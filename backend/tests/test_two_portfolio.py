"""Tests for two-portfolio factor decomposition, deal-level diff, calibrated confidence, and OpenAI LLM."""

from datetime import date
import math

from factor_lab.adapters.llm.openai_compat import OpenAICompatExplainer, _extract_json
from factor_lab.adapters.llm.template import TemplateExplainer
from factor_lab.application.evolution import EvolutionParams, evolve_deals
from factor_lab.application.explanation import ExplainService
from factor_lab.application.pipeline import RunPipeline, RunRequest
from factor_lab.application.ports import DealValues, PortfolioValuation
from factor_lab.application.two_portfolio import TWO_PORTFOLIO_FACTORS, TWO_PORTFOLIO_SPLIT_FACTORS
from factor_lab.domain.curves import BASE, Curve, CurvePoint, ScenarioCurves

TENORS = [0.25, 0.5, 1, 2, 3, 5, 7, 10, 15, 20]
SHOCKS = {
    "PARALLEL_UP": 0.04,
    "PARALLEL_DOWN": -0.04,
    "SHORT_UP": 0.03,
    "SHORT_DOWN": -0.03,
    "STEEPENER": 0.01,
    "FLATTENER": -0.01,
}


class MemorySource:
    def __init__(self, rows, desc="memory"):
        self._rows = rows
        self._desc = desc

    def batches(self, size):
        for i in range(0, len(self._rows), size):
            yield self._rows[i : i + size]

    def summary(self):
        dates = sorted({r["report_dttm"][:10] for r in self._rows})
        return {"count": len(self._rows), "report_dates": dates}

    def describe(self):
        return self._desc


def _make_portfolio(n: int = 40, report_date: str = "2022-08-31"):
    rows = []
    for i in range(1, n + 1):
        # Include 2 deals that naturally mature within 3 months (between 2022-08-31 and 2022-11-30).
        mat = "2022-10-15" if i <= 2 else f"{2023 + (i % 10)}-09-15"
        rows.append({
            "deal_id": str(i),
            "report_dttm": report_date,
            "deal_report_dttm": report_date,
            "currency_id": "RUB",
            "deal_dttm": "2021-01-15",
            "maturity_dttm": mat,
            "start_principal_amt": f"{100_000 * (i % 12 + 1):.2f}",
            "current_principal_amt": f"{80_000 * (i % 12 + 1):.2f}",
            "interest_rate": f"{0.06 + 0.015 * (i % 6):.4f}",
            "discriminator": ["ANN", "RGM", "SIMPLE"][i % 3],
            "rate_type_cd": "FIXED",
            "regular_payment_rule_period_cd": "1M",
            "product": ["mortgage", "consumer_loans", "loans_corporate"][i % 3],
        })
    return rows


class Curves:
    def _curve(self, d: str, shift: float = 0.0) -> Curve:
        month = (date.fromisoformat(d) - date(2022, 8, 31)).days / 30.0
        return Curve(d, tuple(CurvePoint(t, 0.08 + 0.004 * month + 0.003 * math.log1p(t) + shift) for t in TENORS))

    def snapshot(self, on_or_before):
        return self.shock(self._curve(on_or_before))

    def shock(self, base):
        return ScenarioCurves(
            base,
            {
                k: Curve(
                    base.trade_date,
                    tuple(
                        CurvePoint(p.tenor_years, p.rate + (v if k != "STEEPENER" else v * p.tenor_years / 10))
                        for p in base.points
                    ),
                )
                for k, v in SHOCKS.items()
            },
        )

    def health(self):
        return True


