"""Point-in-time walk-forward research for the opening-range strategy."""
import argparse
import datetime as dt
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from secrets import token_hex

from paper import Account, TRAILING, buy_shares, commission, fen, sale_proceeds
from replay_data import load, market, previous_refresh, refresh, session_minutes

MIN_TRAIN_DAYS = 10
TRAIN_WINDOW = 12
MIN_SETTLED_TRADES = 4
INITIAL_CASH = 1_000_000
ARCHIVE_NAME = "观市历史回放.sqlite3"
REPORT_NAME = "观市逐日策略验证.md"


@dataclass(frozen=True)
class Rule:
    name: str
    volume: float = 1
    chase_bp: int | None = None
    strongest: bool = False
    cap: int | None = None
    early_exit: bool = False


RULES = (
    Rule("旧固定退出基线"),
    Rule("累计量比大于1.5", volume=1.5),
    Rule("限制追价至0.6%", chase_bp=60),
    Rule("同刻优先高量比", strongest=True),
    Rule("固定20%仓位", cap=20),
    Rule("次日首根退出", early_exit=True),
)
BASE = RULES[0]


@dataclass(frozen=True)
class Signal:
    symbol: str
    upper: float
    volume_ratio: float


@dataclass
class Position:
    symbol: str
    bought: str
    shares: int
    price: int
    mark: int
    early_exit: bool
    sell: bool = False


@dataclass
class Day:
    date: str
    rule: Rule
    equity: int
    closed: int
    bought: str | None
    bought_price: int | None
    next_return: float | None = None
    bought_shares: int = 0


@dataclass(frozen=True)
class ExitResult:
    equity: int
    drawdown: float
    settled: bool
    take_profit: bool
    trimmed: bool


