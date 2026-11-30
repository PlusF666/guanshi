"""Evaluate paired quote-based opportunities at equal simulated budgets."""
from collections import defaultdict
from dataclasses import dataclass
from math import ceil, floor
from random import Random

from paper import commission

PAIR_BUDGET = 1_000_000
LOT_SIZE = 100
MIN_INTERVAL_DAYS = 10
MIN_REVIEW_DAYS = 20
MIN_REVIEW_PAIRS = 50
BOOTSTRAP_REPEATS = 2_000


@dataclass(frozen=True)
class AuditSummary:
    pairs: int
    skipped: int
    days: int
    signal_return: float | None
    control_return: float | None
    excess_return: float | None
    stress_signal_return: float | None
    stress_excess_return: float | None
    interval: tuple[float, float] | None
    status: str


def required_shares(entry_ask):
    """Size against the entry price plus one tick so both scenarios use the same lots."""
    if entry_ask <= 0:
        return 0
    price = entry_ask + 1
    lots = PAIR_BUDGET // (price * LOT_SIZE)
    while lots:
        gross = price * LOT_SIZE * lots
        if gross + commission(gross) <= PAIR_BUDGET:
            return lots * LOT_SIZE
        lots -= 1
    return 0


def net_return(shares, entry, exit_):
    bought = shares * entry
    sold = shares * exit_
    levy = (sold + 1_000) // 2_000  # Same sell-side levy as the simulated account.
    return (sold - commission(sold) - levy - bought - commission(bought)) / PAIR_BUDGET


def confidence_interval(day_totals):
    """Resample contiguous blocks of observed signal dates and retain all pairs in each day."""
    size = len(day_totals)
    if size < MIN_INTERVAL_DAYS:
        return None
    block = max(2, round(size ** (1 / 3)))
    sample = []
    rng = Random(0)
    for _ in range(BOOTSTRAP_REPEATS):
        remaining = size
        total = count = 0
        while remaining:
            start = rng.randrange(size)
            length = min(remaining, block)
            for offset in range(length):
                excess, pairs = day_totals[(start + offset) % size]
                total += excess
                count += pairs
            remaining -= length
        sample.append(total / count)
    sample.sort()
    last = len(sample) - 1
    return sample[floor(last * .025)], sample[ceil(last * .975)]


def summarize(pairs):
    """Rows are (signal date, signal ask, signal exit bid, control ask, control exit bid)."""
    groups = defaultdict(list)
    signal_total = control_total = stress_signal = stress_control = 0.0
    count = skipped = 0
    for day, ask, bid, control_ask, control_bid in pairs:
        qty = required_shares(ask)
        control_qty = required_shares(control_ask)
        if min(qty, control_qty) == 0 or min(bid, control_bid) <= 1:
            skipped += 1
            continue
        signal = net_return(qty, ask, bid)
        control = net_return(control_qty, control_ask, control_bid)
        count += 1
        signal_total += signal
        control_total += control
        stress_signal += net_return(qty, ask + 1, bid - 1)
        stress_control += net_return(control_qty, control_ask + 1, control_bid - 1)
        groups[day].append(signal - control)

    days = len(groups)
    if not count:
        return AuditSummary(0, skipped, 0, None, None, None, None, None, None, "尚无可计算配对")

    interval = confidence_interval([(sum(groups[day]), len(groups[day])) for day in sorted(groups)])
    if days < MIN_REVIEW_DAYS or count < MIN_REVIEW_PAIRS:
        status = "继续积累前向样本"
    elif not interval or interval[0] <= 0 or min(stress_signal, stress_signal - stress_control) <= 0:
        status = "尚未显示费用和滑点下的正优势"
    else:
        status = "达到收益初筛条件，可复核覆盖、回撤和跨行情稳定性"
    return AuditSummary(count, skipped, days, signal_total / count, control_total / count,
                        (signal_total - control_total) / count, stress_signal / count,
                        (stress_signal - stress_control) / count, interval, status)


def format_summary(result):
    """Human-readable lines for the daily review evidence panel."""
    lines = [f"可计算配对 {result.pairs} 笔 · {result.days} 个信号日 · 无法估算 {result.skipped} 笔",
             f"当前判断 · {result.status}"]
    if result.pairs:
        lines.insert(1,
                     f"平均费后收益 · 信号 {result.signal_return:+.2%} · 同期对照 {result.control_return:+.2%} "
                     f"· 超额 {result.excess_return * 100:+.2f} 个百分点")
        lines.insert(2,
                     f"买贵一分、卖便宜一分 · 信号 {result.stress_signal_return:+.2%} "
                     f"· 超额 {result.stress_excess_return * 100:+.2f} 个百分点")
    if result.interval:
        low, high = result.interval
        lines.append(f"按连续信号日分块估计的超额 95% 区间 · "
                     f"[{low * 100:+.2f}, {high * 100:+.2f}] 个百分点")
    elif result.pairs:
        lines.append(f"至少取得 {MIN_INTERVAL_DAYS} 个信号日后再估计超额波动范围")
    lines.append("每边按 10,000 元预算、100 股整手和模拟账户费率估算。各对独立计算。")
    return lines
