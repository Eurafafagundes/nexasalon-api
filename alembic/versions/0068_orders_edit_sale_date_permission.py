"""orders.edit_sale_date permission — alterar a competencia financeira
(Order.sale_competence_override) no fechamento de comanda

Rodada "Gestao de comandas abertas e competencia financeira no
fechamento". Ate aqui, `OrderClose.sale_date`/`ConsolidatedOrderClose.
sale_dates` (migration 0055 + esta rodada) so exigiam `payments.register`
para gravar -- a mesma permissao que QUALQUER usuario autorizado a
registrar pagamento ja possui. Isso nunca distinguiu "pode fechar
comanda" de "pode alterar a data a que uma venda e atribuida" -- e e
exatamente a lacuna que a auditoria desta rodada confirmou (qualquer ator
com `payments.register` conseguia destravar a competencia pela API, sem
nenhuma checagem adicional).

Concessao (mesmo raciocinio conservador das migrations 0026/0030/0045 --
"OWNER/ADMIN so", nunca RECEPTIONIST/PROFESSIONAL de fabrica):
  OWNER        -> tem (todas as permissions do catalogo, migration 0007)
  ADMIN        -> tem (mesmo padrao de "tudo exceto organization.manage")
  RECEPTIONIST -> NAO (fechar comanda e registrar pagamento continuam
                  liberados; alterar a COMPETENCIA financeira de uma
                  venda e decisao administrativa)
  PROFESSIONAL -> NAO (nunca teve nenhuma permission de escrita/.manage)

Organizacoes podem conceder a um perfil customizado via
ManageAccessDrawer (override por membership), como qualquer outra
permission -- o toggle correspondente no frontend faz parte desta mesma
rodada.

Revision ID: 0068
Revises: 0067
Create Date: 2026-12-12
"""
from alembic import op

revision = "0068"
down_revision = "0067"
branch_labels = None
depends_on = None

_KEY = "orders.edit_sale_date"
_MODULE = "orders"
_DESCRIPTION = "Alterar a data da venda (competencia financeira) de uma comanda no fechamento"
_GRANTED_TO = ["OWNER", "ADMIN"]


def upgrade() -> None:
    conn = op.get_bind()
    conn.exec_driver_sql(
        "INSERT INTO permissions (key, module, description) VALUES (%s, %s, %s) "
        "ON CONFLICT (key) DO NOTHING",
        (_KEY, _MODULE, _DESCRIPTION),
    )
    for role_name in _GRANTED_TO:
        conn.exec_driver_sql(
            "INSERT INTO role_permissions (role_id, permission_key) "
            "SELECT id, %s FROM roles WHERE name = %s AND organization_id IS NULL "
            "AND NOT EXISTS ("
            "  SELECT 1 FROM role_permissions rp "
            "  JOIN roles r ON r.id = rp.role_id "
            "  WHERE r.name = %s AND r.organization_id IS NULL AND rp.permission_key = %s"
            ")",
            (_KEY, role_name, role_name, _KEY),
        )


def downgrade() -> None:
    conn = op.get_bind()
    conn.exec_driver_sql("DELETE FROM role_permissions WHERE permission_key = %s", (_KEY,))
    conn.exec_driver_sql("DELETE FROM permissions WHERE key = %s", (_KEY,))
