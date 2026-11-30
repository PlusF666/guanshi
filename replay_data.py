"""Store public minute bars for a fixed research sample of main-board stocks."""
import datetime as dt
import hashlib
import json
import math
import sqlite3
import zlib
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import closing
from typing import NamedTuple

import 全市场盯盘 as market

SOURCE = "https://quotes.sina.cn/cn/api/json_v2.php/CN_MarketDataService.getKLineData"
SAMPLE_PER_EXCHANGE = 60


class Bar(NamedTuple):
    minute: int
    opening: float
    close: float
    volume: float
    amount: float


def session_minutes(interval):
    return (*range(570+interval, 691, interval), *range(780+interval, 901, interval))


def fetch(symbol, interval, through):
    raw = json.loads(market.read(f"{SOURCE}?symbol={symbol}&scale={interval}&ma=no&datalen=1023"))
    if not isinstance(raw, list):
        raise ValueError("分钟源未返回列表")
    minutes = set(session_minutes(interval))
    by_day = defaultdict(dict)
    for row in raw:
        stamp = dt.datetime.fromisoformat(row["day"])
        minute = stamp.hour*60+stamp.minute
        day = stamp.date().isoformat()
        if day > through or minute not in minutes:
            continue
        values = tuple(float(row[key]) for key in ("open", "close", "volume", "amount"))
        if all(math.isfinite(v) for v in values) and min(values[:2]) > 0 and min(values[2:]) >= 0:
            by_day[day][minute] = Bar(minute, *values)
    return {day: sorted(bars.values()) for day, bars in by_day.items()}


def refresh(path, names, through):
    with closing(sqlite3.connect(path, timeout=20)) as db:
        db.executescript("""
            CREATE TABLE IF NOT EXISTS replay_symbols(symbol TEXT PRIMARY KEY);
            CREATE TABLE IF NOT EXISTS replay_bars(
                interval INTEGER, symbol TEXT, day TEXT, count INTEGER, data BLOB,
                PRIMARY KEY(interval,symbol,day));
            CREATE TABLE IF NOT EXISTS replay_refresh(
                day TEXT PRIMARY KEY, fetched INTEGER, requested INTEGER);
        """)
        with db:
            db.execute("BEGIN IMMEDIATE")
            symbols = [row[0] for row in db.execute("SELECT symbol FROM replay_symbols ORDER BY symbol")]
            if not symbols:
                for exchange in ("sh", "sz"):
                    listed = [s for s in names if s.startswith(exchange) and market.main_board(s)]
                    symbols.extend(sorted(listed, key=lambda s: hashlib.sha256(s.encode()).digest())
                                   [:SAMPLE_PER_EXCHANGE])
                if not any(s.startswith("sh") for s in symbols) or not any(s.startswith("sz") for s in symbols):
                    raise ValueError("研究样本必须覆盖沪深两市主板")
                db.executemany("INSERT INTO replay_symbols VALUES(?)", [(s,) for s in symbols])
        with ThreadPoolExecutor(max_workers=6) as pool:
            jobs = {pool.submit(fetch, s, period, through): (s, period)
                    for s in symbols for period in (1, 5)}
            received = 0
            for job in as_completed(jobs):
                symbol, period = jobs[job]
                try:
                    records = job.result()
                except (OSError, ValueError, TypeError, KeyError):
                    continue
                if records:
                    received += 1
                with db:
                    db.executemany("""INSERT INTO replay_bars VALUES(?,?,?,?,?)
                        ON CONFLICT(interval,symbol,day) DO UPDATE SET
                        count=excluded.count, data=excluded.data
                        WHERE excluded.count > replay_bars.count""",
                        [(period, symbol, day, len(bars), zlib.compress(json.dumps(bars).encode()))
                         for day, bars in records.items()])
            with db:
                db.execute("INSERT OR REPLACE INTO replay_refresh VALUES(?,?,?)",
                           (through, received, len(jobs)))
    return received, len(jobs)


def load(path, interval):
    with closing(sqlite3.connect(path)) as db:
        days = defaultdict(dict)
        for symbol, day, data in db.execute("SELECT symbol,day,data FROM replay_bars WHERE interval=? ORDER BY day",
                                            (interval,)):
            bars = [Bar(*row) for row in json.loads(zlib.decompress(data))]
            days[day][symbol] = {bar.minute: bar for bar in bars}
        count = db.execute("SELECT count(*) FROM replay_symbols").fetchone()[0]
    return dict(days), count


def previous_refresh(path, day):
    if not path.is_file():
        return None
    with closing(sqlite3.connect(path,timeout=10)) as db:
        exists = db.execute("SELECT 1 FROM sqlite_master WHERE name='replay_refresh'").fetchone()
        if exists:
            return db.execute("SELECT fetched,requested FROM replay_refresh WHERE day=?",(day,)).fetchone()
    return None
