"""沪深北 A 股全市场行情与开盘区间突破监测器（Python 标准库）。"""
import concurrent.futures as cf
import datetime as dt
import json
import math
import queue
import re
import sqlite3
import sys
import threading
import time
from collections import deque
from contextlib import closing
from pathlib import Path
from typing import NamedTuple
from urllib.request import Request, urlopen

CN = dt.timezone(dt.timedelta(hours=8))
ROOT = Path(sys.executable if getattr(sys, "frozen", False) else __file__).resolve().parent
LIST_URL = "https://www.cninfo.com.cn/new/data/szse_stock.json"
QUOTE_URL = "https://qt.gtimg.cn/q="
MINUTE_URL = "https://web.ifzq.gtimg.cn/appstock/app/day/query?code="
BATCH = 120
MINUTE_BATCH = 12
PRIORITY_SLOTS = 4
SIGNAL_WINDOW = 90


class PaperCandidate(NamedTuple):
    day: str
    minute: str
    symbol: str
    found: dt.datetime
    price: float
    upper: float


def confirmation_end(day, minute):
    return dt.datetime.strptime(day + minute, "%Y%m%d%H%M").replace(tzinfo=CN) + dt.timedelta(minutes=1)

def read(url):
    req = Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urlopen(req, timeout=8) as response:
        return response.read()

def main_board(symbol):
    if not re.fullmatch(r"(sh|sz)[0-9]{6}",symbol):
        return False
    code=symbol[2:]
    if symbol.startswith("sh"):
        return code.startswith(("600","601","603","605"))
    return "000001"<=code<="000999" or "001200"<=code<="004999"

def universe():
    result = {}
    for item in json.loads(read(LIST_URL))["stockList"]:
        code = item["code"]
        if item["category"] != "A股" or not re.fullmatch(r"\d{6}", code):
            continue
        market = {"gfsh":"sh", "gssh":"sh", "gssz":"sz", "gfsz":"sz", "gfbj":"bj", "gsbj":"bj"}.get(item["orgId"][:4])
        if not market:
            market = "sh" if code.startswith("6") else "sz" if code.startswith(("0","3")) else "bj" if code.startswith(("4","8","92")) else None
        if not market or not main_board(market+code):
            continue
        if market:
            result[market+code] = item["zwjc"]
    if not all(any(key.startswith(m) for key in result) for m in ("sh","sz")):
        raise ValueError("名录未覆盖沪深两市主板")
    return result

def quotes(symbols,book=False):
    raw=read(QUOTE_URL+",".join(symbols)).decode("gb18030", errors="replace")
    out={}
    for symbol, body in re.findall(r'v_([a-z]{2}\d{6})="([^"]*)"', raw):
        f=body.split("~")
        try:
            if symbol not in symbols or f[2]!=symbol[2:] or float(f[3])<=0:
                continue
            stamp=dt.datetime.strptime(f[30],"%Y%m%d%H%M%S").replace(tzinfo=CN)
            quote=(float(f[3]),float(f[32]),stamp,int(float(f[6])))
            if book:
                quote+=(float(f[9] or 0),int(float(f[10] or 0)),float(f[19] or 0),int(float(f[20] or 0)))
                try:
                    prev = max(0, round(float(f[4])*100))
                except (ValueError,OverflowError):
                    prev = 0
                try:
                    opening = round(float(f[5])*100)
                    gap=(opening-prev)/prev if prev and opening>0 else None
                except (ValueError,OverflowError):
                    gap=None
                # Tencent's quoted upper limit also covers nonstandard limit percentages.
                try:
                    limit_up = float(f[47])
                    if not math.isfinite(limit_up) or limit_up <= 0:
                        limit_up = None
                except (IndexError, ValueError):
                    limit_up = None
                quote += (gap, limit_up, prev/100 if prev else None)
            out[symbol]=quote
        except (IndexError,ValueError):
            continue
    return out

def book_snapshot(quote):
    if not quote:
        return None
    return json.dumps((quote[2].isoformat(), *quote[:2], *quote[3:]), ensure_ascii=False)

def session(now):
    hm=now.strftime("%H%M")
    return now.weekday()<5 and ("0930"<=hm<="1130" or "1300"<=hm<="1500")

def minute_data(symbol):
    obj=json.loads(read(MINUTE_URL+symbol))
    return obj["data"][symbol]["data"]

