"""Incidente real de produção (05/12) — `authApi.refresh` manda o
header `X-Request-Id` em TODA chamada de `/auth/refresh` desde a
rodada "logout indevido" (ver `auth-context.tsx::refreshWithRetry` no
frontend), mas o `CORSMiddleware` nunca incluiu esse header em
`allow_headers`. O browser rejeita o PREFLIGHT inteiro com 400
"Disallowed CORS headers" quando algum header pedido não está
autorizado — a requisição real de refresh nunca chega a saber do 401/
429/5xx nenhum, simplesmente nunca sai do navegador. Reproduzido
contra produção antes da correção; estes testes garantem que o
header nunca seja removido de novo sem que alguém note."""
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.cors import CORSMiddleware
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.testclient import TestClient as StarletteTestClient

from nexasalon_api.main import app


def _real_cors_kwargs() -> dict:
    cors = next(m for m in app.user_middleware if m.cls is CORSMiddleware)
    return cors.kwargs


def test_cors_allow_headers_inclui_x_request_id():
    """Checagem estrutural, independente de `.env`/ambiente: confirma
    direto na configuração real do app que `X-Request-Id` está
    autorizado — sem isto, ninguém notaria a remoção até o próximo
    incidente de produção."""
    assert "X-Request-Id" in _real_cors_kwargs()["allow_headers"]


def test_preflight_real_de_refresh_com_x_request_id_e_aceito():
    """Reproduz o preflight OPTIONS real que o browser manda antes de
    `POST /api/v1/auth/refresh` — mesma lista de headers que
    `authApi.refresh` envia de verdade (Authorization, Content-Type,
    X-NexaSalon-Csrf, X-Request-Id). Monta um app isolado com a MESMA
    config de CORS do app real (lida dinamicamente, nunca hardcoded —
    se a lista mudar em `main.py`, este teste acompanha), mas com uma
    origin controlada, pra não depender de `NEXASALON_CORS_ALLOWED_ORIGINS`
    do ambiente (vazio em CI, só configurado no `.env` local)."""

    async def _ok(request):
        return JSONResponse({"ok": True})

    cors_kwargs = dict(_real_cors_kwargs())
    cors_kwargs["allow_origins"] = ["https://nexasalon.com.br"]

    isolated_app = Starlette(
        routes=[Route("/api/v1/auth/refresh", _ok, methods=["POST"])],
        middleware=[Middleware(CORSMiddleware, **cors_kwargs)],
    )

    with StarletteTestClient(isolated_app) as client:
        preflight = client.options(
            "/api/v1/auth/refresh",
            headers={
                "Origin": "https://nexasalon.com.br",
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "authorization,content-type,x-nexasalon-csrf,x-request-id",
            },
        )

    assert preflight.status_code == 200
    allowed = preflight.headers["access-control-allow-headers"].lower()
    assert "x-request-id" in allowed
