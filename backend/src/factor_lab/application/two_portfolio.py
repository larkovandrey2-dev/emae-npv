"""Two-portfolio factor decomposition (8 banking factors) and deal-level diff between t1 and t2.

Compares portfolio P1 on date t1 against portfolio P2 on date t2 (e.g. k months later)
and attributes the exact change in EC and Base NPV across 8 transparent banking factors:
  1. matured_deals   — deals naturally maturing on or before t2
  2. closed_deals    — deals present in P1 that closed early (maturity > t2, absent in P2)
  3. new_deals       — newly originated deals present only in P2
  4. scheduled_amort — passage of time & scheduled amortisation on continuing deals
  5. prepayment      — unscheduled principal reduction (P2 balance < scheduled balance)
  6. rate_change     — contractual interest rate changes on continuing deals
  7. maturity_change — maturity restructuring / schedule term changes on continuing deals
  8. market_curve    — shift in the discounting yield curve (or <1Y / 1-5Y / >5Y if split_curve=True)

All scenario NPV totals are summed across the whole portfolio BEFORE taking the worst-scenario
minimum for EC, so exact Shapley values sum to the observed change with zero residual and capture
nonlinearity (scenario switching, convexity) and cross-factor interactions accurately.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from itertools import combinations, product
from typing import Any

from ..domain.curves import BASE, CURVE_BUCKETS, ScenarioCurves, blend
from ..domain.metrics import Valuation
from ..domain.portfolio import DealRecord, expected_principal_at, roll_deal_scheduled
from ..domain.shapley import exact_shapley
from .ports import Calculator, CurveService, CurveSets, DealValues

MATURED = "matured_deals"
CLOSED = "closed_deals"
NEW = "new_deals"
SCHEDULED_AMORT = "scheduled_amort"
PREPAYMENT = "prepayment"
RATE_CHANGE = "rate_change"
MATURITY_CHANGE = "maturity_change"
MARKET_CURVE = "market_curve"

TWO_PORTFOLIO_FACTORS = [
    MATURED,
    CLOSED,
    NEW,
    SCHEDULED_AMORT,
    PREPAYMENT,
    RATE_CHANGE,
    MATURITY_CHANGE,
    MARKET_CURVE,
]
TWO_PORTFOLIO_SPLIT_FACTORS = [
    MATURED,
    CLOSED,
    NEW,
    SCHEDULED_AMORT,
    PREPAYMENT,
    RATE_CHANGE,
    MATURITY_CHANGE,
    *CURVE_BUCKETS,
]

TWO_PORTFOLIO_LABELS = {
    MATURED: "Matured deals",
    CLOSED: "Closed deals",
    NEW: "New deals",
    SCHEDULED_AMORT: "Time & schedule",
    PREPAYMENT: "Prepayment",
    RATE_CHANGE: "Deal rates",
    MATURITY_CHANGE: "Maturity & terms",
    MARKET_CURVE: "Market curve",
    "curve_short": "Curve <1Y",
    "curve_medium": "Curve 1–5Y",
    "curve_long": "Curve >5Y",
}

UPLOAD_BATCH = 25_000
TOP_DEALS = 10
MAX_DIFF_DEALS = 200

_IGNORE_DIFF = frozenset({"report_dttm", "deal_report_dttm", "current_principal_amt", "accrued_interest"})
_RATE_FIELDS = frozenset({
    "interest_rate",
    "rate_type_cd",
    "base_indicator",
    "base_indicator_rate",
    "cap_limit_interest_rate",
    "floor_limit_interest_rate",
    "sub_rate_type_cd",
    "sub_interest_rate",
})


@dataclass
class _GroupResult:
    totals: dict[str, dict[str, float]]
    deals: dict[str, DealValues]
    valued: int
    failed_total: int
    failures: dict[str, str]


def _float(val: str | None) -> float:
    try:
        return float(val) if val else 0.0
    except ValueError:
        return 0.0


def _rem_months(deal: DealRecord, ref_date: str) -> float:
    mat = date.fromisoformat(deal["maturity_dttm"][:10])
    ref = date.fromisoformat(ref_date[:10])
    return round(max(0.0, (mat - ref).days / 30.4375), 2)


def _field_differs(v1: str, v2: str) -> bool:
    if v1 == v2:
        return False
    try:
        return abs(float(v1) - float(v2)) >= 1e-7
    except ValueError:
        return True


def _changed_categories(d1: DealRecord, d2: DealRecord) -> tuple[bool, bool]:
    """Returns (rate_changed, maturity_or_other_terms_changed)."""
    rate_changed = False
    mat_changed = False
    for k in (set(d1) | set(d2)) - _IGNORE_DIFF:
        v1 = (d1.get(k) or "").strip()
        v2 = (d2.get(k) or "").strip()
        if not _field_differs(v1, v2):
            continue
        if k in _RATE_FIELDS:
            rate_changed = True
        else:
            mat_changed = True
    return rate_changed, mat_changed


def _make_state_deal(
    d1: DealRecord,
    d2: DealRecord,
    t2: str,
    p_exp: float,
    alpha: float,
    r_time: bool,
    r_prepay: bool,
    r_rate: bool,
    r_mat: bool,
) -> DealRecord:
    """Constructs the exact counterfactual state of a continuing deal for coalition bits."""
    if not (r_time or r_prepay or r_rate or r_mat):
        return dict(d1)
    if r_time and r_prepay and r_rate and r_mat:
        return dict(d2)

    if r_time:
        base = roll_deal_scheduled(d1, t2) or dict(d2)
        base["report_dttm"] = t2
        if (d2.get("deal_report_dttm") or "").strip():
            base["deal_report_dttm"] = t2
        sched_bal = p_exp
    else:
        base = dict(d1)
        sched_bal = _float(d1.get("current_principal_amt"))

    if r_rate:
        for k in _RATE_FIELDS:
            if k in d2:
                base[k] = d2[k]
            else:
                base.pop(k, None)

    if r_mat:
        for k in (set(d1) | set(d2)) - _IGNORE_DIFF - _RATE_FIELDS:
            if k in d2:
                base[k] = d2[k]
            else:
                base.pop(k, None)

    if r_prepay:
        if r_time:
            base["current_principal_amt"] = d2["current_principal_amt"]
        else:
            adj = max(0.01, round(sched_bal * alpha, 2))
            base["current_principal_amt"] = f"{adj:.2f}"
    else:
        base["current_principal_amt"] = f"{sched_bal:.2f}"

    return base


def _value_group(
    calculator: Calculator,
    deals: list[DealRecord],
    as_of: str,
    curve_sets: CurveSets,
    currency: str,
    prepayment: dict[str, Any] | None,
    sample_ids: list[str] | None = None,
) -> _GroupResult:
    scenarios = list(curve_sets[0][1])
    empty_totals = {name: {s: 0.0 for s in scenarios} for name, _ in curve_sets}
    if not deals:
        return _GroupResult(empty_totals, {}, 0, 0, {})

    session = calculator.open_portfolio(prepayment)
    try:
        rejected_total = 0
        failures: dict[str, str] = {}
        for i in range(0, len(deals), UPLOAD_BATCH):
            r = session.upload(deals[i : i + UPLOAD_BATCH], currency)
            rejected_total += r.get("rejected_total", 0)
            for item in r.get("rejected", []):
                failures[str(item.get("deal_id", ""))] = item.get("error", "rejected")
        sealed = session.seal([as_of])
        rejected_total += sealed.get("failed_total", 0)
        for item in sealed.get("failures", []):
            failures[str(item.get("deal_id", ""))] = item.get("error", "seal failed")
        wanted = None
        if sample_ids is not None:
            present = {d["deal_id"] for d in deals}
            wanted = [i for i in sample_ids if i in present]
        v = session.value(
            as_of,
            curve_sets,
            sample_ids=wanted,
            only_ids=wanted if wanted is not None and len(wanted) == len(deals) else None,
        )
        failures.update(v.failures)
        return _GroupResult(v.totals, v.deals, v.valued, rejected_total + v.failed_total, failures)
    finally:
        session.close()


def _add_totals(acc: dict[str, float], part: dict[str, float]) -> None:
    for s, val in part.items():
        acc[s] = acc.get(s, 0.0) + val


def build_deal_diff(
    deals_before: list[DealRecord],
    deals_after: list[DealRecord],
    date_before: str,
    date_after: str,
    npv_before: dict[str, dict[str, float]],
    npv_after: dict[str, dict[str, float]],
    worst_before: str,
    worst_after: str,
) -> dict[str, Any]:
    """Direct deal-by-deal diff between P1 and P2, keyed by deal_id."""
    by1 = {d["deal_id"]: d for d in deals_before}
    by2 = {d["deal_id"]: d for d in deals_after}
    all_ids = sorted(set(by1) | set(by2), key=lambda x: (0, int(x)) if x.isdigit() else (1, x))

    counts = {
        "total_before": len(by1),
        "total_after": len(by2),
        "continuing": 0,
        "new": 0,
        "closed": 0,
        "matured": 0,
        "prepaid": 0,
        "rate_changed": 0,
        "maturity_changed": 0,
        "unchanged_schedule": 0,
    }
    principal_before_sum = principal_after_sum = prepayment_total = 0.0
    rate_w1 = rate_w2 = 0.0
    rows: list[dict[str, Any]] = []

    for did in all_ids:
        d1 = by1.get(did)
        d2 = by2.get(did)
        p1 = _float(d1.get("current_principal_amt")) if d1 else 0.0
        p2 = _float(d2.get("current_principal_amt")) if d2 else 0.0
        r1 = _float(d1.get("interest_rate")) if d1 else None
        r2 = _float(d2.get("interest_rate")) if d2 else None
        principal_before_sum += p1
        principal_after_sum += p2
        if r1 is not None:
            rate_w1 += p1 * r1
        if r2 is not None:
            rate_w2 += p2 * r2

        v1 = npv_before.get(did)
        v2 = npv_after.get(did)
        nb1 = v1[BASE] if v1 and BASE in v1 else 0.0
        nb2 = v2[BASE] if v2 and BASE in v2 else 0.0
        dw1 = (v1[worst_before] - v1[BASE]) if v1 and worst_before in v1 else 0.0
        dw2 = (v2[worst_after] - v2[BASE]) if v2 and worst_after in v2 else 0.0

        changed_fields: list[str] = []
        p_exp: float | None = None
        prepay_amt = 0.0
        prepay_pct = 0.0
        rate_delta_bp = 0.0
        mat_shift_mo = 0.0

        if d1 is not None and d2 is not None:
            status = "continuing"
            counts["continuing"] += 1
            p_exp = expected_principal_at(d1, date_after)
            if p_exp is None:
                p_exp = p2
            diff_bal = p_exp - p2
            if abs(diff_bal) > max(1.0, 0.001 * max(p_exp, 1.0)):
                prepay_amt = round(diff_bal, 2)
                prepay_pct = round(diff_bal / p_exp, 6) if p_exp > 0 else 0.0
                if diff_bal > 0:
                    counts["prepaid"] += 1
                    prepayment_total += diff_bal
                    changed_fields.append("prepayment")
                else:
                    changed_fields.append("principal_increase")
            if r1 is not None and r2 is not None and abs(r2 - r1) >= 1e-6:
                rate_delta_bp = round((r2 - r1) * 10_000.0, 2)
                counts["rate_changed"] += 1
                changed_fields.append("interest_rate")
            if d1.get("maturity_dttm") != d2.get("maturity_dttm"):
                m1 = date.fromisoformat(d1["maturity_dttm"][:10])
                m2 = date.fromisoformat(d2["maturity_dttm"][:10])
                mat_shift_mo = round((m2 - m1).days / 30.4375, 1)
                counts["maturity_changed"] += 1
                changed_fields.append("maturity_dttm")
            if d1.get("discriminator") != d2.get("discriminator"):
                changed_fields.append("discriminator")
            if not changed_fields:
                counts["unchanged_schedule"] += 1
                changed_fields.append("scheduled_amortization")
        elif d1 is not None:
            p_exp = expected_principal_at(d1, date_after)
            if p_exp is None:
                status = "matured"
                counts["matured"] += 1
                changed_fields.append("matured")
            else:
                status = "closed"
                counts["closed"] += 1
                changed_fields.append("closed_early")
        else:
            status = "new"
            counts["new"] += 1
            changed_fields.append("new_deal")

        ref = d2 or d1 or {}
        rem1 = _rem_months(d1, date_before) if d1 else None
        rem2 = _rem_months(d2, date_after) if d2 else None
        rows.append({
            "deal_id": did,
            "status": status,
            "discriminator": ref.get("discriminator", ""),
            "rate_type_cd": ref.get("rate_type_cd", ""),
            "product": ref.get("product", ""),
            "principal_before": round(p1, 2),
            "principal_expected": round(p_exp, 2) if p_exp is not None else None,
            "principal_after": round(p2, 2),
            "principal_change": round(p2 - p1, 2),
            "prepayment_amount": prepay_amt,
            "prepayment_pct": prepay_pct,
            "rate_before": r1,
            "rate_after": r2,
            "rate_change_bp": rate_delta_bp,
            "maturity_shift_months": mat_shift_mo,
            "remaining_months_before": rem1,
            "remaining_months_after": rem2,
            "remaining_months_change": round(rem2 - rem1, 2) if rem1 is not None and rem2 is not None else None,
            "npv_base_before": round(nb1, 2),
            "npv_base_after": round(nb2, 2),
            "npv_base_change": round(nb2 - nb1, 2),
            "dnpv_worst_before": round(dw1, 2),
            "dnpv_worst_after": round(dw2, 2),
            "dnpv_worst_change": round(dw2 - dw1, 2),
            "changed_fields": changed_fields,
        })

    rows_sorted = sorted(rows, key=lambda r: (-abs(r["npv_base_change"]), -abs(r["principal_change"])))
    return {
        "from": date_before,
        "to": date_after,
        "summary": {
            **counts,
            "principal_before": round(principal_before_sum, 2),
            "principal_after": round(principal_after_sum, 2),
            "principal_change": round(principal_after_sum - principal_before_sum, 2),
            "prepayment_total": round(prepayment_total, 2),
            "avg_rate_before": round(rate_w1 / principal_before_sum, 6) if principal_before_sum > 0 else 0.0,
            "avg_rate_after": round(rate_w2 / principal_after_sum, 6) if principal_after_sum > 0 else 0.0,
        },
        "deals": rows_sorted[:MAX_DIFF_DEALS],
        "deals_total": len(rows),
    }


def decompose_two_portfolios(
    deals_before: list[DealRecord],
    deals_after: list[DealRecord],
    date_before: str,
    date_after: str,
    curves_before: ScenarioCurves,
    curves_after: ScenarioCurves,
    calculator: Calculator,
    curve_service: CurveService,
    currency: str = "RUB",
    prepayment_cfg: dict[str, Any] | None = None,
    split_curve: bool = False,
    metrics: tuple[str, ...] = ("ec", "npv_base"),
    sample_ids: list[str] | None = None,
    progress: Callable[[str, float], None] | None = None,
) -> dict[str, Any]:
    """Exact 8-factor Shapley decomposition + deal-level diff for two distinct portfolio snapshots."""
    step = progress or (lambda _s, _p: None)
    factors = list(TWO_PORTFOLIO_SPLIT_FACTORS if split_curve else TWO_PORTFOLIO_FACTORS)
    curve_factors = list(CURVE_BUCKETS) if split_curve else [MARKET_CURVE]

    curve_map: dict[frozenset[str], str] = {}
    curve_sets: CurveSets = []
    curve_subsets = [
        frozenset(c) for k in range(len(curve_factors) + 1) for c in combinations(curve_factors, k)
    ]
    for cs in curve_subsets:
        cname = "+".join(sorted(cs)) or "start"
        curve_map[cs] = cname
        if not cs:
            sc = curves_before
        elif len(cs) == len(curve_factors):
            sc = curves_after
        else:
            blended_base = blend(curves_before.base, curves_after.base, set(cs))
            sc = curve_service.shock(blended_base)
        curve_sets.append((cname, sc.all()))

    by1 = {d["deal_id"]: d for d in deals_before}
    by2 = {d["deal_id"]: d for d in deals_after}

    closed_deals: list[DealRecord] = []
    matured_deals: list[DealRecord] = []
    new_deals: list[DealRecord] = [d for did, d in by2.items() if did not in by1]

    # Group continuing deals by their exact change-flag pattern (has_prepay, has_rate, has_mat)
    # so we only evaluate the minimal set of counterfactual states per bucket.
    buckets: dict[tuple[bool, bool, bool], list[tuple[DealRecord, DealRecord, float, float]]] = defaultdict(list)
    for did, d1 in by1.items():
        d2 = by2.get(did)
        p_exp = expected_principal_at(d1, date_after)
        if d2 is None:
            if p_exp is None:
                matured_deals.append(d1)
            else:
                closed_deals.append(d1)
            continue
        p2 = _float(d2.get("current_principal_amt"))
        p_exp_val = p_exp if p_exp is not None else p2
        alpha = (p2 / p_exp_val) if p_exp_val > 0 else 1.0
        has_prepay = abs(p2 - p_exp_val) > max(1.0, 0.001 * max(p_exp_val, 1.0))
        has_rate, has_mat = _changed_categories(d1, d2)
        buckets[(has_prepay, has_rate, has_mat)].append((d1, d2, p_exp_val, alpha))

    diff_ids_set = set(sample_ids or []) | set(by1) | set(by2)
    if len(diff_ids_set) > 5000:
        changed_ids = [
            item[0]["deal_id"]
            for pat, items in buckets.items()
            if any(pat)
            for item in items[:500]
        ]
        diff_ids_set = (
            set(sample_ids or [])
            | {d["deal_id"] for d in closed_deals[:500]}
            | {d["deal_id"] for d in new_deals[:500]}
            | {d["deal_id"] for d in matured_deals[:500]}
            | set(changed_ids)
        )
    wanted_ids = sorted(diff_ids_set)

    step("Valuing closed, new, and matured deals", 0.25)
    g_closed = _value_group(calculator, closed_deals, date_before, curve_sets, currency, prepayment_cfg, wanted_ids)
    g_matured = _value_group(calculator, matured_deals, date_before, curve_sets, currency, prepayment_cfg, wanted_ids)
    g_new = _value_group(calculator, new_deals, date_after, curve_sets, currency, prepayment_cfg, wanted_ids)

    # Evaluate each non-empty continuing-deal bucket over only its active internal flags.
    bucket_jobs: list[tuple[tuple[bool, bool, bool], tuple[bool, bool, bool, bool]]] = []
    for pat in buckets:
        hp, hr, hm = pat
        for rt, rp, rr, rm in product(
            (False, True),
            (False, True) if hp else (False,),
            (False, True) if hr else (False,),
            (False, True) if hm else (False,),
        ):
            bucket_jobs.append((pat, (rt, rp, rr, rm)))

    g_buckets: dict[tuple[tuple[bool, bool, bool], tuple[bool, bool, bool, bool]], _GroupResult] = {}
    for idx, (pat, state_bits) in enumerate(bucket_jobs, start=1):
        step(f"Valuing counterfactual state {idx}/{len(bucket_jobs)}", 0.30 + 0.42 * idx / max(len(bucket_jobs), 1))
        rt, rp, rr, rm = state_bits
        state_deals = [
            _make_state_deal(d1, d2, date_after, p_exp, alpha, rt, rp, rr, rm)
            for d1, d2, p_exp, alpha in buckets[pat]
        ]
        as_of = date_after if rt else date_before
        g_buckets[(pat, state_bits)] = _value_group(
            calculator, state_deals, as_of, curve_sets, currency, prepayment_cfg, wanted_ids
        )

    def _bucket_state(pat: tuple[bool, bool, bool], rt: bool, rp: bool, rr: bool, rm: bool) -> _GroupResult:
        hp, hr, hm = pat
        return g_buckets[(pat, (rt, rp and hp, rr and hr, rm and hm))]

    # Assemble exact coalition Valuation for every coalition S subset of factors.
    coalitions = [frozenset(c) for k in range(len(factors) + 1) for c in combinations(factors, k)]
    curve_idx = {name: i for i, (name, _) in enumerate(curve_sets)}
    scenarios = list(curve_sets[0][1])

    coalition_vals: dict[frozenset[str], Valuation] = {}
    for c in coalitions:
        rt = SCHEDULED_AMORT in c
        rp = PREPAYMENT in c
        rr = RATE_CHANGE in c
        rm = MATURITY_CHANGE in c
        c_curve = frozenset(f for f in c if f in curve_factors)
        cname = curve_map[c_curve]

        tot = {s: 0.0 for s in scenarios}
        if MATURED not in c:
            _add_totals(tot, g_matured.totals[cname])
        if CLOSED not in c:
            _add_totals(tot, g_closed.totals[cname])
        if NEW in c:
            _add_totals(tot, g_new.totals[cname])
        for pat in buckets:
            _add_totals(tot, _bucket_state(pat, rt, rp, rr, rm).totals[cname])

        as_of = date_after if rt else date_before
        c_date = date_after if c_curve else date_before
        coalition_vals[c] = Valuation(report_date=as_of, curve_date=c_date, npv=tot)

    empty, full = frozenset(), frozenset(factors)
    val_start = coalition_vals[empty]
    val_end = coalition_vals[full]

    def _collect_deal_npvs(c: frozenset[str], all_scenarios: bool = False) -> dict[str, Any]:
        rt = SCHEDULED_AMORT in c
        rp = PREPAYMENT in c
        rr = RATE_CHANGE in c
        rm = MATURITY_CHANGE in c
        c_curve = frozenset(f for f in c if f in curve_factors)
        ci = curve_idx[curve_map[c_curve]]
        out: dict[str, Any] = {}
        sources = [_bucket_state(pat, rt, rp, rr, rm).deals for pat in buckets]
        if MATURED not in c:
            sources.append(g_matured.deals)
        if CLOSED not in c:
            sources.append(g_closed.deals)
        if NEW in c:
            sources.append(g_new.deals)
        for src in sources:
            for did, dv in src.items():
                if ci < len(dv.npv):
                    out[did] = dv.npv[ci] if all_scenarios else dv.npv[ci].get(BASE, 0.0)
        return out

    npv_before_all = _collect_deal_npvs(empty, all_scenarios=True)
    npv_after_all = _collect_deal_npvs(full, all_scenarios=True)

    start_failures = {**g_closed.failures, **g_matured.failures}
    end_failures = dict(g_new.failures)
    valued_before = g_closed.valued + g_matured.valued
    valued_after = g_new.valued
    failed_total = g_closed.failed_total + g_matured.failed_total + g_new.failed_total
    for pat in buckets:
        g0 = _bucket_state(pat, False, False, False, False)
        g1 = _bucket_state(pat, True, True, True, True)
        start_failures.update(g0.failures)
        end_failures.update(g1.failures)
        valued_before += g0.valued
        valued_after += g1.valued
        failed_total += g0.failed_total + g1.failed_total

    val_start_full = Valuation(
        report_date=date_before,
        curve_date=date_before,
        npv=val_start.npv,
        deal_npv=npv_before_all,
        failed=start_failures,
    )
    val_end_full = Valuation(
        report_date=date_after,
        curve_date=date_after,
        npv=val_end.npv,
        deal_npv=npv_after_all,
        failed=end_failures,
    )

    step("Computing exact 8-factor Shapley attribution and deal diff", 0.78)
    deal_diff = build_deal_diff(
        deals_before,
        deals_after,
        date_before,
        date_after,
        npv_before_all,
        npv_after_all,
        val_start_full.worst_scenario,
        val_end_full.worst_scenario,
    )

    decomposition: dict[str, Any] = {
        "from": date_before,
        "to": date_after,
        "factors": [{"id": f, "label": TWO_PORTFOLIO_LABELS[f]} for f in factors],
        "metrics": {},
        "evaluations": len(coalition_vals),
    }
    for metric in metrics:
        phi, inter, _ = exact_shapley(factors, lambda s, m=metric: coalition_vals[s].metric(m))
        before = val_start.metric(metric)
        after = val_end.metric(metric)
        change = after - before
        explained = sum(phi.values())
        oat = {f: coalition_vals[frozenset({f})].metric(metric) - before for f in factors}
        oat_sum = sum(oat.values())
        decomposition["metrics"][metric] = {
            "before": before,
            "after": after,
            "change": change,
            "contributions": [
                {"factor": f, "shapley": phi[f], "one_at_a_time": oat[f]} for f in factors
            ],
            "interactions": sorted(
                ({"factors": [a, b], "value": v} for (a, b), v in inter.items()),
                key=lambda x: -abs(x["value"]),
            ),
            "explained": explained,
            "residual": change - explained,
            "explained_share": explained / change if abs(change) > 1e-9 else 1.0,
            "linear_baseline": {
                "sum": oat_sum,
                "residual": change - oat_sum,
                "unexplained_share": (change - oat_sum) / change if abs(change) > 1e-9 else 0.0,
            },
        }
        if metric == "ec":
            decomposition["metrics"][metric]["worst_scenario_by_coalition"] = {
                "+".join(sorted(s)) or "start": coalition_vals[s].worst_scenario for s in coalitions
            }

    top_rows = deal_diff["deals"][:TOP_DEALS]
    top_ids = {r["deal_id"] for r in top_rows}
    deal_coalition_base: dict[frozenset[str], dict[str, float]] = {}
    for c in coalitions:
        base_map = _collect_deal_npvs(c, all_scenarios=False)
        deal_coalition_base[c] = {did: base_map.get(did, 0.0) for did in top_ids}

    top_deals_out = []
    for row in top_rows:
        did = row["deal_id"]
        phi_d, _, _ = exact_shapley(factors, lambda s, d=did: deal_coalition_base[s].get(d, 0.0))
        top_deals_out.append({
            "deal_id": did,
            "status": row["status"],
            "before": row["npv_base_before"],
            "after": row["npv_base_after"],
            "change": row["npv_base_change"],
            "contributions": {f: phi_d[f] for f in factors},
            "diff": {
                "principal_before": row["principal_before"],
                "principal_expected": row["principal_expected"],
                "principal_after": row["principal_after"],
                "prepayment_amount": row["prepayment_amount"],
                "rate_before": row["rate_before"],
                "rate_after": row["rate_after"],
                "rate_change_bp": row["rate_change_bp"],
                "maturity_shift_months": row["maturity_shift_months"],
                "changed_fields": row["changed_fields"],
            },
        })
    decomposition["deals"] = top_deals_out

    return {
        "valuation_before": val_start_full,
        "valuation_after": val_end_full,
        "valued_before": valued_before,
        "valued_after": valued_after,
        "failed_total": failed_total,
        "decomposition": decomposition,
        "deal_diff": deal_diff,
        "counts": {
            "matured": len(matured_deals),
            "closed": len(closed_deals),
            "new": len(new_deals),
            "continuing_static": len(buckets.get((False, False, False), [])),
            "continuing_changed": sum(len(v) for k, v in buckets.items() if any(k)),
        },
    }
