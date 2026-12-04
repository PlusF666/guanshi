"""Local forward-only paper account; money and prices in integer fen."""
import datetime as dt
import json
import sqlite3
from carry import CarryLedger
from 全市场盯盘 import SIGNAL_WINDOW, confirmation_end, main_board
from decimal import Decimal, ROUND_HALF_UP
from typing import NamedTuple

TRAILING = "移动止盈 v3"
MIN_TRIM_FEN = 100_000
LATE_EXIT = "尾盘退出"
NOTICE_RISK = "近30日已知预亏公告"

def fen(price):
    return int((Decimal(str(price))*100).quantize(Decimal("1"),rounding=ROUND_HALF_UP))

def commission(gross):
    return max(500,(gross+1000)//2000)

def sell_fee(gross):
    return commission(gross) + (gross + 1000) // 2000

def sale_proceeds(gross):
    return gross - sell_fee(gross) if gross else 0

def live(t):
    return t.weekday()<5 and ("0930"<=t.strftime("%H%M")<"1130" or "1300"<=t.strftime("%H%M")<"1457")

def entry_block(quote, now):
    if not quote or not 0 <= (now-quote[2]).total_seconds() <= 60:
        return "缺少当时有效报价"
    if len(quote)<9 or quote[8] is None:
        return "缺少开盘价或昨收"
    if quote[8]>0.03:
        return "高开超过3%"
    bid,ask=fen(quote[4]),fen(quote[6])
    if not (0<bid<=ask and quote[5]>0 and quote[7]>0):
        return "缺少有效双边盘口"
    if (ask-bid)*1000>bid*2:
        return "买卖价差超过0.20%"
    return ""


def buy_shares(budget, price, lots):
    qty = min(budget//price, int(lots)*100)//100*100
    while qty and qty*price+commission(qty*price)>budget:
        qty -= 100
    return qty

class Exit(NamedTuple):
    shares: int
    reason: str
    recheck: bool = False


def trailing_line(cost, peak):
    return max(cost * 103 // 100, peak * 975 // 1_000)


def trailing_exit(position, quote):
    """Decide on a new, fresh T+1 quote. All prices in this decision are in fen."""
    last, _, stamp, _, bid, bids, ask, asks = quote[:8]
    cost, shares = position["price"], position["shares"]
    bid, last = fen(bid), fen(last)
    bid = bid if bids > 0 and bid > 0 else 0
    observed_price = bid or last
    trail = position["trail"]
    limit_up = quote[9] if len(quote) > 9 else None
    at_seal = bool(limit_up and last == bid == fen(limit_up) and ask == 0 and asks == 0)
    previous = trail.get("seal_time")
    sealed = at_seal and previous is not None and (
        0 < (stamp - dt.datetime.fromisoformat(previous)).total_seconds() <= 60
    )
    trail.update(sealed=sealed, seal_time=stamp.isoformat() if at_seal else None)

    if observed_price * 100 <= cost * 97:
        return Exit(shares, "成本下方 3% 止损")
    peak = trail.get("peak", 0)
    if bids * 100 >= shares and (peak or bid * 100 >= cost * 106):
        peak = max(peak, bid)
        trail["peak"] = peak
    if peak and observed_price <= trailing_line(cost, peak):
        return Exit(shares, "触发移动止盈")
    if stamp.strftime("%H%M") >= "1450":
        if sealed and peak:
            return None
        return Exit(shares, LATE_EXIT, recheck=True)
    if not at_seal and not trail.get("trimmed") and shares >= 200:
        trim = shares // 200 * 100
        if (bid * 100 >= cost * 108 and bids * 100 >= trim
                and bid * trim >= MIN_TRIM_FEN):
            return Exit(trim, "盈利 8% 分批止盈", recheck=True)
    return None


def trailing_status(position):
    trail = position["trail"]
    peak = trail.get("peak", 0)
    if peak:
        prefix = "盘口封板 · " if trail["sealed"] else ""
        return prefix + f"移动止盈线 {trailing_line(position['price'], peak) / 100:.2f}"
    return "等待买一达到成本上方 6%"

class Account:
    def __init__(self,path,capital=500000):
        if type(capital) is not int or capital<=0:raise ValueError("本金必须为正整数分")
        self.db=sqlite3.connect(path,timeout=3)
        with self.db:
            self.db.execute("CREATE TABLE IF NOT EXISTS paper(id INTEGER PRIMARY KEY,state TEXT NOT NULL)")
            self.db.execute("CREATE TABLE IF NOT EXISTS fills(id INTEGER PRIMARY KEY,stamp TEXT,symbol TEXT,side TEXT,price INTEGER,shares INTEGER,fee INTEGER,reason TEXT,detected TEXT)")
            self.db.execute("INSERT OR IGNORE INTO paper VALUES(1,?)",(json.dumps(dict(capital=capital,cash=capital,position=None,pending=None,last='',note='等待盘中连续确认')),))
        self.carry = CarryLedger(self.db)
    def state(self):
        return json.loads(self.db.execute("SELECT state FROM paper WHERE id=1").fetchone()[0])
    def update(self,fn):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            s=self.state()
            if fn(s):self.db.execute("UPDATE paper SET state=? WHERE id=1",(json.dumps(s,ensure_ascii=False),))
    def signal(self,day,hm,symbol,found,*,filtered=False,allocation=None,allocation_source=None,
               exit_policy=None,decided=None,entry_distance=None):
        if not main_board(symbol):return
        placed=decided or found
        if not (live(found) and live(placed) and day==found.strftime("%Y%m%d")):return
        end=confirmation_end(day,hm)
        if not 0 <= (found-end).total_seconds() <= (placed-end).total_seconds() <= SIGNAL_WINDOW:return
        key=day+hm+symbol
        def stage(s):
            if s["position"] or s["pending"] or s["last"]==key:return False
            reason = hm+(" 量价确认与执行过滤 v2" if filtered else " 连续确认")
            order = dict(side="买入",symbol=symbol,time=placed.isoformat(),filtered=filtered)
            if decided is not None:
                order["found"] = found.isoformat()
            if exit_policy:
                order["exit_policy"] = exit_policy
            if allocation is not None:
                order["allocation"] = allocation
                basis = "收盘 "+allocation_source if allocation_source else "缺数据默认"
                reason = f"{hm} 连续确认 · 仓位上限 {allocation}%（{basis}）"
            if entry_distance is not None:
                reason += f" · 距突破位 {entry_distance:+.2%}"
            order["reason"] = reason
            s.update(last=key,pending=order,note="等待后续卖一报价")
            return True
        self.update(stage)
    def scan(self,quotes,now,*,market_context=None,entry_risk=None):
        def step(s):
            pos=s["position"];order=s["pending"]
            sym=(pos or order or {}).get("symbol")
            if not sym:return False
            if not main_board(sym):
                if order:
                    s.update(pending=None,note="交易范围已限定沪深主板，原候单取消")
                    return True
                return False
            q=quotes.get(sym)
            if order and order["side"]=="买入" and (
                    now-dt.datetime.fromisoformat(order.get("found",order["time"]))).total_seconds()>SIGNAL_WINDOW:
                s.update(pending=None,note="买入候单超时");return True
            if not q:return False
            last,_,stamp,vol,bid,bids,ask,asks=q[:8]
            stamp_iso = stamp.isoformat()
            out_of_order = pos and stamp_iso < pos["marked"]
            if pos and not out_of_order and stamp <= now:
                pos.update(mark=fen(last),marked=stamp_iso)
            if not(live(now) and live(stamp) and 0<=(now-stamp).total_seconds()<=60):return bool(pos)
            if pos and not out_of_order and "carry" in pos.get("trail", {}):
                self.carry.observe(pos,q,now,fen(bid),sale_proceeds)
            if not vol:return bool(pos)
            if pos and pos.get("exit_policy") == TRAILING:
                if out_of_order or stamp.date().isoformat() <= pos["day"]:
                    return True
                trail = pos["trail"]
                placed = dt.datetime.fromisoformat(order["time"]) if order else None
                # An unfilled tail exit continues looking for a bid the next session.
                if not order or (order.get("recheck") and
                                 (order["reason"] != LATE_EXIT or placed.date() == stamp.date())):
                    if placed and stamp <= placed:
                        return True
                    if stamp_iso <= trail.get("seen", ""):
                        return True
                    trail["seen"] = stamp_iso
                    exit_order = trailing_exit(pos, q)
                    if exit_order is None:
                        if "carry" not in trail and stamp.strftime("%H%M") >= "1450":
                            context = market_context(sym) if market_context else {}
                            self.carry.hold(pos,q,now,context,sale_proceeds(pos["mark"]*pos["shares"]))
                        s.update(pending=None,note=trailing_status(pos))
                        return True
                    if not order or order["reason"] != exit_order.reason:
                        s.update(pending=dict(side="卖出",symbol=sym,time=now.isoformat(),
                                              reason=exit_order.reason,shares=exit_order.shares,
                                              recheck=exit_order.recheck),note=exit_order.reason)
                        return True
            if pos and not order and stamp.date().isoformat()>pos["day"]:
                change=fen(last)/pos["price"]-1
                reason="回撤止损" if change<=-.03 else "达到止盈" if change>=.06 else "次日尾盘退出" if stamp.strftime("%H%M")>="1450" else ""
                if reason:s["pending"]=dict(side="卖出",symbol=sym,time=now.isoformat(),reason=reason)
                return True
            if not order or stamp<=dt.datetime.fromisoformat(order["time"]):return bool(pos)
            buy=order["side"]=="买入"
            if buy and order.get("filtered"):
                block=entry_block(q,now)
                if not block and entry_risk and entry_risk(sym):
                    block=NOTICE_RISK
                if block:
                    s.update(pending=None,note="成交前取消："+block)
                    return True
            price=fen(ask if buy else bid)
            if price<=0:return bool(pos)
            qty=order.get("shares",pos["shares"]) if not buy else 0
            if buy:
                # A pending buy is only allowed in an empty account, so cash is its equity.
                budget=s["cash"]*order.get("allocation",100)//100
                qty=buy_shares(budget,price,asks)
                if qty<(200 if sym.startswith("sh688") else 100):
                    if int(asks)>0:
                        note="仓位上限内不足一手" if order.get("allocation") and budget<100*price+commission(100*price) else "可用资金或盘口数量不足"
                        s.update(pending=None,note=note)
                        return True
                    return False
            elif bids*100<qty:return True
            gross=qty*price;fee=commission(gross) if buy else sell_fee(gross)
            s["cash"]+=(-gross if buy else gross)-fee
            if not buy and "carry" in pos.get("trail", {}):
                remaining_net = sale_proceeds(pos["mark"] * (pos["shares"] - qty))
                self.carry.sold(pos,stamp_iso,qty,gross,fee,remaining_net)
            if buy:
                s["position"] = dict(symbol=sym,shares=qty,price=price,day=stamp.date().isoformat(),
                                     mark=fen(last),marked=stamp_iso)
                if order.get("exit_policy") == TRAILING:
                    s["position"].update(exit_policy=TRAILING,trail={})
            elif qty < pos["shares"]:
                pos["shares"] -= qty
                pos["trail"]["trimmed"] = True
            else:
                s["position"] = None
            s.update(pending=None,note=order["reason"])
            self.db.execute("INSERT INTO fills(stamp,symbol,side,price,shares,fee,reason,detected) VALUES(?,?,?,?,?,?,?,?)",(stamp.isoformat(),sym,order["side"],price,qty,fee,order["reason"],order["time"]))
            return True
        self.update(step)
