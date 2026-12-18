"""Chạy hằng ngày: cập nhật dữ liệu SSI → tính MCDX → tạo dashboard site/index.html.

    python -m mcdx.run            # chạy thật (cần SSI_CONSUMER_ID, SSI_CONSUMER_SECRET)
    python -m mcdx.run --demo     # dữ liệu giả lập, không cần key
    python -m mcdx.run --force    # chạy lại dù hôm nay đã xong
"""
from __future__ import annotations

import argparse
import datetime as dt
import logging
import os
import re
import sys
import time
from zoneinfo import ZoneInfo

import pandas as pd

from . import store
from .analysis import INDEX, compute
from .build import build_site

VN = ZoneInfo("Asia/Ho_Chi_Minh")
HISTORY_DAYS = 400
RETRY_DAYS = 20  # mã đã tải lịch sử mà vẫn thiếu phiên: chờ bấy nhiêu ngày mới tải lại
HIST_TRIED = store.DATA / "history_tried.json"
log = logging.getLogger("mcdx")


def set_output(key, value):
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a") as f:
            f.write(f"{key}={value}\n")


CORE = ("VN30", "MID", "SMALL")          # 3 rổ chỉ số của HOSE
EXTRA = ("HOSE", "HNX", "UPCOM")         # HOSE ngoài 3 rổ, sàn HNX, sàn UPCoM
BASKETS = CORE + EXTRA
BASKET_CODES = {"MID": ("VNMIDCAP", "VNMID", "VNMidcap"), "SMALL": ("VNSMALLCAP", "VNSML", "VNSmallCap")}
STOCK_RE = re.compile(r"^[A-Z][A-Z0-9]{2}$")  # cổ phiếu: 3 ký tự (bỏ ETF, chứng quyền, trái phiếu)


def _first(client, codes) -> list[str]:
    for code in codes:
        try:
            syms = client.index_components(code)
        except Exception:
            syms = []
        if syms:
            return syms
    return []


def _exchanges(client, core: set[str], cur: dict) -> dict:
    """Mã cổ phiếu từng sàn. Sàn nào lỗi thì giữ danh sách cũ."""
    out = {}
    for ex in EXTRA:
        syms = []
        if hasattr(client, "exchange_symbols"):
            try:
                syms = [s for s in client.exchange_symbols(ex) if STOCK_RE.match(s)]
            except Exception as e:
                log.warning("Không lấy được danh sách mã sàn %s: %s", ex, e)
        if len(syms) < 50:  # sàn nào cũng có vài trăm mã: ít hơn là dữ liệu lỗi
            syms = cur.get(ex, [])
        out[ex] = sorted({s for s in syms if s not in core})
    # một mã chỉ thuộc một sàn
    out["HNX"] = [s for s in out["HNX"] if s not in set(out["HOSE"])]
    out["UPCOM"] = [s for s in out["UPCOM"] if s not in set(out["HOSE"]) | set(out["HNX"])]
    return out


def refresh_universe(client, today: dt.date) -> dict:
    cur = store.read_json(store.UNIVERSE, {})
    fresh = cur.get("updated") and (today - dt.date.fromisoformat(cur["updated"])).days < 7
    ext_ok = all(cur.get(k) for k in EXTRA) or cur.get("ext_tried") == today.isoformat()
    if fresh and all(k in cur for k in CORE) and ext_ok:
        if hasattr(client, "names") and not (store.DATA / "names.json").exists():
            store.write_json(store.DATA / "names.json", client.names())  # rỗng nếu lỗi: thử lại khi làm mới rổ hằng tuần
        for k in BASKETS:
            cur.setdefault(k, [])
        return cur
    uni = {}
    try:
        vn30 = client.index_components("VN30")
        mid = _first(client, BASKET_CODES["MID"])
        if not mid:
            mid = [s for s in client.index_components("VN100") if s not in vn30]
        small = [s for s in _first(client, BASKET_CODES["SMALL"]) if s not in vn30 and s not in mid]
        if len(vn30) >= 25 and len(mid) >= 30:
            uni = {"VN30": vn30, "MID": mid, "SMALL": small, "updated": today.isoformat(),
                   "source": getattr(client, "universe_label", "SSI IndexComponents")}
    except Exception as e:
        log.warning("Không lấy được rổ chỉ số: %s", e)
    if not uni:
        if cur.get("VN30"):
            uni = {k: cur.get(k, []) for k in CORE}
            uni.update(updated=cur.get("updated", today.isoformat()), source=cur.get("source", ""))
        else:
            d = store.read_json(store.CONFIG / "universe_default.json", {})
            uni = {"VN30": d["VN30"], "MID": d["MID"], "SMALL": [], "updated": today.isoformat(),
                   "source": "Danh sách dự phòng (ước lượng)"}
    uni.update(_exchanges(client, {s for k in CORE for s in uni[k]}, cur))
    uni["ext_tried"] = today.isoformat()
    store.write_json(store.UNIVERSE, uni)
    log.info("Rổ: VN30 %d, VNMidCap %d, VNSmallCap %d, HOSE khác %d, HNX %d, UPCoM %d mã (%s)",
             *(len(uni[k]) for k in BASKETS), uni["source"])
    if hasattr(client, "names"):
        nm = client.names()
        if nm:
            store.write_json(store.DATA / "names.json", nm)
    # Ngành tự động cho mã chưa có trong config/sectors.json
    if hasattr(client, "sectors"):
        auto = client.sectors()
        if auto:
            store.write_json(store.DATA / "sectors_auto.json", auto)
            log.info("Ngành tự động: %d mã", len(auto))
    return uni