def analyze(days, stamp):
    date=stamp.strftime("%Y%m%d")
    maps={}
    for day in days:
        if day["date"]>date:
            continue
        bars={}
        for line in day["data"]:
            t,p,v,a,*_=line.split()
            if "0930"<=t<="1130" or "1300"<=t<="1500":
                bars[t]=(float(p),float(v),float(a))
        maps[day["date"]]=bars
    bars=maps.get(date,{})
    opening=[f"09{m}" for m in range(30,45)]
    if any(t not in bars for t in opening) or stamp.strftime("%H%M")<"0945":
        return None,[]
    high=max(bars[t][0] for t in opening)
    past=sorted((d for d in maps if d<date),reverse=True)[:2]
    events=[]
    previous=None
    active=False
    confirmed=False
    for t,(p,v,a) in sorted(bars.items()):
        if t<"0945" or t>=stamp.strftime("%H%M") or not v:
            continue
        above=p>high and p>a/v/100
        minute=int(t[:2])*60+int(t[2:])
        adjacent=previous==minute-1
        if above and not (active and adjacent):
            events.append((t,"分钟突破",p))
            confirmed=False
        volumes=[maps[d][t][1] for d in past if t in maps[d]]
        if above and active and adjacent and not confirmed and len(volumes)==2 and sum(volumes)>0 and v>sum(volumes)/2:
            events.append((t,"连续确认",p))
            confirmed=True
        active=above
        previous=minute
    return high,events


class MinuteSchedule:
    """Revisit near-breakouts without taking all the slots from the full-market sweep."""
    def __init__(self):
        self.opening = {}
        self.previous = {}
        self.attempted = {}
        self.waiting = deque()

    def take(self, quotes, levels, now):
        priority = []
        live_round = session(now) and now.strftime("%H%M") not in ("1130", "1500")
        minute = now.replace(second=0, microsecond=0)
        for symbol, q in quotes.items():
            price, change, stamp = q[:3]
            if not (0 <= (now-stamp).total_seconds() <= 60 and stamp.date() == now.date()):
                continue
            moment = stamp.strftime("%H%M")
            previous = self.previous.get(symbol)
            if previous is None or stamp > previous[0]:
                self.previous[symbol] = (stamp, price)
            if "0930" <= moment < "0945":
                self.opening[symbol] = max(price, self.opening.get(symbol, 0))
            tried = self.attempted.get(symbol)
            if not live_round or moment < "0945" or tried == minute:
                continue
            reference = levels.get(symbol) or self.opening.get(symbol)
            if reference:
                distance = (price-reference)/reference
                crossed = bool(previous and previous[1] < reference <= price)
                if crossed or -.005 <= distance <= .015:
                    priority.append((0 if crossed else 1, tried or minute-dt.timedelta(days=1),
                                     abs(distance), symbol))
            elif len(q) > 8 and q[8] is not None and q[8] > -1:
                since_open = (1 + change/100) / (1 + q[8]) - 1
                rising = (price/previous[1]-1) if previous and previous[1] > 0 else 0.
                if since_open >= .01 or rising >= .003:
                    priority.append((2, tried or minute-dt.timedelta(days=1),
                                     -max(since_open, rising), symbol))
        if now.strftime("%H%M") < "0945":
            return []
        if not self.waiting:
            self.waiting.extend(sorted(quotes))
        fast = [row[-1] for row in sorted(priority)[:PRIORITY_SLOTS]]
        if fast:
            chosen = set(fast)
            self.waiting = deque(s for s in self.waiting if s not in chosen)
        work = [(s, "优先复核") for s in fast]
        while self.waiting and len(work) < MINUTE_BATCH:
            symbol = self.waiting.popleft()
            if symbol in quotes:
                work.append((symbol,"常规轮转"))
        self.attempted.update((s,minute) for s,_ in work)
        return work


