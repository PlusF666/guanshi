"""Adjust the next session's simulated exposure using observed market breadth."""
import datetime as dt
from math import isfinite

from 全市场盯盘 import CN

DEFENSIVE_CAP = 20
MIN_COVERAGE = 80


class AdaptivePolicy:
    def __init__(self, db):
        self.db = db
        with db:
            db.execute("""CREATE TABLE IF NOT EXISTS adaptive_close(
                day TEXT PRIMARY KEY, observed TEXT NOT NULL, rising INTEGER NOT NULL,
                sh_count INTEGER NOT NULL, sh_total INTEGER NOT NULL,
                sz_count INTEGER NOT NULL, sz_total INTEGER NOT NULL, cap INTEGER)""")
            db.execute("""CREATE TABLE IF NOT EXISTS adaptive_session(
                day TEXT PRIMARY KEY, cap INTEGER NOT NULL, source TEXT)""")

    def observe_close(self, names, quotes, observed):
        if observed.weekday() >= 5 or observed.time() < dt.time(15, 1):
            return
        totals = {"sh": 0, "sz": 0}
        valid = totals.copy()
        rising = 0
        start = observed.replace(hour=15, minute=0, second=0, microsecond=0)
        for symbol in names:
            exchange = symbol[:2]
            if exchange not in totals:
                continue
            totals[exchange] += 1
            quote = quotes.get(symbol)
            if quote and start <= quote[2] <= observed and quote[3] > 0 and isfinite(quote[1]):
                valid[exchange] += 1
                rising += quote[1] > 0
        count = sum(valid.values())
        reliable = all(totals[e] and valid[e]*100 >= totals[e]*MIN_COVERAGE for e in totals)
        cap = None
        if reliable:
            cap = 50 if rising*100 >= count*60 else 20 if rising*100 <= count*40 else 35
        with self.db:
            self.db.execute("""INSERT INTO adaptive_close VALUES(?,?,?,?,?,?,?,?)
                ON CONFLICT(day) DO UPDATE SET observed=excluded.observed,rising=excluded.rising,
                sh_count=excluded.sh_count,sh_total=excluded.sh_total,
                sz_count=excluded.sz_count,sz_total=excluded.sz_total,cap=excluded.cap
                WHERE adaptive_close.cap IS NULL
                  AND (excluded.cap IS NOT NULL OR
                       excluded.sh_count+excluded.sz_count > adaptive_close.sh_count+adaptive_close.sz_count)""",
                (observed.strftime("%Y%m%d"), observed.isoformat(), rising,
                 valid["sh"], totals["sh"], valid["sz"], totals["sz"], cap))

    def close(self, day):
        return self.db.execute("SELECT * FROM adaptive_close WHERE day=?", (day,)).fetchone()

    def for_day(self, day):
        applied = self.db.execute("SELECT cap,source FROM adaptive_session WHERE day=?", (day,)).fetchone()
        if applied:
            return applied
        previous = dt.datetime.strptime(day, "%Y%m%d").date()-dt.timedelta(days=1)
        while previous.weekday() >= 5:
            previous -= dt.timedelta(days=1)
        source = previous.strftime("%Y%m%d")
        row = self.close(source)
        if row and row[-1] is not None:
            return row[-1], source
        return DEFENSIVE_CAP, None

    def begin_session(self, day):
        cap, source = self.for_day(day)
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO adaptive_session VALUES(?,?,?)", (day,cap,source))
        return self.for_day(day)

    def describe(self, day):
        running = self.db.execute("SELECT cap,source FROM adaptive_session WHERE day=?", (day,)).fetchone()
        used = "当日暂无入场仓位记录"
        if running:
            cap, source = running
            basis = f"{source[4:6]}-{source[6:]} 收盘" if source else "前一工作日缺少合格收盘样本"
            used = f"当日入场上限 {cap}%（{basis}）"
        row = self.close(day)
        if not row:
            return used+" · 当日暂无收盘判断"
        _, stamp, up, sh, sh_total, sz, sz_total, next_cap = row
        sample = f"沪 {sh}/{sh_total} · 深 {sz}/{sz_total}"
        if next_cap is None:
            return used+f"\n收盘样本不足（{sample}） · 下一工作日采用 {DEFENSIVE_CAP}%"
        return used+f"\n{dt.datetime.fromisoformat(stamp).astimezone(CN):%H:%M} 收盘上涨占比 {up/(sh+sz):.1%}（{sample}） · 下一工作日上限 {next_cap}%"