def update_prices(client, uni: dict, today: dt.date, cutoff: dt.date, persist_recent: bool = True) -> pd.DataFrame:
    df = store.load_prices()
    symbols = [s for b in BASKETS for s in uni.get(b, [])] + [INDEX]

    # 1) Lịch sử cho mã mới / thiếu (chạy lần đầu hoặc khi rổ đổi).
    #    Mã ít giao dịch hoặc mới niêm yết có thể không đủ 200 phiên: chỉ thử lại sau RETRY_DAYS ngày.
    #    Giới hạn thời gian HIST_MINUTES: mã chưa tải kịp sẽ được tải ở lần chạy sau (ưu tiên theo thứ tự rổ).
    have = df.groupby("symbol")["date"].agg(["min", "count"]) if len(df) else pd.DataFrame(columns=["min", "count"])
    start = today - dt.timedelta(days=HISTORY_DAYS)
    tried = store.read_json(HIST_TRIED, {})
    def recently_tried(s):
        t = tried.get(s)
        return bool(t) and (today - dt.date.fromisoformat(t)).days < RETRY_DAYS
    missing = [s for s in symbols if (s not in have.index or have.loc[s, "count"] < 200) and not recently_tried(s)]
    budget = float(os.environ.get("HIST_MINUTES", "35") or 0) * 60
    t0, done = time.monotonic(), []
    if missing:
        log.info("Cần tải lịch sử %d mã (tối đa %.0f phút lần này)", len(missing), budget / 60)
    for i, s in enumerate(missing, 1):
        if time.monotonic() - t0 > budget:
            log.info("Hết thời gian tải lịch sử: còn %d mã, sẽ tải ở lần chạy sau.", len(missing) - i + 1)
            break
        try:
            rows = client.daily_ohlc_range(s, start, today)
            df = store.upsert_prices(df, [r for r in rows if r["date"] <= cutoff], today)
            tried[s] = today.isoformat()
            done.append(s)
            if i <= 20 or i % 50 == 0:
                log.info("[%d/%d] Lịch sử %s: %d phiên", i, len(missing), s, len(rows))
        except Exception as e:
            log.warning("Bỏ qua lịch sử %s: %s", s, e)
        if i % 50 == 0:
            store.save_prices(df)
            store.write_json(HIST_TRIED, tried)
    store.write_json(HIST_TRIED, {k: v for k, v in tried.items() if k in set(symbols)})
    pending = set(missing) - set(done)
    missing = done

    store.save_prices(df)  # lịch sử luôn được lưu

    # 2) Cập nhật 10 ngày gần nhất (kèm khối ngoại). Mã vừa tải lịch sử ở bước 1 không cần tải lại.
    #    Mã chưa tải kịp lịch sử (pending) để lần sau, tránh tải lẻ từng mã ở bước này.
    recent = [s for s in symbols if s not in pending and (getattr(client, "bulk_is_cheap", False) or s not in missing)]
    last_dates = df.groupby("symbol")["date"].max().to_dict() if len(df) else {}
    rows = client.daily_bulk(recent, today - dt.timedelta(days=10), today, today=cutoff if cutoff == today else None,
                             last_dates=last_dates)
    keep = set(symbols)
    # Trước 15:00 dữ liệu hôm nay chưa chốt: bỏ qua để không lưu giá giữa phiên
    df = store.upsert_prices(df, [r for r in rows if r["symbol"] in keep and r["date"] <= cutoff], today)
    log.info("Cập nhật gần nhất: %d dòng", len(rows))
    if missing and cutoff == today and hasattr(client, "foreign_today"):
        fvol = client.foreign_today([s for s in missing if s != INDEX])
        if fvol:
            add = [{**r, "fnet": fvol[r["symbol"]] * r["close"]} for r in df[(df["date"] == today) & df["symbol"].isin(list(fvol))].to_dict("records")]
            df = store.upsert_prices(df, add, today)
    if persist_recent:
        store.save_prices(df)
    else:
        log.info("Giữa phiên: không lưu giá tạm vào kho dữ liệu.")
    return df


