"""Glass-box factor analysis using Explainable Boosting Machine (EBM / GA²M) on a panel table.

Pipeline:
  schema discovery -> profiling -> Linear baseline (RidgeCV) vs EBM (ExplainableBoostingRegressor)
  under grouped CV (by deal_id) -> out-of-fold term importance -> exact EBM learned shape functions
  (threshold, saturation, U-shape, regimes) -> native EBM pairwise interactions (FAST) ->
  exact additive local explanations -> out-of-fold stability checks -> calibrated reliability verdict.

Works for any numeric target and any attribute set (numeric and categorical).
"""

from __future__ import annotations

from dataclasses import dataclass
from itertools import combinations
from typing import Any

import numpy as np
import pandas as pd
from interpret.glassbox import ExplainableBoostingRegressor
from scipy.stats import spearmanr
from sklearn.linear_model import RidgeCV
from sklearn.metrics import r2_score
from sklearn.model_selection import GroupKFold, GroupShuffleSplit

from .profiling import profile
from .schema import Feature, encode, infer_schema

MIN_ROWS = 40
MIN_ENTITIES = 8
MIN_PERIODS = 2
RELIABLE_R2 = 0.7
WEAK_R2 = 0.5
STABLE_RANK = 0.7
TOP3_MIN = 0.65
TOP_SHAPES = 6
TOP_INTERACT = 6


@dataclass(frozen=True)
class PanelSpec:
    target: str
    group_col: str = "deal_id"
    time_col: str = "period"
    exclude_prefixes: tuple[str, ...] = ("npv_", "dnpv_", "target")


def _to_frame(X: np.ndarray, features: list[Feature], vocab: dict[str, list[str]]) -> pd.DataFrame:
    """Converts encoded feature matrix into a DataFrame with native categoricals for EBM."""
    cols: dict[str, Any] = {}
    for j, f in enumerate(features):
        col = X[:, j]
        if f.kind == "categorical":
            cats = vocab.get(f.name, [])
            vals = []
            for v in col:
                if np.isnan(v):
                    vals.append("__MISSING__")
                else:
                    idx = int(v)
                    vals.append(cats[idx] if 0 <= idx < len(cats) else str(idx))
            cols[f.name] = pd.Series(vals, dtype="object")
        else:
            cols[f.name] = col.astype(float)
    return pd.DataFrame(cols)


class _EBM:
    """Explainable Boosting Machine (GA²M): exact additive main effects + pairwise interactions."""

    def __init__(self, features: list[Feature], vocab: dict[str, list[str]], seed: int,
                 interactions: int = 8, **overrides):
        self.features = features
        self.vocab = vocab
        self.names = [f.name for f in features]
        self.types = ["nominal" if f.kind == "categorical" else "continuous" for f in features]
        params: dict[str, Any] = dict(
            feature_names=self.names,
            feature_types=self.types,
            interactions=interactions if len(features) >= 2 else 0,
            outer_bags=4,
            inner_bags=0,
            max_bins=64,
            max_interaction_bins=16,
            max_rounds=1200,
            learning_rate=0.05,
            min_samples_leaf=4,
            random_state=seed,
            n_jobs=1,
        )
        params.update(overrides)
        self.model = ExplainableBoostingRegressor(**params)

    def fit(self, X: np.ndarray, y: np.ndarray) -> "_EBM":
        df = _to_frame(X, self.features, self.vocab)
        self.model.fit(df, y)
        return self

    def predict(self, X: np.ndarray) -> np.ndarray:
        df = _to_frame(X, self.features, self.vocab)
        return np.asarray(self.model.predict(df), dtype=float)

    def feature_importance(self, X_eval: np.ndarray) -> np.ndarray:
        """Out-of-fold mean absolute contribution per feature (main effect + half of its interactions)."""
        df = _to_frame(X_eval, self.features, self.vocab)
        term_scores = np.asarray(self.model.eval_terms(df), dtype=float)
        mean_abs = np.mean(np.abs(term_scores), axis=0)
        imp = np.zeros(len(self.features), dtype=float)
        for t_idx, feat_indices in enumerate(self.model.term_features_):
            share = float(mean_abs[t_idx]) / max(len(feat_indices), 1)
            for fi in feat_indices:
                imp[fi] += share
        return imp


