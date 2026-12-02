"""Forward quote evidence and matched controls for the main-board breakout."""
import datetime as dt
import json
from math import log

from audit_metrics import format_summary, required_shares, summarize
from industry import INDUSTRY_SOURCE
from paper import entry_block, fen, live
from 全市场盯盘 import book_snapshot as snapshot

KINDS = ("分钟突破", "连续确认")
ENTRY_WINDOW = 90
PAIR_MAX_SECONDS = 30


def fresh(quote, now):
    return (quote and len(quote)>=8 and quote[3]>0 and live(now) and live(quote[2])
            and quote[2].date()==now.date() and 0<=(now-quote[2]).total_seconds()<=60)


def buyable(quote, now):
    if not fresh(quote,now) or entry_block(quote,now):
        return False
    shares = required_shares(fen(quote[6]))
    return bool(shares and quote[7]*100>=shares)


def sellable(quote, now, shares):
    return bool(fresh(quote,now) and quote[4]>0 and quote[5]*100>=shares)


class ExecutionAudit:
    def __init__(self,db):
        self.db=db
        self.industries={}
        self.members={}
        self.industry_seen=None
        self.check_day=None
        self.checks={}
        self.confirmed=set()
        self.session_day=None
        db.executescript("""
            CREATE TABLE IF NOT EXISTS audit_session(
                day TEXT PRIMARY KEY, first_quote TEXT, previous_day TEXT);
            CREATE TABLE IF NOT EXISTS audit_industry_snapshot(
                day TEXT PRIMARY KEY, seen TEXT NOT NULL, mapping TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS audit_signal(
                id INTEGER PRIMARY KEY, day TEXT NOT NULL, minute TEXT NOT NULL,
                symbol TEXT NOT NULL, kind TEXT NOT NULL, price REAL NOT NULL, upper REAL,
                found TEXT NOT NULL, lag REAL NOT NULL, profile INTEGER NOT NULL,
                quote TEXT, status TEXT NOT NULL, industry TEXT, industry_seen TEXT,
                UNIQUE(day,minute,symbol,kind));
            CREATE INDEX IF NOT EXISTS audit_signal_by_symbol
                ON audit_signal(day,symbol,kind);
            CREATE TABLE IF NOT EXISTS audit_leg(
                id INTEGER NOT NULL, role INTEGER NOT NULL, symbol TEXT NOT NULL,
                initial_quote TEXT NOT NULL, entry_status TEXT NOT NULL,
                entry_seen TEXT, entry_quote TEXT, shares INTEGER, ask INTEGER,
                first_sell_seen TEXT, first_sell_quote TEXT, sell_seen TEXT, sell_quote TEXT,
                bid INTEGER, PRIMARY KEY(id,role));
            CREATE INDEX IF NOT EXISTS audit_leg_work
                ON audit_leg(entry_status, sell_seen, id);
            CREATE TABLE IF NOT EXISTS audit_holding_exit(
                profile INTEGER NOT NULL, bought TEXT NOT NULL, symbol TEXT NOT NULL,
                shares INTEGER NOT NULL, first_seen TEXT NOT NULL, first_quote TEXT NOT NULL,
                sell_seen TEXT, sell_quote TEXT, PRIMARY KEY(profile,bought,symbol));
            CREATE TABLE IF NOT EXISTS audit_nav(
                profile INTEGER NOT NULL, day TEXT NOT NULL, seen TEXT NOT NULL,
                equity INTEGER NOT NULL, PRIMARY KEY(profile,day));
        """)

    def set_industries(self,mapping,observed):
        day=observed.strftime("%Y%m%d")
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO audit_industry_snapshot VALUES(?,?,?)",
                            (day,observed.isoformat(),json.dumps(mapping,ensure_ascii=False)))
        self.restore_industries(day)

    def restore_industries(self,day):
        row=self.db.execute("SELECT seen,mapping FROM audit_industry_snapshot WHERE day=?",(day,)).fetchone()
        if not row:
            return False
        observed,mapping=row
        mapping=json.loads(mapping)
        self.industries=mapping
        self.members={}
        for symbol,industry in mapping.items():
            self.members.setdefault(industry,[]).append(symbol)
        self.industry_seen=dt.datetime.fromisoformat(observed)
        return True

    def _select_day(self,day):
        if self.check_day==day:
            return
        self.check_day=day
        self.checks={}
        self.confirmed={symbol for symbol, in self.db.execute(
            "SELECT DISTINCT sym FROM signals WHERE day=? AND rule='连续确认' AND found IS NOT NULL",(day,))}

    def checked(self,day,symbol,stamp,ok):
        if not ok:
            return
        self._select_day(day)
        self.checks[symbol]=dt.datetime.fromisoformat(stamp)

    def choose_control(self,symbol,quote,quotes,now,industry):
        price,_,stamp,volume=quote[:4]
        options=[]
        for candidate in self.members.get(industry,()):
            checked=self.checks.get(candidate)
            if (candidate==symbol or candidate[:2]!=symbol[:2] or candidate in self.confirmed or not checked
                    or not 0<=(now-checked).total_seconds()<=180):
                continue
            other=quotes.get(candidate)
            if not buyable(other,now) or abs((other[2]-stamp).total_seconds())>PAIR_MAX_SECONDS:
                continue
            price_ratio=other[0]/price
            value_ratio=other[0]*other[3]/(price*volume)
            if 2/3<=price_ratio<=1.5 and .5<=value_ratio<=2:
                options.append((abs(log(price_ratio))+abs(log(value_ratio)),candidate))
        return min(options)[1] if options else None

    def record(self,day,minute,symbol,kind,found,price,upper,quote,quotes,profile=0):
        # The observation is shared across accounts. Keep the legacy profile column.
        end=dt.datetime.strptime(day+minute,"%Y%m%d%H%M").replace(tzinfo=found.tzinfo)+dt.timedelta(minutes=1)
        lag=(found-end).total_seconds()
        status="首次突破记录"
        control=None
        industry=None
        mapped=self.industry_seen and self.industry_seen.date()==found.date() and self.industry_seen<=found
        if mapped:
            industry=self.industries.get(symbol)
        if kind=="连续确认":
            self._select_day(day)
            self.confirmed.add(symbol)
            if not live(found) or not 0<=lag<=ENTRY_WINDOW:
                status="盘后或超时发现"
            elif not fresh(quote,found):
                status="缺少发现时有效盘口"
            elif not buyable(quote,found):
                status=entry_block(quote,found) or "发现时卖一数量不足"
            elif self.db.execute("""SELECT 1 FROM audit_signal a JOIN audit_leg b ON a.id=b.id
                                    WHERE a.day=? AND a.symbol=? AND b.role=0""",(day,symbol)).fetchone():
                status="同股同日已有入样"
            else:
                control=self.choose_control(symbol,quote,quotes,found,industry)
                status="已匹配" if control else "缺当日行业" if not industry else "未找到符合条件的同行"
        with self.db:
            inserted=self.db.execute("""INSERT OR IGNORE INTO audit_signal
                (day,minute,symbol,kind,price,upper,found,lag,profile,quote,status,industry,industry_seen)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (day,minute,symbol,kind,price,upper,found.isoformat(),lag,profile,snapshot(quote),
                 status,industry,self.industry_seen.isoformat() if mapped else None))
            if inserted.rowcount and status in ("已匹配","缺当日行业","未找到符合条件的同行"):
                event=inserted.lastrowid
                self.add_leg(event,0,symbol,quote)
                if control:
                    self.add_leg(event,1,control,quotes[control])

    def add_leg(self,event,role,symbol,quote):
        self.db.execute("""INSERT INTO audit_leg(id,role,symbol,initial_quote,entry_status)
                           VALUES(?,?,?,?,'待入场参照')""",(event,role,symbol,snapshot(quote)))

    def confirm_session(self,day,previous):
        if not previous or previous>=day:
            return
        self.confirm_sessions((previous,day))

    def confirm_sessions(self,dates):
        with self.db:
            self.db.executemany("""INSERT INTO audit_session(day,previous_day) VALUES(?,?)
                ON CONFLICT(day) DO UPDATE SET previous_day=excluded.previous_day""",
                zip(dates[1:], dates[:-1]))

    def observe(self,quotes,now,has_fresh):
        day=now.strftime("%Y%m%d")
        earliest=(now.date()-dt.timedelta(days=7)).strftime("%Y%m%d")
        if not live(now):
            return
        if has_fresh and day!=self.session_day:
            with self.db:
                self.db.execute("""INSERT INTO audit_session(day,first_quote) VALUES(?,?)
                    ON CONFLICT(day) DO UPDATE SET first_quote=coalesce(first_quote,excluded.first_quote)""",
                    (day,now.isoformat()))
            self.session_day=day
        pending=self.db.execute("""SELECT l.id,l.role,l.symbol,a.found,l.entry_status,l.shares,l.first_sell_seen
            FROM audit_leg l JOIN audit_signal a ON a.id=l.id
            WHERE (l.entry_status='待入场参照' OR (l.entry_status='已有入场参照' AND l.sell_seen IS NULL))
            AND a.day>=? AND a.day<=?""",(earliest,day)).fetchall()
        if not pending:
            return
        observed=now.isoformat()
        with self.db:
            for event,role,symbol,found,stage,shares,first_sell in pending:
                quote=quotes.get(symbol)
                signal_time=dt.datetime.fromisoformat(found)
                if stage=="待入场参照":
                    delay=(now-signal_time).total_seconds()
                    if delay>ENTRY_WINDOW or signal_time.date()<now.date():
                        self.db.execute("UPDATE audit_leg SET entry_status='入场窗口内无合格报价' WHERE id=? AND role=?",(event,role))
                    elif 0<=delay and buyable(quote,now) and quote[2]>signal_time:
                        ask=fen(quote[6])
                        self.db.execute("""UPDATE audit_leg SET entry_status='已有入场参照',entry_seen=?,
                            entry_quote=?,shares=?,ask=? WHERE id=? AND role=?""",
                            (observed,snapshot(quote),required_shares(ask),ask,event,role))
                elif signal_time.date()<now.date() and fresh(quote,now):
                    if not first_sell:
                        self.db.execute("""UPDATE audit_leg SET first_sell_seen=?,first_sell_quote=?
                            WHERE id=? AND role=?""",(observed,snapshot(quote),event,role))
                    if sellable(quote,now,shares):
                        self.db.execute("""UPDATE audit_leg SET sell_seen=?,sell_quote=?,bid=?
                            WHERE id=? AND role=?""",(observed,snapshot(quote),fen(quote[4]),event,role))

    def holding(self,profile,position,quotes,now):
        if not position or position["day"]>=now.date().isoformat():
            return
        symbol=position["symbol"]
        quote=quotes.get(symbol)
        if not fresh(quote,now):
            return
        key=(profile,position["day"],symbol)
        if self.db.execute("SELECT sell_seen FROM audit_holding_exit WHERE profile=? AND bought=? AND symbol=? AND sell_seen IS NOT NULL",key).fetchone():
            return
        stamp=now.isoformat()
        raw=snapshot(quote)
        executable=sellable(quote,now,position["shares"])
        with self.db:
            self.db.execute("""INSERT INTO audit_holding_exit VALUES(?,?,?,?,?,?,?,?)
                ON CONFLICT(profile,bought,symbol) DO UPDATE SET
                  sell_seen=excluded.sell_seen,sell_quote=excluded.sell_quote
                WHERE audit_holding_exit.sell_seen IS NULL AND excluded.sell_seen IS NOT NULL""",
                (*key,position["shares"],stamp,raw,stamp if executable else None,raw if executable else None))

    def account_close(self,profile,state,quotes,now):
        if now.weekday()>=5 or now.time()<dt.time(15,1):
            return
        if not any(q[3]>0 and q[2].date()==now.date() and q[2].time()>=dt.time(15) for q in quotes.values()):
            return
        pos=state["position"]
        if pos:
            mark=dt.datetime.fromisoformat(pos["marked"])
            if mark.date()!=now.date() or mark.time()<dt.time(15):
                return
        equity=state["cash"]+(pos["shares"]*pos["mark"] if pos else 0)
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO audit_nav VALUES(?,?,?,?)",
                            (profile,now.strftime("%Y%m%d"),now.isoformat(),equity))

    def pairs(self):
        rows=self.db.execute("""SELECT a.day,s.ask,s.bid,c.ask,c.bid,s.entry_seen,c.entry_seen,
                   s.sell_seen,c.sell_seen,s.entry_quote,c.entry_quote,s.sell_quote,c.sell_quote
            FROM audit_signal a JOIN audit_leg s ON s.id=a.id AND s.role=0
            JOIN audit_leg c ON c.id=a.id AND c.role=1
            JOIN audit_session b ON b.day=replace(substr(s.sell_seen,1,10),'-','') AND b.previous_day=a.day
            WHERE s.bid IS NOT NULL AND c.bid IS NOT NULL ORDER BY a.day,a.id""")
        for *prices,se,ce,sx,cx,eq,ec,xq,xc in rows:
            observed=tuple(map(dt.datetime.fromisoformat,(se,ce,sx,cx)))
            sourced=tuple(dt.datetime.fromisoformat(json.loads(raw)[0]) for raw in (eq,ec,xq,xc))
            def aligned(stamps):
                entry_a,entry_b,exit_a,exit_b=stamps
                return (exit_a.date()==exit_b.date()
                        and abs((entry_a-entry_b).total_seconds())<=PAIR_MAX_SECONDS
                        and abs((exit_a-exit_b).total_seconds())<=PAIR_MAX_SECONDS)
            if aligned(observed) and aligned(sourced):
                yield tuple(prices)

    def day_markdown(self,day,profile):
        lines=["# 盘中执行证据", "", "## 累计配对检验", ""]
        pairs=list(self.pairs())
        lines.extend(format_summary(summarize(pairs)))
        regimes={day:cap if source else None for day,cap,source in self.db.execute(
            "SELECT day,cap,source FROM adaptive_session")}
        for cap,name in ((20,"偏弱"),(35,"中性"),(50,"偏强"),(None,"未判定")):
            subset=[pair for pair in pairs if regimes.get(pair[0])==cap]
            if subset:
                result=summarize(subset)
                if result.pairs:
                    lines.append(f"- {name}行情 · {result.days} 个信号日 · {result.pairs} 对 · 平均超额 {result.excess_return*100:+.2f} 个百分点")
        daily=[equity for equity, in self.db.execute(
            "SELECT equity FROM audit_nav WHERE profile=? ORDER BY day",(profile,))]
        if len(daily)>=2:
            peak=daily[0]
            drawdown=0.
            for equity in daily:
                peak=max(peak,equity)
                if peak:
                    drawdown=max(drawdown,1-equity/peak)
            lines.append(f"本账户已记录 {len(daily)} 个收盘估值日，最大回撤 {drawdown:.2%}。")
        lines.extend(("", "每只股票每天最多选入一次。配对必须同交易所、同行业，价格和同时点累计成交额近似，并且对照当时近期已扫描且尚未确认突破。各用 1 万元预算，以观察到的双边盘口估算。",
            "入场取发现后 90 秒内首个合格报价。退出取下一交易日首次有足够买一量的观察报价，由指数交易日历核对。配对两边入场及退出的观察时间各须相差不超过 30 秒。报价仅作可成交性估计。", "",
            f"## {day[:4]}-{day[4:6]}-{day[6:]} 的记录", ""))
        counts=self.db.execute("SELECT status,count(*) FROM audit_signal WHERE day=? AND kind='连续确认' GROUP BY status ORDER BY count(*) DESC",(day,)).fetchall()
        session=self.db.execute("SELECT first_quote,previous_day FROM audit_session WHERE day=?",(day,)).fetchone()
        if session and session[0]:
            lines.append(f"首轮有效行情 {session[0][11:19]}。")
        sector=self.db.execute("SELECT seen,mapping FROM audit_industry_snapshot WHERE day=?",(day,)).fetchone()
        if sector:
            lines.append(f"行业快照 {sector[0][11:19]}，共 {len(json.loads(sector[1]))} 只股票，来源为{INDUSTRY_SOURCE}。")
        else:
            lines.append("尚无覆盖合格的当日行业快照。行业分类至少覆盖样本名录的 60%，两市分别至少覆盖 40%。未分类股票仍记录盘口。")
        if not counts:
            lines.append("这一天暂无新版保存的连续确认盘口证据。")
        else:
            lines.append(" · ".join(f"{reason} {count} 条" for reason,count in counts))
        lines.extend(("", "|分钟|股票|发现时间|发现时买一/卖一|账户结果|配对|次日首个可卖参照|","|---|---|---|---|---|---|---|"))
        recent=self.db.execute("""SELECT a.minute,a.symbol,a.found,a.quote,act.outcome,a.status,c.symbol,c.entry_status,s.entry_status,s.sell_quote,s.sell_seen,b.previous_day
            FROM audit_signal a
            LEFT JOIN account_actions act ON act.profile=? AND act.found=a.found AND act.sym=a.symbol
            LEFT JOIN audit_leg s ON s.id=a.id AND s.role=0
            LEFT JOIN audit_leg c ON c.id=a.id AND c.role=1
            LEFT JOIN audit_session b ON b.day=replace(substr(s.sell_seen,1,10),'-','')
            WHERE a.day=? AND a.kind='连续确认'
            ORDER BY (s.id IS NOT NULL) DESC,a.found DESC LIMIT 100""",(profile,day)).fetchall()
        for hm,symbol,found,raw,action,status,control,control_stage,stage,sold,sell_seen,previous in recent:
            q=json.loads(raw) if raw else None
            book=f"{q[4]:.2f}×{q[5]}手 / {q[6]:.2f}×{q[7]}手（{q[0][11:19]}）" if q and len(q)>=8 else "—"
            group=f"{control[2:]} · {control_stage}" if control else status
            outcome=stage or "—"
            if sold:
                sq=json.loads(sold)
                outcome=f"{sell_seen[:16].replace('T',' ')} · {sq[4]:.2f}"
                if previous!=day:
                    outcome+="（次日未核实）"
            lines.append(f"|{hm[:2]}:{hm[2:]}|{symbol[2:]}|{found[11:19]}|{book}|{action or '—'}|{group}|{outcome}|")
        holding=self.db.execute("""SELECT bought,symbol,shares,first_seen,first_quote,sell_seen,sell_quote
            FROM audit_holding_exit WHERE profile=? AND replace(substr(first_seen,1,10),'-','')=?
            ORDER BY first_seen""",(profile,day)).fetchall()
        if holding:
            lines.extend(("","## 本账户持仓可卖报价",""))
        for bought,symbol,shares,first,raw,sell,raw_sell in holding:
            quote=json.loads(raw)
            trade=f"{sell[11:19]} 买一 {json.loads(raw_sell)[4]:.2f}" if sell else "暂无足量买一"
            lines.append(f"- {symbol[2:]}（{bought} 买入，{shares} 股），{first[11:19]} 首次观察到买一 {quote[4]:.2f}、{quote[5]} 手。首次足量报价 {trade}。")
        return "\n".join(lines)
