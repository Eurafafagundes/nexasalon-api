import uuid
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from nexasalon_api.models.auth import RefreshToken


def get_by_hash(session: Session, token_hash: str) -> RefreshToken | None:
    stmt = select(RefreshToken).where(RefreshToken.token_hash == token_hash)
    return session.scalars(stmt).first()


def get_by_hash_for_update(session: Session, token_hash: str) -> RefreshToken | None:
    """Busca com lock de linha (`FOR UPDATE`) — serializa chamadas de
    `refresh` concorrentes que apresentem o MESMO refresh token (a causa
    raiz dos logouts prematuros: duas abas/requisições expirando o
    access token quase ao mesmo tempo, sem mutex/lock no frontend). A
    segunda chamada bloqueia até a primeira cometer a rotação; ao
    destravar, já vê o token revogado e cai na janela de graça de reuso
    em `services/auth.py::refresh`, em vez de uma corrida real contra o
    próprio banco."""
    stmt = select(RefreshToken).where(RefreshToken.token_hash == token_hash).with_for_update()
    return session.scalars(stmt).first()


def get_by_id_for_update(session: Session, token_id: uuid.UUID) -> RefreshToken | None:
    """Busca com lock de linha (`FOR UPDATE`) — usada para andar a
    cadeia `replaced_by_id` até a ponta válida durante a janela de
    graça de reuso em `services/auth.py::refresh`, evitando uma corrida
    nova dentro da própria correção de corrida (duas requisições
    simultâneas seguindo a mesma cadeia não podem rotacionar a partir
    do mesmo nó)."""
    stmt = select(RefreshToken).where(RefreshToken.id == token_id).with_for_update()
    return session.scalars(stmt).first()


def create(
    session: Session,
    *,
    user_id: uuid.UUID,
    organization_id: uuid.UUID,
    membership_id: uuid.UUID,
    token_hash: str,
    issued_at: datetime,
    expires_at: datetime,
    session_started_at: datetime,
    last_used_at: datetime,
) -> RefreshToken:
    token = RefreshToken(
        user_id=user_id,
        organization_id=organization_id,
        membership_id=membership_id,
        token_hash=token_hash,
        issued_at=issued_at,
        expires_at=expires_at,
        session_started_at=session_started_at,
        last_used_at=last_used_at,
    )
    session.add(token)
    session.flush()
    return token


def revoke(session: Session, token: RefreshToken, revoked_at: datetime) -> RefreshToken:
    token.revoked_at = revoked_at
    session.flush()
    return token


def mark_rotated(
    session: Session, old_token: RefreshToken, new_token: RefreshToken, revoked_at: datetime
) -> None:
    old_token.revoked_at = revoked_at
    old_token.replaced_by_id = new_token.id
    session.flush()


def revoke_all_for_user(session: Session, user_id: uuid.UUID, revoked_at: datetime) -> int:
    """Revoga TODOS os refresh tokens ativos do usuário, em TODAS as
    cadeias de sessão — reservado pra eventos que de fato justificam
    isso (ex.: desativação de membership, `services/user_management.py`).

    NUNCA usar isto como resposta a reuse detection (token já rotacionado
    reapresentado) — isso pune todos os dispositivos/abas de um usuário
    por um problema numa única cadeia (rodada "logout indevido",
    incidente real em produção: 1 usuário, 20 eventos, 137 sessões
    destruídas juntas em 7 dias). Ver `revoke_chain` pra esse caso."""
    stmt = select(RefreshToken).where(
        RefreshToken.user_id == user_id, RefreshToken.revoked_at.is_(None)
    )
    tokens = list(session.scalars(stmt).all())
    for token in tokens:
        token.revoked_at = revoked_at
    session.flush()
    return len(tokens)


def revoke_chain(
    session: Session, user_id: uuid.UUID, session_started_at: datetime, revoked_at: datetime
) -> int:
    """Revoga só os refresh tokens ativos de UMA cadeia de sessão
    (`session_started_at` identifica a cadeia — nunca muda entre
    rotações, ver docstring de `models/auth.py::RefreshToken`). Resposta
    correta a reuse detection: mata a cadeia comprometida/atrasada,
    preserva qualquer outra sessão/dispositivo do mesmo usuário."""
    stmt = select(RefreshToken).where(
        RefreshToken.user_id == user_id,
        RefreshToken.session_started_at == session_started_at,
        RefreshToken.revoked_at.is_(None),
    )
    tokens = list(session.scalars(stmt).all())
    for token in tokens:
        token.revoked_at = revoked_at
    session.flush()
    return len(tokens)
