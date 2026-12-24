"""Tests for portfolio evolution P1 -> P2 (turnover <= 1%, scheduled roll, prepayment, rate shifts)."""

from pathlib import Path
import pytest

from factor_lab.adapters.deal_source import CsvFileDealSource
from factor_lab.application.evolution import EvolutionParams, evolve_deals, evolve_to_csv
from factor_lab.application.generator import GeneratorParams, generate
from factor_lab.domain.portfolio import expected_principal_at


def _base_deals(tmp_path: Path, n: int = 200):
    p = tmp_path / "base.csv"
    generate(GeneratorParams(rows=n, report_date="2022-08-31", seed=11), p, workers=1)
    return CsvFileDealSource(str(p)).load()


def test_evolution_respects_1pct_turnover_and_applies_prepayment_and_rate_changes(tmp_path):
    base = _base_deals(tmp_path, n=200)
    params = EvolutionParams(
        months=3,
        close_share=0.005,
        new_share=0.005,
        prepay_share=0.10,
        rate_change_share=0.08,
        seed=42,
    )
    evolved, summary = evolve_deals(base, params)

    assert summary["report_date_from"] == "2022-08-31"
    assert summary["report_date_to"] == "2022-11-30"
    assert summary["turnover_share"] <= 0.01 + 1e-9
    assert summary["closed_deals"] == 1
    assert summary["new_deals"] == 1
    assert summary["prepaid_deals"] > 0
    assert summary["prepaid_principal"] > 0
    assert summary["rate_changed_deals"] > 0
    assert len({d["deal_id"] for d in evolved}) == len(evolved)
    assert all(d["report_dttm"] == "2022-11-30" for d in evolved)

    # Check that prepaid deals genuinely have actual principal < expected scheduled principal.
    by1 = {d["deal_id"]: d for d in base}
    by2 = {d["deal_id"]: d for d in evolved}
    detected_prepay = 0
    for did, d2 in by2.items():
        if did not in by1:
            continue
        exp = expected_principal_at(by1[did], "2022-11-30")
        actual = float(d2["current_principal_amt"])
        if exp is not None and actual < exp - 1.0:
            detected_prepay += 1
    assert detected_prepay == summary["prepaid_deals"]


def test_evolution_is_reproducible_and_writes_valid_csv(tmp_path):
    base = _base_deals(tmp_path, n=100)
    params = EvolutionParams(months=6, close_share=0.01, new_share=0.01, seed=7)
    out1, out2 = tmp_path / "p2_a.csv", tmp_path / "p2_b.csv"
    size1, s1 = evolve_to_csv(base, params, out1)
    size2, s2 = evolve_to_csv(base, params, out2)
    assert size1 == size2 and s1 == s2
    loaded = CsvFileDealSource(str(out1)).load()
    assert len(loaded) == s1["final_deals"]
    assert all(d["report_dttm"] == s1["report_date_to"] for d in loaded)


@pytest.mark.parametrize("bad", [
    {"months": 0},
    {"months": 61},
    {"close_share": 0.4, "new_share": 0.2},
    {"prepay_fraction": {"min": 0.5, "max": 0.2}},
])
def test_evolution_rejects_invalid_params(bad):
    with pytest.raises(ValueError):
        EvolutionParams.from_dict(bad)
