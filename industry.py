"""Current listed-stock industry classifications for contemporaneous controls."""
import json
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlencode

from 全市场盯盘 import main_board, read

INDUSTRY_SOURCE = "东方财富行情列表或新浪财经行业分类"
_HOSTS = ("push2.eastmoney.com", "push2his.eastmoney.com")
_PAGE_SIZE = 100
_SINA = "https://vip.stock.finance.sina.com.cn"


def _page(number, host):
    query = urlencode(dict(pn=number, pz=_PAGE_SIZE, po=0, np=1, fltt=2, invt=2,
                           fid="f12", fs="m:0+t:6,m:0+t:13,m:1+t:2", fields="f12,f13,f100,f127"))
    try:
        data = json.loads(read(f"https://{host}/api/qt/clist/get?{query}"))["data"]
        records = data["diff"]
        if isinstance(records, dict):
            records = records.values()
        return int(data["total"]), tuple(records)
    except (OSError, KeyError, TypeError, ValueError):
        return 0, ()


def _eastmoney():
    preferred = _HOSTS[0]
    total, first_page = 0, ()
    for host in _HOSTS:
        total, first_page = _page(1, host)
        if total > 0 and first_page:
            preferred = host
            break
    if total <= 0:
        return {}, 0
    page_count = (total + _PAGE_SIZE - 1) // _PAGE_SIZE
    pages = {1: first_page}
    with ThreadPoolExecutor(max_workers=3) as executor:
        missing = list(range(2, page_count+1))
        for host in (preferred, *[h for h in _HOSTS if h != preferred], preferred):
            if not missing:
                break
            responses = executor.map(lambda n: _page(n, host), missing)
            for number, (_, records) in zip(missing, responses):
                if records:
                    pages[number] = records
            missing = [number for number in missing if number not in pages]
    result = {}
    conflicts = set()
    for records in pages.values():
        for record in records:
            if not isinstance(record, dict):
                continue
            exchange = {0: "sz", 1: "sh"}.get(record.get("f13"))
            industry = record.get("f100")
            symbol = exchange + str(record.get("f12")) if exchange else ""
            if not main_board(symbol) or not isinstance(industry, str) or industry.strip() in ("", "-"):
                continue
            industry = industry.strip()
            if result.setdefault(symbol, industry) != industry:
                conflicts.add(symbol)
    return {symbol: industry for symbol, industry in result.items() if symbol not in conflicts}, total


def _sina():
    try:
        payload = read(_SINA+"/q/view/newFLJK.php?param=industry").decode("gb18030")
        groups = json.loads(payload.partition("=")[2].strip().rstrip(";"))
        pages = []
        for node, value in groups.items():
            if node.startswith("hangye_"):
                _, name, count, *_ = value.split(",")
                pages.extend((node, name, p) for p in range(1, (int(count)+_PAGE_SIZE-1)//_PAGE_SIZE+1))
    except (OSError, TypeError, ValueError):
        return {}

    def members(page):
        node, name, number = page
        query = urlencode(dict(page=number, num=_PAGE_SIZE, sort="symbol", asc=1,
                               node=node, symbol="", _s_r_a="page"))
        try:
            url = _SINA+"/quotes_service/api/json_v2.php/Market_Center.getHQNodeData?"+query
            data = json.loads(read(url))
            return [(row["symbol"], name) for row in data if main_board(row["symbol"])]
        except (OSError, KeyError, TypeError, ValueError):
            return []

    result = {}
    conflicts = set()
    with ThreadPoolExecutor(max_workers=4) as executor:
        for rows in executor.map(members, pages):
            for symbol, name in rows:
                if result.setdefault(symbol, name) != name:
                    conflicts.add(symbol)
    return {s: industry for s, industry in result.items() if s not in conflicts}


def load_industries() -> dict[str, str]:
    """Choose a single observed classification taxonomy; leave unavailable labels absent."""
    current, total = _eastmoney()
    if not total or len(current)*100 < total*85:
        backup = _sina()
        if len(backup) > len(current):
            return {symbol: f"新浪·{industry}" for symbol, industry in backup.items()}
    return {symbol: f"东方财富·{industry}" for symbol, industry in current.items()}
