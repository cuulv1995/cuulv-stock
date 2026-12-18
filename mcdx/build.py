"""Ghép dữ liệu JSON vào template → site/index.html."""
from __future__ import annotations

import json
import math
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TEMPLATE = ROOT / "template" / "dashboard.html"
SITE = ROOT / "site"
CORE = {"VN30", "MID", "SMALL"}


def _clean(o):
    if isinstance(o, float):
        return None if math.isnan(o) or math.isinf(o) else round(o, 4)
    if isinstance(o, dict):
        return {str(k): _clean(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [_clean(v) for v in o]
    if hasattr(o, "item"):  # numpy scalar
        return _clean(o.item())
    return o


def build_site(report: dict) -> Path:
    report = dict(report)
    analyses = report.pop("analysis", {}) or {}
    # Trang chính chỉ nhúng chuỗi giá của mã trong 3 rổ HOSE, mã đủ thanh khoản và mã đang giữ.
    # Mã ít giao dịch (phần lớn HNX/UPCoM) để chuỗi giá trong file phân tích, tải khi bấm xem → trang nhẹ trên điện thoại.
    rows = report.get("rows") or {}
    keep = {e["sym"] for e in report.get("exits") or []}
    stocks, checks = dict(report.get("stocks") or {}), dict(report.get("checks") or {})
    for sym in list(stocks):
        r = rows.get(sym) or {}
        if r.get("basket") in CORE or r.get("liquid") or sym in keep or sym not in analyses:
            continue
        analyses[sym] = {**analyses[sym], "_series": stocks.pop(sym), "_checks": checks.pop(sym, [])}
    report["stocks"], report["checks"] = stocks, checks
    adir = SITE / "analysis"
    adir.mkdir(parents=True, exist_ok=True)
    for f in adir.glob("*.json"):
        f.unlink()
    for sym, a in analyses.items():
        (adir / f"{sym}.json").write_text(json.dumps(_clean(a), ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    report["has_analysis"] = bool(analyses)
    data = json.dumps(_clean(report), ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
    html = TEMPLATE.read_text(encoding="utf-8").replace("/*__DATA__*/", data)
    SITE.mkdir(exist_ok=True)
    out = SITE / "index.html"
    out.write_text(html, encoding="utf-8")
    (SITE / ".nojekyll").write_text("")
    return out
