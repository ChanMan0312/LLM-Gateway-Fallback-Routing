"""The admin API's bearer token, and the /docs 'Authorize' button that depends on how it is declared."""
import httpx

from app.config import Settings
from app.main import app


class FakePool:
    async def fetch(self, *a, **k): return []


def client(token="s3cret"):
    app.state.settings = Settings(admin_token=token)
    app.state.pool = FakePool()
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gw")


async def test_openapi_declares_a_bearer_scheme_so_swagger_shows_the_authorize_button():
    async with client() as c:
        spec = (await c.get("/openapi.json")).json()
    schemes = spec["components"]["securitySchemes"]
    assert any(v["type"] == "http" and v["scheme"] == "bearer" for v in schemes.values())
    admin_ops = [op for path, item in spec["paths"].items() if path.startswith("/admin") for op in item.values()]
    assert admin_ops and all(op.get("security") for op in admin_ops)              # every admin call carries the lock icon
    assert not any(op.get("security") for path, item in spec["paths"].items() if path.startswith("/v1") for op in item.values())


async def test_missing_wrong_and_correct_tokens():
    async with client() as c:
        none = await c.get("/admin/budgets")
        wrong = await c.get("/admin/budgets", headers={"authorization": "Bearer nope"})
        basic = await c.get("/admin/budgets", headers={"authorization": "Basic s3cret"})
        ok = await c.get("/admin/budgets", headers={"authorization": "Bearer s3cret"})
        lower = await c.get("/admin/budgets", headers={"authorization": "bearer s3cret"})
    assert (none.status_code, wrong.status_code, basic.status_code) == (401, 401, 401)
    assert none.headers["www-authenticate"] == "Bearer"
    assert ok.status_code == 200 and lower.status_code == 200 and ok.json() == []


async def test_admin_api_is_disabled_when_no_token_is_configured():
    async with client(token=None) as c:
        r = await c.get("/admin/budgets", headers={"authorization": "Bearer anything"})
    assert r.status_code == 503 and "ADMIN_TOKEN" in r.json()["detail"]
