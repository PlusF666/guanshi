"""Point-in-time observations of the option to sell a sealed position at the tail."""
import datetime as dt
import json
import sqlite3
from statistics import median

from adaptive import MIN_COVERAGE
from 全市场盯盘 import book_snapshot


class CarryLedger:
    def __init__(self, db):
        self.db = db
        db.executescript("""
            CREATE TABLE IF NOT EXISTS carry_case(
                symbol TEXT NOT NULL, bought TEXT NOT NULL, day TEXT NOT NULL,
                observed TEXT NOT NULL, held_quote TEXT NOT NULL, shares INTEGER NOT NULL,
                market TEXT NOT NULL, reference_seen TEXT, reference_quote TEXT,
                reference_net INTEGER, last_fill TEXT, sold_shares INTEGER NOT NULL DEFAULT 0,
                sold_gross INTEGER NOT NULL DEFAULT 0, sold_net INTEGER NOT NULL DEFAULT 0,
                drawdown_bp INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY(symbol,bought));
            CREATE TABLE IF NOT EXISTS carry_session(
                symbol TEXT NOT NULL, bought TEXT NOT NULL, day TEXT NOT NULL,
                first_seen TEXT NOT NULL, first_quote TEXT NOT NULL, shortage_quote TEXT,
                no_bid INTEGER NOT NULL, thin_bid INTEGER NOT NULL, no_trade INTEGER NOT NULL, bid INTEGER,
                bid_seen TEXT, bid_quote TEXT, PRIMARY KEY(symbol,bought,day));
        """)

    def hold(self, position, quote, now, context, marked_net):
        day = now.strftime("%Y%m%d")
        observed = now.isoformat()
        shares = position["shares"]
        self.db.execute("""INSERT INTO carry_case
            (symbol,bought,day,observed,held_quote,shares,market) VALUES(?,?,?,?,?,?,?)""",
            (position["symbol"], position["day"], day, observed, book_snapshot(quote), shares,
             json.dumps(context, ensure_ascii=False)))
        position["trail"]["carry"] = dict(day=day, observed=observed, shares=shares, peak=marked_net)

    def mark(self, position, marked_net):
        carry = position["trail"]["carry"]
        value = carry.get("realized", 0) + marked_net
        peak = max(carry["peak"], value)
        carry["peak"] = peak
        drawdown = (peak - value) * 10_000 // peak if peak > 0 else 0
        if drawdown > carry.get("drawdown", 0):
            carry["drawdown"] = drawdown
            self.db.execute("UPDATE carry_case SET drawdown_bp=? WHERE symbol=? AND bought=?",
                            (drawdown, position["symbol"], position["day"]))

    def observe(self, position, quote, now, bid, proceeds):
        carry = position["trail"]["carry"]
        self.mark(position, proceeds(position["mark"] * position["shares"]))
        stamp = quote[2]
        day = stamp.strftime("%Y%m%d")
        key = (position["symbol"], position["day"])
        depth = quote[5] * 100 if bid > 0 else 0
        traded = quote[3] > 0
        enough = depth >= carry["shares"] and traded
        if day == carry["day"]:
            if enough and not carry.get("reference") and stamp > dt.datetime.fromisoformat(carry["observed"]):
                gross = bid * carry["shares"]
                self.db.execute("""UPDATE carry_case SET reference_seen=?,reference_quote=?,reference_net=?
                    WHERE symbol=? AND bought=? AND reference_net IS NULL""",
                    (now.isoformat(), book_snapshot(quote), proceeds(gross), *key))
                carry["reference"] = True
            return
        if day < carry["day"]:
            return
        raw = book_snapshot(quote)
        seen = now.isoformat()
        self.db.execute("""INSERT INTO carry_session VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(symbol,bought,day) DO UPDATE SET
              shortage_quote=coalesce(carry_session.shortage_quote,excluded.shortage_quote),
              no_bid=max(carry_session.no_bid,excluded.no_bid),
              thin_bid=max(carry_session.thin_bid,excluded.thin_bid),
              no_trade=max(carry_session.no_trade,excluded.no_trade),
              bid=coalesce(carry_session.bid,excluded.bid),
              bid_seen=coalesce(carry_session.bid_seen,excluded.bid_seen),
              bid_quote=coalesce(carry_session.bid_quote,excluded.bid_quote)
            WHERE excluded.no_bid>carry_session.no_bid OR excluded.thin_bid>carry_session.thin_bid
               OR excluded.no_trade>carry_session.no_trade
               OR (carry_session.bid IS NULL AND excluded.bid IS NOT NULL)""",
            (*key, day, seen, raw, None if enough else raw, int(depth <= 0),
             int(0 < depth < carry["shares"]), int(not traded), bid if enough else None,
             seen if enough else None, raw if enough else None))

    def sold(self, position, stamp, shares, gross, fee, remaining_net):
        carry = position["trail"]["carry"]
        carry["realized"] = carry.get("realized", 0) + gross - fee
        self.mark(position, remaining_net)
        self.db.execute("""UPDATE carry_case SET last_fill=?,sold_shares=sold_shares+?,
            sold_gross=sold_gross+?,sold_net=sold_net+? WHERE symbol=? AND bought=?""",
            (stamp, shares, gross, gross - fee, position["symbol"], position["day"]))