def run(stop, updates,book=False):
    with closing(sqlite3.connect(ROOT/"全市场盯盘记录.sqlite3")) as db, cf.ThreadPoolExecutor(max_workers=5) as pool:
        db.execute("CREATE TABLE IF NOT EXISTS events(day TEXT, symbol TEXT, hm TEXT, kind TEXT, price REAL, PRIMARY KEY(day,symbol,hm,kind))")
        names=universe()
        symbols=sorted(names)
        batches=[symbols[i:i+BATCH] for i in range(0,len(symbols),BATCH)]
        history=deque()
        levels={}
        above={}
        schedule=MinuteSchedule()
        day=""
        reported=set()
        def log(symbol,hm,kind,price,level=None,source=None,candidates=None):
            cur=db.execute("INSERT OR IGNORE INTO events VALUES(?,?,?,?,?)",(day,symbol,hm,kind,price))
            first_found=dt.datetime.now(CN)
            key=(symbol,hm,kind)
            if book and kind in ("分钟突破","连续确认") and key not in reported:
                reported.add(key)
                updates.put(("review_signal",(day,hm,symbol,kind,first_found,bool(cur.rowcount),source)))
                if cur.rowcount:
                    updates.put(("audit_signal",(day,hm,symbol,kind,first_found,price,level,data.get(symbol))))
            if book and cur.rowcount and kind=="连续确认" and candidates is not None and session(first_found):
                if 0 <= (first_found-confirmation_end(day,hm)).total_seconds() <= SIGNAL_WINDOW:
                    candidates.append(PaperCandidate(day,hm,symbol,first_found,price,level))
            if cur.rowcount:
                updates.put(("event",(day,hm,symbol,names[symbol],kind,price)))
        def inspect(symbol,days,now,source,candidates=None):
            level,events=analyze(days,now)
            if level is not None:levels[symbol]=level
            if book:updates.put(("checked",(day,symbol,dt.datetime.now(CN).isoformat(),int(level is not None))))
            for hm,kind,price in events:
                log(symbol,hm,kind,price,level,source,candidates)
        last_round=None
        close_review_day=None
        calendar_day=None
        calendar_attempt=None
        calendar_job=None
        while not stop.is_set():
            now=dt.datetime.now(CN)
            if calendar_job is not None and calendar_job.done():
                try:
                    dates = sorted({row["date"] for row in calendar_job.result() if row.get("data")})
                    if len(dates) >= 2:
                        updates.put(("audit_calendar", dates))
                    today = now.strftime("%Y%m%d")
                    if today in dates:
                        calendar_day = today
                except (OSError,ValueError,TypeError,KeyError,IndexError):
                    pass
                calendar_job=None
            after_close=now.weekday()<5 and now.time()>=dt.time(15,1)
            needs_close=after_close and close_review_day!=now.date()
            if last_round and not needs_close and not session(now) and last_round.date()==now.date() and (now.weekday()>=5 or last_round.hour>=15 or now.hour<9 or (11,31)<=(last_round.hour,last_round.minute)<(13,0) and now.hour<13):
                stop.wait(5);continue
            start=time.monotonic()
            if now.strftime("%Y%m%d")!=day:
                day=now.strftime("%Y%m%d");reported.clear();history.clear();levels.clear();above.clear()
                schedule=MinuteSchedule()
            data={}
            errors=0
            for task in cf.as_completed([pool.submit(quotes,b,book) for b in batches]):
                try:data.update(task.result())
                except Exception:errors+=1
            last_round=now
            if needs_close:
                close_review_day=now.date()
                if book:
                    updates.put(("market_close",(names,data,dt.datetime.now(CN))))
            current={s:q for s,q in data.items() if q[2].date()==now.date() and q[3]>0}
            fresh=0
            for s,q in current.items():
                price,_,ts,_=q[:4]
                age=(dt.datetime.now(CN)-ts).total_seconds()
                if not session(now) or not 0<=age<=90:continue
                fresh+=1
                if s in levels:
                    is_above=price>levels[s]
                    if is_above and above.get(s) is False:
                        log(s,ts.strftime("%H%M%S"),"快照越过区间",price)
                    above[s]=is_above
            observed=dt.datetime.now(CN)
            updates.put(("quotes",(names,data,len(current),fresh,errors,time.monotonic()-start,observed)))
            if book and (fresh or (needs_close and current)) and calendar_day!=day and calendar_job is None and (
                    calendar_attempt is None or (observed-calendar_attempt).total_seconds()>=180):
                calendar_attempt=observed
                calendar_job=pool.submit(minute_data,"sh000001")
            # 分时接口每请求只能读取一只，为报价临近突破的股票预留复核名额。
            block = schedule.take(current,levels,observed) if book else []
            if not book and observed.strftime("%H%M") >= "0945":
                if not history:
                    history.extend(sorted(current))
                block = [(history.popleft(),"常规轮转") for _ in range(min(MINUTE_BATCH,len(history)))]
            if block and not needs_close:
                candidates=[]
                jobs={pool.submit(minute_data,s):(s,source) for s,source in block}
                for task in cf.as_completed(jobs):
                    s,source=jobs[task]
                    try:
                        inspect(s,task.result(),dt.datetime.now(CN),source,candidates)
                    except (OSError,ValueError,KeyError,TypeError,IndexError):continue
                if candidates:
                    updates.put(("paper_signals",tuple(candidates)))
            db.commit()
            waiting=len(schedule.waiting) if book else len(history)
            priority=sum(source=="优先复核" for _,source in block)
            updates.put(("progress",f"已取得开盘区间 {len(levels)} 只 · 优先复核 {priority} 只 · 分时轮转待查 {waiting} 只"))
            if needs_close:
                # 收盘后继续完成一轮历史信号核对，避免再次访问全市场报价。
                history=deque(sorted(current));total=len(history);success=0
                if book:updates.put(("review_progress",(day,total,0,0)))
                while history and not stop.is_set():
                    block=[history.popleft() for _ in range(min(MINUTE_BATCH,len(history)))]
                    for s,task in [(s,pool.submit(minute_data,s)) for s in block]:
                        try:
                            inspect(s,task.result(),now,"收盘补查");success+=1
                        except (OSError,ValueError,KeyError,IndexError,TypeError):continue
                    db.commit()
                    if book:updates.put(("review_progress",(day,total,total-len(history),success)))
                    updates.put(("progress",f"收盘复核 · 已取得区间 {len(levels)} 只 · 待查 {len(history)} 只"))
                    stop.wait(1)
            stop.wait(5)

