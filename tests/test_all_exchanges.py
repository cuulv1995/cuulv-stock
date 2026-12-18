"""Mở rộng ra toàn thị trường: HOSE ngoài 3 rổ, HNX, UPCoM (nguồn vnstock/KBS giả lập).

    python tests/test_all_exchanges.py
"""
import datetime as dt
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path
from unittest import mock

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_vnstock_source as base  # noqa: E402

# 60 mã mỗi sàn (ngưỡng tối thiểu để nhận danh sách sàn là 50)
HOSE_X = [f"H{i:02d}" for i in range(60)]
HNX = [f"N{i:02d}" for i in range(60)]
UPCOM = [f"U{i:02d}" for i in range(60)]
ILLIQ = "U00"  # không khớp lệnh phiên ngày 2


def run_case():
    tmp = Path(tempfile.mkdtemp())
    for d in ("mcdx", "config", "template"):
        shutil.copytree(ROOT / d, tmp / d)
    sys.path.insert(0, str(tmp))
    for m in [m for m in sys.modules if m.startswith("mcdx")]:
        del sys.modules[m]
    from mcdx import run
    from mcdx.demo import demo_prices
    day1, day2 = dt.date(2026, 10, 1), dt.date(2026, 10, 2)
    uni = json.loads((tmp / "config" / "universe_default.json").read_text())
    extra = HOSE_X + HNX + UPCOM
    prices = demo_prices(uni["VN30"] + uni["MID"] + base.SMALL + extra + ["VNINDEX"], day2)
    groups = {"HOSE": uni["VN30"] + uni["MID"] + base.SMALL + HOSE_X + ["E1VFVN30", "CFPT2401"],
              "HNX": HNX, "UPCOM": UPCOM}

    def patched(p, board_day=None):
        ctx = base.install_fake_vnstock(p, uni, board_day)
        L = sys.modules  # noqa: F841

        class Wrap:
            def __enter__(self):
                ctx.__enter__()
                lst = sys.modules["vnstock.explorer.kbs.listing"].Listing
                orig = lst.symbols_by_group

                def by_group(self, group="VN30", **k):
                    if group in groups:
                        return pd.Series(groups[group], name="symbol")
                    return orig(self, group, **k)
                lst.symbols_by_group = by_group
                tr = sys.modules["vnstock.explorer.kbs.trading"].Trading
                orig_b = tr.price_board

                def board(self, symbols_list, get_all=False, **k):
                    df = orig_b(self, symbols_list, get_all, **k)
                    if board_day and ILLIQ in set(df.get("symbol", [])):
                        i = df.index[df["symbol"] == ILLIQ][0]
                        df.loc[i, "reference_price"] = df.loc[i, "close_price"]
                        df.loc[i, ["close_price", "open_price", "high_price", "low_price", "volume_accumulated"]] = 0
                    return df
                tr.price_board = board
                return self

            def __exit__(self, *a):
                return ctx.__exit__(*a)
        return Wrap()

    env = {k: v for k, v in os.environ.items() if not k.startswith("SSI_")}
    env["KBS_DIRECT"] = "0"
    with mock.patch.dict(os.environ, env, clear=True), mock.patch("time.sleep"):
        with patched(prices[prices["date"] <= day1]), mock.patch.object(sys, "argv", ["run", "--today", day1.isoformat()]):
            run.main()
        base.CALLS.update(history=0, board=0)
        with patched(prices, board_day=day2), mock.patch.object(sys, "argv", ["run", "--today", day2.isoformat()]):
            run.main()
    u = json.loads((tmp / "data" / "universe.json").read_text())
    assert sorted(u["HOSE"]) == HOSE_X, u["HOSE"][:5]  # bỏ mã trong 3 rổ, ETF và chứng quyền
    assert u["HNX"] == HNX and u["UPCOM"] == UPCOM
    df = pd.read_csv(tmp / "data" / "prices.csv")
    d2 = df[df["date"] == day2.isoformat()].set_index("symbol")
    for s in extra:
        assert s in d2.index, f"thiếu phiên ngày 2 của {s}"
    assert d2.loc[ILLIQ, "volume"] == 0 and d2.loc[ILLIQ, "close"] > 0, d2.loc[ILLIQ].to_dict()
    assert base.CALLS["history"] <= 5, f"ngày 2 gọi lịch sử quá nhiều: {base.CALLS}"
    html = (tmp / "site" / "index.html").read_text()
    data = json.loads(html.split('<script id="data" type="application/json">')[1].split("</script>")[0])
    assert data["universe_size"]["HNX"] == 60 and data["universe_size"]["UPCOM"] == 60, data["universe_size"]
    assert set(data["lists"]["new"]) == {"VN30", "MID", "SMALL", "HOSE", "HNX", "UPCOM"}
    assert (tmp / "site" / "analysis" / "N05.json").exists()
    sys.path.remove(str(tmp))


def test_all_exchanges():
    run_case()


if __name__ == "__main__":
    run_case()
    print("OK")