class _Linear:
    """Ridge on standardized numeric (median-imputed) and one-hot categorical columns."""

    def __init__(self, cat_mask: np.ndarray, vocab_sizes: list[int]):
        self.cat_mask = cat_mask
        self.sizes = vocab_sizes

    def _design(self, X: np.ndarray) -> np.ndarray:
        parts = []
        for j in range(X.shape[1]):
            col = X[:, j]
            if self.cat_mask[j]:
                onehot = np.zeros((len(col), max(self.sizes[j], 1)))
                ok = ~np.isnan(col)
                idx = col[ok].astype(int)
                valid = (idx >= 0) & (idx < onehot.shape[1])
                rows = np.where(ok)[0][valid]
                onehot[rows, idx[valid]] = 1
                parts.append(onehot)
            else:
                filled = np.where(np.isnan(col), self.med[j], col)
                parts.append(((filled - self.mu[j]) / self.sd[j])[:, None])
        return np.hstack(parts)

    def fit(self, X: np.ndarray, y: np.ndarray) -> "_Linear":
        self.med = np.nanmedian(np.where(self.cat_mask, 0, X), axis=0)
        self.med = np.where(np.isnan(self.med), 0, self.med)
        filled = np.where(np.isnan(X), self.med, X)
        self.mu = filled.mean(axis=0)
        self.sd = np.where(filled.std(axis=0) > 0, filled.std(axis=0), 1.0)
        self.model = RidgeCV(alphas=np.logspace(-3, 3, 13)).fit(self._design(X), y)
        return self

    def predict(self, X: np.ndarray) -> np.ndarray:
        return np.asarray(self.model.predict(self._design(X)), dtype=float)


def _rank_corr(a: np.ndarray, b: np.ndarray) -> float:
    """Tie-aware Spearman correlation focused on active features (avoids noise-tail distortion)."""
    a = np.asarray(a, dtype=float)
    b = np.asarray(b, dtype=float)
    if len(a) < 2:
        return 1.0
    sa, sb = a.sum(), b.sum()
    if sa <= 0 or sb <= 0:
        return 1.0 if np.allclose(a, b) else 0.0
    pa, pb = a / sa, b / sb
    combined = 0.5 * (pa + pb)
    # Keep features with >= 1% combined share, or at least the top 5 features.
    active = combined >= 0.01
    if active.sum() < min(5, len(a)):
        top_idx = np.argsort(-combined)[: min(5, len(a))]
        active = np.zeros(len(a), dtype=bool)
        active[top_idx] = True
    xa, xb = pa[active], pb[active]
    if len(xa) < 2:
        return 1.0
    if np.ptp(xa) <= 1e-12 or np.ptp(xb) <= 1e-12:
        return 1.0 if np.allclose(xa, xb, atol=1e-6) else 0.0
    rho = spearmanr(xa, xb).statistic
    return float(rho) if np.isfinite(rho) else 0.0


def _grid(col: np.ndarray, categorical: bool, size: int = 20) -> np.ndarray:
    v = col[~np.isnan(col)]
    if categorical:
        return np.unique(v)
    return np.unique(np.percentile(v, np.linspace(2, 98, size)))


def _pd_1d(predict, X: np.ndarray, j: int, grid: np.ndarray) -> np.ndarray:
    n = len(X)
    big = np.repeat(X[None, :, :], len(grid), axis=0)
    big[:, :, j] = np.asarray(grid, dtype=float)[:, None]
    return predict(big.reshape(-1, X.shape[1])).reshape(len(grid), n).mean(axis=1)


