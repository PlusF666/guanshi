"""Interactive OHLC chart. Period indicators are calculated before viewport slicing."""
import json
from urllib.parse import urlencode
from PyQt5 import QtCore as C, QtGui as G, QtWidgets as W

COLORS=["#ffd266","#79baff","#df94f7","#5be1c9"]

def historical_five(market,sym,iso):
    url=f"https://quotes.sina.cn/cn/api/json_v2.php/CN_MarketDataService.getKLineData?symbol={sym}&scale=5&ma=no&datalen=1023"
    rows=[];amount=volume=0
    for bar in json.loads(market.read(url)):
        if bar["day"][:10]!=iso:continue
        hm=bar["day"][11:16].replace(":","")
        minute=int(hm[:2])*60+int(hm[2:])
        qty=float(bar["volume"]);volume+=qty;amount+=float(bar["amount"])
        rows.append((hm,minute-570-(90 if minute>=780 else 0),float(bar["close"]),amount/volume if volume else None,qty/100))
    return rows

def benchmarks(market,sym,period,start,end):
    refs={}
    try:
        idx="sh000001" if sym.startswith("sh") else "sz399001"
        data=json.loads(market.read(f"https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param={idx},{period},{start},{end},250,"))["data"][idx]
        refs["上证指数" if idx.startswith("sh") else "深证成指"]={r[0]:float(r[2]) for r in data[period]}
    except (KeyError,IndexError,ValueError,TypeError,OSError):pass
    try:
        sec=("1." if sym.startswith("sh") else "0.")+sym[2:]
        data=json.loads(market.read(f"https://push2.eastmoney.com/api/qt/stock/get?secid={sec}&fields=f100,f127,f140,f141"))["data"]
        industry=data["f100"]
        listing=json.loads(market.read("https://push2.eastmoney.com/api/qt/clist/get?fs=m:90+t:2&pn=1&pz=200&fields=f12,f14"))["data"]["diff"]
        records=listing.values() if isinstance(listing,dict) else listing
        code=next(r["f12"] for r in records if r["f14"]==industry)
        params=urlencode(dict(secid="90."+code,klt={"day":101,"week":102,"month":103}[period],fqt=0,beg=start.replace("-",""),end=end.replace("-",""),fields1="f1,f2",fields2="f51,f52,f53"))
        bars=json.loads(market.read("https://push2his.eastmoney.com/api/qt/stock/kline/get?"+params))["data"]["klines"]
        refs[data.get("f100") or code]={r.split(",")[0]:float(r.split(",")[2]) for r in bars}
    except (StopIteration,KeyError,IndexError,ValueError,TypeError,OSError):pass
    return refs

def indicators(bars):
    out={}
    def put(label,value):out.setdefault(label,[]).append(value)
    closes=[];volumes=[];k=d=50.;g=loss=0.
    for i,(_,o,c,h,l,v) in enumerate(bars):
        delta=c-closes[-1] if closes else 0
        closes.append(c);volumes.append(v)
        for n in (5,10,20,60):
            put("MA"+str(n),sum(closes[-n:])/n if i+1>=n else None)
        for n in (5,10):put("V"+str(n),sum(volumes[-n:])/n if i+1>=n else None)
        if i==0:fast=slow=c;dea=0.
        fast+=(c-fast)*2/13;slow+=(c-slow)*2/27
        dif=fast-slow;dea+=(dif-dea)*.2
        for label,value in zip(("DIF","DEA","MACD"),(dif,dea,2*(dif-dea))):put(label,value)
        window=bars[max(0,i-8):i+1];hi=max(r[3] for r in window);lo=min(r[4] for r in window)
        rsv=(c-lo)*100/(hi-lo) if hi>lo else 50
        k=(2*k+rsv)/3;d=(2*d+k)/3
        for label,value in zip(("K","D","J"),(k,d,3*k-2*d)):put(label,value)
        if i<=14:g+=max(delta,0)/14;loss+=max(-delta,0)/14
        else:g=(13*g+max(delta,0))/14;loss=(13*loss+max(-delta,0))/14
        put("RSI14",100*g/(g+loss) if i>=14 and g+loss else 50 if i>=14 else None)
        mid=out["MA20"][-1];sd=(sum((x-mid)**2 for x in closes[-20:])/20)**.5 if mid is not None else 0
        for label,m in (("中轨",0),("上轨",2),("下轨",-2)):put(label,mid+m*sd if mid is not None else None)
    return out

