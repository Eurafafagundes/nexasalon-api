import uuid
from datetime import datetime

from sqlalchemy import BigInteger, ForeignKey, String, func
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base


class AuthEvent(Base):
    """Telemetria estruturada de autenticação (rodada "logout indevido")
    — append-only, mesmo padrão de `AuditLog` (BigInteger sequencial, sem
    `updated_at`, sem UPDATE/DELETE pela aplicação). Existe pra permitir
    diagnosticar PELO BANCO qual foi o motivo exato de cada desfecho de
    login/refresh/logout, sem depender do log stream do Render (que esta
    sessão não conseguiu acessar — ver auditoria anterior).

    `event_type` é um `String` livre, não um enum Postgres — mesmo
    raciocínio já documentado em `AuditLog.new_values["change_type"]`:
    o vocabulário de eventos cresce com o tempo, e um enum do banco
    exigiria uma migration só pra adicionar um valor novo. O catálogo
    atual (ver `services/auth.py`): `login_success`,
    `login_denied_credentials`, `refresh_success`,
    `refresh_denied_inactivity`, `refresh_denied_absolute`,
    `refresh_reuse_benign`, `refresh_reuse_chain_revoked`,
    `refresh_token_invalid`, `membership_invalid`, `logout`,
    `membership_revoked_sessions`.

    REGRA ABSOLUTA (mesma de `core/logging.py`): `detail` NUNCA guarda
    senha, JWT, cookie de refresh ou qualquer segredo — só texto curto
    e não sensível (ex.: nome de uma validação que falhou)."""

    __tablename__ = "auth_events"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    occurred_at: Mapped[datetime] = mapped_column(server_default=func.now(), nullable=False)
    event_type: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    # Nullable: muitos desfechos (token ausente/garbage, CSRF ausente)
    # nunca chegam a resolver um usuário/organização real.
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), index=True
    )
    organization_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("organizations.id", ondelete="SET NULL")
    )
    # Qual LINHA de `refresh_tokens` — nunca o token bruto nem o hash.
    refresh_token_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("refresh_tokens.id", ondelete="SET NULL")
    )
    # `X-Request-Id` do request (middleware já existente em `main.py`) —
    # correlaciona múltiplas tentativas (retries) da MESMA chamada
    # lógica do frontend sem precisar inventar outro mecanismo.
    correlation_id: Mapped[str | None] = mapped_column(String(64))
    detail: Mapped[str | None] = mapped_column(String(255))
