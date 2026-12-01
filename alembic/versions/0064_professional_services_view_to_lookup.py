"""services.view removido do default de PROFESSIONAL, services.lookup adicionado

Rodada "Permissões da aba Serviços". PROFESSIONAL ganhava `services.view`
de fábrica desde a 0007 — concedia acesso total ao catálogo administrativo
de Serviços (aba "Serviços" inteira) sem nenhum controle correspondente no
ManageAccessDrawer, e sem nenhuma decisão de produto explícita por trás
disso (era só reaproveito do mesmo padrão dado a `professionals.view`/
`clients.view`, que fazem sentido pro profissional enxergar quem ele é/
quem são as clientes, mas não implicam dar acesso ao catálogo
administrativo de Serviços).

Troca, não remoção pura: `services.lookup` (migration 0030) é o
substituto mínimo — continua permitindo que a Agenda resolva nome/
duração/preço de serviço no seletor de "Novo agendamento"
(`GET /services/lookup`, aceita `services.view` OU `services.lookup`),
sem reabrir a aba Serviços (que depende especificamente de
`services.view`, nunca de `services.lookup` — ver `navigation.ts`/
`servicos/page.tsx`).

RECEPTIONIST mantém `services.view` sem mudança (fora do pedido; precisa
do catálogo completo pra montar comanda/agenda no balcão).

Organizações que já têm memberships customizadas com override explícito
em `services.view`/`services.lookup` (`membership_permission_overrides`)
NÃO são afetadas — esta migration só toca o default do ROLE de sistema
PROFESSIONAL (`role_permissions` com `organization_id IS NULL`), nunca
overrides por membership.

Revision ID: 0064
Revises: 0063
Create Date: 2026-12-01
"""
from alembic import op

revision = "0064"
down_revision = "0063"
branch_labels = None
depends_on = None

_ROLE = "PROFESSIONAL"
_REMOVE_KEY = "services.view"
_ADD_KEY = "services.lookup"


def upgrade() -> None:
    conn = op.get_bind()
    conn.exec_driver_sql(
        "DELETE FROM role_permissions WHERE permission_key = %s "
        "AND role_id IN (SELECT id FROM roles WHERE name = %s AND organization_id IS NULL)",
        (_REMOVE_KEY, _ROLE),
    )
    conn.exec_driver_sql(
        "INSERT INTO role_permissions (role_id, permission_key) "
        "SELECT id, %s FROM roles WHERE name = %s AND organization_id IS NULL "
        "AND NOT EXISTS ("
        "  SELECT 1 FROM role_permissions rp "
        "  JOIN roles r ON r.id = rp.role_id "
        "  WHERE r.name = %s AND r.organization_id IS NULL AND rp.permission_key = %s"
        ")",
        (_ADD_KEY, _ROLE, _ROLE, _ADD_KEY),
    )


def downgrade() -> None:
    conn = op.get_bind()
    conn.exec_driver_sql(
        "DELETE FROM role_permissions WHERE permission_key = %s "
        "AND role_id IN (SELECT id FROM roles WHERE name = %s AND organization_id IS NULL)",
        (_ADD_KEY, _ROLE),
    )
    conn.exec_driver_sql(
        "INSERT INTO role_permissions (role_id, permission_key) "
        "SELECT id, %s FROM roles WHERE name = %s AND organization_id IS NULL "
        "AND NOT EXISTS ("
        "  SELECT 1 FROM role_permissions rp "
        "  JOIN roles r ON r.id = rp.role_id "
        "  WHERE r.name = %s AND r.organization_id IS NULL AND rp.permission_key = %s"
        ")",
        (_REMOVE_KEY, _ROLE, _ROLE, _REMOVE_KEY),
    )