class AccurateMockSession:
    """Mock calculator session that respects each deal's own report_dttm, principal, and interest_rate."""

    def __init__(self):
        self.deals = {}
        self.closed = False

    def upload(self, deals, currency):
        ok = [d for d in deals if d.get("currency_id") == currency]
        self.deals.update({d["deal_id"]: d for d in ok})
        return {"accepted": len(ok), "skipped": len(deals) - len(ok), "rejected_total": 0, "rejected": [], "total": len(self.deals)}

    def seal(self, dates):
        return {"deals": len(self.deals), "valid": len(self.deals), "failed_total": 0, "failures": []}

    def value(self, as_of, sets, sample_ids=None, only_ids=None, keep=None):
        t = date.fromisoformat(as_of)
        totals = {name: {s: 0.0 for s in curves} for name, curves in sets}
        deals_out = {}
        valued = matured = 0
        for k, d in self.deals.items():
            if only_ids is not None and k not in only_ids:
                continue
            mat = date.fromisoformat(d["maturity_dttm"][:10])
            if mat <= t:
                matured += 1
                continue
            rd = date.fromisoformat(d["report_dttm"][:10])
            p0 = float(d["current_principal_amt"])
            # If valued at deal's own report_date, use exact current_principal_amt.
            if t <= rd:
                p = p0
            else:
                p = p0 * (mat - t).days / max((mat - rd).days, 1)
            T = (mat - t).days / 365.0
            coupon = float(d["interest_rate"])
            per_set = [
                {s: p * (1.0 + coupon * T) * (1.0 + c.rate_at(T)) ** (-T) for s, c in curves.items()}
                for _, curves in sets
            ]
            for (name, _), npv in zip(sets, per_set):
                for s, v in npv.items():
                    totals[name][s] += v
            valued += 1
            if only_ids is not None or sample_ids is None or k in sample_ids:
                deals_out[k] = DealValues(p, per_set)
        return PortfolioValuation(as_of, valued, matured, 0, {}, totals, deals_out)

    def movers(self, from_key, to_key, n):
        return []

    def close(self):
        self.closed = True


class MockCalc:
    def open_portfolio(self, prepayment=None):
        return AccurateMockSession()

    def health(self):
        return True


class Repo:
    def __init__(self):
        self.runs = {}

    def create(self, request):
        self.runs["r"] = {"status": "running"}
        return "r"

    def progress(self, run_id, stage, progress):
        self.runs.setdefault(run_id, {})["stage"] = stage

    def complete(self, run_id, result):
        self.runs[run_id] = {"status": "done", "result": result}

    def fail(self, run_id, error):
        self.runs[run_id] = {"status": "failed", "error": error}

    def save_explanation(self, run_id, record):
        return record


def test_two_portfolio_auto_evolution_exact_shapley_and_ebm():
    repo = Repo()
    t = TemplateExplainer()
    p1 = _make_portfolio(n=40)
    pipe = RunPipeline(MemorySource(p1, "P1"), Curves(), MockCalc(), repo, ExplainService(t, t, repo), panel_sample=40)

    req = RunRequest(
        evolve_months=3,
        evolution_params={
            "close_share": 0.05,
            "new_share": 0.05,
            "prepay_share": 0.25,
            "rate_change_share": 0.20,
            "maturity_change_share": 0.15,
            "seed": 9,
        },
        explain=True,
    )
    pipe.run("r", req)
    run = repo.runs["r"]
    assert run["status"] == "done", run.get("error")
    res = run["result"]

    assert res["mode"] == "two_portfolio"
    assert [f["id"] for f in res["decomposition"]["factors"]] == TWO_PORTFOLIO_FACTORS
    assert len(TWO_PORTFOLIO_FACTORS) == 8

    # Exact Shapley efficiency (zero residual) for both EC and NPV.
    for metric in ("ec", "npv_base"):
        m = res["decomposition"]["metrics"][metric]
        assert abs(m["residual"]) < 1e-5 * max(1.0, abs(m["change"]))
        contrib_map = {c["factor"]: c["shapley"] for c in m["contributions"]}
        # All 8 factors must have non-zero contributions in this evolved run.
        for factor_id in TWO_PORTFOLIO_FACTORS:
            assert abs(contrib_map[factor_id]) > 0.0, f"expected non-zero {factor_id} for {metric}"

    # Deal-level diff covers matured, new, closed, prepaid, rate-changed, and maturity-changed deals.
    diff = res["deal_diff"]
    assert diff["summary"]["matured"] == 2
    assert diff["summary"]["new"] == 2
    assert diff["summary"]["closed"] == 2
    assert diff["summary"]["prepaid"] > 0
    assert diff["summary"]["rate_changed"] > 0
    assert diff["summary"]["maturity_changed"] > 0
    assert len(diff["deals"]) == diff["deals_total"]

    # Top deal Shapley sums to deal change.
    top = res["decomposition"]["deals"][0]
    assert "diff" in top and "status" in top
    assert abs(sum(top["contributions"].values()) - top["change"]) < 1e-5 * max(1.0, abs(top["change"]))

    # EBM works cleanly on 2 periods (no longer blocked as insufficient!).
    fm = res["factor_model"]
    assert fm["model_type"] == "ebm"
    assert fm["reliability"]["verdict"] != "insufficient"
    assert fm["models"]["ebm_r2"] > 0.8

    # Reliability separates decomposition vs factor model and provides continuous score.
    rel = res["reliability"]
    assert rel["components"]["decomposition"]["confidence"] == "high"
    assert rel["components"]["decomposition"]["max_residual_share"] < 1e-5
    assert 0.0 <= rel["score"] <= 1.0

    # Template explanation + fact-check passes cleanly.
    assert res["explanation"]["verification"]["status"] == "ok"


