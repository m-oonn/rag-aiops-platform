"""两种斜杠形态都要直接命中，不能靠 307 跳转。

2026-12-01 现场问题：`/api/v1/assistants` 被 FastAPI 307 重定向到
`/api/v1/assistants/`。浏览器跨源跟随重定向时会丢掉 `Authorization` 头，
于是同一个请求从「有身份」变成 `401 {"detail":"Not authenticated"}`。
前端走同源相对路径时看不出来，任何直连后端的调用方都会踩。
"""
from fastapi import APIRouter, FastAPI, Header
from fastapi.testclient import TestClient

from src.api.routing import add_slash_aliases


def _app(prefix: str) -> FastAPI:
    """模拟集合路由的真实形态：router 里写 `/`，斜杠来自 include_router 的 prefix。"""
    router = APIRouter()

    @router.get("/")
    async def listed(authorization: str = Header("")):
        return {"authorization": authorization}

    @router.get("/{item_id}")
    async def detail(item_id: int):
        return {"item_id": item_id}

    app = FastAPI()
    app.include_router(router, prefix=prefix)
    add_slash_aliases(app)
    return app


def test_collection_route_answers_with_and_without_trailing_slash():
    app = _app("/api/v1/items")

    with TestClient(app, follow_redirects=False) as client:
        without = client.get("/api/v1/items")
        with_slash = client.get("/api/v1/items/")

    assert without.status_code == 200
    assert with_slash.status_code == 200


def test_slash_alias_keeps_authorization_header_on_the_wire():
    """别名不应该经过重定向：请求头必须原样到达处理函数。"""
    app = _app("/api/v1/items")

    with TestClient(app, follow_redirects=False) as client:
        response = client.get("/api/v1/items", headers={"Authorization": "Bearer token"})

    assert response.status_code == 200
    assert response.json()["authorization"] == "Bearer token"


def test_slash_aliases_are_hidden_from_openapi():
    app = _app("/api/v1/items")

    paths = app.openapi()["paths"]

    # 别名的 operationId 带后缀，靠它判断而不是靠路径（原始路由本来就是带斜杠的）。
    operation_ids = {
        operation.get("operationId", "")
        for item in paths.values()
        for operation in item.values()
        if isinstance(operation, dict)
    }
    assert not any(op.endswith("_slash_alias") for op in operation_ids), sorted(operation_ids)


def test_alias_does_not_shadow_the_detail_route():
    app = _app("/api/v1/items")

    with TestClient(app) as client:
        assert client.get("/api/v1/items/7").json() == {"item_id": 7}


def test_every_method_on_a_collection_path_gets_its_own_alias():
    """同一路径上挂多个方法时，每个方法都要有自己的别名。

    第一版按路径去重，导致 `/assistants` 只有 POST 补上了别名，GET 仍然
    405 —— 真实的集合路由几乎都是「列表 GET + 新建 POST」这种形态，所以
    这个用例锁的是「按路径+方法成对补齐」而不是「按路径补齐」。
    """
    router = APIRouter()

    @router.get("/")
    async def listed():
        return {"method": "GET"}

    @router.post("/")
    async def created():
        return {"method": "POST"}

    app = FastAPI()
    app.include_router(router, prefix="/api/v1/things")
    add_slash_aliases(app)

    with TestClient(app, follow_redirects=False) as client:
        assert client.get("/api/v1/things").json() == {"method": "GET"}
        assert client.post("/api/v1/things").json() == {"method": "POST"}
        assert client.get("/api/v1/things/").json() == {"method": "GET"}
        assert client.post("/api/v1/things/").json() == {"method": "POST"}