class DailyPlot(W.QWidget):
    inspect_date=C.pyqtSignal(str)
    def __init__(self):
        super().__init__()
        self.bars=[];self.refs={};self.events={};self.status="";self.mode="成交量"
        self.count=60;self.end=0;self.cursor=None;self.drag=None
        self.setMouseTracking(True);self.setMinimumHeight(130)
        self.setToolTip("滚轮缩放，拖动平移，双击查看该交易日分时与决策")
    def load(self,bars):
        self.bars=bars;self.end=len(bars);self.refs={};self.lines=indicators(bars);self.cursor=None
    def set_indicator(self,name):self.mode=name;self.update()
    def bounds(self):return max(0,self.end-self.count),self.end
    def wheelEvent(self,e):
        self.count=max(12,min(250,round(self.count*(.8 if e.angleDelta().y()>0 else 1.25))))
        self.end=min(len(self.bars),max(self.count,self.end));self.update()
    def mousePressEvent(self,e):self.drag=(e.x(),self.end)
    def mouseReleaseEvent(self,e):self.drag=None
    def mouseMoveEvent(self,e):
        a,b=self.bounds()
        if b<=a:return
        step=max(1,(self.width()-68)/(b-a))
        if self.drag and e.buttons()&C.Qt.LeftButton:
            self.end=min(len(self.bars),max(min(self.count,len(self.bars)),self.drag[1]+round((self.drag[0]-e.x())/step)))
        self.cursor=e.pos();self.update()
    def leaveEvent(self,e):self.cursor=None;self.update()
    def mouseDoubleClickEvent(self,e):
        a,b=self.bounds()
        if b>a:self.inspect_date.emit(self.bars[min(b-1,max(a,a+int((e.x()-12)*(b-a)/max(1,self.width()-68))))][0])
    def paintEvent(self,event):
        p=G.QPainter(self);p.fillRect(self.rect(),G.QColor("#161a22"))
        def ink(color):p.setPen(G.QColor(color))
        ink("#d4deea")
        if not self.bars:p.drawText(self.rect(),C.Qt.AlignCenter,self.status);return
        a,b=self.bounds();bars=self.bars[a:b];L,R=12,self.width()-56
        top,base=52,int(self.height()*.64);sub,foot=base+25,self.height()-21
        step=(R-L)/len(bars)
        def x(i):return round(L+(i+.5)*step)
        j=len(bars)-1 if self.cursor is None else min(len(bars)-1,max(0,int((self.cursor.x()-L)/step)))
        date,o,c,h,l,v=bars[j];prev=self.bars[a+j-1][2] if a+j else None
        msg=f"{date}  开{o:.2f} 高{h:.2f} 低{l:.2f} 收{c:.2f}  量{v:,.0f}手"
        if prev:msg+=f"  涨跌{(c/prev-1)*100:+.2f}% 振幅{(h-l)/prev*100:.2f}%"
        p.drawText(10,15,msg)
        names=["MA5","MA10","MA20","MA60"]
        def legend(series,y):
            pos=L
            for i,(key,values) in enumerate(series.items()):
                val=values[j];txt=f"{key} {val:.2f}" if val is not None else key+" —"
                ink(COLORS[i%4]);p.drawText(pos,y,txt);pos+=p.fontMetrics().horizontalAdvance(txt)+10
        def scale(values,y0,y1):
            lo=min(values or [0]);hi=max(values or [1])
            return lambda n:round(y1-(n-lo)*(y1-y0)/max(.00001,hi-lo))
        def draw(series,fy):
            for i,values in enumerate(series.values()):
                ink(COLORS[i%4]);last=None
                for ix,value in enumerate(values):
                    if value is None:last=None;continue
                    pt=C.QPoint(x(ix),fy(value))
                    if last is not None:p.drawLine(last,pt)
                    last=pt
        main={key:self.lines[key][a:b] for key in names}
        legend(main,34)
        prices=[v for line in main.values() for v in line if v is not None]+[r[t] for r in bars for t in (3,4)]
        fy=scale(prices,top,base)
        for value in (min(prices),max(prices)):
            ink("#a7aebd");p.drawText(R+3,fy(value)+3,f"{value:.2f}")
        width=max(1,min(14,int(step*.65)))
        for i,(day,op,cl,hi,lo,vol) in enumerate(bars):
            color=G.QColor("#ff6978" if cl>=op else "#46c499");p.setPen(color)
            p.drawLine(x(i),fy(hi),x(i),fy(lo));p.fillRect(x(i)-width//2,min(fy(op),fy(cl)),width,max(1,abs(fy(op)-fy(cl))),color)
            if day in self.events:
                tags=self.events[day];ink("#f2d480")
                p.drawText(x(i)-4,fy(hi)-2,"买" if "买入" in tags else "卖" if "卖出" in tags else "•")
        draw(main,fy)
        keys={"成交量":["V5","V10"],"MACD":["DIF","DEA","MACD"],"KDJ":["K","D","J"],"RSI":["RSI14"],"BOLL":["中轨","上轨","下轨"]}
        lines={k:self.lines[k][a:b] for k in keys.get(self.mode,[])}
        if self.mode=="基准比较":
            maps={"个股":{r[0]:r[2] for r in bars},**self.refs}
            for key,lookup in maps.items():
                origin=lookup.get(bars[0][0])
                if origin:lines[key+"%"]=[100*(lookup[r[0]]/origin-1) if r[0] in lookup else None for r in bars]
            if len(self.refs)<2:
                ink("#a7aebd");p.drawText(L,foot-3,"部分基准暂无同期数据")
        legend(lines,base+17)
        values=[v for line in lines.values() for v in line if v is not None]
        if self.mode=="成交量":values += [0]+[r[5] for r in bars]
        sy=scale(values,sub,foot)
        if self.mode=="成交量":
            for i,r in enumerate(bars):
                p.fillRect(x(i)-width//2,sy(r[5]),width,max(1,foot-sy(r[5])),G.QColor("#ff6978" if r[2]>=r[1] else "#46c499"))
        draw(lines,sy)
        ink("#a7aebd");p.drawText(L,self.height()-4,bars[0][0]);p.drawText(R-75,self.height()-4,bars[-1][0])
        if self.cursor:
            p.setPen(G.QPen(G.QColor("#98a6b8"),1,C.Qt.DashLine))
            p.drawLine(x(j),top,x(j),foot);p.drawLine(L,self.cursor.y(),R,self.cursor.y())
            if date in self.events:self.setToolTip(date+"  "+" · ".join(sorted(self.events[date])))
            else:self.setToolTip("双击查看 "+date+" 分时与决策")