def main():
    import tkinter as tk
    from tkinter import ttk
    root=tk.Tk();root.title("沪深北 A 股盯盘");root.geometry("1020x680")
    messages=queue.Queue();stop=threading.Event()
    def worker():
        while not stop.is_set():
            try:run(stop,messages)
            except Exception as exc:
                messages.put(("status",f"连接失败 · {exc} · 30秒后重试"))
                stop.wait(30)
    bg, panel, surface = "#10151d", "#18212e", "#202d3c"
    white, muted, red, green, gold = "#edf2f8", "#a5b7c9", "#ff7980", "#58dba7", "#ffcf77"
    root.configure(bg=bg)
    root.minsize(840,540)
    root.option_add("*Font", ("Microsoft YaHei UI",10))
    style=ttk.Style(root)
    style.theme_use("clam")
    style.configure("TNotebook",background=bg,borderwidth=0)
    style.configure("TNotebook.Tab",padding=(18,8),background=panel,foreground=muted)
    style.map("TNotebook.Tab",background=[("selected",surface)],foreground=[("selected",gold)])
    style.configure("Treeview",background=bg,fieldbackground=bg,foreground=white,rowheight=29,borderwidth=0,font=("Microsoft YaHei UI",10))
    style.map("Treeview",background=[("selected","#344e67")],foreground=[("selected",white)])
    style.configure("Treeview.Heading",background=surface,foreground=muted,borderwidth=0,padding=(8,6),font=("Microsoft YaHei UI",9,"bold"))
    style.map("Treeview.Heading",background=[("active",surface)])
    style.configure("Vertical.TScrollbar",background=surface,troughcolor=bg,arrowcolor=muted,borderwidth=0)
    def label(parent,text,color=white,size=10,bold=False,background=bg):
        return tk.Label(parent,text=text,bg=background,fg=color,anchor="w",
                        font=("Microsoft YaHei UI",size,"bold" if bold else "normal"))
    header=tk.Frame(root,bg=bg)
    header.pack(fill="x",padx=18,pady=(14,8))
    label(header,"沪深北行情",white,19,True).pack(side="left")
    label(header,"全市场盯盘",gold,10).pack(side="left",padx=12)
    status=tk.StringVar(value="正在连接行情源…")
    progress=tk.StringVar(value="正在读取股票名录")
    tk.Label(header,textvariable=status,bg=bg,fg=muted).pack(side="right")
    cards=tk.Frame(root,bg=bg)
    cards.pack(fill="x",padx=18)
    metrics=[]
    for index,(title,color) in enumerate([("有效报价",white),("当日上涨",red),("当日下跌",green),("当日平盘",muted)]):
        cards.columnconfigure(index,weight=1,uniform="market")
        card=tk.Frame(cards,bg=panel,padx=12,pady=5)
        card.grid(row=0,column=index,sticky="ew",padx=(0,5 if index<3 else 0))
        label(card,title,muted,9,background=panel).pack(anchor="w")
        number=label(card,"—",color,17,True,panel)
        number.pack(anchor="w");metrics.append(number)
    search=tk.StringVar()
    bar=tk.Frame(root,bg=bg);bar.pack(fill="x",padx=18,pady=10)
    label(bar,"查找股票",muted).pack(side="left")
    tk.Entry(bar,textvariable=search,width=22,bg=panel,fg=white,insertbackground=gold,
             relief="flat",highlightthickness=1,highlightbackground=surface,
             highlightcolor=gold).pack(side="left",padx=8,ipady=4)
    detail=tk.StringVar(value="当日涨跌家数按有成交的股票统计")
    tk.Label(bar,textvariable=detail,bg=bg,fg=muted).pack(side="right")
    tabs=ttk.Notebook(root);tabs.pack(fill="both",expand=True,padx=18)
    def grid(title,cols):
        frame=tk.Frame(tabs,bg=bg);tabs.add(frame,text=title)
        tree=ttk.Treeview(frame,columns=cols,show="headings",selectmode="browse")
        for col in cols:
            anchor="e" if col in ("最新价","涨跌幅","价格") else "center"
            tree.heading(col,text=col,anchor=anchor);tree.column(col,width=115,minwidth=60,anchor=anchor)
        scroll=ttk.Scrollbar(frame,command=tree.yview);tree.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right",fill="y");tree.pack(fill="both",expand=True)
        return tree
    prices=grid("行情排行",("市场","代码","简称","最新价","涨跌幅","报价时间"))
    events=grid("策略信号 · 可延迟补录",("日期","行情时刻","代码","简称","信号","价格"))
    for parity,shade in enumerate([bg,"#141b25"]):
        for direction,color in [("up",red),("down",green),("flat",muted)]:
            prices.tag_configure(direction+str(parity),foreground=color,background=shade)
    events.tag_configure("confirm",foreground=gold)
    tk.Label(root,textvariable=progress,bg=bg,fg=muted,anchor="w").pack(fill="x",padx=18,pady=6)
    latest={}
    def render(*_):
        position=prices.yview()
        selection=prices.selection()
        prices.delete(*prices.get_children())
        term=search.get().strip().lower()
        count=0
        for symbol,(name,price,change,stamp) in latest.items():
            if term not in symbol and term not in name:continue
            market={"sh":"沪市","sz":"深市","bj":"北交所"}[symbol[:2]]
            direction="up" if change>0 else "down" if change<0 else "flat"
            prices.insert("","end",iid=symbol,values=(market,symbol[2:],name,f"{price:.2f}",f"{change:+.2f}%",stamp),tags=(direction+str(count%2),))
            count+=1
        if selection and prices.exists(selection[0]):prices.selection_set(selection[0])
        if position:prices.yview_moveto(0 if _ else position[0])
    search.trace_add("write",render)
    def tick():
        nonlocal latest
        for _ in range(300):
            try:kind,val=messages.get_nowait()
            except queue.Empty:break
            if kind=="quotes":
                names,data,current,fresh,errors,elapsed=val[:6]
                latest={s:(names[s],q[0],q[1],q[2].strftime("%m-%d %H:%M:%S")) for s,q in sorted(data.items(),key=lambda kv:-kv[1][1])}
                today=dt.datetime.now(CN).date()
                changes=[q[1] for q in data.values() if q[2].date()==today and q[3]>0]
                counts=[len(data),sum(c>0 for c in changes),sum(c<0 for c in changes),sum(c==0 for c in changes)]
                for widget,count in zip(metrics,counts):widget.configure(text=f"{count:,}")
                render()
                status.set(f"行情扫描 {elapsed:.1f} 秒  ·  失败批次 {errors}")
                detail.set(f"名录 {len(names):,}  ·  当日成交 {current:,}  ·  盘中及时报价 {fresh:,}")
            elif kind=="event":
                events.insert("",0,values=val,tags=("confirm",) if val[4]=="连续确认" else ())
                if len(events.get_children())>500:events.delete(events.get_children()[-1])
            elif kind=="progress":progress.set(val)
            else:status.set(val)
        root.after(400,tick)
    def close():
        stop.set();root.destroy()
    root.protocol("WM_DELETE_WINDOW",close)
    threading.Thread(target=worker,daemon=True).start();root.after(100,tick);root.mainloop()

if __name__=="__main__":main()
