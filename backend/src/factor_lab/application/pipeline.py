"""Run orchestration: deals → curves → calculator → decomposition → factor model → explanation."""

from __future__ import annotations

import logging
import random
import traceback
from calendar import monthrange
from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from ..domain.curves import BASE
from ..domain.metrics import Valuation
from ..domain.portfolio import DealRecord, expected_principal_at
from .analytics.factor_model import PanelSpec, analyze_panel
from .analytics.panel import FIELD_LABELS, TARGETS, build_panel
from .decomposition import Decomposer, PeriodState
from .evolution import EvolutionParams, evolve_deals
from .explanation import ExplainService
from .ports import Calculator, CurveService, DealSource, PortfolioSession, RunRepository
from .two_portfolio import decompose_two_portfolios

log = logging.getLogger(__name__)

UPLOAD_BATCH = 25_000  # deals per JSON request to the calculator (~15 MB)
UPLOAD_PARALLEL = 4  # upload requests in flight at once
MAX_EXCLUDED = 200  # excluded deals listed in the result; the rest are only counted


def _n(value: int) -> str:
    """Thousands separated by spaces: 2 474 921."""
    return f"{value:,}".replace(",", " ")


@dataclass
class Upload:
    rows: int = 0
    matched: int = 0
    accepted: int = 0
    rejected_total: int = 0
    rejected: list[dict[str, str]] = field(default_factory=list)
    report_dates: set[str] = field(default_factory=set)
    sample_seen: list[DealRecord] = field(default_factory=list)
    sample: dict[str, DealRecord] = field(default_factory=dict)


@dataclass
class RunRequest:
    start: str | None = None
    end: str | None = None
    frequency: str = "month"  # month | quarter
    dates: list[str] = field(default_factory=list)
    target: str = "dnpv_worst_per_rub"
    explain: bool = True
    currency: str = "RUB"
    # generated portfolio to run on (None: the configured deal source)
    dataset: str | None = None
    # optional second portfolio state P2 for two-portfolio factor analysis
    dataset_after: str | None = None
    # alternatively, evolve P1 forward by N months automatically for two-portfolio analysis
    evolve_months: int | None = None
    evolution_params: dict[str, Any] = field(default_factory=dict)
    # when False (default for two-portfolio runs), curve shift is a single factor instead of 3 buckets
    split_curve: bool = False
    # behavioural prepayment in the calculator; rates override the standard CPR per model code
    prepayment: bool = True
    prepayment_rates: dict[str, float] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return self.__dict__.copy()


def month_ends(start: str, end: str, step: int) -> list[str]:
    s, e = date.fromisoformat(start), date.fromisoformat(end)
    if e < s:
        raise ValueError("end is before start")
    out = [s.isoformat()]
    y, m = s.year, s.month
    while True:
        m += step
        y, m = y + (m - 1) // 12, (m - 1) % 12 + 1
        d = date(y, m, monthrange(y, m)[1])
        if d > e:
            break
        out.append(d.isoformat())
    if out[-1] != e.isoformat() and e > s:
        out.append(e.isoformat())
    return out


