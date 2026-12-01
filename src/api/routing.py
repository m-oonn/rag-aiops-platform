"""两种斜杠形态都要直接命中，不能靠 307 跳转。

2026-12-01 现场问题：`/api/v1/assistants` 被 FastAPI 307 重定向到
`/api/v1/assistants/`。浏览器跨源跟随重定向时会丢掉 `Authorization` 头，
于是同一个请求从「有身份」变成 `401 {"detail":"Not authenticated"}`。
前端走同源相对路径时看不出来，任何直连后端的调用方都会踩。

这不是某一个路由写错，而是「集合路由只注册了一种斜杠形态」这一类问题。
所以不逐个改装饰器，而是在挂载完成后按最终路径统一补齐另一种形态。

注意必须挂在 app 上而不是 router 上：集合路由在 router 里通常写成 `/`，
真正带斜杠的那一段来自 `include_router(prefix=...)`，只有拿到最终路径才补得对。

按「路径 + 方法」成对补齐，不能按路径去重：同一个路径上常同时挂 GET 和
POST（例如 `/assistants/` 的列表与新建），按路径去重会让第二个方法永远
拿不到别名，表现为 GET 仍然 405/307。
"""
from fastapi import FastAPI
from fastapi.routing import APIRoute

_PRESERVED = (
    "response_model",
    "status_code",
    "tags",
    "dependencies",
    "summary",
    "description",
    "response_description",
    "responses",
    "deprecated",
)


def add_slash_aliases(app: FastAPI) -> None:
    """给每个路由补一个另一种斜杠形态的别名（不进 OpenAPI）。"""
    taken = {
        (route.path, method)
        for route in app.routes
        for method in (getattr(route, "methods", None) or ())
    }
    for route in list(app.routes):
        if not isinstance(route, APIRoute):
            continue
        path = route.path
        alias = path.rstrip("/") if path.endswith("/") else path + "/"
        if alias == path or not alias:
            continue
        options = {name: getattr(route, name) for name in _PRESERVED if hasattr(route, name)}
        for method in sorted(
            m for m in (route.methods or set()) if m not in {"HEAD", "OPTIONS"}
        ):
            if (alias, method) in taken:
                continue
            app.router.add_api_route(
                alias,
                route.endpoint,
                methods=[method],
                include_in_schema=False,
                name=f"{route.name}_slash_alias_{method.lower()}",
                **options,
            )
            taken.add((alias, method))