def test_two_portfolio_explicit_datasets_and_split_curve():
    repo = Repo()
    t = TemplateExplainer()
    p1 = _make_portfolio(n=30)
    p2, _ = evolve_deals(p1, EvolutionParams(months=6, close_share=0.05, new_share=0.05, prepay_share=0.2, rate_change_share=0.1, seed=3))
    pipe = RunPipeline(MemorySource(p1, "P1"), Curves(), MockCalc(), repo, ExplainService(t, t, repo), panel_sample=30)

    pipe.run("r", RunRequest(dataset_after="p2_id", split_curve=True, explain=False), MemorySource(p1, "P1"), MemorySource(p2, "P2"))
    res = repo.runs["r"]["result"]
    assert [f["id"] for f in res["decomposition"]["factors"]] == TWO_PORTFOLIO_SPLIT_FACTORS
    for metric in ("ec", "npv_base"):
        m = res["decomposition"]["metrics"][metric]
        assert abs(m["residual"]) < 1e-5 * max(1.0, abs(m["change"]))


def test_reliability_does_not_penalize_market_sign_flips_and_flags_bad_model():
    dec = {
        "metrics": {
            "ec": {"change": 100.0, "residual": 0.0, "linear_baseline": {"unexplained_share": 0.05}},
            "npv_base": {"change": 500.0, "residual": 0.0, "linear_baseline": {"unexplained_share": 0.02}},
        }
    }
    good_model = {"reliability": {"verdict": "reliable", "score": 0.92, "reasons": []}}
    # Market flipped signs between months (+50 then -40) — should STILL be high confidence!
    volatile_steps = [
        {"from": "2022-08-31", "to": "2022-09-30", "ec": {"market_curve": 50.0, "change": 50.0, "residual": 0.0}},
        {"from": "2022-09-30", "to": "2022-10-31", "ec": {"market_curve": -40.0, "change": -40.0, "residual": 0.0}},
    ]
    rel, lims = RunPipeline._reliability(dec, good_model, volatile_steps, n_periods=3, loaded=100, valued=100)
    assert rel["confidence"] == "high"
    assert rel["components"]["decomposition"]["confidence"] == "high"
    assert any("not attribution error" in x for x in lims)

    # Unreliable EBM (e.g. R² < 0.5) must downgrade overall confidence to low (not falsely medium).
    bad_model = {"reliability": {"verdict": "unreliable", "score": 0.15, "reasons": ["low out-of-fold EBM R²: 0.10 < 0.5"]}}
    rel_bad, _ = RunPipeline._reliability(dec, bad_model, volatile_steps, n_periods=3, loaded=100, valued=100)
    assert rel_bad["confidence"] == "low"
    assert rel_bad["components"]["factor_model"]["confidence"] == "low"
    assert rel_bad["components"]["decomposition"]["confidence"] == "high"

    # Insufficient data must also downgrade overall confidence to low.
    insuff_model = {"reliability": {"verdict": "insufficient", "score": 0.0, "reasons": ["too few deals"]}}
    rel_insuff, _ = RunPipeline._reliability(dec, insuff_model, volatile_steps, n_periods=2, loaded=5, valued=5)
    assert rel_insuff["confidence"] == "low"


def test_openai_compat_json_extraction_strips_think_and_fences():
    raw = """<think>Analyzing facts F1 and F2...</think>
```json
{
  "headline": "EC changed by {{F3}}",
  "blocks": [
    {"type": "metrics", "text": null, "fact_ids": ["F1", "F2", "F3"], "chart": null, "metric": null, "tone": null},
    {"type": "text", "text": "Main driver was prepayment.", "fact_ids": null, "chart": null, "metric": null, "tone": null}
  ],
  "follow_ups": ["Show prepaid deals"],
  "confidence": "high"
}
```"""
    parsed = _extract_json(raw)
    assert parsed["headline"] == "EC changed by {{F3}}"
    assert len(parsed["blocks"]) == 2
    assert parsed["confidence"] == "high"

    exp = OpenAICompatExplainer("https://api.deepseek.com/v1", "", "deepseek-chat")
    assert not exp.available()
    exp_ok = OpenAICompatExplainer("https://api.deepseek.com/v1", "sk-test", "deepseek-chat")
    assert exp_ok.available()