def coverage(names, valid):
    counts = {exchange: [0, 0] for exchange in ("sh", "sz")}
    for symbol in names:
        count = counts.get(symbol[:2])
        if count is not None:
            count[0] += symbol in valid
            count[1] += 1
    reliable = all(total and seen * 100 >= total * MIN_COVERAGE for seen, total in counts.values())
    return counts, reliable


def save_board_close(db, names, quotes, now):
    if now.weekday() >= 5 or now.time() < dt.time(15, 1):
        return
    close = now.replace(hour=15, minute=0, second=0, microsecond=0)
    eligible = {symbol: q for symbol, q in quotes.items()
                if symbol in names and len(q) > 9 and q[9] and q[3] > 0 and close <= q[2] <= now}
    counts, reliable = coverage(names, eligible)
    if not reliable:
        return
    boards = sorted(symbol for symbol, q in eligible.items() if q[0] == q[9])
    with db:
        db.execute("INSERT OR IGNORE INTO carry_board_close VALUES(?,?,?,?)",
                   (now.strftime("%Y%m%d"), now.isoformat(), json.dumps(boards), json.dumps(counts)))


def pulse(db, names, changes, symbol, now, industry, peers):
    """Use only completed snapshots and quotes available at the hold decision."""
    counts, reliable = coverage(names, changes)
    result = {"coverage": counts, "breadth": None, "board": None, "industry": None}
    if reliable:
        result["breadth"] = [sum(value > 0 for value in changes.values()), len(changes)]
    previous = db.execute("SELECT previous_day FROM audit_session WHERE day=?",
                          (now.strftime("%Y%m%d"),)).fetchone()
    if previous and previous[0]:
        row = db.execute("SELECT symbols,observed FROM carry_board_close WHERE day=? AND observed<=?",
                         (previous[0], now.isoformat())).fetchone()
        if row:
            symbols = json.loads(row[0])
            values = [changes[s] for s in symbols if s in changes]
            result["board"] = [previous[0], len(values), len(symbols), comparable_median(values, symbols)]
            result["board_seen"] = row[1]
    if industry:
        peers = [s for s in peers if s != symbol and s in names]
        values = [changes[s] for s in peers if s in changes]
        level = comparable_median(values, peers)
        relative = level - median(changes.values()) if reliable and level is not None else None
        result["industry"] = [industry, len(values), len(peers), relative]
    return result


def comparable_median(values, names):
    if len(values) >= 5 and len(values) * 100 >= len(names) * 70:
        return median(values)


def market_labels(context):
    breadth = context.get("breadth")
    if breadth:
        rises, count = breadth
        market = "偏强" if rises * 100 >= count * 60 else "偏弱" if rises * 100 <= count * 40 else "中性"
    else:
        market = "缺数据"
    board = context.get("board")
    peer = context.get("industry")
    board_return = board[-1] if board else None
    industry_return = peer[-1] if peer else None
    return (market,
            "缺数据" if board_return is None else "上涨" if board_return > 0 else "下跌" if board_return < 0 else "持平",
            "缺数据" if industry_return is None else "强于市场" if industry_return >= .5 else
            "弱于市场" if industry_return <= -.5 else "接近市场")


def show_price(raw):
    quote = json.loads(raw)
    return f"{quote[0][11:19]} @ {quote[4]:.2f}" if quote[4] > 0 and quote[5] else f"{quote[0][11:19]} 无买一"


