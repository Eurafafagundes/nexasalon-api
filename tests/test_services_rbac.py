"""Rodada "Permissões da aba Serviços" — migration 0064: o role de
sistema PROFESSIONAL perde `services.view` (acesso administrativo ao
catálogo inteiro) e ganha `services.lookup` (só leitura operacional,
usada pelo seletor de serviço da Agenda/Comandas) no lugar.

Cobre: PROFESSIONAL continua conseguindo `GET /services/lookup` (a
Agenda não quebra); PROFESSIONAL perde `GET /services` (a aba Serviços
fica bloqueada); RECEPTIONIST não é afetado (mantém `services.view`);
`services.manage` nunca é satisfeito por `services.lookup`."""
import dataclasses


def _restricted(actor, *, permissions: set[str]):
    return dataclasses.replace(actor, permissions=frozenset(permissions))


def test_professional_tem_services_lookup_mas_nao_services_view(client_as, org_a_actor):
    professional = _restricted(org_a_actor, permissions={"agenda.view_own", "agenda.edit", "services.lookup"})
    c = client_as(professional)

    resp_lookup = c.get("/api/v1/services/lookup")
    assert resp_lookup.status_code == 200, resp_lookup.text

    resp_view = c.get("/api/v1/services")
    assert resp_view.status_code == 403, resp_view.text


def test_services_view_sozinho_nunca_satisfaz_services_manage(client_as, org_a_actor):
    professional = _restricted(org_a_actor, permissions={"services.view"})
    c = client_as(professional)

    resp = c.post(
        "/api/v1/services", json={"name": "Corte", "default_duration_minutes": 30, "default_price": "50.00"}
    )
    assert resp.status_code == 403, resp.text


def test_services_lookup_sozinho_nunca_satisfaz_services_manage(client_as, org_a_actor):
    professional = _restricted(org_a_actor, permissions={"services.lookup"})
    c = client_as(professional)

    resp = c.post(
        "/api/v1/services", json={"name": "Corte", "default_duration_minutes": 30, "default_price": "50.00"}
    )
    assert resp.status_code == 403, resp.text


def test_receptionist_continua_com_services_view_amplo(client_as, org_a_actor):
    """Fora do pedido desta rodada: RECEPTIONIST não é tocado pela
    migration 0064, continua enxergando o catálogo inteiro (precisa pra
    montar comanda/agenda no balcão)."""
    receptionist = _restricted(
        org_a_actor, permissions={"clients.view", "clients.manage", "agenda.view_all", "agenda.create", "services.view"}
    )
    c = client_as(receptionist)

    resp = c.get("/api/v1/services")
    assert resp.status_code == 200, resp.text
