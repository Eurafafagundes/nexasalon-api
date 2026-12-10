"""Testes da Etapa "Antecedência de agendamento" (Configurações >
Agendamento Online) — auditoria de incidente real em produção (cliente
reservou ~22h pra 10h do dia seguinte, com antecedência mínima/"mesmo
dia" ambos desligados: nunca existiu uma regra de antecedência mínima
em HORAS pra NOVOS agendamentos). Cobre:

  - leitura/escrita da nova tela (`GET`/`PUT .../online-booking-advance`,
    transação única, isolamento multi-tenant);
  - combinação por MÁXIMO com o piso histórico
    (`online_booking_min_lead_minutes`/`online_booking_same_day_enabled`);
  - override por profissional (herança, "Qualquer profissional" nunca
    rejeita à toa um horário que outro profissional elegível atende,
    confirmação explícita respeita o override individual);
  - reagendamento (override do profissional JÁ atribuído, sem afetar
    `online_change_min_hours`, que é uma regra SEPARADA);
  - agendamento manual/interno NUNCA é afetado por esta regra.
"""
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from nexasalon_api.core.db import SessionLocal
from nexasalon_api.core.exceptions import ValidationDomainError
from nexasalon_api.core.rate_limit import rate_limiter
from nexasalon_api.main import app
from nexasalon_api.schemas.online_booking_advance import (
    OnlineBookingAdvanceUpdate,
    ProfessionalAdvanceOverrideInput,
)
from nexasalon_api.services import (
    online_booking_advance as online_booking_advance_service,
)


@pytest.fixture(autouse=True)
def _reset_rate_limiter():
    """O rate limiter (`core/rate_limit.py`) é um singleton EM MEMÓRIA do
    processo, compartilhado por TODAS as requisições do `TestClient`
    (mesmo pseudo-IP) — sem isto, os muitos registros/reservas públicas
    deste arquivo se acumulam entre os testes e derrubam chamadas de
    SETUP/confirmação mais adiante com 429 (mesmo padrão de
    `test_public_booking.py`)."""
    rate_limiter.reset()
    yield
    rate_limiter.reset()


def _enable_online_booking(c, **overrides):
    payload = {
        "online_booking_enabled": True,
        "online_booking_auto_confirm": True,
        "online_booking_min_lead_minutes": 0,
        "online_booking_max_lead_days": 3650,
        **overrides,
    }
    resp = c.put("/api/v1/organization", json=payload)
    assert resp.status_code == 200, resp.text
    return resp.json()


def _setup_service_and_professional(c, *, professionals_count: int = 1):
    branch = c.post("/api/v1/branches", json={"name": "Matriz", "slug": f"matriz-{uuid.uuid4().hex[:8]}"}).json()
    svc = c.post(
        "/api/v1/services", json={"name": "Corte", "default_duration_minutes": 60, "default_price": "100.00"}
    ).json()
    professionals = []
    for i in range(professionals_count):
        prof = c.post("/api/v1/professionals", json={"name": f"Profissional {i}"}).json()
        c.put(f"/api/v1/professionals/{prof['id']}/services", json={"items": [{"service_id": svc["id"]}]})
        c.put(
            f"/api/v1/professionals/{prof['id']}/working-hours",
            json={"items": [{"weekday": w, "start_time": "00:00:00", "end_time": "23:59:00"} for w in range(7)]},
        )
        professionals.append(prof)
    return branch, professionals, svc


