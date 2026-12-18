"""Testes HTTP das rotas de Agenda/Appointment (Etapa 3A) — exercitam a
pilha inteira (rota -> require_permission/require_any_permission ->
service -> repository -> trigger do banco), diferente de
`test_appointments.py`/`test_agenda.py`, que vão direto no service."""
import uuid
from datetime import datetime

from sqlalchemy import text

from nexasalon_api.core.actor import ActorContext
from nexasalon_api.core.db import SessionLocal
from nexasalon_api.models.identity import User

_START = "2026-08-13T14:00:00-03:00"  # quinta-feira


def _setup_agenda(c, *, duration=60, price="100.00"):
    branch = c.post("/api/v1/branches", json={"name": "Matriz", "slug": f"matriz-{uuid.uuid4().hex[:6]}"}).json()
    professional = c.post("/api/v1/professionals", json={"name": "Ianka"}).json()
    service = c.post(
        "/api/v1/services", json={"name": "Corte", "default_duration_minutes": duration, "default_price": price}
    ).json()
    resp = c.put(
        f"/api/v1/professionals/{professional['id']}/services",
        json={"items": [{"service_id": service["id"]}]},
    )
    assert resp.status_code == 200, resp.text
    resp = c.put(
        f"/api/v1/professionals/{professional['id']}/working-hours",
        json={"items": [{"weekday": 4, "start_time": "09:00:00", "end_time": "18:00:00"}]},
    )
    assert resp.status_code == 200, resp.text
    client = c.post("/api/v1/clients", json={"name": "Maria"}).json()
    return branch, professional, service, client


def _restricted_actor(base_actor: ActorContext, *, permissions, professional_id=None) -> ActorContext:
    """Ator com permissions restritas na MESMA organização — cria um User
    real (FK de created_by) via sessão direta, fora do fluxo HTTP."""
    with SessionLocal() as session:
        session.execute(
            text("SELECT set_config('app.current_org_id', :oid, false)"), {"oid": str(base_actor.organization_id)}
        )
        user = User(email=f"restrito-{uuid.uuid4().hex[:8]}@nexasalon.local", name="Usuário Restrito")
        session.add(user)
        session.commit()
        user_id = user.id
    return ActorContext(
        organization_id=base_actor.organization_id, user_id=user_id, membership_id=uuid.uuid4(),
        role_id=uuid.uuid4(), role_name="Restrito", permissions=frozenset(permissions),
        professional_id=professional_id,
    )


