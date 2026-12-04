import logging
import uuid
from datetime import datetime

from sqlalchemy import delete as sa_delete
from sqlalchemy.orm import Session

from nexasalon_api.core.db import SessionLocal
from nexasalon_api.models.auth_event import AuthEvent

logger = logging.getLogger(__name__)


def create(
    session: Session,
    *,
    event_type: str,
    user_id: uuid.UUID | None = None,
    organization_id: uuid.UUID | None = None,
    refresh_token_id: uuid.UUID | None = None,
    correlation_id: str | None = None,
    detail: str | None = None,
) -> AuthEvent:
    """Grava na MESMA `session`/transação de quem chama — só usar em
    teste (que já quer ler de volta na mesma sessão) ou em código que já
    tenha avaliado o risco. Qualquer chamador do fluxo real de
    autenticação deve usar `record_safe` abaixo, nunca esta função
    direto: uma falha AQUI propagaria e abortaria a transação inteira
    (no Postgres, um statement que falha deixa toda a transação em
    estado "aborted" até o fim do bloco — mesmo um commit posterior do
    trabalho REAL falharia). Append-only — ver docstring de
    `models/auth_event.py::AuthEvent`. NUNCA chamar com `detail`
    contendo senha/token/cookie/connection string (mesma regra de
    `core/logging.py`)."""
    event = AuthEvent(
        event_type=event_type,
        user_id=user_id,
        organization_id=organization_id,
        refresh_token_id=refresh_token_id,
        correlation_id=correlation_id,
        detail=detail,
    )
    session.add(event)
    session.flush()
    return event


def record_safe(
    *,
    event_type: str,
    user_id: uuid.UUID | None = None,
    organization_id: uuid.UUID | None = None,
    refresh_token_id: uuid.UUID | None = None,
    correlation_id: str | None = None,
    detail: str | None = None,
) -> None:
    """Telemetria é diagnóstico, nunca pode ser parte crítica do fluxo
    de autenticação — rodada "logout indevido": uma falha ao gravar NÃO
    PODE quebrar login/refresh/logout de verdade. Por isso:

    1. Sessão/transação PRÓPRIA, independente da do chamador — nunca
       compartilha a transação do fluxo real (ver docstring de
       `create` acima pra entender por que isso é obrigatório, não só
       uma preferência de estilo).
    2. Qualquer exceção é capturada e só LOGADA (nunca repropagada) —
       quem chama nunca precisa de try/except próprio.

    Chamado DEPOIS que a decisão/mutação real já foi commitada (ou já
    está definitivamente perdida, no caminho de erro) — nunca antes,
    pra nunca registrar "sucesso" antes de ele ser durável."""
    try:
        with SessionLocal() as session:
            create(
                session,
                event_type=event_type,
                user_id=user_id,
                organization_id=organization_id,
                refresh_token_id=refresh_token_id,
                correlation_id=correlation_id,
                detail=detail,
            )
            session.commit()
    except Exception:
        logger.exception("Falha ao gravar auth_event (nao afeta o fluxo de autenticacao): event_type=%s", event_type)


def purge_older_than(session: Session, cutoff: datetime) -> int:
    """Retenção — `services/auth.py::purge_auth_events_older_than`
    decide o `cutoff` real a partir de `settings.auth_events_retention_days`
    (mesmo padrão de `public_page_event_repo.purge_older_than`). Devolve
    a contagem de linhas removidas (verificável em teste e em log de
    execução manual)."""
    stmt = sa_delete(AuthEvent).where(AuthEvent.occurred_at < cutoff)
    result = session.execute(stmt)
    session.flush()
    return result.rowcount or 0  # type: ignore[attr-defined]
