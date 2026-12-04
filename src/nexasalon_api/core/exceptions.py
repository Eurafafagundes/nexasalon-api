"""Exceções de domínio e tratamento padronizado de erros.

Toda resposta de erro da API segue o mesmo formato:

    {"error": {"type": "not_found", "message": "...", "details": null}}

Rotas e a camada de serviço levantam as exceções de domínio abaixo — elas
nunca formatam a resposta HTTP diretamente. Os handlers registrados em
`main.py` fazem essa tradução num único lugar.
"""
from typing import Any


class DomainError(Exception):
    """Base de todas as exceções de domínio da aplicação."""

    status_code = 500
    error_type = "internal_error"

    def __init__(self, message: str, details: Any = None) -> None:
        self.message = message
        self.details = details
        super().__init__(message)


class NotFoundError(DomainError):
    status_code = 404
    error_type = "not_found"


class ConflictError(DomainError):
    status_code = 409
    error_type = "conflict"


class ValidationDomainError(DomainError):
    """Erro de regra de negócio (não confundir com validação de schema do
    Pydantic, que o próprio FastAPI já trata)."""

    status_code = 422
    error_type = "validation_error"


class UnauthorizedError(DomainError):
    """Credenciais ausentes, inválidas, expiradas ou token revogado —
    quem está pedindo não está autenticado."""

    status_code = 401
    error_type = "unauthorized"


class ForbiddenError(DomainError):
    """Autenticado, mas sem a permissão/role necessária para a ação —
    ou membership inativa/removida na organização atual."""

    status_code = 403
    error_type = "forbidden"


# Subtipos de UnauthorizedError/ForbiddenError específicos pra
# `services/auth.py::refresh` (rodada "logout indevido") — mesmo status
# HTTP de sempre, só um `error_type` distinto por `type`. Sem isso, o
# frontend não tinha como diferenciar "falha transitória" de "sessão de
# fato morta" sem comparar string de mensagem (frágil, muda com i18n).
# NUNCA tratar como transitório/retentável — ver `client.ts::isTransientError`.
class RefreshTokenInvalidError(UnauthorizedError):
    """Cookie de refresh ausente, ou token que nunca existiu/garbage —
    nunca houve sessão válida pra recuperar."""

    error_type = "refresh_token_invalid"


class SessionExpiredInactivityError(UnauthorizedError):
    """Última atividade há mais de `refresh_token_inactivity_hours`."""

    error_type = "session_expired_inactivity"


class SessionExpiredAbsoluteError(UnauthorizedError):
    """Sessão atingiu o limite absoluto de `refresh_token_ttl_days` desde
    o login original — nunca se estende, mesmo com atividade contínua."""

    error_type = "session_expired_absolute"


class SessionRevokedError(UnauthorizedError):
    """Reuso de um refresh token já rotacionado, fora da janela de graça
    — a CADEIA de sessão foi revogada por segurança (ver
    `repositories/refresh_token_repo.py::revoke_chain`)."""

    error_type = "session_revoked"


class MembershipInvalidError(ForbiddenError):
    """Membership removida/inativa associada ao refresh token
    apresentado — acesso revogado, nunca contornável por retry."""

    error_type = "membership_invalid"


class CsrfRequiredError(ForbiddenError):
    """Header de proteção CSRF ausente em `/auth/refresh`/`/auth/logout`
    — nunca deveria acontecer numa chamada legítima do frontend; tratado
    como terminal, nunca retentado."""

    error_type = "csrf_required"


class TooManyRequestsError(DomainError):
    """Limite de tentativas excedido num endpoint sensível (login,
    refresh, seleção de organização) — ver `core/rate_limit.py`."""

    status_code = 429
    error_type = "rate_limited"


class PublicSignupDisabledError(DomainError):
    """Feature flag `NEXASALON_PUBLIC_SIGNUP_ENABLED=false` — cadastro
    público temporariamente fechado (fase de testes), decisão de
    produto, não uma falha técnica (por isso 403, não 503 — a
    dependência não está indisponível, o servidor está recusando de
    propósito). Nunca aplicado a login, convite de funcionário ou
    qualquer outra rota autenticada."""

    status_code = 403
    error_type = "public_signup_disabled"


class ServiceUnavailableError(DomainError):
    """Dependência externa opcional não configurada neste ambiente —
    ex.: upload de logo (Etapa D) quando nenhum storage foi
    configurado. Diferente de `ValidationDomainError`: não é o cliente
    que errou o payload, é o ambiente que não tem o recurso ligado."""

    status_code = 503
    error_type = "service_unavailable"