def test_fluxo_completo_via_http(client_as, org_a_actor):
    c = client_as(org_a_actor)
    branch, professional, service, client = _setup_agenda(c)

    resp = c.post(
        "/api/v1/appointments",
        json={
            "branch_id": branch["id"], "client_id": client["id"],
            "items": [{"professional_id": professional["id"], "service_id": service["id"], "start_at": _START}],
        },
    )
    assert resp.status_code == 201, resp.text
    appointment = resp.json()
    assert len(appointment["items"]) == 1
    assert appointment["items"][0]["duration_minutes"] == 60
    assert appointment["items"][0]["price"] == "100.00"
    appointment_id = appointment["id"]

    resp = c.get(f"/api/v1/appointments/{appointment_id}")
    assert resp.status_code == 200

    resp = c.put(
        f"/api/v1/appointments/{appointment_id}",
        json={
            "branch_id": branch["id"], "client_id": client["id"],
            "items": [
                {"professional_id": professional["id"], "service_id": service["id"],
                 "start_at": "2026-08-13T16:00:00-03:00"}
            ],
        },
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["items"][0]["start_at"].startswith("2026-08-13T16:00:00")

    resp = c.patch(f"/api/v1/appointments/{appointment_id}/status", json={"status": "confirmed"})
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "confirmed"

    # PATCH genérico não pode cancelar (tem que usar o endpoint dedicado).
    resp = c.patch(f"/api/v1/appointments/{appointment_id}/status", json={"status": "cancelled"})
    assert resp.status_code == 422, resp.text

    resp = c.post(f"/api/v1/appointments/{appointment_id}/cancel")
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "cancelled"


def test_criar_agendamento_sem_permissao_da_403(client_as, org_a_actor):
    c = client_as(org_a_actor)
    branch, professional, service, client = _setup_agenda(c)

    restricted = _restricted_actor(org_a_actor, permissions={"agenda.view_all"})
    resp = client_as(restricted).post(
        "/api/v1/appointments",
        json={
            "branch_id": branch["id"], "client_id": client["id"],
            "items": [{"professional_id": professional["id"], "service_id": service["id"], "start_at": _START}],
        },
    )
    assert resp.status_code == 403


def test_agenda_listagem_com_filtro(client_as, org_a_actor):
    c = client_as(org_a_actor)
    branch, professional, service, client = _setup_agenda(c)
    professional_2 = c.post("/api/v1/professionals", json={"name": "João"}).json()
    c.put(
        f"/api/v1/professionals/{professional_2['id']}/services",
        json={"items": [{"service_id": service["id"]}]},
    )
    c.put(
        f"/api/v1/professionals/{professional_2['id']}/working-hours",
        json={"items": [{"weekday": 4, "start_time": "09:00:00", "end_time": "18:00:00"}]},
    )

    c.post(
        "/api/v1/appointments",
        json={
            "branch_id": branch["id"], "client_id": client["id"],
            "items": [{"professional_id": professional["id"], "service_id": service["id"], "start_at": _START}],
        },
    )
    c.post(
        "/api/v1/appointments",
        json={
            "branch_id": branch["id"], "client_id": client["id"],
            "items": [
                {"professional_id": professional_2["id"], "service_id": service["id"],
                 "start_at": "2026-08-13T10:00:00-03:00"}
            ],
        },
    )

    resp = c.get("/api/v1/agenda", params={"date": "2026-08-13", "branch_id": branch["id"]})
    assert resp.status_code == 200
    assert len(resp.json()) == 2

    resp = c.get(
        "/api/v1/agenda",
        params={"date": "2026-08-13", "branch_id": branch["id"], "professional_id": professional["id"]},
    )
    assert resp.status_code == 200
    assert len(resp.json()) == 1
    assert resp.json()[0]["professional_id"] == professional["id"]


def test_availability_via_http(client_as, org_a_actor):
    c = client_as(org_a_actor)
    branch, professional, service, client = _setup_agenda(c)

    resp = c.get(
        "/api/v1/agenda/availability",
        params={
            "branch_id": branch["id"], "professional_id": professional["id"], "service_id": service["id"],
            "date": "2026-08-13", "slot_minutes": 30,
        },
    )
    assert resp.status_code == 200, resp.text
    slots = resp.json()
    assert len(slots) > 0
    assert slots[0]["start_at"].startswith("2026-08-13T09:00:00")


def test_isolamento_entre_organizacoes_via_http(client_as, org_a_actor, org_b_actor):
    c_a = client_as(org_a_actor)
    branch, professional, service, client = _setup_agenda(c_a)
    resp = c_a.post(
        "/api/v1/appointments",
        json={
            "branch_id": branch["id"], "client_id": client["id"],
            "items": [{"professional_id": professional["id"], "service_id": service["id"], "start_at": _START}],
        },
    )
    appointment_id = resp.json()["id"]

    resp_b = client_as(org_b_actor).get(f"/api/v1/appointments/{appointment_id}")
    assert resp_b.status_code == 404


def test_agenda_list_isolamento_entre_organizacoes_via_http(client_as, org_a_actor, org_b_actor):
    """`GET /api/v1/agenda` (usado pela Agenda pra carregar a grade) só
    devolve itens da própria organização — mesmo `org_b_actor` com
    `agenda.view_all` de fábrica (`org_b_actor`/`seed_organization`
    concede TODAS as permissions) não vê nada da Org A."""
    c_a = client_as(org_a_actor)
    branch, professional, service, client = _setup_agenda(c_a)
    c_a.post(
        "/api/v1/appointments",
        json={
            "branch_id": branch["id"], "client_id": client["id"],
            "items": [{"professional_id": professional["id"], "service_id": service["id"], "start_at": _START}],
        },
    )

    resp_a = c_a.get("/api/v1/agenda", params={"date": "2026-08-13", "branch_id": branch["id"]})
    assert resp_a.status_code == 200, resp_a.text
    assert len(resp_a.json()) == 1

    resp_b = client_as(org_b_actor).get("/api/v1/agenda", params={"date": "2026-08-13", "branch_id": branch["id"]})
    assert resp_b.status_code == 200, resp_b.text
    assert resp_b.json() == []


def test_view_own_via_http(client_as, org_a_actor):
    c = client_as(org_a_actor)
    branch, professional, service, client = _setup_agenda(c)
    resp = c.post(
        "/api/v1/appointments",
        json={
            "branch_id": branch["id"], "client_id": client["id"],
            "items": [{"professional_id": professional["id"], "service_id": service["id"], "start_at": _START}],
        },
    )
    appointment_id = resp.json()["id"]

    other_professional_id = uuid.UUID(c.post("/api/v1/professionals", json={"name": "Outro"}).json()["id"])
    stranger = _restricted_actor(
        org_a_actor, permissions={"agenda.view_own"}, professional_id=other_professional_id
    )
    resp = client_as(stranger).get(f"/api/v1/appointments/{appointment_id}")
    assert resp.status_code == 404

    owner_prof = _restricted_actor(
        org_a_actor, permissions={"agenda.view_own"}, professional_id=uuid.UUID(professional["id"])
    )
    resp = client_as(owner_prof).get(f"/api/v1/appointments/{appointment_id}")
    assert resp.status_code == 200


def test_view_own_ve_o_nome_real_da_cliente_sem_nenhum_dado_de_contato(client_as, org_a_actor):
    """Rodada "Nome da cliente na Agenda": um ator só com
    `agenda.view_own` (sem `clients.view`/`clients.view_contact_data`)
    já vê o NOME real da cliente — nunca o texto fixo "Cliente" — tanto
    em `GET /agenda` quanto em `GET /appointments/{id}`. `name` nunca é
    sensível (`core/client_privacy.py` nunca o mascara); o que continua
    bloqueado é qualquer outro dado de contato/cadastro, que nem existe
    nesses dois schemas."""
    c = client_as(org_a_actor)
    branch, professional, service, client = _setup_agenda(c)
    resp = c.post(
        "/api/v1/appointments",
        json={
            "branch_id": branch["id"], "client_id": client["id"],
            "items": [{"professional_id": professional["id"], "service_id": service["id"], "start_at": _START}],
        },
    )
    assert resp.status_code == 201, resp.text
    appointment_id = resp.json()["id"]

    owner_prof = _restricted_actor(
        org_a_actor, permissions={"agenda.view_own"}, professional_id=uuid.UUID(professional["id"])
    )
    restricted_client = client_as(owner_prof)

    detail_resp = restricted_client.get(f"/api/v1/appointments/{appointment_id}")
    assert detail_resp.status_code == 200, detail_resp.text
    detail_body = detail_resp.json()
    assert detail_body["client_name"] == client["name"]
    assert not any(key in detail_body for key in ("phone", "whatsapp", "email", "cpf", "address_line"))

    agenda_resp = restricted_client.get("/api/v1/agenda", params={"date": _START[:10]})
    assert agenda_resp.status_code == 200, agenda_resp.text
    agenda_items = agenda_resp.json()
    assert len(agenda_items) == 1
    assert agenda_items[0]["client_name"] == client["name"]
    assert not any(key in agenda_items[0] for key in ("phone", "whatsapp", "email", "cpf", "address_line"))


def test_agenda_client_name_isolamento_entre_organizacoes_via_http(client_as, org_a_actor, org_b_actor):
    """Rodada "Nome da cliente na Agenda" — autorização explícita da
    publicação exigiu confirmar por teste automatizado (não só leitura
    de código) que a resolução em lote de `client_name`
    (`client_repo.list_by_ids`, sempre filtrado por `organization_id`)
    nunca atravessa organizações: a Org B, com seu próprio cliente de
    nome diferente, não vê o nome do cliente da Org A em `GET /agenda`
    nem em `GET /appointments/{id}` — e vice-versa."""
    # `client_as(a)` e `client_as(b)` substituem o MESMO override no app
    # compartilhado (ver docstring da fixture em conftest.py) — por isso
    # cada org completa sua própria sequência (setup + agendamento + GET
    # /agenda) antes de trocar pra outra, nunca intercalado.
    c_a = client_as(org_a_actor)
    branch_a, professional_a, service_a, _ = _setup_agenda(c_a)
    client_a = c_a.post("/api/v1/clients", json={"name": "Cliente da Org A"}).json()
    resp_a = c_a.post(
        "/api/v1/appointments",
        json={
            "branch_id": branch_a["id"], "client_id": client_a["id"],
            "items": [{"professional_id": professional_a["id"], "service_id": service_a["id"], "start_at": _START}],
        },
    )
    assert resp_a.status_code == 201, resp_a.text
    appointment_a_id = resp_a.json()["id"]

    agenda_a = c_a.get("/api/v1/agenda", params={"date": _START[:10], "branch_id": branch_a["id"]})
    assert agenda_a.status_code == 200, agenda_a.text
    names_a = {item["client_name"] for item in agenda_a.json()}
    assert names_a == {"Cliente da Org A"}

    c_b = client_as(org_b_actor)
    branch_b, professional_b, service_b, _ = _setup_agenda(c_b)
    client_b = c_b.post("/api/v1/clients", json={"name": "Cliente da Org B"}).json()
    resp_b = c_b.post(
        "/api/v1/appointments",
        json={
            "branch_id": branch_b["id"], "client_id": client_b["id"],
            "items": [{"professional_id": professional_b["id"], "service_id": service_b["id"], "start_at": _START}],
        },
    )
    assert resp_b.status_code == 201, resp_b.text

    agenda_b = c_b.get("/api/v1/agenda", params={"date": _START[:10], "branch_id": branch_b["id"]})
    assert agenda_b.status_code == 200, agenda_b.text
    names_b = {item["client_name"] for item in agenda_b.json()}
    assert names_b == {"Cliente da Org B"}

    # `GET /appointments/{id}` já era isolado por organização (404 pra
    # outra org, ver test_isolamento_entre_organizacoes_via_http) — aqui
    # confirma especificamente que isso vale também pro agendamento cujo
    # `client_name` acabou de ser resolvido. Override ainda é org_b (não
    # houve troca desde `c_b` acima).
    cross_org_resp = c_b.get(f"/api/v1/appointments/{appointment_a_id}")
    assert cross_org_resp.status_code == 404


def test_force_overlap_sem_permissao_via_http_gera_403(client_as, org_a_actor):
    c = client_as(org_a_actor)
    branch, professional, service, client = _setup_agenda(c)
    c.post(
        "/api/v1/appointments",
        json={
            "branch_id": branch["id"], "client_id": client["id"],
            "items": [{"professional_id": professional["id"], "service_id": service["id"], "start_at": _START}],
        },
    )

    restricted = _restricted_actor(org_a_actor, permissions={"agenda.create"})
    resp = client_as(restricted).post(
        "/api/v1/appointments",
        json={
            "branch_id": branch["id"], "client_id": client["id"], "force_overlap": True,
            "items": [
                {"professional_id": professional["id"], "service_id": service["id"],
                 "start_at": "2026-08-13T14:30:00-03:00"}
            ],
        },
    )
    assert resp.status_code == 403, resp.text
    assert resp.json()["error"]["type"] == "forbidden"


def test_force_overlap_sem_permissao_sem_conflito_tambem_e_403(client_as, org_a_actor):
    """403 é sobre a permissão em si, não sobre existir (ou não) um
    conflito real por trás — o pedido é recusado mesmo num horário livre."""
    c = client_as(org_a_actor)
    branch, professional, service, client = _setup_agenda(c)
    restricted = _restricted_actor(org_a_actor, permissions={"agenda.create"})
    resp = client_as(restricted).post(
        "/api/v1/appointments",
        json={
            "branch_id": branch["id"], "client_id": client["id"], "force_overlap": True,
            "items": [{"professional_id": professional["id"], "service_id": service["id"], "start_at": _START}],
        },
    )
    assert resp.status_code == 403, resp.text


def test_editar_preco_do_item_via_http(client_as, org_a_actor):
    """Etapa F, item 1 — `PATCH /appointments/{id}/items/{item_id}` pela
    API real: exige `reason` pra alteração de preço, recalcula o total
    exibido no item e audita (a auditoria em si já é coberta em
    `test_appointments.py`, aqui só confere que a rota real aplica)."""
    c = client_as(org_a_actor)
    branch, professional, service, client = _setup_agenda(c)
    appt = c.post(
        "/api/v1/appointments",
        json={
            "branch_id": branch["id"], "client_id": client["id"],
            "items": [{"professional_id": professional["id"], "service_id": service["id"], "start_at": _START}],
        },
    ).json()
    item_id = appt["items"][0]["id"]

    # Sem `reason`, altera preço é recusado.
    resp = c.patch(
        f"/api/v1/appointments/{appt['id']}/items/{item_id}", json={"price_override": "80.00"}
    )
    assert resp.status_code == 422, resp.text

    resp = c.patch(
        f"/api/v1/appointments/{appt['id']}/items/{item_id}",
        json={"price_override": "80.00", "reason": "desconto combinado com a cliente"},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["items"][0]["price"] == "80.00"


def test_mover_horario_do_item_via_http_drag_and_drop(client_as, org_a_actor):
    """Etapa F, item 2 — mesma rota PATCH cobre o "arrastar" (mudar
    `start_at`/`professional_id`), sem precisar de `reason`."""
    c = client_as(org_a_actor)
    branch, professional, service, client = _setup_agenda(c)
    appt = c.post(
        "/api/v1/appointments",
        json={
            "branch_id": branch["id"], "client_id": client["id"],
            "items": [{"professional_id": professional["id"], "service_id": service["id"], "start_at": _START}],
        },
    ).json()
    item_id = appt["items"][0]["id"]

    resp = c.patch(
        f"/api/v1/appointments/{appt['id']}/items/{item_id}",
        json={"start_at": "2026-08-13T16:00:00-03:00"},
    )
    assert resp.status_code == 200, resp.text
    assert datetime.fromisoformat(resp.json()["items"][0]["start_at"]) == datetime.fromisoformat("2026-08-13T16:00:00-03:00")


def test_permissao_agenda_edit_e_exigida_para_editar_item(client_as, org_a_actor):
    c = client_as(org_a_actor)
    branch, professional, service, client = _setup_agenda(c)
    appt = c.post(
        "/api/v1/appointments",
        json={
            "branch_id": branch["id"], "client_id": client["id"],
            "items": [{"professional_id": professional["id"], "service_id": service["id"], "start_at": _START}],
        },
    ).json()
    item_id = appt["items"][0]["id"]

    restricted = _restricted_actor(org_a_actor, permissions={"agenda.view_all"})
    resp = client_as(restricted).patch(
        f"/api/v1/appointments/{appt['id']}/items/{item_id}",
        json={"start_at": "2026-08-13T16:00:00-03:00"},
    )
    assert resp.status_code == 403


def test_adicionar_servico_via_http(client_as, org_a_actor):
    """`POST /appointments/{id}/items` pela API real — adiciona sem
    apagar o item original, resposta já traz os dois itens."""
    c = client_as(org_a_actor)
    branch, professional, service, client = _setup_agenda(c)
    outra_profissional = c.post("/api/v1/professionals", json={"name": "Maria"}).json()
    escova = c.post(
        "/api/v1/services", json={"name": "Escova", "default_duration_minutes": 45, "default_price": "80.00"}
    ).json()
    assert c.put(
        f"/api/v1/professionals/{outra_profissional['id']}/services",
        json={"items": [{"service_id": escova["id"]}]},
    ).status_code == 200
    assert c.put(
        f"/api/v1/professionals/{outra_profissional['id']}/working-hours",
        json={"items": [{"weekday": 4, "start_time": "09:00:00", "end_time": "19:00:00"}]},
    ).status_code == 200

    appt = c.post(
        "/api/v1/appointments",
        json={
            "branch_id": branch["id"], "client_id": client["id"],
            "items": [{"professional_id": professional["id"], "service_id": service["id"], "start_at": _START}],
        },
    ).json()
    first_item_id = appt["items"][0]["id"]

    resp = c.post(
        f"/api/v1/appointments/{appt['id']}/items",
        json={
            "professional_id": outra_profissional["id"], "service_id": escova["id"],
            "start_at": "2026-08-13T16:30:00-03:00",
        },
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert len(body["items"]) == 2
    assert any(i["id"] == first_item_id for i in body["items"])
    novo = next(i for i in body["items"] if i["id"] != first_item_id)
    assert novo["service_id"] == escova["id"]
    assert novo["professional_id"] == outra_profissional["id"]


def test_permissao_agenda_edit_e_exigida_para_adicionar_servico(client_as, org_a_actor):
    c = client_as(org_a_actor)
    branch, professional, service, client = _setup_agenda(c)
    appt = c.post(
        "/api/v1/appointments",
        json={
            "branch_id": branch["id"], "client_id": client["id"],
            "items": [{"professional_id": professional["id"], "service_id": service["id"], "start_at": _START}],
        },
    ).json()

    restricted = _restricted_actor(org_a_actor, permissions={"agenda.view_all"})
    resp = client_as(restricted).post(
        f"/api/v1/appointments/{appt['id']}/items",
        json={
            "professional_id": professional["id"], "service_id": service["id"],
            "start_at": "2026-08-13T16:00:00-03:00",
        },
    )
    assert resp.status_code == 403


def test_trocar_servico_do_item_via_http(client_as, org_a_actor):
    """`PATCH /appointments/{id}/items/{item_id}` com `service_id` —
    item 1 do pedido ("trocar o serviço atual") pela API real."""
    c = client_as(org_a_actor)
    branch, professional, service, client = _setup_agenda(c)
    hidratacao = c.post(
        "/api/v1/services", json={"name": "Hidratação", "default_duration_minutes": 45, "default_price": "90.00"}
    ).json()
    assert c.put(
        f"/api/v1/professionals/{professional['id']}/services",
        json={"items": [{"service_id": service["id"]}, {"service_id": hidratacao["id"]}]},
    ).status_code == 200

    appt = c.post(
        "/api/v1/appointments",
        json={
            "branch_id": branch["id"], "client_id": client["id"],
            "items": [{"professional_id": professional["id"], "service_id": service["id"], "start_at": _START}],
        },
    ).json()
    item_id = appt["items"][0]["id"]

    resp = c.patch(
        f"/api/v1/appointments/{appt['id']}/items/{item_id}", json={"service_id": hidratacao["id"]}
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["items"][0]["service_id"] == hidratacao["id"]
