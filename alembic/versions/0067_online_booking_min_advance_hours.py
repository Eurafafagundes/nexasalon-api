"""online booking: antecedencia minima para novos agendamentos (geral e por profissional)

Etapa "Antecedencia de agendamento" (Configuracoes > Agendamento Online)
-- auditoria de incidente real em producao (cliente reservou ~22h pra
10h do dia seguinte com antecedencia minima/dia permitido ambos
desligados: nunca existiu uma regra de antecedencia minima em HORAS
para NOVOS agendamentos, so antecedencia em MINUTOS + "mesmo dia"
(migrations 0030/0033) e antecedencia de CANCELAMENTO/REAGENDAMENTO
(`online_change_min_hours`, migration 0035) -- nenhuma das duas
cobre o caso).

Duas colunas aditivas, nenhuma delas substitui/migra dado de coluna
existente (`online_booking_min_lead_minutes`/`online_booking_same_day_enabled`/
`online_change_min_hours` continuam existindo e funcionando exatamente
como antes -- ver `services/availability.py::earliest_public_booking_start`,
que combina a regra nova com o piso historico por MAXIMO, nunca
afrouxando o que ja era aceito):

  - `organizations.online_booking_min_advance_hours` (int, NOT NULL,
    nasce `0` -- "sem antecedencia adicional" = comportamento IDENTICO
    ao de antes desta coluna existir, pra toda organizacao ja
    cadastrada).
  - `professionals.online_booking_min_advance_hours_override` (int,
    NULLABLE, nasce `NULL` -- herda o padrao da organizacao, mesmo
    padrao de `ProfessionalService.duration_override_minutes`/
    `price_override`, migration 0019).

Ambas limitadas a [0, 720] horas (30 dias, teto aprovado explicitamente
para o valor personalizado) por CHECK constraint -- validacao em
profundidade no banco, nunca so no schema Pydantic.

Sem downgrade de dado (as duas colunas sao aditivas) -- `downgrade()`
so remove os CHECKs e as colunas, simetria padrao do Alembic.

Revision ID: 0067
Revises: 0066
Create Date: 2026-12-10
"""
import sqlalchemy as sa

from alembic import op

revision = "0067"
down_revision = "0066"
branch_labels = None
depends_on = None

_ORG_CHECK_NAME = "online_booking_min_advance_hours_range"
_PROFESSIONAL_CHECK_NAME = "online_booking_min_advance_hours_override_range"


def upgrade() -> None:
    op.add_column(
        "organizations",
        sa.Column("online_booking_min_advance_hours", sa.Integer(), server_default="0", nullable=False),
    )
    op.create_check_constraint(
        _ORG_CHECK_NAME,
        "organizations",
        "online_booking_min_advance_hours BETWEEN 0 AND 720",
    )

    op.add_column(
        "professionals",
        sa.Column("online_booking_min_advance_hours_override", sa.Integer(), nullable=True),
    )
    op.create_check_constraint(
        _PROFESSIONAL_CHECK_NAME,
        "professionals",
        "online_booking_min_advance_hours_override IS NULL OR "
        "online_booking_min_advance_hours_override BETWEEN 0 AND 720",
    )


def downgrade() -> None:
    op.drop_constraint(_PROFESSIONAL_CHECK_NAME, "professionals", type_="check")
    op.drop_column("professionals", "online_booking_min_advance_hours_override")

    op.drop_constraint(_ORG_CHECK_NAME, "organizations", type_="check")
    op.drop_column("organizations", "online_booking_min_advance_hours")