def _register_customer(p, *, name: str = "Cliente Teste", phone: str = "61999990000") -> str:
    email = f"cliente-{uuid.uuid4().hex[:10]}@example.com"
    resp = p.post(
        "/api/v1/customer-auth/register",
        json={
            "name": name, "email": email, "phone": phone,
            "password": "Senha123!", "password_confirm": "Senha123!",
        },
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["access_token"]


def _auth(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def _public() -> TestClient:
    return TestClient(app)


def _aligned_start_at(delta: timedelta) -> str:
    """"Qualquer profissional" resolve o horário via
    `compute_availability` (grade de slots de 15 min, ver
    `services/availability.py::compute_availability`), não só a janela
    de antecedência — diferente da reserva com `professional_id`
    explícito, que nunca passa por essa grade. `America/Sao_Paulo` tem
    offset em horas inteiras, então arredondar em UTC já alinha com a
    grade local."""
    target = datetime.now(timezone.utc) + delta
    aligned_minute = (target.minute // 15) * 15
    return target.replace(minute=aligned_minute, second=0, microsecond=0).isoformat()


# ---------------------------------------------------------------------
# Incidente real — antecedência mínima em HORAS combinada por MÁXIMO
# com o piso histórico (minutos/"mesmo dia")
# ---------------------------------------------------------------------


def test_incidente_real_22h_para_10h_e_bloqueado_com_antecedencia_de_24h(client_as, org_a_actor):
    """Reprodução exata do incidente de produção: "mesmo dia" e
    antecedência em minutos desligados (sem nenhum piso), mas a NOVA
    antecedência mínima em 24h — o horário de ~10h de distância precisa
    ser rejeitado, coisa que NUNCA acontecia antes desta etapa."""
    c = client_as(org_a_actor)
    org = _enable_online_booking(c, online_booking_min_lead_minutes=0)
    put_resp = c.put(
        "/api/v1/organization/online-booking-advance",
        json={"min_advance_hours": 24, "professional_overrides": []},
    )
    assert put_resp.status_code == 200, put_resp.text

    _branch, professionals, svc = _setup_service_and_professional(c)
    prof = professionals[0]
    p = _public()
    start_at = (datetime.now(timezone.utc) + timedelta(hours=10, minutes=12)).isoformat()
    token = _register_customer(p, phone="61900010001")
    resp = p.post(
        f"/api/v1/public/booking/{org['slug']}",
        json={"service_id": svc["id"], "professional_id": prof["id"], "start_at": start_at},
        headers=_auth(token),
    )
    assert resp.status_code == 422, resp.text


def test_mesmo_cenario_e_permitido_com_antecedencia_de_12h(client_as, org_a_actor):
    c = client_as(org_a_actor)
    org = _enable_online_booking(c, online_booking_min_lead_minutes=0)
    c.put(
        "/api/v1/organization/online-booking-advance",
        json={"min_advance_hours": 12, "professional_overrides": []},
    )
    _branch, professionals, svc = _setup_service_and_professional(c)
    prof = professionals[0]
    p = _public()
    start_at = (datetime.now(timezone.utc) + timedelta(hours=13)).isoformat()
    token = _register_customer(p, phone="61900010002")
    resp = p.post(
        f"/api/v1/public/booking/{org['slug']}",
        json={"service_id": svc["id"], "professional_id": prof["id"], "start_at": start_at},
        headers=_auth(token),
    )
    assert resp.status_code == 201, resp.text


def test_antecedencia_nova_nunca_afrouxa_o_piso_historico_so_pode_restringir_mais(client_as, org_a_actor):
    """"Mesmo dia" desligado continua empurrando o primeiro horário pra
    amanhã 00:00 local, MESMO que a antecedência nova (1h) fosse, por
    si só, permissiva o bastante pra aceitar hoje — o `max()` nunca
    pode ser mais PERMISSIVO do que o comportamento de antes desta
    etapa."""
    c = client_as(org_a_actor)
    org = _enable_online_booking(c, online_booking_min_lead_minutes=0, online_booking_same_day_enabled=False)
    c.put(
        "/api/v1/organization/online-booking-advance",
        json={"min_advance_hours": 1, "professional_overrides": []},
    )
    _branch, professionals, svc = _setup_service_and_professional(c)
    prof = professionals[0]
    p = _public()
    # +3h é maior que a antecedência nova (1h) mas ainda é HOJE —
    # "mesmo dia" desligado já proibiria isto independente da etapa nova.
    start_at = (datetime.now(timezone.utc) + timedelta(hours=3)).isoformat()
    token = _register_customer(p, phone="61900010003")
    resp = p.post(
        f"/api/v1/public/booking/{org['slug']}",
        json={"service_id": svc["id"], "professional_id": prof["id"], "start_at": start_at},
        headers=_auth(token),
    )
    assert resp.status_code == 422, resp.text


# ---------------------------------------------------------------------
# Tela de configuração — leitura, gravação atômica, isolamento
# ---------------------------------------------------------------------


def test_get_settings_nasce_com_zero_e_profissionais_herdando_o_padrao(client_as, org_a_actor):
    c = client_as(org_a_actor)
    _enable_online_booking(c)
    _branch, professionals, _svc = _setup_service_and_professional(c, professionals_count=2)

    resp = c.get("/api/v1/organization/online-booking-advance")
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["min_advance_hours"] == 0
    by_id = {p["id"]: p for p in data["professionals"]}
    for prof in professionals:
        assert by_id[prof["id"]]["min_advance_hours_override"] is None
        assert by_id[prof["id"]]["effective_min_advance_hours"] == 0


def test_put_settings_grava_padrao_e_override_individual_em_uma_transacao(client_as, org_a_actor):
    c = client_as(org_a_actor)
    _enable_online_booking(c)
    _branch, professionals, _svc = _setup_service_and_professional(c, professionals_count=2)
    prof_a, prof_b = professionals

    resp = c.put(
        "/api/v1/organization/online-booking-advance",
        json={
            "min_advance_hours": 6,
            "professional_overrides": [{"professional_id": prof_a["id"], "min_advance_hours_override": 48}],
        },
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["min_advance_hours"] == 6
    by_id = {p["id"]: p for p in data["professionals"]}
    assert by_id[prof_a["id"]]["min_advance_hours_override"] == 48
    assert by_id[prof_a["id"]]["effective_min_advance_hours"] == 48
    # Profissional B nunca foi mencionado no payload -> herda o padrão.
    assert by_id[prof_b["id"]]["min_advance_hours_override"] is None
    assert by_id[prof_b["id"]]["effective_min_advance_hours"] == 6


def test_put_settings_restaura_padrao_enviando_override_null(client_as, org_a_actor):
    c = client_as(org_a_actor)
    _enable_online_booking(c)
    _branch, professionals, _svc = _setup_service_and_professional(c)
    prof = professionals[0]
    c.put(
        "/api/v1/organization/online-booking-advance",
        json={
            "min_advance_hours": 6,
            "professional_overrides": [{"professional_id": prof["id"], "min_advance_hours_override": 48}],
        },
    )
    resp = c.put(
        "/api/v1/organization/online-booking-advance",
        json={
            "min_advance_hours": 6,
            "professional_overrides": [{"professional_id": prof["id"], "min_advance_hours_override": None}],
        },
    )
    assert resp.status_code == 200, resp.text
    row = resp.json()["professionals"][0]
    assert row["min_advance_hours_override"] is None
    assert row["effective_min_advance_hours"] == 6


def test_put_settings_rejeita_valor_personalizado_acima_de_720_horas(client_as, org_a_actor):
    c = client_as(org_a_actor)
    _enable_online_booking(c)
    resp = c.put(
        "/api/v1/organization/online-booking-advance",
        json={"min_advance_hours": 721, "professional_overrides": []},
    )
    assert resp.status_code == 422, resp.text


def test_put_settings_com_profissional_de_outra_organizacao_falha_sem_alterar_nada(
    client_as, org_a_actor, org_b_actor
):
    """Isolamento multi-tenant + integridade atômica: um `professional_id`
    de outra organização precisa falhar a gravação INTEIRA — inclusive
    o campo `min_advance_hours` da própria organização, que NÃO pode
    mudar como efeito colateral de uma tentativa inválida."""
    c = client_as(org_a_actor)
    _enable_online_booking(c)
    _branch, professionals, _svc = _setup_service_and_professional(c)
    prof_a = professionals[0]
    c.put(
        "/api/v1/organization/online-booking-advance",
        json={"min_advance_hours": 3, "professional_overrides": []},
    )

    c_b = client_as(org_b_actor)
    _enable_online_booking(c_b)
    _branch_b, professionals_b, _svc_b = _setup_service_and_professional(c_b)
    prof_b = professionals_b[0]

    # `client_as` substitui o override no `app` compartilhado (ver sua
    # docstring) — reatribui `c` pra voltar a autenticar como org_a
    # antes de continuar usando esta variável.
    c = client_as(org_a_actor)
    resp = c.put(
        "/api/v1/organization/online-booking-advance",
        json={
            "min_advance_hours": 99,
            "professional_overrides": [
                {"professional_id": prof_a["id"], "min_advance_hours_override": 10},
                {"professional_id": prof_b["id"], "min_advance_hours_override": 10},
            ],
        },
    )
    assert resp.status_code == 422, resp.text

    check = c.get("/api/v1/organization/online-booking-advance").json()
    assert check["min_advance_hours"] == 3  # nada mudou
    by_id = {p["id"]: p for p in check["professionals"]}
    assert by_id[prof_a["id"]]["min_advance_hours_override"] is None  # também nada mudou


# ---------------------------------------------------------------------
# Override por profissional + "Qualquer profissional"
# ---------------------------------------------------------------------


def test_qualquer_profissional_nunca_rejeita_horario_que_outro_profissional_atende(client_as, org_a_actor):
    """Item explícito: profissional A exige 48h (não respeitadas pelo
    horário escolhido), profissional B não tem override e o padrão da
    organização é baixo — "Qualquer profissional" precisa resolver pra
    B, nunca recusar o horário à toa."""
    c = client_as(org_a_actor)
    org = _enable_online_booking(c, online_booking_min_lead_minutes=0)
    _branch, professionals, svc = _setup_service_and_professional(c, professionals_count=2)
    prof_a, prof_b = professionals
    c.put(
        "/api/v1/organization/online-booking-advance",
        json={
            "min_advance_hours": 1,
            "professional_overrides": [{"professional_id": prof_a["id"], "min_advance_hours_override": 48}],
        },
    )

    p = _public()
    start_at = _aligned_start_at(timedelta(hours=3))
    token = _register_customer(p, phone="61900010004")
    resp = p.post(
        f"/api/v1/public/booking/{org['slug']}",
        json={"service_id": svc["id"], "professional_id": None, "start_at": start_at},
        headers=_auth(token),
    )
    assert resp.status_code == 201, resp.text
    assigned = resp.json()
    # A confirmação pública não devolve o profissional diretamente —
    # confere via leitura autenticada do agendamento criado.
    appt = c.get(f"/api/v1/appointments/{assigned['id']}").json()
    assert appt["items"][0]["professional_id"] == prof_b["id"]


def test_confirmacao_direta_respeita_override_individual_mesmo_quando_padrao_permitiria(
    client_as, org_a_actor
):
    c = client_as(org_a_actor)
    org = _enable_online_booking(c, online_booking_min_lead_minutes=0)
    _branch, professionals, svc = _setup_service_and_professional(c)
    prof = professionals[0]
    c.put(
        "/api/v1/organization/online-booking-advance",
        json={
            "min_advance_hours": 1,
            "professional_overrides": [{"professional_id": prof["id"], "min_advance_hours_override": 48}],
        },
    )
    p = _public()
    start_at = (datetime.now(timezone.utc) + timedelta(hours=3)).isoformat()
    token = _register_customer(p, phone="61900010005")
    resp = p.post(
        f"/api/v1/public/booking/{org['slug']}",
        json={"service_id": svc["id"], "professional_id": prof["id"], "start_at": start_at},
        headers=_auth(token),
    )
    assert resp.status_code == 422, resp.text


def test_listagem_de_disponibilidade_sem_profissional_oferece_horario_de_quem_atende(client_as, org_a_actor):
    """Mesma lógica do teste de confirmação acima, agora na LISTAGEM —
    nunca pode ocultar um horário que pelo menos um profissional
    elegível atenderia."""
    c = client_as(org_a_actor)
    org = _enable_online_booking(c, online_booking_min_lead_minutes=0)
    _branch, professionals, svc = _setup_service_and_professional(c, professionals_count=2)
    prof_a, _prof_b = professionals
    c.put(
        "/api/v1/organization/online-booking-advance",
        json={
            "min_advance_hours": 1,
            "professional_overrides": [{"professional_id": prof_a["id"], "min_advance_hours_override": 48}],
        },
    )
    p = _public()
    tomorrow = (datetime.now(timezone.utc) + timedelta(days=1)).date().isoformat()
    resp = p.get(
        f"/api/v1/public/booking/{org['slug']}/availability",
        params={"service_id": svc["id"], "date": tomorrow},
    )
    assert resp.status_code == 200, resp.text
    assert len(resp.json()) > 0


# ---------------------------------------------------------------------
# Reagendamento — override do profissional JÁ atribuído, SEM afetar
# `online_change_min_hours` (regra separada, de cancelamento/reagendamento)
# ---------------------------------------------------------------------


def test_reagendamento_respeita_override_do_profissional_no_novo_horario(client_as, org_a_actor):
    c = client_as(org_a_actor)
    org = _enable_online_booking(c, online_booking_min_lead_minutes=0)
    c.put("/api/v1/organization", json={"online_reschedule_enabled": True, "online_change_min_hours": 0})
    _branch, professionals, svc = _setup_service_and_professional(c)
    prof = professionals[0]
    c.put(
        "/api/v1/organization/online-booking-advance",
        json={
            "min_advance_hours": 0,
            "professional_overrides": [{"professional_id": prof["id"], "min_advance_hours_override": 48}],
        },
    )

    p = _public()
    token = _register_customer(p, phone="61900010006")
    start_at = (datetime.now(timezone.utc) + timedelta(days=5)).isoformat()
    booking = p.post(
        f"/api/v1/public/booking/{org['slug']}",
        json={"service_id": svc["id"], "professional_id": prof["id"], "start_at": start_at},
        headers=_auth(token),
    )
    assert booking.status_code == 201, booking.text
    appointment_id = booking.json()["id"]

    too_soon = (datetime.now(timezone.utc) + timedelta(hours=3)).isoformat()
    resp = p.patch(
        f"/api/v1/public/booking/{org['slug']}/me/appointments/{appointment_id}/reschedule",
        json={"start_at": too_soon},
        headers=_auth(token),
    )
    assert resp.status_code == 422, resp.text


# ---------------------------------------------------------------------
# Agendamento manual/interno NUNCA é afetado por esta regra
# ---------------------------------------------------------------------


def test_agendamento_manual_interno_nao_e_afetado_pela_antecedencia_online(client_as, org_a_actor):
    c = client_as(org_a_actor)
    _enable_online_booking(c)
    c.put(
        "/api/v1/organization/online-booking-advance",
        json={"min_advance_hours": 700, "professional_overrides": []},
    )
    branch = c.post("/api/v1/branches", json={"name": "Matriz", "slug": f"matriz-{uuid.uuid4().hex[:8]}"}).json()
    professional = c.post("/api/v1/professionals", json={"name": "Interna"}).json()
    service = c.post(
        "/api/v1/services", json={"name": "Corte", "default_duration_minutes": 60, "default_price": "100.00"}
    ).json()
    c.put(
        f"/api/v1/professionals/{professional['id']}/services",
        json={"items": [{"service_id": service["id"]}]},
    )
    c.put(
        f"/api/v1/professionals/{professional['id']}/working-hours",
        json={"items": [{"weekday": w, "start_time": "00:00:00", "end_time": "23:59:00"} for w in range(7)]},
    )
    client = c.post("/api/v1/clients", json={"name": "Cliente Balcão"}).json()
    start_at = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()

    resp = c.post(
        "/api/v1/appointments",
        json={
            "branch_id": branch["id"], "client_id": client["id"],
            "items": [{"professional_id": professional["id"], "service_id": service["id"], "start_at": start_at}],
        },
    )
    assert resp.status_code == 201, resp.text


def test_novo_profissional_criado_depois_herda_o_padrao_automaticamente(client_as, org_a_actor):
    c = client_as(org_a_actor)
    _enable_online_booking(c)
    c.put(
        "/api/v1/organization/online-booking-advance",
        json={"min_advance_hours": 9, "professional_overrides": []},
    )
    new_prof = c.post("/api/v1/professionals", json={"name": "Recém-chegado"}).json()
    data = c.get("/api/v1/organization/online-booking-advance").json()
    row = next(p for p in data["professionals"] if p["id"] == new_prof["id"])
    assert row["min_advance_hours_override"] is None
    assert row["effective_min_advance_hours"] == 9


# ---------------------------------------------------------------------
# Service layer — sanidade da combinação `max()`
# ---------------------------------------------------------------------


def test_service_update_settings_atomico_nao_persiste_nada_em_erro(client_as, org_a_actor):
    """Mesma garantia do teste HTTP acima, agora direto no service (sem
    passar pela validação 422 do Pydantic, que já impediria o payload
    de chegar) — confirma que `update_settings` nunca faz `setattr`
    antes de validar TODOS os profissionais do payload."""
    c = client_as(org_a_actor)
    _enable_online_booking(c)
    c.put(
        "/api/v1/organization/online-booking-advance",
        json={"min_advance_hours": 5, "professional_overrides": []},
    )

    session = SessionLocal()
    session.execute(
        text("SELECT set_config('app.current_org_id', :oid, false)"),
        {"oid": str(org_a_actor.organization_id)},
    )
    try:
        payload = OnlineBookingAdvanceUpdate(
            min_advance_hours=50,
            professional_overrides=[
                ProfessionalAdvanceOverrideInput(professional_id=uuid.uuid4(), min_advance_hours_override=10)
            ],
        )
        try:
            online_booking_advance_service.update_settings(session, org_a_actor.organization_id, payload)
            raised = False
        except ValidationDomainError:
            raised = True
        session.rollback()
    finally:
        session.close()

    assert raised
    check = c.get("/api/v1/organization/online-booking-advance").json()
    assert check["min_advance_hours"] == 5