def pick_source(choice: str):
    """Chọn nguồn dữ liệu. auto: SSI khi có key và đăng nhập được, nếu không thì KBS."""
    choice = "kbs" if choice == "vnstock" else choice  # tên cũ của nguồn KBS
    cid, secret = os.environ.get("SSI_CONSUMER_ID", ""), os.environ.get("SSI_CONSUMER_SECRET", "")
    if choice in ("auto", "ssi") and cid and secret:
        from .ssi import SSIClient
        try:
            c = SSIClient(cid, secret)
            c.authenticate()
            return c, "SSI FastConnect Data"
        except Exception as e:
            if choice == "ssi":
                raise
            log.warning("SSI lỗi (%s), chuyển sang KBS.", e)
    elif choice == "ssi":
        raise RuntimeError("Thiếu SSI_CONSUMER_ID / SSI_CONSUMER_SECRET (đặt trong GitHub Secrets).")
    else:
        log.info("Chưa có key SSI, dùng KBS.")
    from .kbs_source import KbsClient
    c = KbsClient()
    c.authenticate()
    return c, "KBS"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--demo", action="store_true")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--today", help="YYYY-MM-DD (thử nghiệm)")
    ap.add_argument("--source", choices=["auto", "ssi", "kbs", "vnstock"], default=os.environ.get("DATA_SOURCE", "auto") or "auto",
                    help="auto: dùng SSI nếu có key, lỗi thì chuyển sang KBS (vnstock = tên cũ của kbs)")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    now = dt.datetime.now(VN)
    today = dt.date.fromisoformat(args.today) if args.today else now.date()
    status = store.read_json(store.STATUS, {})
    intraday = False

    if args.demo:
        from .demo import demo_prices
        uni = store.read_json(store.CONFIG / "universe_default.json", {})
        uni = {"VN30": uni["VN30"], "MID": uni["MID"]}
        prices = demo_prices(uni["VN30"] + uni["MID"] + [INDEX], today)
        source = "Dữ liệu giả lập"
    else:
        if status.get("date") == today.isoformat() and status.get("complete") and not args.force:
            log.info("Hôm nay đã chạy xong, bỏ qua.")
            set_output("skip", "true")
            return
        if today.weekday() >= 5 and not args.force:
            log.info("Cuối tuần, không có phiên.")
            set_output("skip", "true")
            return
        client, source = pick_source(args.source)
        uni = refresh_universe(client, today)
        mins = now.hour * 60 + now.minute
        # 11:30–15:00: chế độ giữa phiên — dùng giá phiên sáng, lần chạy 17:00 sẽ ghi đè bằng giá đóng cửa
        intraday = not args.today and 11 * 60 + 30 <= mins < 15 * 60
        cutoff = today if (mins >= 15 * 60 or args.today or intraday) else today - dt.timedelta(days=1)
        if hasattr(client, "intraday"):
            client.intraday = intraday
            client.calib_path = store.DATA / "board_calib.json"
        if intraday:
            log.info("Chế độ giữa phiên: số liệu tạm tính đến giờ chạy.")
        prices = update_prices(client, uni, today, cutoff, persist_recent=not intraday)
        uni = {b: uni[b] for b in BASKETS if uni.get(b)}

    fund = {}
    if not args.demo:
        from . import fundamentals
        minutes = float(os.environ.get("FUND_MINUTES", "15") or 0)
        fund = fundamentals.load_cache()
        if minutes > 0 and not intraday:
            per_symbol = 6  # giây/mã thực tế: 5 lần gọi KBS
            budget = max(1, int(minutes * 60 / per_symbol))
            prio = [s for b in BASKETS for s in uni.get(b, [])]
            signal = store.read_json(store.DATA / "signal_syms.json", [])
            fund = fundamentals.refresh(prio, signal, budget, today, seconds=minutes * 60)
    # Lệnh khớp lớn trong phiên (≥ 80.000 cổ)
    big, tcbs_state = {}, {"valid": False}
    if not args.demo:
        from . import bigorders, tcbs
        minutes = float(os.environ.get("BIG_MINUTES", "25") or 0)
        try:
            tcbs_state = tcbs.status()
        except Exception as e:
            log.warning("Không đọc được token TCBS: %s", e)
        if minutes > 0:
            syms = [s for b in BASKETS for s in uni.get(b, [])]
            session = max(prices[prices["symbol"].isin(syms)]["date"])
            first = store.load_holdings() + store.read_json(store.DATA / "signal_syms.json", [])
            order = bigorders.priority(prices, syms, first)
            tc = tcbs.client_from_env() if tcbs_state.get("valid") else None
            if tc:
                log.info("Lệnh lớn: dùng TCBS iFlash Open API (token đến %s)", tcbs_state.get("exp"))
                big = bigorders.scan(tc, order, float(os.environ.get("BIG_MINUTES_TCBS", "45") or 45), session, workers=4)
                if not big.get("scanned"):
                    log.warning("TCBS không trả dữ liệu, chuyển sang KBS.")
                    big = {}
            if not big and hasattr(client, "ticks"):
                if not tc:
                    log.info("Chưa có token TCBS còn hạn: lệnh lớn dùng KBS (nhập OTP ở workflow Đăng nhập TCBS).")
                big = bigorders.scan(client, order, minutes, session)
    big_hist = []
    if not args.demo:
        from . import bigorders
        big = big or bigorders.load_latest()
        big_hist = bigorders.load_hist(5)
    report = compute(prices, uni, store.load_sectors(), store.load_holdings(), fund=fund,
                     names=store.read_json(store.DATA / "names.json", {}), big=big, big_hist=big_hist)
    # mã đang có tín hiệu → ưu tiên làm mới báo cáo tài chính ở lần chạy sau
    sig = list(dict.fromkeys([t["sym"] for t in report["lists"]["top5"]] + report["lists"]["sustain"][:10]
                             + [s for v in report["lists"]["new"].values() for s in v[:10]]))
    if not args.demo:
        store.write_json(store.DATA / "signal_syms.json", sig)
    latest = dt.date.fromisoformat(report["date"])
    complete = latest >= today and not intraday
    report.update({"tcbs": tcbs_state if not args.demo else {"valid": False}, "source": source, "demo": args.demo, "generated_at": now.strftime("%H:%M %d/%m/%Y"),
                   "complete": complete, "intraday": bool(intraday and latest >= today)})
    out = build_site(report)
    log.info("Đã tạo %s (phiên %s)", out, report["date"])

    if not args.demo and not intraday:
        store.write_json(store.STATUS, {"date": today.isoformat(), "complete": complete, "latest_session": report["date"],
                                        "intraday": bool(intraday), "generated_at": now.isoformat(timespec="minutes")})
    if not args.demo and not intraday:
        # lưu Top 5 và danh sách mỗi ngày để theo dõi "số phiên trong danh sách" và hiệu quả thực tế
        hist = pd.read_csv(store.SIGNALS) if store.SIGNALS.exists() else pd.DataFrame(columns=["date", "list", "symbol", "price"])
        hist = hist[hist["date"] != report["date"]]
        add = [{"date": report["date"], "list": "top5", "symbol": r["sym"], "price": r["price"]} for r in report["lists"]["top5"]]
        for b, syms in report["lists"]["new"].items():
            add += [{"date": report["date"], "list": f"new_{b}", "symbol": s, "price": report["rows"][s]["price"]} for s in syms[:10]]
        add += [{"date": report["date"], "list": "sustain", "symbol": s, "price": report["rows"][s]["price"]} for s in report["lists"]["sustain"][:10]]
        pd.concat([hist, pd.DataFrame(add)]).to_csv(store.SIGNALS, index=False)
        if not complete:
            log.warning("Chưa có dữ liệu phiên %s (mới nhất: %s). Lịch chạy sau sẽ thử lại.", today, latest)
    set_output("skip", "false")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        logging.getLogger("mcdx").error("Lỗi: %s", e)
        sys.exit(1)
