"""HTTP API (FastAPI). Handlers map payloads to use cases; no business logic here."""

from __future__ import annotations

import csv
import io
import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, JSONResponse, Response
from starlette.concurrency import run_in_threadpool

from datetime import date

from ..application.analytics.panel import TARGETS
from ..application.evolution import EvolutionParams
from ..application.facts import build_facts
from ..application.generator import GeneratorParams, add_months
from ..application.pipeline import RunRequest
from ..config import Settings
from ..container import Container, build
from .schemas import DatasetCreate, DatasetEvolve, QuestionCreate, RunCreate

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
logging.getLogger("interpret").setLevel(logging.WARNING)
log = logging.getLogger(__name__)


def _warm(cont: Container) -> None:
    try:
        cont.deals.summary()
    except Exception as exc:  # the endpoint will report the error when asked
        log.warning("deal summary warm-up failed: %s", exc)


def create_app(container: Container | None = None) -> FastAPI:
    runner = ThreadPoolExecutor(max_workers=2, thread_name_prefix="run")

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.c = container or build(Settings.from_env())
        # the portfolio profile is one pass over the source; warm it up off the request path
        threading.Thread(target=_warm, args=(app.state.c,), daemon=True).start()
        yield
        runner.shutdown(wait=False, cancel_futures=True)

    app = FastAPI(title="Factor Lab: orchestrator and EC factor analysis", version="2.0.0", lifespan=lifespan)

    def c() -> Container:
        return app.state.c

    @app.get("/api/v1/health")
    def health():
        cont = c()
        services = {
            "database": cont.repository.ping(),
            "calculator": cont.calculator.health(),
            "curves": cont.curves.health(),
            "llm": cont.primary_explainer.available(),
        }
        return {"status": "ok" if all(v for k, v in services.items() if k != "llm") else "degraded",
                "services": services,
                "llm": {"provider": cont.primary_explainer.name, "model": cont.primary_explainer.model}}

    def source(dataset: str | None):
        try:
            return c().datasets.source(dataset)
        except LookupError as exc:
            raise HTTPException(404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(409, detail=str(exc)) from exc

    @app.get("/api/v1/deals")
    def deals(dataset: str | None = None):
        src = source(dataset)
        return {"source": src.describe(), "dataset": dataset or "default", **src.summary()}

    @app.get("/api/v1/generator/defaults")
    def generator_defaults():
        return GeneratorParams().to_dict()

    @app.get("/api/v1/evolution/defaults")
    def evolution_defaults():
        return EvolutionParams().to_dict()

    @app.get("/api/v1/prepayment")
    def prepayment_defaults():
        try:
            return c().calculator.prepayment_defaults()
        except Exception as exc:
            raise HTTPException(502, detail=f"calculator did not respond: {exc}") from exc

    @app.get("/api/v1/datasets")
    def list_datasets():
        return c().datasets.repo.list()

    @app.post("/api/v1/datasets", status_code=202)
    def create_dataset(body: DatasetCreate):
        params = GeneratorParams.from_dict(body.params)  # ValueError -> 422
        name = body.name.strip() or f"Synthetic, {params.rows:,} deals"
        return c().datasets.start(name, params)

    @app.post("/api/v1/datasets/{dataset_id}/evolve", status_code=202)
    def evolve_dataset(dataset_id: str, body: DatasetEvolve):
        params = EvolutionParams.from_dict(body.params)  # ValueError -> 422
        base_id = None if dataset_id in ("", "default") else dataset_id
        # Validate base dataset exists and is ready before scheduling.
        source(base_id)
        label = body.name.strip() or f"Evolved +{params.months}M"
        return c().datasets.start_evolution(label, base_id, params)

    def _dataset(dataset_id: str) -> dict:
        record = c().datasets.repo.get(dataset_id)
        if not record:
            raise HTTPException(404, detail="dataset not found")
        return record

    @app.get("/api/v1/datasets/{dataset_id}")
    def get_dataset(dataset_id: str):
        return _dataset(dataset_id)

    @app.delete("/api/v1/datasets/{dataset_id}", status_code=204)
    def delete_dataset(dataset_id: str):
        record = _dataset(dataset_id)
        if record["status"] == "running":
            raise HTTPException(409, detail="dataset is still being generated")
        c().datasets.repo.delete(dataset_id)
        c().datasets.forget(dataset_id)
        return Response(status_code=204)

    @app.get("/api/v1/datasets/{dataset_id}/download")
    def download_dataset(dataset_id: str):
        record = _dataset(dataset_id)
        if record["status"] != "done":
            raise HTTPException(409, detail="dataset is not ready")
        return FileResponse(record["path"], media_type="text/csv; charset=utf-8",
                            filename=f"deals-{dataset_id[:8]}.csv")

    @app.get("/api/v1/targets")
    def targets():
        return [{"id": k, "label": v} for k, v in TARGETS.items()]

    @app.post("/api/v1/runs", status_code=202)
    def create_run(body: RunCreate):
        cont = c()
        req = RunRequest(
            start=body.start.isoformat() if body.start else None,
            end=body.end.isoformat() if body.end else None,
            frequency=body.frequency,
            dates=[d.isoformat() for d in body.dates],
            target=body.target,
            explain=body.explain,
            dataset=None if body.dataset in (None, "", "default") else body.dataset,
            dataset_after=None if body.dataset_after in (None, "") else body.dataset_after,
            evolve_months=body.evolve_months,
            evolution_params=body.evolution_params,
            split_curve=body.split_curve,
            prepayment=body.prepayment,
            prepayment_rates=body.prepayment_rates,
        )
        src = source(req.dataset)
        report_dates = src.summary()["report_dates"]
        if not report_dates:
            raise HTTPException(422, detail="no deals in the source")
        report = report_dates[0]
        src_after = None
        if req.dataset_after is not None:
            src_after = source(req.dataset_after)
            after_dates = src_after.summary()["report_dates"]
            if not after_dates:
                raise HTTPException(422, detail="no deals in dataset_after")
            if after_dates[0] <= report:
                raise HTTPException(422, detail=f"dataset_after report date {after_dates[0]} must be after {report}")
            req_periods = [report, after_dates[0]]
        elif req.evolve_months is not None:
            evo_params = EvolutionParams.from_dict({**req.evolution_params, "months": req.evolve_months})
            target_d = evo_params.target_date or add_months(date.fromisoformat(report), evo_params.months).isoformat()
            req_periods = [report, target_d]
        else:
            try:
                req_periods = cont.pipeline.periods(req, report)
            except ValueError as exc:
                raise HTTPException(422, detail=str(exc)) from exc
        run_id = cont.repository.create({**req.to_dict(), "periods": req_periods})
        runner.submit(cont.pipeline.run, run_id, req, src, src_after)
        return {"id": run_id, "status": "running", "periods": req_periods}

    @app.get("/api/v1/runs")
    def list_runs(limit: int = 50):
        return c().repository.list(min(max(limit, 1), 200))

    def _run(run_id: str) -> dict:
        run = c().repository.get(run_id)
        if not run:
            raise HTTPException(404, detail="run not found")
        return run

    @app.get("/api/v1/runs/{run_id}")
    def get_run(run_id: str):
        run = _run(run_id)
        run["explanations"] = c().repository.explanations(run_id)
        return run

    @app.delete("/api/v1/runs/{run_id}", status_code=204)
    def delete_run(run_id: str):
        run = _run(run_id)
        if run["status"] == "running":
            raise HTTPException(409, detail="run is still in progress")
        c().repository.delete(run_id)
        return Response(status_code=204)

    @app.get("/api/v1/runs/{run_id}/facts")
    def run_facts(run_id: str):
        run = _run(run_id)
        if run["status"] != "done":
            raise HTTPException(409, detail="run is not finished")
        return build_facts(run["result"])["facts"]

    @app.get("/api/v1/runs/{run_id}/deal-diff")
    def run_deal_diff(run_id: str):
        run = _run(run_id)
        if run["status"] != "done":
            raise HTTPException(409, detail="run is not finished")
        diff = (run.get("result") or {}).get("deal_diff")
        if not diff:
            raise HTTPException(404, detail="deal diff is only available for two-portfolio runs")
        return diff

    @app.post("/api/v1/runs/{run_id}/explanations")
    async def ask(run_id: str, body: QuestionCreate):
        run = _run(run_id)
        if run["status"] != "done":
            raise HTTPException(409, detail="run is not finished")
        return await run_in_threadpool(c().explain.explain, run_id, run["result"], body.question)

    @app.get("/api/v1/runs/{run_id}/export.csv")
    def export(run_id: str):
        run = _run(run_id)
        if run["status"] != "done":
            raise HTTPException(409, detail="run is not finished")
        res = run["result"]
        out = io.StringIO()
        w = csv.writer(out, delimiter=";")
        scen = res["scenarios"]
        w.writerow(["period", "curve_date", "deals", "npv_base", "ec", "worst_scenario", *[f"dnpv_{s}" for s in scen]])
        for p in res["periods"]:
            w.writerow([p["date"], p["curve_date"], p["deals"], f"{p['npv_base']:.2f}", f"{p['ec']:.2f}",
                        p["worst_scenario"], *[f"{p['dnpv'][s]:.2f}" for s in scen]])
        w.writerow([])
        w.writerow(["factor", "ec_shapley", "ec_one_at_a_time", "npv_shapley", "npv_one_at_a_time"])
        m = res["decomposition"]["metrics"]
        for a, b in zip(m["ec"]["contributions"], m["npv_base"]["contributions"]):
            w.writerow([a["factor"], f"{a['shapley']:.2f}", f"{a['one_at_a_time']:.2f}",
                        f"{b['shapley']:.2f}", f"{b['one_at_a_time']:.2f}"])
        w.writerow(["TOTAL_CHANGE", f"{m['ec']['change']:.2f}", f"{m['ec']['linear_baseline']['sum']:.2f}",
                    f"{m['npv_base']['change']:.2f}", f"{m['npv_base']['linear_baseline']['sum']:.2f}"])
        w.writerow(["RESIDUAL", f"{m['ec']['residual']:.2f}", f"{m['ec']['linear_baseline']['residual']:.2f}",
                    f"{m['npv_base']['residual']:.2f}", f"{m['npv_base']['linear_baseline']['residual']:.2f}"])

        ec_inter = m["ec"].get("interactions") or []
        npv_inter = {tuple(i["factors"]): i["value"] for i in (m["npv_base"].get("interactions") or [])}
        if ec_inter:
            w.writerow([])
            w.writerow(["interaction_pair", "ec_interaction", "npv_interaction"])
            for it in ec_inter[:10]:
                pair = tuple(it["factors"])
                w.writerow([f"{pair[0]} x {pair[1]}", f"{it['value']:.2f}", f"{npv_inter.get(pair, 0.0):.2f}"])

        diff = res.get("deal_diff")
        if diff:
            w.writerow([])
            w.writerow(["deal_diff_metric", "value"])
            for k, v in diff.get("summary", {}).items():
                w.writerow([k, f"{v:.2f}" if isinstance(v, float) else str(v)])
        return Response(out.getvalue().encode("utf-8-sig"), media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="ec-factor-{run_id[:8]}.csv"'})

    @app.exception_handler(ValueError)
    async def value_error(_, exc: ValueError):
        return JSONResponse(status_code=422, content={"detail": str(exc)})

    return app


app = create_app()
