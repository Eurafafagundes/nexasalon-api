"""Controle de inclusão da observação da comanda no Comprovante de Atendimento

Contexto: a observação da comanda (`Order.observation`) é uma nota
operacional de uso livre, editada pela equipe em 4 telas (Comanda, Ficha
da Cliente, Financeiro, Drawer de Agendamento) via um único componente
compartilhado — sem nenhuma distinção hoje entre "nota interna" e "nota
apropriada para a cliente ler". `OrderReceiptRead.build()` já nunca
inclui essa observação no comprovante, por decisão deliberada (mesmo
raciocínio de nunca incluir observação interna do cliente ali).

Esta migration adiciona o controle que permite ligar isso ponto a ponto:
`observation_visible_on_receipt`, `NOT NULL DEFAULT false`. Default
seguro — nenhuma observação já escrita hoje passa a aparecer em
comprovante só por existir a coluna nova; só aparece quando a equipe
marcar explicitamente essa comanda. Default literal (`false`), não uma
expressão dinâmica, então a coluna inteira é adicionada em uma única
operação (Postgres >= 11 não reescreve a tabela pra isso).

Revision ID: 0065
Revises: 0064
Create Date: 2026-12-03
"""
import sqlalchemy as sa

from alembic import op

revision = "0065"
down_revision = "0064"
branch_labels = None
depends_on = None

_TABLE_NAME = "orders"
_COLUMN_NAME = "observation_visible_on_receipt"


def upgrade() -> None:
    op.add_column(
        _TABLE_NAME,
        sa.Column(_COLUMN_NAME, sa.Boolean(), nullable=False, server_default=sa.text("false")),
    )


def downgrade() -> None:
    op.drop_column(_TABLE_NAME, _COLUMN_NAME)
