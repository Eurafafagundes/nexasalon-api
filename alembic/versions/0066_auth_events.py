"""Telemetria estruturada de autenticação (auth_events)

Contexto: a rodada "logout indevido" (auditoria de incidente real em
produção) descobriu que o log stream do Render não é acessível por esta
sessão/ferramenta — toda a investigação precisou reconstruir o que
aconteceu a partir de `refresh_tokens`, com esforço manual considerável.
`auth_events` é a telemetria estruturada pedida explicitamente: cada
desfecho de login/refresh/logout grava uma linha, consultável
diretamente via SQL, sem depender do log stream.

Append-only, BigInteger sequencial — mesmo padrão de `audit_logs`
(migration 0002). Sem RLS: mesma categoria de infraestrutura global que
`refresh_tokens`/`users` (ver docstring de `models/auth.py::RefreshToken`
e `models/auth_event.py`).

`event_type` é `String` livre, não um enum do Postgres — o vocabulário
cresce com o tempo (mesmo raciocínio já documentado em
`AuditLog.new_values["change_type"]`); um enum do banco exigiria uma
migration só pra adicionar um valor novo.

Revision ID: 0066
Revises: 0065
Create Date: 2026-12-04
"""
import sqlalchemy as sa

from alembic import op

revision = "0066"
down_revision = "0065"
branch_labels = None
depends_on = None

_TABLE_NAME = "auth_events"


def upgrade() -> None:
    op.create_table(
        _TABLE_NAME,
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("occurred_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("event_type", sa.String(length=64), nullable=False),
        sa.Column("user_id", sa.UUID(), nullable=True),
        sa.Column("organization_id", sa.UUID(), nullable=True),
        sa.Column("refresh_token_id", sa.UUID(), nullable=True),
        sa.Column("correlation_id", sa.String(length=64), nullable=True),
        sa.Column("detail", sa.String(length=255), nullable=True),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"],
            name=op.f(f"fk_{_TABLE_NAME}_user_id_users"), ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"], ["organizations.id"],
            name=op.f(f"fk_{_TABLE_NAME}_organization_id_organizations"), ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["refresh_token_id"], ["refresh_tokens.id"],
            name=op.f(f"fk_{_TABLE_NAME}_refresh_token_id_refresh_tokens"), ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f(f"pk_{_TABLE_NAME}")),
    )
    op.create_index(op.f(f"ix_{_TABLE_NAME}_event_type"), _TABLE_NAME, ["event_type"])
    op.create_index(op.f(f"ix_{_TABLE_NAME}_user_id"), _TABLE_NAME, ["user_id"])
    # Índice pra retenção eficiente (`purge_older_than`, "DELETE ...
    # WHERE occurred_at < cutoff") — sem ele, a purga periódica (90
    # dias por padrão, ver `settings.auth_events_retention_days`)
    # precisaria varrer a tabela inteira a cada execução.
    op.create_index(op.f(f"ix_{_TABLE_NAME}_occurred_at"), _TABLE_NAME, ["occurred_at"])


def downgrade() -> None:
    op.drop_index(op.f(f"ix_{_TABLE_NAME}_occurred_at"), table_name=_TABLE_NAME)
    op.drop_index(op.f(f"ix_{_TABLE_NAME}_user_id"), table_name=_TABLE_NAME)
    op.drop_index(op.f(f"ix_{_TABLE_NAME}_event_type"), table_name=_TABLE_NAME)
    op.drop_table(_TABLE_NAME)
