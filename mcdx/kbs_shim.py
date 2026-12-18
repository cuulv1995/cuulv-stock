"""Gọi thẳng API công khai của KB Securities (KBS). Không dùng thư viện vnstock.

Các lớp và phương thức KbsClient (kbs_source.py) và fundamentals.py dùng:

    Quote(sym).history(start, end, interval="1D")   → time, open, high, low, close, volume (cổ phiếu: nghìn đồng)
    Quote(sym).intraday(page_size, page)            → time, price, volume, match_type (buy/sell/other)
    Listing().symbols_by_group(group)               → danh sách mã của rổ (VN30, VNMidCap, VNSmallCap, ...)
    Listing().symbols_by_exchange()                 → symbol, organ_name
    Listing().symbols_by_industries(lang="vi")      → symbol, industry_code, industry_name
    Trading().price_board(symbols_list, get_all)    → bảng giá phiên hiện tại (open_price, close_price, ...)
    Finance(sym).table(type, periods)               → báo cáo tài chính theo quý: item, unit, levels, row_number, '2026-Q3', ...

    python -m mcdx.kbs_shim            # thử nhanh từng endpoint (in kích thước dữ liệu trả về)
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import re
import sys
import time

import pandas as pd
import requests

log = logging.getLogger("kbs")

IIS = "https://kbbuddywts.kbsec.com.vn/iis-server/investment"
SAS = "https://kbbuddywts.kbsec.com.vn/sas/kbsv-stock-data-store"
INDEXES = {"VNINDEX", "HNXINDEX", "UPCOMINDEX", "VN30", "HNX30", "VN100"}
GROUP_CODE = {"VN30": "30", "VN100": "100", "VNMidCap": "MID", "VNSmallCap": "SML", "HOSE": "HOSE", "HNX": "HNX",
              "UPCOM": "UPCOM", "VNALL": "ALL", "VNXALL": "XALL"}
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
                  "Chrome/131.0.0.0 Safari/537.36",
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "vi-VN,vi;q=0.9,en;q=0.8",
    "x-lang": "vi",
}
BOARD_MAP = {"SB": "symbol", "OP": "open_price", "HI": "high_price", "LO": "low_price", "CP": "close_price",
             "TT": "volume_accumulated", "TV": "total_value", "FB": "foreign_buy_volume", "FS": "foreign_sell_volume",
             "RE": "reference_price", "EX": "exchange"}

_session = requests.Session()
_session.headers.update(HEADERS)


def _req(method: str, url: str, timeout: int = 30, **kw):
    r = _session.request(method, url, timeout=timeout, **kw)
    if r.status_code not in (200, 201):
        path = url.split("/investment")[-1].split("/kbsv-stock-data-store")[-1].split("?")[0]
        raise RuntimeError(f"KBS HTTP {r.status_code} {path}: {r.text[:200]}")
    try:
        return r.json()
    except ValueError:
        raise RuntimeError(f"KBS trả dữ liệu không phải JSON: {r.text[:200]}") from None


def _items(j, *keys):
    if isinstance(j, list):
        return j
    if isinstance(j, dict):
        for k in keys:
            if isinstance(j.get(k), list):
                return j[k]
    return []


def _sym_of(x) -> str:
    if isinstance(x, str):
        return x.strip().upper()
    if isinstance(x, dict):
        for k in ("symbol", "sb", "SB", "code", "stockCode", "ticker"):
            if x.get(k):
                return str(x[k]).strip().upper()
    return ""


class Quote:
    def __init__(self, symbol: str, **_):
        self.symbol = symbol.upper()

    def history(self, start: str, end: str, interval: str = "1D", **_) -> pd.DataFrame:
        fmt = lambda s: dt.date.fromisoformat(str(s)[:10]).strftime("%d-%m-%Y")  # noqa: E731
        kind = "index" if self.symbol in INDEXES else "stocks"
        j = _req("GET", f"{IIS}/{kind}/{self.symbol}/data_day", params={"sdate": fmt(start), "edate": fmt(end)})
        rows = j.get("data_day") if isinstance(j, dict) else None
        if not rows:
            return pd.DataFrame(columns=["time", "open", "high", "low", "close", "volume"])
        df = pd.DataFrame(rows).rename(columns={"t": "time", "o": "open", "h": "high", "l": "low", "c": "close", "v": "volume"})
        df["time"] = pd.to_datetime(df["time"])
        for c in ("open", "high", "low", "close", "volume"):
            df[c] = pd.to_numeric(df[c], errors="coerce")
        return df[["time", "open", "high", "low", "close", "volume"]].sort_values("time").reset_index(drop=True)

    def intraday(self, page_size: int = 100, page: int = 1, **_) -> pd.DataFrame:
        j = _req("GET", f"{IIS}/trade/history/{self.symbol}", params={"page": page, "limit": page_size})
        rows = _items(j, "data")
        if not rows:
            return pd.DataFrame(columns=["time", "price", "volume", "match_type"])
        df = pd.DataFrame(rows)

        def ts(r):
            t = r.get("t")
            if isinstance(t, str) and t.count(":") >= 3:  # "2026-01-14 14:27:23:15" (mili giây sau dấu ':')
                return t.rsplit(":", 1)[0]
            if isinstance(t, str) and len(t) > 8:
                return t
            d = r.get("TD")
            if isinstance(d, str) and "/" in d:
                d = dt.datetime.strptime(d, "%d/%m/%Y").date().isoformat()
            return f"{d} {r.get('FT')}"
        side = {"B": "buy", "S": "sell"}
        return pd.DataFrame({
            "time": pd.to_datetime([ts(r) for r in rows]),
            "price": pd.to_numeric(df.get("FMP"), errors="coerce"),
            "volume": pd.to_numeric(df.get("FV"), errors="coerce"),
            "match_type": [side.get(str(r.get("LC") or "").upper(), str(r.get("LC") or "other").lower() or "other")
                           for r in rows],
        })


class Listing:
    def __init__(self, **_):
        pass

    def symbols_by_group(self, group: str = "VN30", **_) -> pd.Series:
        code = GROUP_CODE.get(group, group)
        j = _req("GET", f"{IIS}/index/{code}/stocks")
        syms = [s for s in (_sym_of(x) for x in _items(j, "data", "stocks")) if s]
        return pd.Series(sorted(set(syms)), name="symbol")

    def symbols_by_exchange(self, **_) -> pd.DataFrame:
        j = _req("GET", f"{IIS}/stock/search/data")
        rows = _items(j, "data")
        def ex(r):
            for k in ("exchange", "ex", "EX", "floor", "marketCode", "market", "comGroupCode"):
                if r.get(k):
                    return str(r[k]).upper()
            return ""
        out = [{"symbol": _sym_of(r), "organ_name": r.get("name") or r.get("organName") or "", "exchange": ex(r)}
               for r in rows if isinstance(r, dict) and str(r.get("type", "stock")).lower() == "stock"]
        return pd.DataFrame(out, columns=["symbol", "organ_name", "exchange"])

    def symbols_by_industries(self, lang: str = "vi", **_) -> pd.DataFrame:
        inds = _items(_req("GET", f"{IIS}/sector/all"), "data")
        out = []
        for ind in inds:
            code, name = ind.get("code"), ind.get("name")
            if code is None:
                continue
            try:
                j = _req("GET", f"{IIS}/sector/stock", params={"code": code, "l": 1})
            except Exception as e:
                log.warning("Không lấy được mã ngành %s: %s", name, e)
                continue
            for x in _items(j, "stocks", "data"):
                s = _sym_of(x)
                if s:
                    out.append({"symbol": s, "industry_code": code, "industry_name": name})
            time.sleep(0.2)
        return pd.DataFrame(out, columns=["symbol", "industry_code", "industry_name"])


class Trading:
    def __init__(self, symbol: str | None = None, **_):
        pass

    def price_board(self, symbols_list: list[str], get_all: bool = False, **_) -> pd.DataFrame:
        j = _req("POST", f"{IIS}/stock/iss", data=json.dumps({"code": ",".join(symbols_list)}),
                 headers={"Content-Type": "application/json"})
        rows = _items(j, "data")
        if not rows:
            return pd.DataFrame(columns=list(BOARD_MAP.values()))
        return pd.DataFrame(rows).rename(columns=BOARD_MAP)


class Finance:
    """Báo cáo tài chính. type: KQKD (kết quả kinh doanh), CDKT (cân đối kế toán), LCTT (lưu chuyển tiền tệ),
    CSTC (chỉ số tài chính). termtype: 1 = năm, 2 = quý. Giá trị trả về theo đồng (unit=1)."""

    def __init__(self, symbol: str, **_):
        self.symbol = symbol.upper()

    def raw(self, report_type: str, termtype: int = 2, page: int = 1, page_size: int = 1) -> dict:
        j = _req("GET", f"{SAS}/stock/finance-info/{self.symbol}",
                 params={"page": page, "pageSize": page_size, "type": report_type, "unit": 1,
                         "termtype": termtype, "languageid": 1})
        if isinstance(j, dict) and isinstance(j.get("data"), dict) and "Head" not in j:
            j = j["data"]
        return j if isinstance(j, dict) else {}

    @staticmethod
    def _label(h: dict) -> str:
        year = h.get("YearPeriod") or h.get("yearPeriod") or h.get("Year")
        term = str(h.get("TermCode") or h.get("termCode") or "").upper()
        if not year:
            name = str(h.get("TermName") or h.get("ReportTermName") or "")
            m = re.search(r"(?:Q|Quý\s*)(\d)\D*(\d{4})", name, re.I)
            return f"{m.group(2)}-Q{m.group(1)}" if m else name
        m = re.search(r"(\d)", term)
        return f"{year}-Q{m.group(1)}" if term.startswith("Q") and m else str(year)

    @classmethod
    def parse(cls, j: dict) -> pd.DataFrame:
        """{"Head": [kỳ...], "Content": {nhóm: [dòng...]}} → item, item_en, unit, levels, row_number, <kỳ>..."""
        head = j.get("Head") or j.get("head") or []
        labels = [cls._label(h) for h in head]
        content = j.get("Content") or j.get("content") or {}
        groups = content.values() if isinstance(content, dict) else [content]
        out = []
        for rows in groups:
            for r in rows or []:
                if not isinstance(r, dict):
                    continue
                rec = {"item": r.get("Name") or r.get("name") or "", "item_en": r.get("NameEn") or "",
                       "unit": r.get("Unit"), "levels": r.get("Levels"),
                       "row_number": r.get("ReportNormID") or r.get("ID") or len(out) + 1}
                for k, v in r.items():
                    m = re.match(r"^[Vv]alue(\d+)$", str(k))
                    if m and 0 < int(m.group(1)) <= len(labels):
                        rec[labels[int(m.group(1)) - 1]] = pd.to_numeric(v, errors="coerce")
                out.append(rec)
        df = pd.DataFrame(out)
        df.attrs["periods"] = labels
        return df

    def table(self, report_type: str, periods: int = 1, termtype: int = 2, pause: float = 0.0) -> pd.DataFrame:
        """Mỗi kỳ một lần gọi (lấy nhiều kỳ một lúc thì KBS có thể gán nhầm số giữa các kỳ)."""
        frames = []
        for page in range(1, periods + 1):
            df = self.parse(self.raw(report_type, termtype, page=page, page_size=1))
            if len(df):
                frames.append(df)
            if pause:
                time.sleep(pause)
        if not frames:
            return pd.DataFrame()
        base = frames[0]
        for f in frames[1:]:
            add = [c for c in f.columns if c not in base.columns]
            if add:
                key = "item" if base["item"].is_unique and f["item"].is_unique else "row_number"
                base = base.merge(f[[key] + add], on=key, how="left")
        return base


def _probe():
    logging.basicConfig(level=logging.INFO)
    today = dt.date.today()
    checks = {
        "history FPT": lambda: Quote("FPT").history((today - dt.timedelta(days=10)).isoformat(), today.isoformat()),
        "history VNINDEX": lambda: Quote("VNINDEX").history((today - dt.timedelta(days=10)).isoformat(), today.isoformat()),
        "intraday VIX": lambda: Quote("VIX").intraday(page_size=50000, page=1),
        "group VN30": lambda: Listing().symbols_by_group("VN30"),
        "group VNMidCap": lambda: Listing().symbols_by_group("VNMidCap"),
        "group VNSmallCap": lambda: Listing().symbols_by_group("VNSmallCap"),
        "group HOSE": lambda: Listing().symbols_by_group("HOSE"),
        "group HNX": lambda: Listing().symbols_by_group("HNX"),
        "group UPCOM": lambda: Listing().symbols_by_group("UPCOM"),
        "names": lambda: Listing().symbols_by_exchange(),
        "board": lambda: Trading().price_board(["FPT", "VIX", "HPG"], get_all=True),
        "finance KQKD FPT": lambda: Finance("FPT").table("KQKD", 2),
        "finance CSTC FPT": lambda: Finance("FPT").table("CSTC", 1),
    }
    # Thăm dò đường dẫn API báo cáo tài chính (in mã trạng thái và đầu phản hồi)
    host = "https://kbbuddywts.kbsec.com.vn"
    q = {"page": 1, "pageSize": 1, "type": "KQKD", "unit": 1, "termtype": 2, "languageid": 1}
    for path in ["/sas/kbsv-stock-data-store/stock/finance-info/FPT", "/sas/stock/finance-info/FPT",
                 "/iis-server/investment/stock/finance-info/FPT", "/iis-server/investment/stocks/FPT/finance-info",
                 "/iis-server/investment/stock/FPT/finance-info", "/iis-server/investment/finance-info/FPT",
                 "/iis-server/investment/stock/finance/FPT", "/iis-server/investment/finance/FPT",
                 "/iis-server/investment/stockfinance/FPT", "/iis-server/investment/stock/FPT/finance",
                 "/kbsv-stock-data-store/stock/finance-info/FPT", "/sas/kbsv-stock-data-store/stock/finance-info/FPT/",
                 "/iis-server/investment/stock/FPT", "/iis-server/investment/stocks/FPT/data_day"]:
        try:
            r = _session.get(host + path, params=q, timeout=20)
            print(f"URL {r.status_code} {path}: {r.text[:160]!r}")
        except Exception as e:
            print(f"URL LỖI {path}: {e}")
    for url in ["https://kbbuddywts.kbsec.com.vn/sas/", "https://kbbuddywts.kbsec.com.vn/iis-server/"]:
        try:
            r = _session.get(url, timeout=20)
            print(f"URL {r.status_code} {url}: {r.text[:160]!r}")
        except Exception as e:
            print(f"URL LỖI {url}: {e}")
    ok = True
    for name, fn in checks.items():
        try:
            t0 = time.time()
            r = fn()
            n = len(r)
            print(f"OK   {name}: {n} dòng ({time.time() - t0:.1f}s)")
            if isinstance(r, pd.DataFrame) and n:
                print("     ", r.head(2).to_dict("records"), "| cột:", list(r.columns)[:12])
            elif n:
                print("     ", list(r)[:8])
        except Exception as e:
            ok = False
            print(f"LỖI {name}: {e}")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    _probe()
