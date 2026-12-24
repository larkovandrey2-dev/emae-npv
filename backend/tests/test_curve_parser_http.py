import httpx

from factor_lab.adapters.curve_parser_http import CurveParserClient


class FakeService:
    def __init__(self, grid):
        self.grid = grid
        self.reads = 0
        self.has_grid_endpoint = True

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/api/v1/curves/grid":
            if not self.has_grid_endpoint:
                return httpx.Response(422, json={"code": "validation_error", "message": "date"})
            return httpx.Response(200, json={"tenors_years": self.grid})
        if path == "/api/v1/curves":
            return httpx.Response(200, json={"dates": ["2023-02-28"]})
        self.reads += 1
        tenors = [{"tenor_years": y, "base_rate": 0.08, "scenarios": []} for y in self.grid]
        return httpx.Response(200, json={"date": "2023-02-28", "tenors": tenors})


def client_of(service: FakeService) -> CurveParserClient:
    client = CurveParserClient("http://curves")
    client.client = httpx.Client(transport=httpx.MockTransport(service))
    return client


def test_cached_curve_is_read_again_after_the_grid_changes():
    service = FakeService([0.25, 1, 10])
    client = client_of(service)
    client.snapshot("2023-02-28")
    client.snapshot("2023-02-28")
    assert service.reads == 1

    service.grid = [0.5, 5]
    points = client.snapshot("2023-02-28").base.points
    assert [p.tenor_years for p in points] == [0.5, 5]
    assert service.reads == 2


def test_service_without_the_grid_endpoint_keeps_the_cache():
    service = FakeService([1, 10])
    service.has_grid_endpoint = False
    client = client_of(service)
    client.snapshot("2023-02-28")
    client.snapshot("2023-02-28")
    assert service.reads == 1