def classify_shape(x: np.ndarray, y: np.ndarray, target_std: float) -> dict[str, Any]:
    """Names the dependence form of a response curve (EBM shape function)."""
    span = float(y.max() - y.min()) if len(y) else 0.0
    if len(x) < 4 or span <= 0.02 * max(target_std, 1e-12):
        return {"shape": "flat", "effect_range": span, "nonlinearity": 0.0}
    coef = np.polyfit(x, y, 1)
    fit = np.polyval(coef, x)
    ss_res, ss_tot = float(((y - fit) ** 2).sum()), float(((y - y.mean()) ** 2).sum())
    nonlin = ss_res / ss_tot if ss_tot > 0 else 0.0
    steps = np.diff(y)
    n = len(y)
    edge = max(1, int(round(0.15 * n)))
    i_min, i_max = int(np.argmin(y)), int(np.argmax(y))
    result: dict[str, Any] = {"effect_range": span, "nonlinearity": nonlin, "slope_sign": int(np.sign(coef[0]))}
    for idx, kind in ((i_min, "u_shape"), (i_max, "inverted_u")):
        if edge <= idx < n - edge:
            left = abs(y[0] - y[idx]) / span
            right = abs(y[-1] - y[idx]) / span
            if left > 0.2 and right > 0.2:
                result.update(shape=kind, turning_point=float(x[idx]))
                return result
    big = int(np.argmax(np.abs(steps)))
    if edge <= big < n - 1 - edge and abs(steps[big]) >= 0.4 * span and nonlin > 0.05:
        result.update(shape="threshold", threshold=float((x[big] + x[big + 1]) / 2))
        return result
    third = max(1, (n - 1) // 3)
    first = abs(y[third] - y[0]) / max(x[third] - x[0], 1e-12)
    last = abs(y[-1] - y[-1 - third]) / max(x[-1] - x[-1 - third], 1e-12)
    if nonlin > 0.05 and max(first, last) > 0 and min(first, last) < 0.25 * max(first, last):
        result.update(shape="saturation" if last < first else "acceleration")
        return result
    result["shape"] = "linear" if nonlin <= 0.05 else "nonlinear_monotonic"
    return result


def _ebm_shape_curve(ebm: _EBM, global_exp, feat_idx: int, col: np.ndarray, max_points: int = 24) -> tuple[np.ndarray, np.ndarray]:
    """Extracts the exact learned EBM main-effect shape function f_j(x_j) on bin midpoints."""
    for t_idx, tf in enumerate(ebm.model.term_features_):
        if len(tf) == 1 and tf[0] == feat_idx:
            data = global_exp.data(t_idx)
            edges = np.asarray(data["names"], dtype=float)
            scores = np.asarray(data["scores"], dtype=float)
            if len(edges) == len(scores) + 1:
                mids = 0.5 * (edges[:-1] + edges[1:])
            else:
                mids = edges[: len(scores)]
            # Filter out extreme non-finite edges if any.
            ok = np.isfinite(mids) & np.isfinite(scores)
            mids, scores = mids[ok], scores[ok]
            if len(mids) > max_points:
                pick = np.unique(np.round(np.linspace(0, len(mids) - 1, max_points)).astype(int))
                mids, scores = mids[pick], scores[pick]
            if len(mids) >= 4:
                return mids, scores
    # Fallback to grid evaluation if bin edges were degenerate.
    g = _grid(col, False, max_points)
    return g, np.zeros_like(g)


def _conditional_effect(predict, X: np.ndarray, a: int, b: int, cat_b: bool) -> dict[str, float]:
    col_a, col_b = X[:, a], X[:, b]
    grid = _grid(col_a, False, 10)
    if cat_b:
        vals, counts = np.unique(col_b[~np.isnan(col_b)], return_counts=True)
        order = np.argsort(-counts)
        levels = [vals[order[0]], vals[order[min(1, len(order) - 1)]]]
    else:
        levels = list(np.nanpercentile(col_b, [25, 75]))
    effects = []
    for lv in levels:
        Xc = X.copy()
        Xc[:, b] = lv
        pd_vals = _pd_1d(predict, Xc, a, grid)
        effects.append(float(pd_vals[-1] - pd_vals[0]))
    return {
        "b_low": float(levels[0]),
        "b_high": float(levels[1]),
        "effect_of_a_at_b_low": effects[0],
        "effect_of_a_at_b_high": effects[1],
    }


def _model_reliability_score(r2: float, ranks: list[float], top3: float) -> float:
    """Continuous [0, 1] reliability score combining out-of-fold fit quality and ranking stability."""
    fit_score = float(np.clip(r2, 0.0, 1.0))
    stab_score = float(np.clip(min(ranks), 0.0, 1.0)) if ranks else 0.7
    top3_score = float(np.clip(top3, 0.0, 1.0))
    return round(0.5 * fit_score + 0.35 * stab_score + 0.15 * top3_score, 3)


_PREFERRED_CANONICAL = {
    "maturity_dttm": 0,
    "deal_dttm": 1,
    "current_principal_amt": 2,
    "interest_rate": 3,
    "rate_spread_to_curve": 4,
    "amortization_progress": 5,
    "curve_level": 6,
    "interest_payment_rule_day_num": 7,
}


def _drop_collinear(
    X: np.ndarray,
    features: list[Feature],
    dropped: list[dict[str, str]],
    threshold: float = 0.99,
) -> tuple[np.ndarray, list[Feature]]:
    """Removes near-exact collinear numeric duplicates (|ρ| >= threshold) before fitting EBM.

    Duplicate columns (e.g. `deal_dttm == regular_payment_rule_start_dttm` or constant-shift
    curve descriptors on 2 dates) split importance arbitrarily across folds and degrade stability.
    """
    n = len(features)
    numeric = [j for j, f in enumerate(features) if f.kind == "numeric"]
    # Order numeric features so canonical business columns are preferred over schedule copies.
    numeric.sort(key=lambda j: (_PREFERRED_CANONICAL.get(features[j].source, 100), j))
    drop_idx: set[int] = set()
    for pos, a in enumerate(numeric):
        if a in drop_idx:
            continue
        col_a = X[:, a]
        for b in numeric[pos + 1 :]:
            if b in drop_idx:
                continue
            col_b = X[:, b]
            ok = ~np.isnan(col_a) & ~np.isnan(col_b)
            if ok.sum() < 10 or np.ptp(col_a[ok]) <= 1e-12 or np.ptp(col_b[ok]) <= 1e-12:
                continue
            rho = spearmanr(col_a[ok], col_b[ok]).statistic
            if np.isfinite(rho) and abs(rho) >= threshold:
                drop_idx.add(b)
                dropped.append({
                    "column": features[b].name,
                    "reason": f"collinear with {features[a].name} (|ρ| = {abs(rho):.2f})",
                })
    if not drop_idx:
        return X, features
    keep = [j for j in range(n) if j not in drop_idx]
    return X[:, keep], [features[j] for j in keep]


def analyze_panel(rows: list[dict], spec: PanelSpec, labels: dict[str, str] | None = None,
                  seed: int = 7) -> dict[str, Any]:
    labels = labels or {}
    exclude = {c for r in rows[:1] for c in r if c.startswith(spec.exclude_prefixes)} | {spec.target}
    rows = [r for r in rows if r.get(spec.target) is not None and np.isfinite(r[spec.target])]
    features, dropped = infer_schema(rows, exclude=exclude, group_col=spec.group_col, time_col=spec.time_col)
    out: dict[str, Any] = {
        "target": spec.target,
        "model_type": "ebm",
        "features": [f.__dict__ for f in features],
        "dropped": dropped,
    }
    if not features or len(rows) < 2:
        out["reliability"] = {"verdict": "insufficient", "score": 0.0, "reasons": ["no usable features or observations"]}
        return out

    X, vocab = encode(rows, features, spec.time_col)
    y = np.array([float(r[spec.target]) for r in rows])
    groups = np.array([str(r[spec.group_col]) for r in rows])
    times = np.array([str(r[spec.time_col]) for r in rows])
    out["profile"] = profile(X, y, features, vocab, groups, times)
    X, features = _drop_collinear(X, features, dropped)
    out["features"] = [f.__dict__ for f in features]
    out["dropped"] = dropped
    cat_mask = np.array([f.kind == "categorical" for f in features])
    names = [f.name for f in features]

    reasons = []
    n_groups, n_periods = len(np.unique(groups)), len(np.unique(times))
    if len(rows) < MIN_ROWS:
        reasons.append(f"too few observations: {len(rows)} < {MIN_ROWS}")
    if n_groups < MIN_ENTITIES:
        reasons.append(f"too few deals: {n_groups} < {MIN_ENTITIES}")
    if n_periods < MIN_PERIODS:
        reasons.append(f"too few periods: {n_periods} < {MIN_PERIODS}")
    if float(np.std(y)) == 0:
        reasons.append("target does not vary")
    if reasons:
        out["reliability"] = {"verdict": "insufficient", "score": 0.0, "reasons": reasons}
        return out

    # Grouped CV: a deal never sits in train and test simultaneously.
    k = min(5, n_groups)
    oof_ebm, oof_lin = np.zeros_like(y), np.zeros_like(y)
    fold_importance = []
    rng = np.random.default_rng(seed)
    for train, test in GroupKFold(n_splits=k).split(X, y, groups):
        ebm = _EBM(features, vocab, seed).fit(X[train], y[train])
        lin = _Linear(cat_mask, [len(vocab.get(n, [])) for n in names]).fit(X[train], y[train])
        oof_ebm[test], oof_lin[test] = ebm.predict(X[test]), lin.predict(X[test])
        fold_importance.append(ebm.feature_importance(X[test]))

    r2_ebm, r2_lin = float(r2_score(y, oof_ebm)), float(r2_score(y, oof_lin))
    out["models"] = {
        "model_name": "EBM (Explainable Boosting Machine)",
        "cv_folds": k,
        "gradient_boosting_r2": r2_ebm,  # kept for prism-frontend compatibility
        "ebm_r2": r2_ebm,
        "linear_r2": r2_lin,
        "nonlinear_gain": r2_ebm - r2_lin,
    }

    final = _EBM(features, vocab, seed).fit(X, y)
    fi = np.vstack(fold_importance)
    mean_imp = fi.mean(axis=0)
    share = mean_imp / mean_imp.sum() if mean_imp.sum() > 0 else mean_imp
    fold_rank = [_rank_corr(fi[i], fi[j]) for i, j in combinations(range(len(fi)), 2)]

    # Out-of-fold hyperparameter sensitivity (never evaluated in-sample).
    gss = GroupShuffleSplit(n_splits=1, test_size=0.25, random_state=seed)
    tr_idx, val_idx = next(gss.split(X, y, groups))
    main_val = _EBM(features, vocab, seed).fit(X[tr_idx], y[tr_idx]).feature_importance(X[val_idx])
    alt_vals = [
        _EBM(features, vocab, seed + 1, max_bins=32, learning_rate=0.08, max_leaves=2).fit(X[tr_idx], y[tr_idx]).feature_importance(X[val_idx]),
        _EBM(features, vocab, seed + 2, max_bins=128, learning_rate=0.03, max_leaves=4).fit(X[tr_idx], y[tr_idx]).feature_importance(X[val_idx]),
    ]
    param_rank = [_rank_corr(main_val, a) for a in alt_vals]

    # Out-of-fold time-split stability (requires >= 4 periods so both halves have time variation).
    period_order = sorted(np.unique(times))
    time_rank = None
    if len(period_order) >= 4:
        mid = len(period_order) // 2
        early = np.isin(times, period_order[:mid])
        late = ~early
        if early.sum() >= 16 and late.sum() >= 16:
            early_groups, late_groups = groups[early], groups[late]
            if len(np.unique(early_groups)) >= 4 and len(np.unique(late_groups)) >= 4:
                et, ev = next(GroupShuffleSplit(n_splits=1, test_size=0.25, random_state=seed).split(X[early], y[early], early_groups))
                lt, lv = next(GroupShuffleSplit(n_splits=1, test_size=0.25, random_state=seed).split(X[late], y[late], late_groups))
                ie = _EBM(features, vocab, seed).fit(X[early][et], y[early][et]).feature_importance(X[early][ev])
                il = _EBM(features, vocab, seed).fit(X[late][lt], y[late][lt]).feature_importance(X[late][lv])
                time_rank = _rank_corr(ie, il)

    order = np.argsort(-mean_imp)
    top_k = min(3, len(order))
    out["importance"] = [
        {
            "feature": names[j],
            "label": labels.get(features[j].source, features[j].source),
            "kind": features[j].kind,
            "importance": float(mean_imp[j]),
            "share": float(share[j]),
            "fold_std": float(fi[:, j].std()),
            "rank": int(r + 1),
        }
        for r, j in enumerate(order)
    ]
    stability = {
        "fold_rank_corr": float(np.mean(fold_rank)) if fold_rank else None,
        "hyperparam_rank_corr": float(np.mean(param_rank)),
        "time_split_rank_corr": time_rank,
        "top3_consistency": float(np.mean([len(set(np.argsort(-f)[:top_k]) & set(order[:top_k])) / max(top_k, 1) for f in fi])),
    }
    out["stability"] = stability

    # Exact learned EBM main-effect shape functions f_j(x_j).
    global_exp = final.model.explain_global()
    shapes = []
    for j in [int(j) for j in order if not cat_mask[j]][:TOP_SHAPES]:
        grid, curve_vals = _ebm_shape_curve(final, global_exp, j, X[:, j])
        shape = classify_shape(grid, curve_vals, float(np.std(y)))
        shapes.append({
            "feature": names[j],
            "label": labels.get(features[j].source, features[j].source),
            "grid": grid.tolist(),
            "partial_dependence": curve_vals.tolist(),
            **shape,
        })
    out["shapes"] = shapes

    # Native EBM pairwise interactions with normalized strength index h and conditional effect.
    term_imp = np.asarray(final.model.term_importances(), dtype=float)
    main_imp_map = {tf[0]: float(term_imp[t_idx]) for t_idx, tf in enumerate(final.model.term_features_) if len(tf) == 1}
    sub = X[rng.choice(len(X), size=min(250, len(X)), replace=False)]
    inter = []
    for t_idx, tf in enumerate(final.model.term_features_):
        if len(tf) != 2:
            continue
        a, b = int(tf[0]), int(tf[1])
        val = float(term_imp[t_idx])
        denom = max(val + main_imp_map.get(a, 0.0) + main_imp_map.get(b, 0.0), 1e-12)
        h_strength = float(val / denom)
        # Prefer numeric feature as `a` for conditional effect readability.
        if cat_mask[a] and not cat_mask[b]:
            a, b = b, a
        entry: dict[str, Any] = {
            "features": [names[a], names[b]],
            "labels": [
                labels.get(features[a].source, features[a].source),
                labels.get(features[b].source, features[b].source),
            ],
            "h": round(h_strength, 4),
            "importance": round(val, 6),
        }
        if not cat_mask[a]:
            entry["conditional"] = _conditional_effect(final.predict, sub, a, b, bool(cat_mask[b]))
        inter.append(entry)
    inter.sort(key=lambda e: (-e["importance"], -e["h"]))
    out["interactions"] = inter[:TOP_INTERACT]

    # Exact additive local EBM explanations for the 3 largest-|target| observations in the last period.
    last_mask = times == period_order[-1]
    idx = np.where(last_mask)[0]
    idx = idx[np.argsort(-np.abs(y[idx]))][:3]
    local = []
    if len(idx) > 0:
        X_loc = X[idx]
        df_loc = _to_frame(X_loc, features, vocab)
        term_mat = np.asarray(final.model.eval_terms(df_loc), dtype=float)
        preds = final.predict(X_loc)
        intercept = float(final.model.intercept_)
        term_names = list(final.model.term_names_)
        for row_i, orig_i in enumerate(idx):
            scores = term_mat[row_i]
            top_terms = np.argsort(-np.abs(scores))[:8]
            shown = [{"feature": term_names[t], "value": float(scores[t])} for t in top_terms]
            pred_val = float(preds[row_i])
            local.append({
                "entity": groups[orig_i],
                "period": times[orig_i],
                "actual": float(y[orig_i]),
                "predicted": pred_val,
                "baseline": intercept,
                "contributions": shown,
                "unexplained": float(pred_val - intercept - sum(c["value"] for c in shown)),
            })
    out["local"] = local

    # Calibrated reliability verdict (compatible with prism-frontend badges: reliable/weak/unstable/unreliable).
    ranks = [v for v in (stability["fold_rank_corr"], stability["hyperparam_rank_corr"], time_rank) if v is not None]
    why = []
    if r2_ebm < WEAK_R2:
        verdict = "unreliable"
        why.append(f"low out-of-fold EBM R²: {r2_ebm:.2f} < {WEAK_R2}")
    elif r2_ebm < RELIABLE_R2:
        verdict = "weak"
        why.append(f"moderate out-of-fold EBM R²: {r2_ebm:.2f} < {RELIABLE_R2}")
    else:
        verdict = "reliable"

    if ranks and min(ranks) < STABLE_RANK:
        if verdict == "reliable":
            verdict = "unstable"
        why.append(f"unstable active-feature ranking: min ρ = {min(ranks):.2f} < {STABLE_RANK}")
    if stability["top3_consistency"] < TOP3_MIN:
        if verdict == "reliable":
            verdict = "unstable"
        why.append(f"inconsistent top-3 features across folds: {stability['top3_consistency']:.2f} < {TOP3_MIN}")

    out["reliability"] = {
        "verdict": verdict,
        "score": _model_reliability_score(r2_ebm, ranks, stability["top3_consistency"]),
        "reasons": why,
    }
    return out
