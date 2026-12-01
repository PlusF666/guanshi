"""Forward-only paired paper accounts and a durable daily review."""
import sqlite3
from math import isfinite
from adaptive import AdaptivePolicy
from carry import pulse, save_board_close
from experiments import Experiments
from execution_audit import ExecutionAudit, fresh
from paper import Account, TRAILING, buy_shares, commission, entry_block, fen, live
from 全市场盯盘 import SIGNAL_WINDOW, confirmation_end

RULES={"连续确认":"历史 · 连续确认","分钟突破":"历史 · 首次突破"}
class Review:
    def __init__(self,root):
        self.db=sqlite3.connect(root/"观市每日复盘.sqlite3",timeout=5)
        self.accounts={rule:Account(root/("对照_"+rule+".sqlite3")) for rule in RULES}
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS coverage(day TEXT,hm TEXT,quotes INTEGER DEFAULT 0,PRIMARY KEY(day,hm));
        CREATE TABLE IF NOT EXISTS signals(day TEXT,hm TEXT,sym TEXT,rule TEXT,found TEXT,delay REAL,outcome TEXT,
          PRIMARY KEY(day,hm,sym,rule));
        CREATE TABLE IF NOT EXISTS actual(found TEXT,sym TEXT,outcome TEXT,PRIMARY KEY(found,sym));
        CREATE TABLE IF NOT EXISTS marks(day TEXT,rule TEXT,equity INTEGER,peak INTEGER,drawdown REAL,
          PRIMARY KEY(day,rule));
        """)
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS progress(day PRIMARY KEY,total,done,success);
        CREATE TABLE IF NOT EXISTS checks(day,sym,stamp,ok,PRIMARY KEY(day,sym,stamp));
        CREATE INDEX IF NOT EXISTS signal_lookup ON signals(day,sym,hm);
        CREATE TABLE IF NOT EXISTS account_actions(profile,found,sym,outcome,PRIMARY KEY(profile,found,sym));
        CREATE TABLE IF NOT EXISTS signal_scan(day TEXT,hm TEXT,sym TEXT,source TEXT,
          PRIMARY KEY(day,hm,sym));
        CREATE TABLE IF NOT EXISTS carry_board_close(
          day TEXT PRIMARY KEY, observed TEXT NOT NULL, symbols TEXT NOT NULL, coverage TEXT NOT NULL);
        """)
        self.experiments=Experiments(root,self.db)
        self.adaptive=AdaptivePolicy(self.db)
        self.audit=ExecutionAudit(self.db)
        self.profile=1
        self.minute=None
    def heartbeat(self,now,quotes=False):
        day,hm=now.strftime("%Y%m%d"),now.strftime("%H%M")
        if now.weekday()>=5 or not ("0930"<=hm<"1130" or "1300"<=hm<"1500"):return
        if self.minute==(day,hm) and not quotes:return
        self.minute=(day,hm)
        with self.db:
            self.db.execute("INSERT INTO coverage VALUES(?,?,?) ON CONFLICT(day,hm) DO UPDATE SET quotes=max(quotes,excluded.quotes)",(day,hm,int(quotes)))
    def signal(self,day,hm,sym,rule,found,new,source=None,*,compare=True):
        end=confirmation_end(day,hm)
        lag=(found-end).total_seconds()
        account=self.accounts[rule]
        with self.db:
            args=(day,hm,sym,rule)
            if self.db.execute("SELECT 1 FROM signals WHERE day=? AND hm=? AND sym=? AND rule=?",args).fetchone():return
            if not new:reason="旧记录：首次发现未知"
            elif not live(found) or lag>SIGNAL_WINDOW or lag<0:reason="盘后或超时发现"
            elif not compare:reason="盘中发现"
            else:
                s=account.state()
                if s["position"]:reason="已有持仓"
                elif s["pending"]:reason="已有候单"
                else:
                    account.signal(day,hm,sym,found)
                    reason="候单" if account.state()["pending"] else "未接受"
            self.db.execute("INSERT INTO signals VALUES(?,?,?,?,?,?,?)",(*args,found.isoformat() if new else None,lag if new else None,reason))
            if rule=="连续确认" and new and source:
                self.db.execute("INSERT OR IGNORE INTO signal_scan VALUES(?,?,?,?)",(day,hm,sym,source))

    def discovery(self,day):
        rows=self.db.execute("""SELECT coalesce(c.source,'旧记录'),count(*),
            count(CASE WHEN s.outcome!='盘后或超时发现' AND s.delay BETWEEN 0 AND ? THEN 1 END)
            FROM signals s LEFT JOIN signal_scan c ON c.day=s.day AND c.hm=s.hm AND c.sym=s.sym
            WHERE s.day=? AND s.rule='连续确认' AND s.found IS NOT NULL
            GROUP BY 1 ORDER BY 1""",(SIGNAL_WINDOW,day)).fetchall()
        count=sum(row[1] for row in rows)
        if not count:
            return "90 秒内发现 · 暂无首次发现记录"
        timely=sum(row[2] for row in rows)
        parts=" · ".join(f"{source} {yes}/{total}" for source,total,yes in rows)
        return f"90 秒内发现 {timely}/{count}（{timely/count:.1%}） · {parts}"
    def scan(self,data,now,fresh):
        self.heartbeat(now,bool(fresh))
        self.experiments.scan(data,now)
        day=now.strftime("%Y%m%d")
        with self.db:
            for rule,a in self.accounts.items():
                before=a.state();a.scan(data,now);after=a.state()
                order=before["pending"]
                if order and order["side"]=="买入" and not after["pending"]:
                    outcome="已模拟成交" if after["position"] else after["note"]
                    self.db.execute("UPDATE signals SET outcome=? WHERE rule=? AND found=? AND sym=?",(outcome,rule,order["time"],order["symbol"]))
                pos=after["position"]
                eq=after["cash"]+(pos["shares"]*pos["mark"] if pos else 0)
                prev=self.db.execute("SELECT peak,drawdown FROM marks WHERE rule=? AND day<=? ORDER BY day DESC LIMIT 1",(rule,day)).fetchone() or (500000,0)
                peak=max(eq,prev[0]);dd=max(prev[1],1-eq/peak)
                self.db.execute("INSERT OR REPLACE INTO marks VALUES(?,?,?,?,?)",(day,rule,eq,peak,dd))
    def primary_signals(self,account,candidates,quotes,now):
        ranked = []
        for candidate in candidates:
            distance = (candidate.price-candidate.upper)/candidate.upper if candidate.upper>0 else float("inf")
            ranked.append((candidate.day,candidate.minute,distance,candidate.symbol,candidate))
        for _,_,distance,_,candidate in sorted(ranked):
            self.primary_signal(account,candidate[:4],quotes.get(candidate.symbol),decided=now,
                                entry_distance=distance if isfinite(distance) else None)

    def primary_signal(self,account,args,quote,*,decided=None,entry_distance=None):
        day,hm,sym,found=args
        key=(found.isoformat(),sym)
        state=account.state()
        now=decided or found
        if decided is not None and (not live(now) or not 0 <= (now-confirmation_end(day,hm)).total_seconds() <= SIGNAL_WINDOW):
            reason="执行时信号已超时"
        else:
            reason="已有持仓" if state["position"] else "已有候单" if state["pending"] else entry_block(quote,now)
        if not reason and self.experiments.evidence(sym,found)[1]:
            reason="近30日已知预亏公告"
        if not reason:
            cap, source = self.adaptive.begin_session(day)
            if decided is not None:
                budget=state["cash"]*cap//100
                ask=fen(quote[6])
                if not buy_shares(budget,ask,quote[7]):
                    reason="仓位上限内不足一手" if budget<100*ask+commission(100*ask) else "可用资金或盘口数量不足"
            if not reason:
                account.signal(*args,filtered=True,allocation=cap,allocation_source=source,
                               exit_policy=TRAILING,decided=decided,entry_distance=entry_distance)
                order=account.state()["pending"]
                reason="候单" if order and order["symbol"]==sym and order.get("found",order["time"])==key[0] else "未接受"
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO account_actions VALUES(?,?,?,?)",(self.profile,*key,reason))
            self.db.execute("INSERT OR IGNORE INTO actual VALUES(?,?,?)",(*key,reason))
    def market_close(self,names,data,now):
        self.adaptive.observe_close(names,data,now)
        save_board_close(self.db,names,data,now)

    def carry_context(self,names,data,now,symbol):
        changes = {s: q[1] for s, q in data.items() if s in names and fresh(q, now) and isfinite(q[1])}
        seen = self.audit.industry_seen
        industry = self.audit.industries.get(symbol) if seen and seen.date() == now.date() and seen <= now else None
        context = pulse(self.db, names, changes, symbol, now, industry, self.audit.members.get(industry, ()))
        if industry:
            context["industry_seen"] = seen.isoformat()
        return context

    def primary_scan(self,account,data,now,names=None):
        before=account.state()
        pending=before["pending"]
        self.audit.holding(self.profile,before["position"],data,now)
        account.scan(data,now,market_context=lambda symbol:self.carry_context(names or {},data,now,symbol))
        if now.hour>=15:
            self.audit.account_close(self.profile,account.state(),data,now)
        if pending and pending["side"]=="买入":
            state=account.state()
            if not state["pending"]:
                found=pending.get("found",pending["time"])
                with self.db:
                    self.db.execute("UPDATE account_actions SET outcome=? WHERE profile=? AND found=? AND sym=?",("已模拟成交" if state["position"] else state["note"],self.profile,found,pending["symbol"]))
                    self.db.execute("UPDATE actual SET outcome=? WHERE found=? AND sym=?",("已模拟成交" if state["position"] else state["note"],found,pending["symbol"]))
    def report(self,day,category="全部"):
        coverage=self.db.execute("SELECT count(*),coalesce(sum(quotes),0) FROM coverage WHERE day=?",(day,)).fetchone()
        stats=[]
        for rule,name in RULES.items():
            total,timely,bought=self.db.execute("SELECT count(*),count(CASE WHEN outcome NOT IN ('旧记录：首次发现未知','盘后或超时发现') THEN 1 END),count(CASE WHEN outcome='已模拟成交' THEN 1 END) FROM signals WHERE day=? AND rule=?",(day,rule)).fetchone()
            mark=self.db.execute("SELECT equity,drawdown FROM marks WHERE day=? AND rule=?",(day,rule)).fetchone()
            stats.append((name,str(total),str(timely),str(bought),f"{100*bought/timely:.1f}%" if timely else "—",f"{(mark[0]-500000)/100:+.2f}" if mark else "—",f"{100*mark[1]:.2f}%" if mark else "—"))
        clause={"全部":"","本账户已成交":" AND a.outcome='已模拟成交'","盘中未成交":" AND s.found IS NOT NULL AND s.delay BETWEEN 0 AND 90 AND s.outcome!='盘后或超时发现' AND coalesce(a.outcome,'')!='已模拟成交'","盘后或超时":" AND s.outcome='盘后或超时发现'"}[category]
        rows=self.db.execute("SELECT s.hm,s.sym,s.rule,s.found,s.delay,s.outcome,a.outcome FROM signals s LEFT JOIN account_actions a ON a.profile=? AND s.found=a.found AND s.sym=a.sym AND s.rule='连续确认' AND s.outcome NOT IN ('旧记录：首次发现未知','盘后或超时发现') WHERE s.day=?"+clause+" ORDER BY s.hm DESC,s.sym LIMIT 500",(self.profile,day))
        detail=[(hm,sym,rule,t[11:19] if t else "未知",f"{delay:.0f}" if delay is not None else "—",reason,actual or (reason if rule=="连续确认" and reason in ("盘后或超时发现","旧记录：首次发现未知") else "—")) for hm,sym,rule,t,delay,reason,actual in rows]
        return coverage,stats,detail