class RunPipeline:
    def __init__(self, deals: DealSource, curves: CurveService, calculator: Calculator,
                 repository: RunRepository, explainer: ExplainService, workers: int = 2,
                 panel_sample: int = 5000):
        self.deals = deals
        self.curves = curves
        self.calculator = calculator
        self.repo = repository
        self.explainer = explainer
        self.workers = workers
        self.panel_sample = panel_sample

    def periods(self, req: RunRequest, report_date: str) -> list[str]:
        if req.dates:
            dates = sorted(set(req.dates))
        else:
            start = req.start or report_date
            end = req.end or f"{int(start[:4]) + 1}{start[4:]}".replace("-02-29", "-02-28")
            dates = month_ends(start, end, 3 if req.frequency == "quarter" else 1)
        if len(dates) < 2:
            raise ValueError("at least two report dates are required")
        if len(dates) > 40:
            raise ValueError("at most 40 report dates per run")
        if dates[0] < report_date:
            raise ValueError(f"dates must not be earlier than the deals report date {report_date}")
        return dates

    def run(
        self,
        run_id: str,
        req: RunRequest,
        source: DealSource | None = None,
        source_after: DealSource | None = None,
    ) -> None:
        try:
            result = self._run(run_id, req, source or self.deals, source_after)
            self.repo.complete(run_id, result)
        except Exception as exc:  # the run record must always end in a terminal state
            log.error("run_failed id=%s: %s\n%s", run_id, exc, traceback.format_exc())
            self.repo.fail(run_id, str(exc))

    def _run(
        self,
        run_id: str,
        req: RunRequest,
        source: DealSource,
        source_after: DealSource | None = None,
    ) -> dict[str, Any]:
        step = lambda stage, p: self.repo.progress(run_id, stage, p)  # noqa: E731
        if source_after is not None or req.evolve_months is not None:
            return self._run_two_portfolios(run_id, req, step, source, source_after)
        prepayment = {"enabled": req.prepayment, "rates": dict(req.prepayment_rates)}
        session = self.calculator.open_portfolio(prepayment)
        try:
            return self._run_in(session, run_id, req, step, source)
        finally:
            session.close()

    @staticmethod
    def _load_currency_deals(source: DealSource, currency: str) -> tuple[list[DealRecord], str]:
        deals: list[DealRecord] = []
        report_dates: set[str] = set()
        for batch in source.batches(UPLOAD_BATCH):
            for d in batch:
                if d.get("currency_id", "").upper() != currency:
                    continue
                deals.append(d)
                rd = (d.get("report_dttm") or "")[:10]
                if rd:
                    report_dates.add(rd)
        if not deals:
            raise ValueError(f"no {currency} deals in the source")
        if len(report_dates) != 1:
            raise ValueError("source deals must share one report date")
        return deals, next(iter(report_dates))

    def _run_two_portfolios(
        self,
        run_id: str,
        req: RunRequest,
        step,
        source_before: DealSource,
        source_after: DealSource | None,
    ) -> dict[str, Any]:
        step("Loading base portfolio (P1)", 0.05)
        deals_before, date_before = self._load_currency_deals(source_before, req.currency)
        evolution_summary: dict[str, Any] | None = None

        if source_after is not None:
            step("Loading comparison portfolio (P2)", 0.12)
            deals_after, date_after = self._load_currency_deals(source_after, req.currency)
            after_desc = source_after.describe()
        else:
            step(f"Generating evolved portfolio (+{req.evolve_months}M)", 0.12)
            evo_dict = dict(req.evolution_params or {})
            evo_dict["months"] = req.evolve_months or evo_dict.get("months", 3)
            evo_params = EvolutionParams.from_dict(evo_dict)
            deals_after, evolution_summary = evolve_deals(deals_before, evo_params)
            date_after = evolution_summary["report_date_to"]
            after_desc = f"evolved(+{evo_params.months}M)"

        if date_after <= date_before:
            raise ValueError(f"second portfolio date {date_after} must be after first portfolio date {date_before}")

        step("Fetching market curves", 0.18)
        curves_before = self.curves.snapshot(date_before)
        curves_after = self.curves.snapshot(date_after)

        # Pick a deterministic sample of deal_ids for the EBM factor model.
        rng = random.Random(17)
        all_ids = sorted({d["deal_id"] for d in deals_before} | {d["deal_id"] for d in deals_after})
        sample_ids = all_ids if len(all_ids) <= self.panel_sample else rng.sample(all_ids, self.panel_sample)
        sample_set = set(sample_ids)

        prepayment = {"enabled": req.prepayment, "rates": dict(req.prepayment_rates)}
        tp = decompose_two_portfolios(
            deals_before=deals_before,
            deals_after=deals_after,
            date_before=date_before,
            date_after=date_after,
            curves_before=curves_before,
            curves_after=curves_after,
            calculator=self.calculator,
            curve_service=self.curves,
            currency=req.currency,
            prepayment_cfg=prepayment,
            split_curve=req.split_curve,
            sample_ids=sample_ids,
            progress=step,
        )

        val_b, val_a = tp["valuation_before"], tp["valuation_after"]
        periods = [
            {
                "date": date_before,
                "curve_date": curves_before.base.trade_date,
                "deals": tp["valued_before"],
                "npv_base": val_b.npv_base,
                "ec": val_b.ec,
                "worst_scenario": val_b.worst_scenario,
                "npv": val_b.npv,
                "dnpv": val_b.dnpv(),
                "curve": [{"tenor_years": p.tenor_years, "rate": p.rate} for p in curves_before.base.points],
                "curve_features": curves_before.base.features(),
            },
            {
                "date": date_after,
                "curve_date": curves_after.base.trade_date,
                "deals": tp["valued_after"],
                "npv_base": val_a.npv_base,
                "ec": val_a.ec,
                "worst_scenario": val_a.worst_scenario,
                "npv": val_a.npv,
                "dnpv": val_a.dnpv(),
                "curve": [{"tenor_years": p.tenor_years, "rate": p.rate} for p in curves_after.base.points],
                "curve_features": curves_after.base.features(),
            },
        ]

        decomposition = tp["decomposition"]
        steps = [
            {
                "from": date_before,
                "to": date_after,
                **{
                    m: {c["factor"]: c["shapley"] for c in decomposition["metrics"][m]["contributions"]}
                    | {
                        "change": decomposition["metrics"][m]["change"],
                        "residual": decomposition["metrics"][m]["residual"],
                    }
                    for m in ("ec", "npv_base")
                },
            }
        ]

        step(f"EBM factor model on {_n(len(sample_ids))} deals", 0.82)
        by1 = {d["deal_id"]: d for d in deals_before}
        by2 = {d["deal_id"]: d for d in deals_after}
        panel_deals_1: list[DealRecord] = []
        for d in deals_before:
            if d["deal_id"] not in sample_set:
                continue
            row = dict(d)
            row["prepayment_ratio"] = "0.0"
            row["rate_change_bp"] = "0.0"
            row["maturity_shift_months"] = "0.0"
            row["deal_status"] = "continuing" if d["deal_id"] in by2 else "closing"
            panel_deals_1.append(row)

        panel_deals_2: list[DealRecord] = []
        for d in deals_after:
            if d["deal_id"] not in sample_set:
                continue
            row = dict(d)
            prev = by1.get(d["deal_id"])
            if prev is None:
                row["prepayment_ratio"] = "0.0"
                row["rate_change_bp"] = "0.0"
                row["maturity_shift_months"] = "0.0"
                row["deal_status"] = "new"
            else:
                p_exp = expected_principal_at(prev, date_after)
                p2 = float(d.get("current_principal_amt") or 0.0)
                prepay_r = ((p_exp - p2) / p_exp) if p_exp and p_exp > 0 else 0.0
                r1 = float(prev.get("interest_rate") or 0.0)
                r2 = float(d.get("interest_rate") or 0.0)
                m1 = date.fromisoformat(prev["maturity_dttm"][:10])
                m2 = date.fromisoformat(d["maturity_dttm"][:10])
                row["prepayment_ratio"] = f"{prepay_r:.6f}"
                row["rate_change_bp"] = f"{(r2 - r1) * 10000.0:.2f}"
                row["maturity_shift_months"] = f"{(m2 - m1).days / 30.4375:.2f}"
                row["deal_status"] = "continuing"
            panel_deals_2.append(row)

        panel = build_panel([
            (date_before, panel_deals_1, val_b, curves_before.base.features()),
            (date_after, panel_deals_2, val_a, curves_after.base.features()),
        ])
        target = req.target if req.target in TARGETS or req.target.startswith("dnpv_") else "dnpv_worst_per_rub"
        factor_model = analyze_panel(panel, PanelSpec(target=target), FIELD_LABELS)
        factor_model["sample"] = {"deals": len(sample_ids), "of": len(all_ids)}

        reliability, limitations = self._reliability(
            decomposition,
            factor_model,
            steps,
            n_periods=2,
            behaviour=None,
            loaded=len(deals_before) + len(deals_after),
            valued=tp["valued_before"] + tp["valued_after"],
            two_portfolio=True,
        )
        if len(sample_ids) < len(all_ids):
            limitations.append(
                f"The EBM factor model is trained on a random sample of {_n(len(sample_ids))} of {_n(len(all_ids))} "
                "deals; totals, Shapley attribution and deal diff cover the full portfolios."
            )

        result: dict[str, Any] = {
            "mode": "two_portfolio",
            "request": req.to_dict(),
            "source": {
                "deals": source_before.describe(),
                "deals_after": after_desc,
                "dataset": req.dataset,
                "dataset_after": req.dataset_after,
                "report_date": date_before,
                "report_date_after": date_after,
                "loaded": len(deals_before),
                "loaded_after": len(deals_after),
                "valued": tp["valued_before"],
                "valued_after": tp["valued_after"],
                "excluded": [],
                "excluded_total": tp["failed_total"],
            },
            "behaviour": {},
            "evolution": evolution_summary,
            "periods": periods,
            "decomposition": decomposition,
            "deal_diff": tp["deal_diff"],
            "steps": steps,
            "factor_model": factor_model,
            "target": {"id": target, "label": TARGETS.get(target, target)},
            "reliability": reliability,
            "limitations": limitations,
            "scenarios": [s for s in periods[0]["npv"] if s != BASE],
        }
        if req.explain:
            step("LLM summary", 0.92)
            try:
                result["explanation"] = self.explainer.explain(run_id, result, None, persist=False)
            except Exception as exc:
                result["explanation"] = {"error": str(exc)}
        step("Done", 1.0)
        return result

    def _upload(self, session: PortfolioSession, currency: str, step, source: DealSource) -> Upload:
        """Streams the source into the calculator in JSON batches, several in flight at once.

        On the way it collects the report dates and a reservoir sample of deals for the
        factor model, so the whole portfolio is never held here.
        """
        up = Upload()
        rng = random.Random(17)
        in_flight: deque[Future] = deque()

        def settle(f: Future) -> None:
            r = f.result()
            up.accepted += r["accepted"]
            up.rejected_total += r["rejected_total"]
            for x in r["rejected"]:
                if len(up.rejected) < MAX_EXCLUDED:
                    up.rejected.append({"deal_id": str(x.get("deal_id", "")), "reason": x["error"]})

        with ThreadPoolExecutor(UPLOAD_PARALLEL) as pool:
            for batch in source.batches(UPLOAD_BATCH):
                mine = []
                for d in batch:
                    up.rows += 1
                    if d.get("currency_id", "").upper() != currency:
                        continue
                    mine.append(d)
                    up.report_dates.add(d.get("report_dttm", "")[:10])
                    seen = len(up.sample_seen)
                    if seen < self.panel_sample:
                        up.sample_seen.append(d)
                    else:
                        j = rng.randrange(up.matched + 1)
                        if j < self.panel_sample:
                            up.sample_seen[j] = d
                    up.matched += 1
                if not mine:
                    continue
                in_flight.append(pool.submit(session.upload, mine, currency))
                while len(in_flight) >= UPLOAD_PARALLEL * 2:
                    settle(in_flight.popleft())
                step(f"Loading deals: {_n(up.matched)} of {_n(up.rows)}",
                     0.02 + min(0.08, 0.08 * up.rows / max(up.rows + 1, 2_500_000)))
            while in_flight:
                settle(in_flight.popleft())
        up.sample = {d["deal_id"]: d for d in up.sample_seen}
        return up

    def _run_in(self, session: PortfolioSession, run_id: str, req: RunRequest, step,
                source: DealSource) -> dict[str, Any]:
        step("Loading deals", 0.02)
        up = self._upload(session, req.currency, step, source)
        if up.matched == 0:
            raise ValueError(f"no {req.currency} deals in the source")
        if len(up.report_dates) != 1:
            raise ValueError("source deals must share one report date")
        report_date = next(iter(up.report_dates))
        dates = self.periods(req, report_date)

        step("Fetching curves", 0.1)
        snapshots = {}
        for i, d in enumerate(dates):
            snapshots[d] = self.curves.snapshot(d)
            step(f"Curve {d}: trade date {snapshots[d].base.trade_date}", 0.1 + 0.15 * (i + 1) / len(dates))

        step(f"Cash flows: {_n(up.accepted)} deals × {len(dates)} dates", 0.26)
        sealed = session.seal(dates)
        excluded = list(up.rejected)
        excluded_total = up.rejected_total + sealed["failed_total"]
        for f in sealed["failures"]:
            if len(excluded) < MAX_EXCLUDED:
                excluded.append({"deal_id": str(f["deal_id"]), "reason": f["error"]})

        sample_ids = list(up.sample)
        states: list[PeriodState] = []
        for i, d in enumerate(dates):
            v = session.value(d, [("own", snapshots[d].all())], sample_ids=sample_ids, keep=d)
            valuation = Valuation(report_date=d, curve_date=d, npv=v.totals["own"],
                                  deal_npv={k: x.npv[0] for k, x in v.deals.items()}, failed=v.failures)
            states.append(PeriodState(d, snapshots[d], valuation, count=v.valued, sample=v.deals))
            excluded_total += v.failed_total
            for k, msg in v.failures.items():
                if len(excluded) < MAX_EXCLUDED:
                    excluded.append({"deal_id": k, "reason": f"{d}: {msg}"})
            step(f"NPV {d}: {_n(v.valued)} deals × 7 scenarios", 0.3 + 0.18 * (i + 1) / len(dates))

        periods = []
        for s in states:
            v = s.valuation
            periods.append({
                "date": s.report_date,
                "curve_date": s.curves.base.trade_date,
                "deals": s.count,
                "npv_base": v.npv_base,
                "ec": v.ec,
                "worst_scenario": v.worst_scenario,
                "npv": v.npv,
                "dnpv": v.dnpv(),
                "curve": [{"tenor_years": p.tenor_years, "rate": p.rate} for p in s.curves.base.points],
                "curve_features": s.curves.base.features(),
            })

        step("Shapley attribution", 0.5)
        last = len(states) - 1
        pairs = [(0, last)] + [(i - 1, i) for i in range(1, len(states)) if (i - 1, i) != (0, last)]
        decomposer = Decomposer(session, self.curves, self.workers)
        results = decomposer.decompose_pairs(
            states, pairs, ["ec", "npv_base"],
            progress=lambda k, n: step(f"Attribution: {k} of {n} dates", 0.5 + 0.2 * k / n),
        )
        by_pair = dict(zip(pairs, results))
        decomposition = by_pair[(0, last)]
        steps = []
        for i in range(1, len(states)):
            d = by_pair[(i - 1, i)]
            steps.append({
                "from": d["from"], "to": d["to"],
                **{m: {c["factor"]: c["shapley"] for c in d["metrics"][m]["contributions"]}
                   | {"change": d["metrics"][m]["change"], "residual": d["metrics"][m]["residual"]}
                   for m in ("ec", "npv_base")},
            })

        step(f"Factor model on {_n(len(up.sample))} deals", 0.72)
        panel = build_panel([(s.report_date, self._sample_deals(up.sample, s), s.valuation, s.curves.base.features())
                             for s in states])
        target = req.target if req.target in TARGETS or req.target.startswith("dnpv_") else "dnpv_worst_per_rub"
        factor_model = analyze_panel(panel, PanelSpec(target=target), FIELD_LABELS)
        factor_model["sample"] = {"deals": len(up.sample), "of": up.accepted}

        behaviour = sealed.get("behaviour") or {}
        reliability, limitations = self._reliability(
            decomposition,
            factor_model,
            steps,
            len(states),
            behaviour,
            loaded=up.accepted,
            valued=sealed["valid"],
            two_portfolio=False,
        )
        if len(up.sample) < up.accepted:
            limitations.append(
                f"The factor model is trained on a random sample of {_n(len(up.sample))} of {_n(up.accepted)} deals; "
                "totals, attribution and top deals use the full book.")
        result: dict[str, Any] = {
            "request": req.to_dict(),
            "source": {"deals": source.describe(), "dataset": req.dataset, "report_date": report_date,
                       "loaded": up.accepted, "valued": sealed["valid"], "excluded": excluded,
                       "excluded_total": excluded_total},
            "behaviour": behaviour,
            "periods": periods,
            "decomposition": decomposition,
            "steps": steps,
            "factor_model": factor_model,
            "target": {"id": target, "label": TARGETS.get(target, target)},
            "reliability": reliability,
            "limitations": limitations,
            "scenarios": [s for s in periods[0]["npv"] if s != BASE],
        }
        if req.explain:
            step("LLM summary", 0.9)
            try:
                result["explanation"] = self.explainer.explain(run_id, result, None, persist=False)
            except Exception as exc:
                result["explanation"] = {"error": str(exc)}
        step("Done", 1.0)
        return result

    @staticmethod
    def _sample_deals(sample: dict[str, DealRecord], state: PeriodState) -> list[DealRecord]:
        """Sampled deals as they stand on the period date (balance from the calculator's roll)."""
        out = []
        for deal_id, v in state.sample.items():
            base = sample.get(deal_id)
            if base is None:
                continue
            row = dict(base)
            row["report_dttm"] = state.report_date
            if row.get("deal_report_dttm"):
                row["deal_report_dttm"] = state.report_date
            row["current_principal_amt"] = f"{v.outstanding:.2f}"
            row.pop("accrued_interest", None)
            out.append(row)
        return out

    @staticmethod
    def _reliability(
        dec: dict,
        model: dict,
        steps: list,
        n_periods: int,
        behaviour: dict | None = None,
        loaded: int | None = None,
        valued: int | None = None,
        two_portfolio: bool = False,
    ) -> tuple[dict, list[str]]:
        """Calibrated reliability separating exact Shapley attribution from the EBM surrogate model.

        Market direction flips across months are reported as analytical context, NOT treated as
        methodological unreliability.
        """
        reasons: list[str] = []
        limitations: list[str] = []

        # 1. Exact Shapley decomposition reliability: residual accuracy + portfolio coverage.
        res_ratios = []
        for m_name in ("ec", "npv_base"):
            m = dec.get("metrics", {}).get(m_name)
            if not m:
                continue
            chg = abs(m.get("change", 0.0))
            res = abs(m.get("residual", 0.0))
            res_ratios.append(res / chg if chg > 1e-6 else (0.0 if res <= 1e-6 else 1.0))
        max_res_ratio = max(res_ratios) if res_ratios else 0.0
        coverage = (valued / loaded) if (loaded and valued is not None and loaded > 0) else 1.0

        if max_res_ratio > 0.05:
            decomp_level, decomp_score = "low", max(0.0, 1.0 - max_res_ratio)
            reasons.append(f"Shapley attribution residual is large ({max_res_ratio * 100:.1f}%)")
        elif max_res_ratio > 0.01:
            decomp_level, decomp_score = "medium", 0.8
            reasons.append(f"Shapley attribution has minor residual ({max_res_ratio * 100:.1f}%)")
        else:
            decomp_level, decomp_score = "high", 1.0

        if coverage < 0.80:
            decomp_level = "low"
            decomp_score = min(decomp_score, coverage)
            reasons.append(f"Only {coverage * 100:.1f}% of deals were valued successfully")
        elif coverage < 0.95:
            if decomp_level == "high":
                decomp_level = "medium"
            decomp_score = min(decomp_score, coverage)
            reasons.append(f"Valuation coverage is {coverage * 100:.1f}% (< 95%)")

        # 2. EBM surrogate factor model reliability (OOF R² + active-feature rank stability).
        model_rel = model.get("reliability") or {}
        verdict = model_rel.get("verdict", "insufficient")
        model_score = float(model_rel.get("score", 0.0))
        if verdict == "reliable":
            model_level = "high"
        elif verdict in ("weak", "unstable"):
            model_level = "medium"
            reasons.extend(model_rel.get("reasons", []))
        else:
            model_level = "low"
            reasons.extend(model_rel.get("reasons", []))

        # Combine into an overall calibrated confidence level and continuous [0, 1] score.
        if decomp_level == "low":
            level = "low"
        elif verdict in ("unreliable", "insufficient"):
            level = "low"
        elif decomp_level == "high" and model_level == "high":
            level = "high"
        else:
            level = "medium"
        overall_score = round(0.6 * decomp_score + 0.4 * model_score, 3)

        # Analytical context & limitations (informational, do not falsely penalise market volatility).
        signs: dict[str, set[bool]] = {}
        for s in steps:
            for f, v in s["ec"].items():
                if f not in ("change", "residual") and abs(v) > 0:
                    signs.setdefault(f, set()).add(v > 0)
        flip = [f for f, s_set in signs.items() if len(s_set) > 1]
        if flip:
            limitations.append(
                "Market/factor direction varied between adjacent dates for: " + ", ".join(flip)
                + " (reflects period volatility, not attribution error)."
            )
        limitations.append(
            "Shapley factor contributions are exact from calculator repricing; "
            "feature importance, nonlinear shapes and pairwise interactions come from the EBM (GA²M) model."
        )
        if two_portfolio:
            limitations.append(
                "Two-portfolio mode compares actual P1 and P2 states (new/closed deals, scheduled roll-down, "
                "unscheduled prepayment, deal rate changes, and market curve shift)."
            )
        else:
            prepay = (behaviour or {}).get("prepayment") or {}
            if prepay.get("enabled") and prepay.get("deals"):
                deals = _n(prepay["deals"])
                limitations.append(
                    f"Prepayment applied to {deals} deals with a behaviour model: a constant annual CPR per model code, "
                    "the same in every scenario; new business is not modelled."
                )
                if prepay.get("unknown_models"):
                    limitations.append(
                        "Model codes without a CPR (deals follow the contract schedule): "
                        + ", ".join(sorted(prepay["unknown_models"]))
                    )
            else:
                limitations.append("Deals follow the contract schedule: no new business, no prepayment.")
        if n_periods < 3 and not two_portfolio:
            limitations.append("Fewer than three dates: time-series stability is preliminary.")
        ec = dec["metrics"]["ec"]
        if ec["linear_baseline"]["unexplained_share"] and abs(ec["linear_baseline"]["unexplained_share"]) > 0.1:
            limitations.append(
                "Isolated effects do not add up to the EC change: nonlinearity "
                "(scenario minimum, convexity) or factor interactions."
            )

        reliability = {
            "confidence": level,
            "score": overall_score,
            "reasons": reasons,
            "factor_model": verdict,
            "components": {
                "decomposition": {
                    "confidence": decomp_level,
                    "score": round(decomp_score, 3),
                    "max_residual_share": round(max_res_ratio, 6),
                    "valuation_coverage": round(coverage, 4),
                },
                "factor_model": {
                    "confidence": model_level,
                    "verdict": verdict,
                    "score": round(model_score, 3),
                },
            },
        }
        return reliability, limitations