class Replay:
    def __init__(self, data, universe_count, interval):
        self.data = data
        self.minutes = session_minutes(interval)
        first_bar = self.minutes[0]
        self.dates = sorted(date for date,stocks in data.items()
                            if sum(first_bar in bars for bars in stocks.values())*100>=universe_count*30)
        self.interval = interval
        self.universe_count = universe_count
        self.complete = [sum(len(bars)*100 >= len(self.minutes)*95 and first_bar in bars and 900 in bars
                             for bars in data[d].values())
                         for d in self.dates]
        self.signals = self.find_signals()
        self.caps = self.market_caps()

    def market_caps(self):
        """Use only closes that would have been known before the session."""
        caps = [20]*len(self.dates)
        for i in range(2,len(self.dates)):
            old, latest = (self.data[day] for day in self.dates[i-2:i])
            paired = [(symbol, old[symbol][900].close, bars[900].close)
                      for symbol,bars in latest.items() if 900 in bars and 900 in old.get(symbol,{})]
            minimum = (self.universe_count//2)*.8
            if all(sum(s.startswith(board) for s,_,_ in paired) >= minimum for board in ("sh","sz")):
                rising = sum(end > start for _,start,end in paired)/len(paired)
                caps[i] = 50 if rising >= .6 else 20 if rising <= .4 else 35
        return caps

    def find_signals(self):
        result = {ratio: [{} for _ in self.dates] for ratio in {rule.volume for rule in RULES}}
        opening_times = [m for m in self.minutes if m <= 585]
        for i in range(2,len(self.dates)):
            first, second, current = (self.data[day] for day in self.dates[i-2:i+1])
            for symbol, bars in current.items():
                older, yesterday = first.get(symbol,{}), second.get(symbol,{})
                if not all(m in bars for m in opening_times) or 900 not in yesterday:
                    continue
                opening = bars[opening_times[0]].opening
                prev_close = yesterday[900].close
                if (fen(opening)-fen(prev_close))*100 > 3*fen(prev_close):
                    continue
                upper = max(bars[m].close for m in opening_times)
                vol_a = vol_b = volume = amount = 0.
                consecutive = 0
                sent = set()
                for m in self.minutes:
                    bar = bars.get(m)
                    if bar:
                        volume += bar.volume
                        amount += bar.amount
                    if m in older:
                        vol_a += older[m].volume
                    if m in yesterday:
                        vol_b += yesterday[m].volume
                    if m == 780+self.interval:
                        consecutive = 0
                        sent.clear()
                    if m<=585 or not bar or not volume or bar.close<=max(upper,amount/volume):
                        consecutive = 0
                        sent.clear()
                        continue
                    consecutive += 1
                    baseline = (vol_a+vol_b)/2
                    if (consecutive<2 or m>=897 or m in (690,900)
                            or not baseline or m not in older or m not in yesterday):
                        continue
                    for threshold, by_date in result.items():
                        ratio = volume/baseline
                        if ratio > threshold and threshold not in sent:
                            by_date[i].setdefault(m,[]).append(Signal(symbol,upper,ratio))
                            sent.add(threshold)
        return result

    def simulate(self, rules, first_day=0, *, capital=INITIAL_CASH, slippage=1):
        cash = capital
        pos = None
        results = []
        for i in range(first_day,len(self.dates)):
            date, rule = self.dates[i],rules[i]
            stocks = self.data[date]
            position_limit = self.caps[i] if rule.cap is None else rule.cap
            pending = None
            closed = 0
            purchased = None
            price_paid = None
            bought_shares = 0
            for minute in self.minutes:
                if pos:
                    bar = stocks.get(pos.symbol,{}).get(minute)
                    if bar and bar.volume>0:
                        pos.mark = fen(bar.close)
                        if date > pos.bought:
                            if pos.sell or pos.early_exit:
                                if bar.volume >= pos.shares and minute != 690 and minute < 897:
                                    gross = max(1,pos.mark-slippage)*pos.shares
                                    cash += sale_proceeds(gross)
                                    closed += 1
                                    pos = None
                            elif (pos.mark*100 <= pos.price*97 or pos.mark*100 >= pos.price*106
                                  or minute>=890):
                                pos.sell = True
                if pending:
                    trigger, signal = pending
                    pending = None
                    bar = stocks.get(signal.symbol,{}).get(minute)
                    if bar and bar.volume>0 and minute-trigger==self.interval and minute != 690 and minute < 897:
                        price = fen(bar.close)+slippage
                        upper = fen(signal.upper)
                        if rule.chase_bp is None or (price-upper)*10_000<=rule.chase_bp*upper:
                            budget = cash*position_limit//100
                            shares = buy_shares(budget,price,int(bar.volume)//100)
                            if shares:
                                gross = price*shares
                                cost = gross+commission(gross)
                                cash -= cost
                                pos = Position(signal.symbol,date,shares,price,fen(bar.close),rule.early_exit)
                                purchased,price_paid = signal.symbol,price
                                bought_shares = shares
                candidates = self.signals[rule.volume][i].get(minute,[])
                if pos is None and candidates:
                    budget = cash*position_limit//100
                    ready = []
                    for signal in candidates:
                        # The current completed bar alone determines entry eligibility and rank.
                        bar = stocks[signal.symbol][minute]
                        ask = fen(bar.close)+slippage
                        if buy_shares(budget, ask, int(bar.volume)//100):
                            distance = (bar.close-signal.upper)/signal.upper
                            ready.append((-signal.volume_ratio if rule.strongest else 0,
                                          distance,signal.symbol,signal))
                    if ready:
                        pending = minute,min(ready)[-1]
            end_equity = cash+(pos.mark*pos.shares if pos else 0)
            result = Day(date,rule,end_equity,closed,purchased,price_paid,bought_shares=bought_shares)
            if purchased and i+1<len(self.dates):
                current = stocks[purchased].get(900)
                after = self.data[self.dates[i+1]].get(purchased,{}).get(900)
                if current and after:
                    result.next_return = after.close/current.close-1
            results.append(result)
        return results

    def choose_daily(self):
        historical = {rule:self.simulate([rule]*len(self.dates)) for rule in RULES}
        eligible = []
        selected = [BASE]*len(self.dates)
        for i in range(2+MIN_TRAIN_DAYS,len(self.dates)):
            begin = max(2,i-TRAIN_WINDOW)
            if any(n*100<self.universe_count*80 for n in self.complete[begin:i]):
                continue
            past = {rule:daily[begin:i] for rule,daily in historical.items()}
            if sum(day.closed for day in past[BASE]) < MIN_SETTLED_TRADES:
                continue
            eligible.append(i)
            base_score = score(past[BASE],historical[BASE][begin-1].equity)
            contenders = []
            for rule in RULES[1:]:
                rows = past[rule]
                if sum(day.closed for day in rows)>=MIN_SETTLED_TRADES:
                    value = score(rows,historical[rule][begin-1].equity)
                    if value>base_score:
                        contenders.append((rule,value))
            if contenders:
                selected[i] = max(contenders,key=lambda pair:pair[1])[0]
        return selected,eligible


def metrics(days, initial):
    top = initial
    drawdown = 0.
    for day in days:
        top = max(top,day.equity)
        drawdown = max(drawdown,1-day.equity/top)
    return days[-1].equity/initial-1,drawdown


def score(days, initial):
    net,drawdown = metrics(days,initial)
    return net-drawdown*.5


def summary(rows):
    net,drawdown = metrics(rows,INITIAL_CASH)
    predictions = [row.next_return for row in rows if row.next_return is not None]
    direction = f"{sum(value>0 for value in predictions)}/{len(predictions)}" if predictions else "—"
    return (f"{net:+.2%} | {drawdown:.2%} | {sum(row.closed for row in rows)} | "
            f"{direction} | {sum(bool(row.bought) and row.next_return is None for row in rows)}")


def daily_rows(rows):
    yield "|判断日|当日规则|模拟买入|次日收盘相对当日收盘|"
    yield "|---|---|---|---:|"
    for day in rows[-20:]:
        fill = f"{day.bought[2:]} @ {day.bought_price/100:.2f}" if day.bought else "—"
        actual = f"{day.next_return:+.2%}" if day.next_return is not None else "待验证或缺报价"
        yield f"|{day.date}|{day.rule.name}|{fill}|{actual if day.bought else '—'}|"


def replay_exit(day, next_day, bars, initial, trailing):
    """Use the paper account to compare exits from one fixed entry."""
    account = Account(":memory:", initial)
    with closing(account.db):
        position = dict(symbol=day.bought, shares=day.bought_shares, price=day.bought_price,
                        day=day.date, mark=day.bought_price, marked=day.date)
        if trailing:
            position.update(exit_policy=TRAILING, trail={})
        account.update(lambda state: state.update(position=position, cash=0) or True)
        equity = high = initial
        drawdown = 0.
        session_date = dt.date.fromisoformat(next_day)
        for minute, bar in sorted(bars.items()):
            now = dt.datetime.combine(session_date, dt.time(
                minute // 60, minute % 60, tzinfo=market.CN))
            # These are proxies from the completed bar. There is no upper-limit or order book.
            bid = max(0, fen(bar.close) - 1) / 100
            lots = int(bar.volume) // 100
            quote = (bar.close, 0, now, bar.volume, bid, lots, bar.close, lots)
            account.scan({day.bought: quote}, now)
            state = account.state()
            remaining = state["position"]
            equity = state["cash"] + (remaining["mark"] * remaining["shares"] if remaining else 0)
            high = max(high, equity)
            drawdown = max(drawdown, 1 - equity / high)
            if remaining is None:
                break
        reasons = {reason for (reason,) in account.db.execute("SELECT reason FROM fills")}
        return ExitResult(equity, drawdown, remaining is None,
                          "达到止盈" in reasons, "盈利 8% 分批止盈" in reasons)


def paired_exits(replay, entries):
    pairs = []
    missing = 0
    for index, entry in enumerate(entries):
        if not entry.bought_shares:
            continue
        if index == len(entries) - 1:
            missing += 1
            continue
        next_day = entries[index + 1].date
        bars = replay.data[next_day].get(entry.bought, {})
        if 900 not in bars or len(bars) * 100 < len(replay.minutes) * 95:
            missing += 1
            continue
        gross = entry.bought_price * entry.bought_shares
        initial = gross + commission(gross)
        fixed = replay_exit(entry, next_day, bars, initial, False)
        trailing = replay_exit(entry, next_day, bars, initial, True)
        pairs.append((initial, fixed, trailing))
    return pairs, missing


def exit_section(replay, entries):
    pairs, missing = paired_exits(replay, entries)
    lines = [
        "### 同一入场比较卖出规则",
        "",
        f"共同入场 {len(pairs)} 笔，另有 {missing} 笔待下一日或缺行情。"
        "每笔只看下一交易日，两种规则使用相同买价、股数和分钟数据。",
        "分时柱收盘价减一分钱近似买一，柱内成交量近似可成交数量上限。缺真实盘口和涨停价，"
        "因此这里只检验分批及移动止盈，封板留仓需用随后采集的真实盘口验证。",
        "未清仓按该日收盘估值，费后收益计入已发生费用。回撤列为各笔最大盘中估值回撤中的最大值。",
    ]
    if not pairs:
        return lines
    invested = sum(pair[0] for pair in pairs)
    lines.extend(("", "|卖出规则|共同入场费后收益|最大单笔盘中回撤|已清仓|",
                  "|---|---:|---:|---:|"))
    for index, name in enumerate(("原固定止盈", "移动止盈 v3"), start=1):
        outcomes = [pair[index] for pair in pairs]
        net = sum(out.equity for out in outcomes) / invested - 1
        lines.append(f"|{name}|{net:+.2%}|{max(out.drawdown for out in outcomes):.2%}|"
                     f"{sum(out.settled for out in outcomes)}/{len(pairs)}|")
    changed = sum(fixed.equity != trailing.equity for _, fixed, trailing in pairs)
    hits = sum(fixed.take_profit for _, fixed, _ in pairs)
    trimmed = sum(trailing.trimmed for _, _, trailing in pairs)
    lines.extend(("", f"原规则因 +6% 止盈完成 {hits} 笔，新规则分批减仓 {trimmed} 笔，"
                      f"两种规则的期末估值不同 {changed} 笔。"))
    return lines


def section(replay):
    dates = replay.dates
    if not dates:
        return ["没有可用行情。"]
    selected,eligible = replay.choose_daily()
    base = replay.simulate([BASE]*len(dates))
    sensitivity = ["### 本金与滑点", "",
                   "|本金|单边滑点|固定退出参照费后收益|收盘最大回撤|已平仓|",
                   "|---:|---:|---:|---:|---:|"]
    for capital in (INITIAL_CASH,500_000):
        for slip in (1,2):
            rows = base if (capital,slip)==(INITIAL_CASH,1) else replay.simulate(
                [BASE]*len(dates),capital=capital,slippage=slip)
            net,dd = metrics(rows,capital)
            sensitivity.append(f"|{capital/100:,.0f} 元|{slip} 分|{net:+.2%}|{dd:.2%}|{sum(row.closed for row in rows)}|")
    lines = [
        f"{dates[0]} 至 {dates[-1]} 共 {len(dates)} 日，"
        f"{sum(n*100>=replay.universe_count*80 for n in replay.complete)} 日满足整日覆盖门槛。",
        "固定起始资金 10,000 元。表中扣费收益按期末估值计算，尚未卖出的仓位也参与计价。",
        "",
        "|验证方式|费后收益|收盘净值最大回撤|已卖出笔数|次日上涨命中/有标签|方向待验证或缺失|",
        "|---|---:|---:|---:|---:|---:|",
        f"|全窗口旧固定退出基线（含预热，仅供诊断）|{summary(base)}|",
    ]
    if not eligible:
        lines.extend(("",f"尚无日期达到滚动选参门槛（至少 {MIN_TRAIN_DAYS} 个覆盖合格的训练日，固定退出基线至少平仓 {MIN_SETTLED_TRADES} 笔）。"))
        lines.extend(("",*sensitivity,"",*exit_section(replay, base), "", *daily_rows(base)))
        return lines
    first = eligible[0]
    rolling = replay.simulate(selected,first)
    fixed = replay.simulate([BASE]*len(dates),first)
    lines.extend((f"|旧固定退出基线（共同验证窗口）|{summary(fixed)}|",
                  f"|逐日选择规则（共同验证窗口）|{summary(rolling)}|", "",
                  f"共同验证窗口 {dates[first]} 至 {dates[-1]}，{len(rolling)} 日中有 {len(eligible)} 日满足选参门槛。",
                  "如果某天不满足门槛，沿用旧固定退出基线参与该日验证。", "",
                  *sensitivity, "", *exit_section(replay, base), "",
                  *daily_rows(rolling)))
    return lines


def write_report(root, through, status=None):
    archive = root/ARCHIVE_NAME
    lines = ["# 观市逐日策略验证", "", f"数据截止日 {through}。",
             f"本次历史接口成功 {status[0]}/{status[1]} 项。" if status else "使用本地行情缓存。", "",
             "## 验证口径", "",
             "- 从沪深各抽取 60 只当前上市主板股票，按代码哈希固定样本。早期已退市公司未进入样本，结果有存活偏差。",
             "- 研究日历以样本中至少 30% 股票出现开盘柱为准。选参窗口要求每天至少 80% 股票同时拥有首尾柱，并覆盖至少 95% 的分时栏位。",
             "- 当日用已结束的分时柱确认突破和量比。买入后预测下一交易日收盘高于买入日收盘。方向标签只在核对结果时读取。",
             "- 信号柱先按当时可知的价量和仓位上限检查费用后能否买到一手，同刻候选优先考虑距突破位较近的股票。后续可交易分时柱用于估算成交价与数量。",
             "- 共同对比采用每边一分钱滑点。「本金与滑点」也展示 5,000 元与每边两分钱的结果。模拟遵循 T+1、100 股整手、分时成交量上限及现有费率。",
             "- 五分钟用两根五分钟柱近似确认。历史缺盘口、排队、采集延迟和当时已知的公告快照，无法完整复现主账户成交或涨跌停约束。",
             "- 每个验证日只用此前最多 12 日的费后收益和收盘回撤选规则。候选分别调整量比、追价距离、同刻排序、资金上限和退出。评选分数为收益减去一半最大回撤。门槛未满足时使用现行结构。",
             "- 当前输出用于研究。样本外优势和真实执行尚待检验，结果不自动写入主账户。", ""]
    for interval in (1,5):
        data,count = load(archive,interval)
        replay = Replay({date:bars for date,bars in data.items() if date<=through},count,interval)
        lines.extend((f"## {interval} 分钟历史", "", *section(replay), ""))
    target = root/REPORT_NAME
    tmp = root/(REPORT_NAME+"."+token_hex(8)+".tmp")
    tmp.write_text("\n".join(lines),encoding="utf8")
    tmp.replace(target)
    return target


def update(root, names, observed):
    through = observed.date().isoformat()
    archive = root/ARCHIVE_NAME
    counts = previous_refresh(archive,through)
    if not counts or counts[0]*100 < counts[1]*80:
        counts = refresh(archive,names,through)
    return write_report(root,through,counts)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root",type=Path,default=Path("outputs"))
    parser.add_argument("--through",required=True,help="最后一个已收盘交易日 YYYY-MM-DD")
    parser.add_argument("--refresh",action="store_true",help="先更新公开行情")
    args = parser.parse_args()
    through = dt.date.fromisoformat(args.through).isoformat()
    now = dt.datetime.now(market.CN)
    if through>now.date().isoformat() or (through==now.date().isoformat() and now.time()<dt.time(15,1)):
        parser.error("截止日必须已经收盘")
    status = refresh(args.root/ARCHIVE_NAME,market.universe(),through) if args.refresh else None
    print(write_report(args.root,through,status))