def report(account_db, review_db, through, now):
    cursor = account_db.cursor()
    cursor.row_factory = sqlite3.Row
    cases = cursor.execute("SELECT * FROM carry_case WHERE day<=? ORDER BY day DESC,observed DESC",
                           (through,)).fetchall()
    next_days = {previous: day for previous, day in review_db.execute(
        "SELECT previous_day,min(day) FROM audit_session WHERE previous_day IS NOT NULL GROUP BY previous_day")}
    today = now.strftime("%Y%m%d")
    lines = ["# 封板续持复盘", "",
             "同一持仓首次决定续持后，用当天第一条较新的足量买一估算卖出。"
             "实际卖出合计扣除佣金和卖出税费，共同比较相同股数。"]
    if not cases:
        return "\n".join((*lines, "", "本账户截至所选日期暂无新版记录的封板续持。"))
    totals = []
    counts = {"当天已退出": 0, "待清仓": 0, "当日缺可卖参照": 0,
              "次日无采样": 0, "次日未见可撮合买一": 0, "次日观察到无买一": 0}
    details = []
    environment = []
    for case in cases:
        day, bought, symbol = (case[key] for key in ("day", "bought", "symbol"))
        next_day = next_days.get(day)
        complete = case["sold_shares"] == case["shares"]
        same_day = complete and case["last_fill"][:10].replace("-", "") == day
        reference = case["reference_net"]
        diff = case["sold_net"] - reference if reference is not None and complete else None
        counts["当天已退出"] += same_day
        counts["待清仓"] += not complete
        counts["当日缺可卖参照"] += reference is None
        date_finished = bool(next_day and (next_day < today or next_day == today and now.time() >= dt.time(14, 57)))
        next_quote = cursor.execute("SELECT * FROM carry_session WHERE symbol=? AND bought=? AND day=?",
                                    (symbol, bought, next_day)).fetchone() if next_day else None
        if same_day:
            next_text = "当天已退出"
        elif not next_day:
            next_text = "次交易日待核"
        elif not next_quote:
            next_text = "未采到个股报价" if date_finished else "等待次日报价"
            counts["次日无采样"] += date_finished
        else:
            counts["次日观察到无买一"] += next_quote["no_bid"]
            shortage = "".join(f" / {text}" for key, text in (
                ("no_bid", "曾无买一"), ("thin_bid", "曾量不足"), ("no_trade", "曾无成交")) if next_quote[key])
            if next_quote["bid"] is not None:
                next_text = show_price(next_quote["bid_quote"]) + shortage
            else:
                counts["次日未见可撮合买一"] += date_finished
                next_text = "未见可撮合买一" + shortage
            next_text = next_day[4:6] + "-" + next_day[6:] + " " + next_text
        fills = case["sold_shares"]
        actual = f"{case['last_fill'][5:16].replace('T', ' ')} / {case['sold_gross'] / fills / 100:.2f}" if fills else "暂无"
        if not complete and fills:
            actual += f"（已卖 {fills} 股）"
        delta = f"{diff/100:+.2f}" if diff is not None else "—"
        benchmark = show_price(case["reference_quote"]) if case["reference_quote"] else "—"
        details.append(f"|{day}|{symbol} / {case['shares']} 股|{show_price(case['held_quote'])}|"
                       f"{benchmark}|{next_text}|{actual}|{delta}|{case['drawdown_bp']/100:.2f}%|")
        context = json.loads(case["market"])
        labels = market_labels(context)
        if complete and not same_day and diff is not None:
            totals.append((labels, diff, reference))
        breadth = context.get("breadth")
        board = context.get("board")
        peer = context.get("industry")
        market = f"{labels[0]} {breadth[0]/breadth[1]:.1%}" if breadth else "缺合格报价"
        board_text = (f"{board[0]} {board[1]}/{board[2]} / {board[3]:+.2f}%" if board and board[3] is not None
                      else "样本不足" if board else "缺昨日封板快照")
        industry_text = (f"{peer[0]} {peer[1]}/{peer[2]} / {peer[3]:+.2f} 点" if peer and peer[3] is not None
                         else "样本不足" if peer else "缺行业归属")
        environment.append(f"|{day}|{symbol}|{market}|{board_text}|{industry_text}|")
    lines.extend(("", f"续持观察 {len(cases)} 笔，已隔夜清仓且有当日参照 {len(totals)} 笔。",
                  " · ".join(f"{name} {count}" for name, count in counts.items()),
                  "单笔估值回撤按已卖净回款加剩余股数的最新价费后估值计算，只覆盖已采集时点。"))
    if totals:
        net = sum(diff for _, diff, _ in totals)
        base = sum(reference for _, _, reference in totals)
        relative = f"（{net/base:+.2%}）" if base > 0 else ""
        lines.append(f"隔夜续持相对当日退出，费后合计 {net/100:+.2f} 元{relative}。")
        lines.extend(("", "|环境|可比较|费后增量（元）|", "|---|---:|---:|"))
        for index, name in enumerate(("市场广度", "昨日封板股反馈", "同行业相对强弱")):
            labels = sorted({labels[index] for labels, _, _ in totals})
            for label in labels:
                deltas = [diff for tags, diff, _ in totals if tags[index] == label]
                lines.append(f"|{name} · {label}|{len(deltas)}|{sum(deltas)/100:+.2f}|")
    lines.extend(("", "## 逐笔记录", "",
                  "|决定日|股票 / 股数|封板报价|当日卖出参照|次日首个足量买一|模拟卖出时间 / 均价|收益差（元）|估值回撤|",
                  "|---|---|---|---|---|---|---:|---:|", *details[:100], "",
                  "## 续持决定时的行情", "",
                  "市场广度是沪深主板上涨占比，各市报价覆盖须达 80%。昨日封板股和同行业反馈取涨跌幅中位数，"
                  "至少 5 只且覆盖名单 70%。同行业使用剔除当前股票后的样本，与主板涨跌幅中位数比较。",
                  "", "|决定日|股票|市场广度|昨日封板股反馈|同行业相对市场|",
                  "|---|---|---|---|---|", *environment[:100], "",
                  "报价只反映实际采集时点的可见深度。选定日期用于筛选续持决定，后续结果随观察更新。"))
    return "\n".join(lines)
