"""Đọc báo cáo tài chính từ phản hồi API KBS (giả lập, không cần mạng)."""
import sys
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


KQKD = {
    "Q3": {"Head": [{"YearPeriod": 2026, "TermCode": "Q3"}],
           "Content": {"Kết quả kinh doanh": [
               {"ReportNormID": 3, "Name": "3. Doanh thu thuần về bán hàng và cung cấp dịch vụ", "Value1": 20e12},
               {"ReportNormID": 15, "Name": "15. Tổng lợi nhuận kế toán trước thuế", "Value1": 4e12},
               {"ReportNormID": 18, "Name": "18. Lợi nhuận sau thuế thu nhập doanh nghiệp", "Value1": 3.4e12},
               {"ReportNormID": 19, "Name": "Lợi nhuận sau thuế của cổ đông của Công ty mẹ", "Value1": 3e12}]}},
    "Q2": {"Head": [{"YearPeriod": 2026, "TermCode": "Q2"}],
           "Content": {"Kết quả kinh doanh": [
               {"ReportNormID": 3, "Name": "3. Doanh thu thuần về bán hàng và cung cấp dịch vụ", "Value1": 17e12},
               {"ReportNormID": 15, "Name": "15. Tổng lợi nhuận kế toán trước thuế", "Value1": 3.3e12},
               {"ReportNormID": 18, "Name": "18. Lợi nhuận sau thuế thu nhập doanh nghiệp", "Value1": 2.9e12},
               {"ReportNormID": 19, "Name": "Lợi nhuận sau thuế của cổ đông của Công ty mẹ", "Value1": 2.4e12}]}},
}
CSTC = {"Head": [{"YearPeriod": 2026, "TermCode": "Q3"}],
        "Content": {"Nhóm chỉ số Định giá": [
            {"Name": "Chỉ số giá thị trường trên thu nhập (P/E)", "Value1": 18.5},
            {"Name": "Beta", "Value1": 1.1}],
            "Nhóm chỉ số Hiệu quả hoạt động": [
            {"Name": "ROE bình quân 4 quý gần nhất", "Value1": 27.2},
            {"Name": "Tỷ lệ lãi EBIT", "Value1": 19.0},
            {"Name": "Tỷ lệ lãi EBITDA", "Value1": 23.0}]}}


def fake_raw(self, report_type, termtype=2, page=1, page_size=1):
    if report_type == "CSTC":
        return CSTC if page == 1 else {}
    return [KQKD["Q3"], KQKD["Q2"], {}, {}][page - 1]


def test_fetch():
    from mcdx import fundamentals, kbs_shim  # nạp lúc chạy: các test khác có thể đã nạp lại gói mcdx
    with mock.patch.object(kbs_shim.Finance, "raw", fake_raw):
        rec = fundamentals.FundSource(pause=0).fetch("FPT")
    inc, r = rec["income"], rec["ratio"]
    assert inc["revenue"] == {"2026-Q3": 20e12, "2026-Q2": 17e12}, inc["revenue"]
    assert inc["net_profit"]["2026-Q3"] == 3e12 and inc["net_profit_total"]["2026-Q3"] == 3.4e12, inc
    assert inc["pbt"]["2026-Q2"] == 3.3e12
    assert r["pe"] == {"2026-Q3": 18.5} and r["beta"] == {"2026-Q3": 1.1} and r["roe"] == {"2026-Q3": 27.2}
    assert r["ebit_margin"] == {"2026-Q3": 19.0}, r
    assert fundamentals.latest_period(rec) == "2026-Q3"


if __name__ == "__main__":
    test_fetch()
    print("OK")
