from datetime import date
from pathlib import Path
from unittest.mock import patch

import pytest

import puc_tdu as m


@pytest.mark.parametrize("utility,printed,bill,precise", [
    ("AEPCC", 0.057, 60.15, 0.056898),
    ("AEPNC", 0.056, 59.00, 0.055751),
])
def test_november_rounding_preserves_precision_and_origins(utility, printed, bill, precise, capsys):
    effective = date(2026, 11, 1)
    low = m.Rate(utility, 3.24, printed, effective, bill, "PUCT", puct_published_bill=True)
    high = m.Rate(utility, 3.24, precise, effective, round(3.24 + 1000 * precise, 2), "TXU")
    # Selection and agreement must not depend on which rate arrives first.
    for first, second in ((low, high), (high, low)):
        merged, agreements = m.merge_sources([first], [second])
        assert merged == [high]
        assert agreements == [utility]
    row = dict(utility=utility, monthly="3.24", perKwh=str(precise),
               startDate="11/01/2026", endDate="02/28/2027")
    m.validate_csv_sources([low, high], [row])
    # A rounded CSV row has no published bill checksum, so it cannot be excused.
    with pytest.raises(SystemExit, match="SOURCE CONFLICT"):
        m.validate_csv_sources([high], [dict(row, perKwh=str(printed))])
    with pytest.raises(SystemExit, match="SOURCE CONFLICT"):
        m.plan_updates([dict(row, perKwh=str(printed))], [high])
    # The existing October row must remain unchanged under the merged rate.
    october_row = dict(row, startDate="10/04/2026")
    closes, adds, unchanged, ahead, extends = m.plan_updates([october_row], merged)
    assert (closes, adds, ahead, extends) == ([], [], [], [])
    assert len(unchanged) == 1
    with patch.object(m, "fetch_all", return_value=[low]), \
         patch.object(m, "fetch_txu", return_value=[high]):
        assert m.main([]) == 0
    assert f"perKwh {precise:.8f}  effective 11/01/2026  [PUCT + TXU]" in capsys.readouterr().out


def test_september_difference_uses_puct_but_csv_conflict_still_fails_closed():
    effective = date(2026, 9, 1)
    low = m.Rate("AEPCC", 3.24, 0.058, effective, 61.07, "PUCT", puct_published_bill=True)
    high = m.Rate("AEPCC", 3.24, 0.057554, effective, None, "supplier")
    assert low.derived_per_kwh == 0.057830
    assert not m._same_rate(low, high)
    merged, agreements = m.merge_sources([low], [high])
    assert merged[0].per_kwh == low.per_kwh
    assert merged[0].origin == "PUCT; TXU differs: 0.057554"
    assert agreements == []
    row = dict(utility="AEPCC", monthly="3.24", perKwh="0.057554",
               startDate="09/01/2026", endDate="02/28/2027")
    with pytest.raises(SystemExit, match="SOURCE CONFLICT"):
        m.validate_csv_sources([low], [row])


@pytest.mark.parametrize("printed,monthly,bill,precise,agrees", [
    (0.057, 3.24, 60.15, 0.056898, True),
    (0.057, 3.25, 60.16, 0.056898, False),  # Monthly charges still must match.
    (0.056, 3.24, 60.15, 0.056898, False),  # Bill alone cannot establish agreement.
    (0.057, 3.24, 60.16, 0.056898, False),  # Bill drift exceeds 2e-5.
    (0.0569, 3.24, 60.15, 0.056898, False),  # Four decimals is not low precision.
    (0.057, 3.24, None, 0.056, False),  # Two differing low-precision rates conflict.
    (0.057, 3.24, None, 0.057, True),  # Exact agreement remains sufficient.
])
def test_precision_exception_guards(printed, monthly, bill, precise, agrees):
    effective = date(2026, 11, 1)
    a = m.Rate("AEPCC", monthly, printed, effective, bill, "PUCT", puct_published_bill=True)
    b = m.Rate("AEPCC", 3.24, precise, effective, None, "CSV")
    assert m._same_rate(a, b) is agrees
    assert m._same_rate(b, a) is agrees


def test_same_date_txu_rounding_conflict():
    text = (Path(__file__).parent / "fixtures/txu_20261004_res_layout.txt").read_text()
    table = text.split("Prior TDU Delivery Charges:")[0]
    text = table.replace("5.68980¢", "5.70000¢") + table.replace("5.68980¢", "5.69900¢")
    rates = m.parse_txu_text(text, today=date(2026, 11, 1))
    assert [r.per_kwh for r in rates if r.utility == "AEPCC"] == [0.057, 0.05699]
    assert all(not r.puct_published_bill for r in rates)
    for candidates in (rates, list(reversed(rates))):
        with pytest.raises(SystemExit, match="SOURCE CONFLICT for AEPCC"):
            m.merge_sources([], candidates)


@pytest.mark.parametrize("unreachable", [False, True])
def test_main_puct_fallback_retains_precise_csv(tmp_path, capsys, unreachable):
    path = tmp_path / "rates.csv"
    contents = """utility,monthly,perKwh,startDate,endDate
ONCOR,4.06,0.068673,11/01/2026,02/28/2027
CNP,4.90,0.064130,11/01/2026,02/28/2027
AEPCC,3.24,0.056898,11/01/2026,02/28/2027
AEPNC,3.24,0.055751,11/01/2026,02/28/2027
TNMP,7.56,0.077710,11/01/2026,02/28/2027
"""
    path.write_text(contents)
    low = m.Rate("AEPCC", 3.24, 0.057, date(2026, 11, 1), 60.15,
                 "PUCT", puct_published_bill=True)
    with patch.object(m, "fetch_all", return_value=[low]), \
         patch.object(m, "fetch_txu", return_value=[], side_effect=(
             m.requests.ConnectionError("unreachable") if unreachable else None)):
        assert m.main([str(path), "--apply", "--today", "11/01/2026"]) == 0
    output = capsys.readouterr().out
    assert "AEPCC  unchanged" in output
    assert "No change. CSV is current." in output
    if unreachable:
        assert "TXU unreachable; falling back to PUCT alone" in output
    assert path.read_bytes() == contents.encode()
