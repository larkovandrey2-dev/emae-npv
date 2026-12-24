"""Tests for the dataset service: the stored size of a portfolio is the number of deals in its file."""

from factor_lab.adapters.deal_source import CsvFileDealSource
from factor_lab.application.datasets import DatasetService
from factor_lab.application.evolution import EvolutionParams
from factor_lab.application.generator import GeneratorParams, generate


class _Repo:
    def __init__(self, folder):
        self.folder = folder
        self.records = {}

    def interrupted(self):
        pass

    def path_for(self, dataset_id):
        return self.folder / f"{dataset_id}.csv"

    def create(self, name, rows, params):
        did = f"d{len(self.records) + 1}"
        self.records[did] = {"id": did, "name": name, "status": "running", "rows": rows, "written": 0,
                             "size_bytes": None, "params": params, "path": str(self.path_for(did)), "error": None}
        return dict(self.records[did])

    def progress(self, dataset_id, written):
        self.records[dataset_id]["written"] = written

    def complete(self, dataset_id, rows, size):
        self.records[dataset_id].update(status="done", rows=rows, written=rows, size_bytes=size)

    def fail(self, dataset_id, error):
        self.records[dataset_id].update(status="failed", error=error)

    def get(self, dataset_id):
        return self.records.get(dataset_id)


def _service(tmp_path):
    base = tmp_path / "base.csv"
    generate(GeneratorParams(rows=200, report_date="2022-08-31", seed=11), base, workers=1)
    return DatasetService(_Repo(tmp_path), CsvFileDealSource(str(base)), CsvFileDealSource)


def _finished(service, record):
    service._pool.shutdown(wait=True)
    out = service.repo.get(record["id"])
    assert out["status"] == "done", out["error"]
    return out, len(CsvFileDealSource(out["path"]).load())


def test_evolved_dataset_is_stored_with_its_own_size(tmp_path):
    service = _service(tmp_path)
    params = EvolutionParams(months=6, close_share=0.10, new_share=0.02, seed=7)
    out, in_file = _finished(service, service.start_evolution("P2", None, params))
    assert in_file != 200  # otherwise the base size would pass too
    assert out["rows"] == out["written"] == in_file


def test_generated_dataset_is_stored_with_the_requested_size(tmp_path):
    service = _service(tmp_path)
    out, in_file = _finished(service, service.start("P1", GeneratorParams(rows=150, seed=3)))
    assert out["rows"] == out["written"] == in_file == 150
