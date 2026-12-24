from __future__ import annotations

from dataclasses import dataclass
from datetime import date

DealRecord = dict[str, str]


@dataclass(frozen=True)
class ScheduledFlow:
    date: str
    principal: float
    balance_after: float


def _d(value: str) -> date:
    return date.fromisoformat(value[:10])


def roll_forward(deal: DealRecord, flows: list[ScheduledFlow], to_date: str) -> DealRecord | None:
    """State of a deal on a later report date, derived from its contractual schedule.

    Outstanding principal is the balance after the last scheduled payment on or before
    `to_date`; explicit principal and interest schedules drop past dates. Returns None
    when the deal has matured or is fully repaid by then.
    """
    report = _d(deal["report_dttm"])
    target = _d(to_date)
    if target < report:
        raise ValueError(f"cannot roll deal {deal.get('deal_id')} backwards to {to_date}")
    if _d(deal["maturity_dttm"]) <= target:
        return None
    rolled = dict(deal)
    if target == report:
        return rolled
    balance = float(deal["current_principal_amt"])
    for flow in flows:
        if _d(flow.date) <= target:
            balance = flow.balance_after
        else:
            break
    if balance <= 0.005:
        return None
    rolled["report_dttm"] = to_date
    if (deal.get("deal_report_dttm") or "").strip():
        rolled["deal_report_dttm"] = to_date
    rolled["current_principal_amt"] = f"{balance:.2f}"
    rolled["accrued_interest"] = ""
    if (deal.get("principal_payment") or "").strip():
        future = []
        for item in deal["principal_payment"].split():
            day, amount = item.split(",")
            if _d(day) > target:
                future.append((day, float(amount)))
        if not future:
            return None
        rolled["principal_payment"] = " ".join(f"{d},{a}" for d, a in future)
        rolled["current_principal_amt"] = f"{sum(a for _, a in future):.2f}"
    if (deal.get("interest_payment") or "").strip():
        kept = [d for d in deal["interest_payment"].split() if _d(d) > target]
        rolled["interest_payment"] = " ".join(kept)
    return rolled


def remaining_term_years(deal: DealRecord) -> float:
    return (_d(deal["maturity_dttm"]) - _d(deal["report_dttm"])).days / 365.0


def _period_months(code: str | None) -> int:
    c = (code or "1M").strip().upper()
    if c.endswith("M") and c[:-1].isdigit():
        return max(1, int(c[:-1]))
    if c.endswith("Y") and c[:-1].isdigit():
        return max(1, int(c[:-1]) * 12)
    return 1


def expected_principal_at(deal: DealRecord, to_date: str) -> float | None:
    """Expected contractual balance of `deal` on `to_date` without unscheduled prepayment.

    Returns None if the deal has matured or is scheduled to be fully repaid on or before `to_date`.
    """
    t1 = _d(deal["report_dttm"])
    t2 = _d(to_date)
    mat = _d(deal["maturity_dttm"])
    if mat <= t2:
        return None
    p0 = float(deal.get("current_principal_amt") or 0.0)
    if p0 <= 0.005:
        return None
    if t2 <= t1:
        return round(p0, 2)
    if (deal.get("principal_payment") or "").strip():
        future = 0.0
        for item in deal["principal_payment"].split():
            day, amount = item.split(",")
            if _d(day) > t2:
                future += float(amount)
        return round(future, 2) if future > 0.005 else None

    kind = (deal.get("discriminator") or "ANN").strip().upper()
    if kind == "SIMPLE":
        return round(p0, 2)

    total_days = max(1, (mat - t1).days)
    rem_days = max(0, (mat - t2).days)
    if kind == "RGM":
        bal = p0 * (rem_days / total_days)
        return round(bal, 2) if bal > 0.005 else None

    # ANN (annuity amortization)
    pm = _period_months(deal.get("regular_payment_rule_period_cd") or deal.get("interest_payment_rule_period_cd"))
    period_days = pm * 30.4375
    n_total = max(1.0, total_days / period_days)
    k_paid = min(n_total, max(0.0, (t2 - t1).days / period_days))
    rate = float(deal.get("interest_rate") or 0.0)
    if (deal.get("rate_type_cd") or "").upper() == "FLOAT":
        base = float(deal.get("base_indicator_rate") or 0.08)
        rate = max(0.0, rate + base)
    i = rate * (pm / 12.0)
    if i > 1e-8:
        factor = (1.0 + i) ** n_total
        bal = p0 * (factor - (1.0 + i) ** k_paid) / max(factor - 1.0, 1e-12)
    else:
        bal = p0 * (n_total - k_paid) / n_total
    return round(bal, 2) if bal > 0.005 else None


def roll_deal_scheduled(deal: DealRecord, to_date: str) -> DealRecord | None:
    """Advances a deal to `to_date` along its contractual schedule (no unscheduled prepayment)."""
    bal = expected_principal_at(deal, to_date)
    if bal is None:
        return None
    t1 = _d(deal["report_dttm"])
    t2 = _d(to_date)
    rolled = dict(deal)
    if t2 <= t1:
        return rolled
    rolled["report_dttm"] = to_date
    if (deal.get("deal_report_dttm") or "").strip():
        rolled["deal_report_dttm"] = to_date
    rolled["current_principal_amt"] = f"{bal:.2f}"
    rolled.pop("accrued_interest", None)
    if (deal.get("principal_payment") or "").strip():
        future = []
        for item in deal["principal_payment"].split():
            day, amount = item.split(",")
            if _d(day) > t2:
                future.append((day, float(amount)))
        if not future:
            return None
        rolled["principal_payment"] = " ".join(f"{d},{a}" for d, a in future)
        rolled["current_principal_amt"] = f"{sum(a for _, a in future):.2f}"
    if (deal.get("interest_payment") or "").strip():
        kept = [d for d in deal["interest_payment"].split() if _d(d) > t2]
        rolled["interest_payment"] = " ".join(kept)
    return rolled
