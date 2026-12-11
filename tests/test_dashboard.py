"""Testes do Dashboard/BI (`services/dashboard.py`) — foco em REGRAS DE
DADOS, não renderização (item 17 do pedido). Direto no service layer via
`SessionLocal`, construindo Appointment/Order/OrderItem/Payment
diretamente pelo ORM (não via `services/appointments.py`/`orders.py`)
porque estes testes precisam de datas HISTÓRICAS controladas (mês
passado, ano passado, "90 dias atrás") que os serviços reais não
permitem simular (`close_order` sempre usa `datetime.now()`).

Cobertura: isolamento multi-tenant, filtro de unidade, período atual x
comparativo, faturamento (soma de `OrderItem` de comanda FECHADA, nunca
`AppointmentItem`/estimativa), ticket médio (incl. divisão por zero),
clientes únicos, cliente novo por primeira visita real, taxa de faltas
com elegibilidade, pontos percentuais na comparação de taxas, top
serviços, desempenho por profissional, formas de pagamento (bucket),
novos×recorrentes, retenção 90 dias com censura temporal, status por
código interno, e a prova explícita de que nenhuma query duplica
faturamento por causa de JOIN 1:N entre Order/OrderItem/Payment."""
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy import text

from nexasalon_api.core.actor import ActorContext
from nexasalon_api.core.db import SessionLocal
from nexasalon_api.core.exceptions import ValidationDomainError
from nexasalon_api.models.appointment import Appointment, AppointmentItem
from nexasalon_api.models.cash_register import CashRegister
from nexasalon_api.models.client import Client
from nexasalon_api.models.enums import (
    AppointmentStatus,
    BenefitType,
    CardBrand,
    CashRegisterStatus,
    OrderStatus,
    PaymentFeeStatus,
    PaymentMethod,
)
from nexasalon_api.models.identity import User
from nexasalon_api.models.order import Order, OrderItem, OrderProductItem, Payment
from nexasalon_api.models.organization import Branch, Organization
from nexasalon_api.models.product import Product
from nexasalon_api.models.professional import Professional
from nexasalon_api.models.service import Service
from nexasalon_api.schemas.dashboard import PaymentMethodBucket
from nexasalon_api.services import dashboard as dashboard_service
from nexasalon_api.services import professionals

_TZ = timezone(timedelta(hours=-3))


@pytest.fixture()
def org_session():
    org_id = uuid.uuid4()
    with SessionLocal() as session:
        session.execute(text("SELECT set_config('app.current_org_id', :oid, false)"), {"oid": str(org_id)})
        session.add(Organization(id=org_id, name="Org dashboard", slug=f"org-dash-{org_id.hex[:8]}"))
        session.flush()
        yield session, org_id
        session.rollback()


def _actor(session, org_id) -> ActorContext:
    user = User(email=f"user-{uuid.uuid4().hex[:8]}@nexasalon.local", name="Usuário Teste")
    session.add(user)
    session.flush()
    return ActorContext(
        organization_id=org_id, user_id=user.id, membership_id=uuid.uuid4(), role_id=uuid.uuid4(),
        role_name="Owner", permissions=frozenset({"dashboard.view"}),
    )


def _branch(session, org_id, name="Unidade") -> Branch:
    b = Branch(organization_id=org_id, name=name, slug=f"{name.lower()}-{uuid.uuid4().hex[:8]}")
    session.add(b)
    session.flush()
    return b


def _client(session, org_id, name="Cliente") -> Client:
    c = Client(organization_id=org_id, name=name)
    session.add(c)
    session.flush()
    return c


def _professional(session, org_id, branch_id, name="Profissional") -> Professional:
    p = Professional(organization_id=org_id, branch_id=branch_id, name=name)
    session.add(p)
    session.flush()
    return p


def _service(session, org_id, name="Serviço") -> Service:
    s = Service(organization_id=org_id, name=name, default_duration_minutes=60, default_price=Decimal("100.00"))
    session.add(s)
    session.flush()
    return s


def _cash_register(session, org_id, branch_id, user_id) -> CashRegister:
    cr = CashRegister(
        organization_id=org_id, branch_id=branch_id, opened_by=user_id, opened_by_name="Caixa Teste",
        initial_amount=Decimal("0"), status=CashRegisterStatus.OPEN,
    )
    session.add(cr)
    session.flush()
    return cr


_order_number_counter = 0


def _next_order_number() -> int:
    global _order_number_counter
    _order_number_counter += 1
    return _order_number_counter


def _appointment(
    session, org_id, branch_id, client_id, professional_id, service_id, *,
    start_at: datetime, duration_minutes=60, status=AppointmentStatus.SCHEDULED, price=Decimal("100.00"),
) -> Appointment:
    appt = Appointment(organization_id=org_id, branch_id=branch_id, client_id=client_id, status=status)
    session.add(appt)
    session.flush()
    item = AppointmentItem(
        organization_id=org_id, appointment_id=appt.id, service_id=service_id, professional_id=professional_id,
        start_at=start_at, end_at=start_at + timedelta(minutes=duration_minutes), duration_minutes=duration_minutes,
        price=price,
    )
    session.add(item)
    session.flush()
    session.refresh(appt)
    return appt


def _closed_order(
    session, org_id, branch_id, client_id, appointment_id, *,
    closed_at: datetime,
    items: list[dict],
    payments: list[dict],
    cash_register_id,
    # Competência de venda (correção priorizada) — `Order.created_at`,
    # agora a fonte real usada por `services/dashboard.py` pra
    # Faturamento/Recebido/etc. Default = `closed_at` (comportamento
    # IDÊNTICO ao de antes desta correção para TODOS os testes
    # existentes, que nunca precisaram diferenciar as duas datas) — só
    # os testes NOVOS de competência passam um `created_at` diferente
    # de propósito.
    created_at: datetime | None = None,
) -> Order:
    order = Order(
        organization_id=org_id, order_number=_next_order_number(), appointment_id=appointment_id,
        branch_id=branch_id, client_id=client_id, status=OrderStatus.CLOSED, closed_at=closed_at,
        created_at=created_at if created_at is not None else closed_at,
    )
    session.add(order)
    session.flush()
    for it in items:
        session.add(
            OrderItem(
                organization_id=org_id, order_id=order.id, service_id=it["service_id"],
                professional_id=it["professional_id"], duration_minutes=it.get("duration_minutes", 60),
                price=it["price"], service_name=it.get("service_name", "Serviço"),
                professional_name=it.get("professional_name", "Profissional"),
                # Etapa "Benefício por Item" — Fidelidade/Cortesia, opcional
                # (default None+None = sem benefício, comportamento de
                # sempre pros testes que já existiam antes desta chave).
                benefit_type=it.get("benefit_type"), benefit_amount=it.get("benefit_amount"),
            )
        )
    for p in payments:
        session.add(
            Payment(
                organization_id=org_id, order_id=order.id, cash_register_id=cash_register_id,
                method=p["method"], amount=p["amount"], created_by_name="Teste",
                card_brand=p.get("card_brand"), fee_status=p.get("fee_status"),
                fee_percent_snapshot=p.get("fee_percent_snapshot"),
                fee_amount_snapshot=p.get("fee_amount_snapshot"),
                net_amount_snapshot=p.get("net_amount_snapshot"),
                # Data REAL de registro do pagamento (item 4 do pedido:
                # "Payment continua com sua própria data") — default =
                # `closed_at` da comanda (comportamento de sempre); só os
                # testes novos de competência passam um valor diferente
                # de propósito (pagamento registrado em dia posterior ao
                # da comanda).
                **({"created_at": p["created_at"]} if "created_at" in p else {}),
            )
        )
    session.flush()
    return order


def _sale(
    session, org_id, branch_id, client_id, professional_id, service_id, cash_register_id, *,
    closed_at: datetime, price=Decimal("100.00"), method=PaymentMethod.PIX,
    service_name="Serviço", professional_name="Profissional", appointment_status=AppointmentStatus.PAID,
    created_at: datetime | None = None,
) -> Order:
    """Atalho: 1 agendamento + 1 comanda fechada com 1 item + 1 pagamento
    — o caso comum usado pela maioria dos testes de faturamento.
    `created_at` (opcional) = competência de venda; default = `closed_at`
    (mesmo comportamento de sempre pros testes que não diferenciam as
    duas datas)."""
    appt = _appointment(
        session, org_id, branch_id, client_id, professional_id, service_id,
        start_at=(created_at or closed_at) - timedelta(hours=1), status=appointment_status, price=price,
    )
    return _closed_order(
        session, org_id, branch_id, client_id, appt.id, closed_at=closed_at, created_at=created_at,
        items=[
            {
                "service_id": service_id, "professional_id": professional_id, "price": price,
                "service_name": service_name, "professional_name": professional_name,
            }
        ],
        # Payment.created_at (correção "Recebido = Payment.created_at")
        # — default = a MESMA data de `closed_at`/`created_at` da
        # comanda (nunca "agora", o server_default), preservando o
        # comportamento de TODOS os testes existentes que nunca
        # diferenciaram as duas datas. Só os testes novos de competência
        # passam um `created_at` de Payment diferente de propósito.
        payments=[{"method": method, "amount": price, "created_at": created_at or closed_at}],
        cash_register_id=cash_register_id,
    )


def _dt(y, m, d, h=10):
    return datetime(y, m, d, h, 0, tzinfo=_TZ)


# ---------------------------------------------------------------------------
# Isolamento / filtros
# ---------------------------------------------------------------------------


def test_isolamento_entre_organizacoes(org_session):
    session, org_a = org_session
    actor_a = _actor(session, org_a)
    branch_a = _branch(session, org_a)
    client_a = _client(session, org_a)
    prof_a = _professional(session, org_a, branch_a.id)
    cr_a = _cash_register(session, org_a, branch_a.id, actor_a.user_id)
    service_a = _service(session, org_a)
    _sale(session, org_a, branch_a.id, client_a.id, prof_a.id, service_a.id, cr_a.id, closed_at=_dt(2026, 8, 10), price=Decimal("100"))

    org_b = uuid.uuid4()
    session.execute(text("SELECT set_config('app.current_org_id', :oid, false)"), {"oid": str(org_b)})
    session.add(Organization(id=org_b, name="Org B", slug=f"org-b-{org_b.hex[:8]}"))
    session.flush()
    actor_b = _actor(session, org_b)
    branch_b = _branch(session, org_b)
    client_b = _client(session, org_b)
    prof_b = _professional(session, org_b, branch_b.id)
    cr_b = _cash_register(session, org_b, branch_b.id, actor_b.user_id)
    service_b = _service(session, org_b)
    _sale(session, org_b, branch_b.id, client_b.id, prof_b.id, service_b.id, cr_b.id, closed_at=_dt(2026, 8, 10), price=Decimal("500"))

    # volta pro contexto de RLS da org A antes de consultar (troca de
    # `app.current_org_id` — mesma mecânica de `get_db` numa request real).
    session.execute(text("SELECT set_config('app.current_org_id', :oid, false)"), {"oid": str(org_a)})

    overview = dashboard_service.get_overview(
        session, actor_a, branch_id=None, date_from=_dt(2026, 8, 1, 0), date_to=_dt(2026, 9, 1, 0),
        compare_from=None, compare_to=None,
    )
    assert overview.kpis.revenue.value == Decimal("100")  # nunca R$600 (100+500) — org B não vaza pra org A.


def test_filtro_por_unidade(org_session):
    session, org_id = org_session
    actor = _actor(session, org_id)
    branch1 = _branch(session, org_id, "Unidade 1")
    branch2 = _branch(session, org_id, "Unidade 2")
    client = _client(session, org_id)
    prof1 = _professional(session, org_id, branch1.id)
    prof2 = _professional(session, org_id, branch2.id)
    cr1 = _cash_register(session, org_id, branch1.id, actor.user_id)
    cr2 = _cash_register(session, org_id, branch2.id, actor.user_id)
    service_id = _service(session, org_id).id
    _sale(session, org_id, branch1.id, client.id, prof1.id, service_id, cr1.id, closed_at=_dt(2026, 8, 10), price=Decimal("100"))
    _sale(session, org_id, branch2.id, client.id, prof2.id, service_id, cr2.id, closed_at=_dt(2026, 8, 10), price=Decimal("250"))

    overview_branch1 = dashboard_service.get_overview(
        session, actor, branch_id=branch1.id, date_from=_dt(2026, 8, 1, 0), date_to=_dt(2026, 9, 1, 0),
        compare_from=None, compare_to=None,
    )
    overview_all = dashboard_service.get_overview(
        session, actor, branch_id=None, date_from=_dt(2026, 8, 1, 0), date_to=_dt(2026, 9, 1, 0),
        compare_from=None, compare_to=None,
    )
    assert overview_branch1.kpis.revenue.value == Decimal("100")
    assert overview_all.kpis.revenue.value == Decimal("350")


def test_periodo_atual_conta_so_vendas_dentro_do_intervalo(org_session):
    session, org_id = org_session
    actor = _actor(session, org_id)
    branch = _branch(session, org_id)
    client = _client(session, org_id)
    prof = _professional(session, org_id, branch.id)
    cr = _cash_register(session, org_id, branch.id, actor.user_id)
    service_id = _service(session, org_id).id
    _sale(session, org_id, branch.id, client.id, prof.id, service_id, cr.id, closed_at=_dt(2026, 7, 31, 23), price=Decimal("10"))  # antes
    _sale(session, org_id, branch.id, client.id, prof.id, service_id, cr.id, closed_at=_dt(2026, 8, 15), price=Decimal("100"))  # dentro
    _sale(session, org_id, branch.id, client.id, prof.id, service_id, cr.id, closed_at=_dt(2026, 9, 1), price=Decimal("10"))  # depois (exclusive)

    overview = dashboard_service.get_overview(
        session, actor, branch_id=None, date_from=_dt(2026, 8, 1, 0), date_to=_dt(2026, 9, 1, 0),
        compare_from=None, compare_to=None,
    )
    assert overview.kpis.revenue.value == Decimal("100")


# ---------------------------------------------------------------------------
# Faturamento / ticket médio / clientes
# ---------------------------------------------------------------------------


def test_faturamento_usa_orderitem_de_comanda_fechada_nao_orderitem_de_comanda_aberta(org_session):
    """Uma comanda ABERTA (nunca fechada, nenhum pagamento registrado)
    não pode contar como faturamento — senão "faturamento" viraria
    estimativa de agendamento em vez de dinheiro recebido."""
    session, org_id = org_session
    actor = _actor(session, org_id)
    branch = _branch(session, org_id)
    client = _client(session, org_id)
    prof = _professional(session, org_id, branch.id)
    service_id = _service(session, org_id).id

    appt = _appointment(session, org_id, branch.id, client.id, prof.id, service_id, start_at=_dt(2026, 8, 10, 9))
    order = Order(
        organization_id=org_id, order_number=_next_order_number(), appointment_id=appt.id, branch_id=branch.id,
        client_id=client.id, status=OrderStatus.OPEN,
    )
    session.add(order)
    session.flush()
    session.add(
        OrderItem(
            organization_id=org_id, order_id=order.id, service_id=service_id, professional_id=prof.id,
            duration_minutes=60, price=Decimal("9999.00"), service_name="Serviço", professional_name="Profissional",
        )
    )
    session.flush()

    overview = dashboard_service.get_overview(
        session, actor, branch_id=None, date_from=_dt(2026, 8, 1, 0), date_to=_dt(2026, 9, 1, 0),
        compare_from=None, compare_to=None,
    )
    assert overview.kpis.revenue.value == Decimal("0")


def test_faturamento_reflete_preco_editado_da_comanda_nao_o_preco_do_agendamento(org_session):
    """`OrderItem.price` pode ser editado na comanda (lápis na UI) e fica
    independente do `AppointmentItem.price` original — o Dashboard tem
    que ler o preço da COMANDA (o que de fato foi cobrado), não o do
    agendamento (o que foi reservado)."""
    session, org_id = org_session
    actor = _actor(session, org_id)
    branch = _branch(session, org_id)
    client = _client(session, org_id)
    prof = _professional(session, org_id, branch.id)
    cr = _cash_register(session, org_id, branch.id, actor.user_id)
    service_id = _service(session, org_id).id

    appt = _appointment(
        session, org_id, branch.id, client.id, prof.id, service_id, start_at=_dt(2026, 8, 10, 9), price=Decimal("100.00")
    )
    _closed_order(
        session, org_id, branch.id, client.id, appt.id, closed_at=_dt(2026, 8, 10, 10),
        items=[{"service_id": service_id, "professional_id": prof.id, "price": Decimal("70.00")}],  # desconto dado na comanda
        payments=[{"method": PaymentMethod.PIX, "amount": Decimal("70.00")}],
        cash_register_id=cr.id,
    )

    overview = dashboard_service.get_overview(
        session, actor, branch_id=None, date_from=_dt(2026, 8, 1, 0), date_to=_dt(2026, 9, 1, 0),
        compare_from=None, compare_to=None,
    )
    assert overview.kpis.revenue.value == Decimal("70.00")  # nunca 100 (preço do agendamento).


def test_ticket_medio_e_faturamento_dividido_por_comandas_fechadas(org_session):
    session, org_id = org_session
    actor = _actor(session, org_id)
    branch = _branch(session, org_id)
    prof = _professional(session, org_id, branch.id)
    cr = _cash_register(session, org_id, branch.id, actor.user_id)
    service_id = _service(session, org_id).id
    for i, price in enumerate([Decimal("100"), Decimal("300")]):
        client = _client(session, org_id, name=f"Cliente {i}")
        _sale(session, org_id, branch.id, client.id, prof.id, service_id, cr.id, closed_at=_dt(2026, 8, 10 + i), price=price)

    overview = dashboard_service.get_overview(
        session, actor, branch_id=None, date_from=_dt(2026, 8, 1, 0), date_to=_dt(2026, 9, 1, 0),
        compare_from=None, compare_to=None,
    )
    assert overview.kpis.revenue.value == Decimal("400")
    assert overview.kpis.ticket_average.value == Decimal("200.00")  # 400 / 2 comandas


def test_ticket_medio_zero_sem_erro_quando_nao_ha_comandas(org_session):
    session, org_id = org_session
    actor = _actor(session, org_id)
    overview = dashboard_service.get_overview(
        session, actor, branch_id=None, date_from=_dt(2026, 8, 1, 0), date_to=_dt(2026, 9, 1, 0),
        compare_from=None, compare_to=None,
    )
    assert overview.kpis.ticket_average.value == Decimal("0")
    assert overview.kpis.revenue.value == Decimal("0")


def test_clientes_atendidos_conta_unicos_nao_numero_de_comandas(org_session):
    session, org_id = org_session
    actor = _actor(session, org_id)
    branch = _branch(session, org_id)
    client = _client(session, org_id)
    prof = _professional(session, org_id, branch.id)
    cr = _cash_register(session, org_id, branch.id, actor.user_id)
    service_id = _service(session, org_id).id
    # mesmo cliente, 2 comandas fechadas no período.
    _sale(session, org_id, branch.id, client.id, prof.id, service_id, cr.id, closed_at=_dt(2026, 8, 5), price=Decimal("50"))
    _sale(session, org_id, branch.id, client.id, prof.id, service_id, cr.id, closed_at=_dt(2026, 8, 20), price=Decimal("50"))

    overview = dashboard_service.get_overview(
        session, actor, branch_id=None, date_from=_dt(2026, 8, 1, 0), date_to=_dt(2026, 9, 1, 0),
        compare_from=None, compare_to=None,
    )
    assert overview.kpis.clients_served.value == Decimal("1")
    assert overview.kpis.revenue.value == Decimal("100")


def test_cliente_novo_usa_primeira_visita_real_nao_created_at(org_session):
    session, org_id = org_session
    actor = _actor(session, org_id)
    branch = _branch(session, org_id)
    prof = _professional(session, org_id, branch.id)
    cr = _cash_register(session, org_id, branch.id, actor.user_id)
    service_id = _service(session, org_id).id

    # Cliente cadastrado há muito tempo (created_at antigo) mas cuja
    # PRIMEIRA comanda fechada só acontece dentro do período — conta
    # como novo (a definição é "primeira visita real", não cadastro).
    client_new = _client(session, org_id, name="Cliente Novo")
    client_new.created_at = _dt(2020, 1, 1)
    session.flush()
    _sale(session, org_id, branch.id, client_new.id, prof.id, service_id, cr.id, closed_at=_dt(2026, 8, 10), price=Decimal("100"))

    # Cliente recorrente: primeira visita foi ANTES do período (em
    # julho); uma segunda visita cai dentro do período — não deve
    # contar como novo cliente em agosto.
    client_returning = _client(session, org_id, name="Cliente Recorrente")
    _sale(session, org_id, branch.id, client_returning.id, prof.id, service_id, cr.id, closed_at=_dt(2026, 7, 5), price=Decimal("80"))
    _sale(session, org_id, branch.id, client_returning.id, prof.id, service_id, cr.id, closed_at=_dt(2026, 8, 12), price=Decimal("80"))

    overview = dashboard_service.get_overview(
        session, actor, branch_id=None, date_from=_dt(2026, 8, 1, 0), date_to=_dt(2026, 9, 1, 0),
        compare_from=None, compare_to=None,
    )
    assert overview.kpis.new_clients.value == Decimal("1")
    assert overview.kpis.clients_served.value == Decimal("2")


# ---------------------------------------------------------------------------
# Agendamentos / faltas / pontos percentuais
# ---------------------------------------------------------------------------


def test_taxa_de_faltas_usa_elegiveis_excluindo_cancelados(org_session):
    session, org_id = org_session
    actor = _actor(session, org_id)
    branch = _branch(session, org_id)
    client = _client(session, org_id)
    prof = _professional(session, org_id, branch.id)
    service_id = _service(session, org_id).id

    _appointment(session, org_id, branch.id, client.id, prof.id, service_id, start_at=_dt(2026, 8, 5, 9), status=AppointmentStatus.NO_SHOW)
    _appointment(session, org_id, branch.id, client.id, prof.id, service_id, start_at=_dt(2026, 8, 6, 9), status=AppointmentStatus.CONFIRMED)
    _appointment(session, org_id, branch.id, client.id, prof.id, service_id, start_at=_dt(2026, 8, 7, 9), status=AppointmentStatus.CANCELLED)

    overview = dashboard_service.get_overview(
        session, actor, branch_id=None, date_from=_dt(2026, 8, 1, 0), date_to=_dt(2026, 9, 1, 0),
        compare_from=None, compare_to=None,
    )
    # elegíveis = NO_SHOW + CONFIRMED (cancelado fica de fora do denominador) = 2; faltas = 1 -> 50%.
    assert overview.kpis.no_show_rate.value == Decimal("50.00")
    assert overview.kpis.appointments_count.value == Decimal("3")  # agendamentos conta TODOS, inclusive cancelado.


def test_pontos_percentuais_na_comparacao_de_taxa_nao_percentual_de_percentual(org_session):
    session, org_id = org_session
    actor = _actor(session, org_id)
    branch = _branch(session, org_id)
    client = _client(session, org_id)
    prof = _professional(session, org_id, branch.id)
    service_id = _service(session, org_id).id

    # Julho: 10 elegíveis, 8 faltas -> 80%.
    for i in range(8):
        _appointment(session, org_id, branch.id, client.id, prof.id, service_id, start_at=_dt(2026, 7, 1 + i, 9), status=AppointmentStatus.NO_SHOW)
    for i in range(2):
        _appointment(session, org_id, branch.id, client.id, prof.id, service_id, start_at=_dt(2026, 7, 9 + i, 9), status=AppointmentStatus.CONFIRMED)
    # Agosto: 10 elegíveis, 2 faltas -> 20%.
    for i in range(2):
        _appointment(session, org_id, branch.id, client.id, prof.id, service_id, start_at=_dt(2026, 8, 1 + i, 9), status=AppointmentStatus.NO_SHOW)
    for i in range(8):
        _appointment(session, org_id, branch.id, client.id, prof.id, service_id, start_at=_dt(2026, 8, 3 + i, 9), status=AppointmentStatus.CONFIRMED)

    overview = dashboard_service.get_overview(
        session, actor, branch_id=None, date_from=_dt(2026, 8, 1, 0), date_to=_dt(2026, 9, 1, 0),
        compare_from=_dt(2026, 7, 1, 0), compare_to=_dt(2026, 8, 1, 0),
    )
    kpi = overview.kpis.no_show_rate
    assert kpi.value == Decimal("20.00")
    assert kpi.comparison_value == Decimal("80.00")
    assert kpi.delta_points == pytest.approx(-60.0)  # 20 - 80, NUNCA "-75%" (percentual de percentual).
    assert kpi.delta_percent is None  # taxa nunca usa delta_percent como comparação principal.


def test_divisao_por_zero_periodo_anterior_zero_nao_gera_infinity_nem_nan(org_session):
    session, org_id = org_session
    actor = _actor(session, org_id)
    branch = _branch(session, org_id)
    client = _client(session, org_id)
    prof = _professional(session, org_id, branch.id)
    cr = _cash_register(session, org_id, branch.id, actor.user_id)
    service_id = _service(session, org_id).id
    # sem nenhuma venda em julho (comparativo) — só em agosto.
    _sale(session, org_id, branch.id, client.id, prof.id, service_id, cr.id, closed_at=_dt(2026, 8, 10), price=Decimal("150"))

    overview = dashboard_service.get_overview(
        session, actor, branch_id=None, date_from=_dt(2026, 8, 1, 0), date_to=_dt(2026, 9, 1, 0),
        compare_from=_dt(2026, 7, 1, 0), compare_to=_dt(2026, 8, 1, 0),
    )
    kpi = overview.kpis.revenue
    assert kpi.has_comparison is True
    assert kpi.comparison_value == Decimal("0")
    assert kpi.delta_absolute == Decimal("150")
    assert kpi.delta_percent is None  # "sem base de comparação" — nunca Infinity/NaN.


def test_sem_periodo_comparativo_kpi_marca_has_comparison_false(org_session):
    session, org_id = org_session
    actor = _actor(session, org_id)
    overview = dashboard_service.get_overview(
        session, actor, branch_id=None, date_from=_dt(2026, 8, 1, 0), date_to=_dt(2026, 9, 1, 0),
        compare_from=None, compare_to=None,
    )
    assert overview.kpis.revenue.has_comparison is False
    assert overview.kpis.revenue.comparison_value is None
    assert overview.kpis.revenue.delta_percent is None


def test_data_final_antes_da_inicial_e_rejeitada(org_session):
    session, org_id = org_session
    actor = _actor(session, org_id)
    with pytest.raises(ValidationDomainError):
        dashboard_service.get_overview(
            session, actor, branch_id=None, date_from=_dt(2026, 8, 31, 0), date_to=_dt(2026, 8, 1, 0),
            compare_from=None, compare_to=None,
        )


# ---------------------------------------------------------------------------
# Top serviços / profissionais / formas de pagamento
# ---------------------------------------------------------------------------


def test_top_servicos_agrega_por_servico_sem_duplicar_faturamento(org_session):
    """UMA comanda com 2 serviços e pagamento MISTO (2 lançamentos de
    Payment) — o join Order->OrderItem->Payment é o risco clássico de
    duplicar faturamento (produto cartesiano 2 itens x 2 pagamentos =
    4 linhas). `_fetch_period_data` nunca faz esse join junto; este
    teste prova que o total bate exatamente com a soma dos itens."""
    session, org_id = org_session
    actor = _actor(session, org_id)
    branch = _branch(session, org_id)
    client = _client(session, org_id)
    prof = _professional(session, org_id, branch.id)
    cr = _cash_register(session, org_id, branch.id, actor.user_id)
    corte_id = _service(session, org_id, name="Corte").id
    coloracao_id = _service(session, org_id, name="Coloração").id

    appt = _appointment(session, org_id, branch.id, client.id, prof.id, corte_id, start_at=_dt(2026, 8, 10, 9))
    _closed_order(
        session, org_id, branch.id, client.id, appt.id, closed_at=_dt(2026, 8, 10, 11),
        items=[
            {"service_id": corte_id, "professional_id": prof.id, "price": Decimal("100"), "service_name": "Corte"},
            {"service_id": coloracao_id, "professional_id": prof.id, "price": Decimal("280"), "service_name": "Coloração"},
        ],
        payments=[
            {"method": PaymentMethod.PIX, "amount": Decimal("200")},
            {"method": PaymentMethod.CREDIT, "amount": Decimal("180")},
        ],
        cash_register_id=cr.id,
    )

    overview = dashboard_service.get_overview(
        session, actor, branch_id=None, date_from=_dt(2026, 8, 1, 0), date_to=_dt(2026, 9, 1, 0),
        compare_from=None, compare_to=None,
    )
    assert overview.kpis.revenue.value == Decimal("380")  # 100+280, nunca 760 (x2) nem 1520 (x4).
    services_by_name = {row.service_name: row for row in overview.top_services}
    assert services_by_name["Corte"].revenue == Decimal("100")
    assert services_by_name["Coloração"].revenue == Decimal("280")
    assert services_by_name["Corte"].quantity == 1
    total_top_services = sum((r.revenue for r in overview.top_services), Decimal("0"))
    assert total_top_services == Decimal("380")

    payment_total = sum((r.amount for r in overview.payment_methods), Decimal("0"))
    assert payment_total == Decimal("380")  # formas de pagamento também não duplica.


# ---------------------------------------------------------------------------
# Faturamento × Recebido — reconciliação (`RevenueReconciliation`, drill-down
# de `revenue`). Três conceitos que NUNCA se misturam: Faturamento
# (`OrderItem`, o que foi vendido) sempre vem do drill-down `revenue`;
# Recebido (`Payment.amount`, o que entrou de fato) só aparece aqui — a
# soma de pagamentos nunca altera o valor de Faturamento, só sinaliza
# pendência/excedente.
# ---------------------------------------------------------------------------


def _overview(session, actor, *, date_from=None, date_to=None, branch_id=None):
    return dashboard_service.get_overview(
        session, actor, branch_id=branch_id,
        date_from=date_from or _dt(2026, 8, 1, 0), date_to=date_to or _dt(2026, 9, 1, 0),
        compare_from=None, compare_to=None,
    )


def _revenue_detail(session, actor):
    return dashboard_service.get_kpi_detail(
        session, actor, key="revenue", branch_id=None, date_from=_dt(2026, 8, 1, 0), date_to=_dt(2026, 9, 1, 0),
        compare_from=None, compare_to=None,
    )


def test_reconciliacao_comanda_paga_exatamente_o_total(org_session):
    """Comanda de R$800 paga R$800 (um único pagamento) — sem
    pendência, sem excedente."""
    session, org_id = org_session
    actor = _actor(session, org_id)
    branch = _branch(session, org_id)
    client = _client(session, org_id)
    prof = _professional(session, org_id, branch.id)
    cr = _cash_register(session, org_id, branch.id, actor.user_id)
    service_id = _service(session, org_id).id

    appt = _appointment(session, org_id, branch.id, client.id, prof.id, service_id, start_at=_dt(2026, 8, 10, 9))
    _closed_order(
        session, org_id, branch.id, client.id, appt.id, closed_at=_dt(2026, 8, 10, 11),
        items=[{"service_id": service_id, "professional_id": prof.id, "price": Decimal("800")}],
        payments=[{"method": PaymentMethod.CASH, "amount": Decimal("800")}],
        cash_register_id=cr.id,
    )

    detail = _revenue_detail(session, actor)
    assert detail.kpi.value == Decimal("800")
    assert detail.reconciliation is not None
    assert detail.reconciliation.revenue == Decimal("800")
    assert detail.reconciliation.received == Decimal("800")
    assert detail.reconciliation.pending_amount == Decimal("0")
    assert detail.reconciliation.overpaid_amount == Decimal("0")


def test_reconciliacao_pagamento_misto_nao_duplica_faturamento_nem_gera_diferenca(org_session):
    """R$300 Pix + R$500 Crédito numa comanda de R$800 — Faturamento
    continua R$800 (nunca 1600, nunca a soma de linhas de pagamento
    tratada como se fosse item vendido), Recebido bate exatamente,
    sem pendência nem excedente."""
    session, org_id = org_session
    actor = _actor(session, org_id)
    branch = _branch(session, org_id)
    client = _client(session, org_id)
    prof = _professional(session, org_id, branch.id)
    cr = _cash_register(session, org_id, branch.id, actor.user_id)
    service_id = _service(session, org_id).id

    appt = _appointment(session, org_id, branch.id, client.id, prof.id, service_id, start_at=_dt(2026, 8, 10, 9))
    _closed_order(
        session, org_id, branch.id, client.id, appt.id, closed_at=_dt(2026, 8, 10, 11),
        items=[{"service_id": service_id, "professional_id": prof.id, "price": Decimal("800")}],
        payments=[
            {"method": PaymentMethod.PIX, "amount": Decimal("300")},
            {"method": PaymentMethod.CREDIT, "amount": Decimal("500")},
        ],
        cash_register_id=cr.id,
    )

    detail = _revenue_detail(session, actor)
    assert detail.kpi.value == Decimal("800")
    assert detail.reconciliation.revenue == Decimal("800")
    assert detail.reconciliation.received == Decimal("800")
    assert detail.reconciliation.pending_amount == Decimal("0")
    assert detail.reconciliation.overpaid_amount == Decimal("0")


def test_reconciliacao_pagamento_abaixo_do_total_vira_pendencia_sem_reduzir_faturamento(org_session):
    """Comanda de R$800 com só R$600 registrados em `Payment` (dado
    inconsistente, fora do fluxo normal de `close_order`) — Faturamento
    continua R$800 (o que foi VENDIDO não muda), Recebido reflete os
    R$600 reais, e a diferença aparece como pendência, nunca reduz o
    Faturamento."""
    session, org_id = org_session
    actor = _actor(session, org_id)
    branch = _branch(session, org_id)
    client = _client(session, org_id)
    prof = _professional(session, org_id, branch.id)
    cr = _cash_register(session, org_id, branch.id, actor.user_id)
    service_id = _service(session, org_id).id

    appt = _appointment(session, org_id, branch.id, client.id, prof.id, service_id, start_at=_dt(2026, 8, 10, 9))
    _closed_order(
        session, org_id, branch.id, client.id, appt.id, closed_at=_dt(2026, 8, 10, 11),
        items=[{"service_id": service_id, "professional_id": prof.id, "price": Decimal("800")}],
        payments=[{"method": PaymentMethod.CASH, "amount": Decimal("600")}],
        cash_register_id=cr.id,
    )

    detail = _revenue_detail(session, actor)
    assert detail.kpi.value == Decimal("800")  # Faturamento não cai por causa de pagamento parcial.
    assert detail.reconciliation.revenue == Decimal("800")
    assert detail.reconciliation.received == Decimal("600")
    assert detail.reconciliation.pending_amount == Decimal("200")
    assert detail.reconciliation.overpaid_amount == Decimal("0")


def test_reconciliacao_pagamento_acima_do_total_nao_infla_faturamento(org_session):
    """Comanda de R$800 com R$850 registrados em `Payment` (troco não
    lançado / erro de lançamento) — Faturamento continua exatamente
    R$800 (NUNCA lê `Payment`, item 6 do pedido), o excedente de R$50
    aparece só como `overpaid_amount`, nunca como faturamento
    adicional."""
    session, org_id = org_session
    actor = _actor(session, org_id)
    branch = _branch(session, org_id)
    client = _client(session, org_id)
    prof = _professional(session, org_id, branch.id)
    cr = _cash_register(session, org_id, branch.id, actor.user_id)
    service_id = _service(session, org_id).id

    appt = _appointment(session, org_id, branch.id, client.id, prof.id, service_id, start_at=_dt(2026, 8, 10, 9))
    _closed_order(
        session, org_id, branch.id, client.id, appt.id, closed_at=_dt(2026, 8, 10, 11),
        items=[{"service_id": service_id, "professional_id": prof.id, "price": Decimal("800")}],
        payments=[{"method": PaymentMethod.CASH, "amount": Decimal("850")}],
        cash_register_id=cr.id,
    )

    detail = _revenue_detail(session, actor)
    assert detail.kpi.value == Decimal("800")  # NUNCA 850 — Faturamento não lê Payment.
    assert detail.reconciliation.revenue == Decimal("800")
    assert detail.reconciliation.received == Decimal("850")
    assert detail.reconciliation.pending_amount == Decimal("0")
    assert detail.reconciliation.overpaid_amount == Decimal("50")


def test_reconciliacao_multiplos_servicos_na_mesma_comanda_soma_corretamente(org_session):
    """Comanda com 2 serviços (R$120 + R$680 = R$800) e pagamento exato
    — Faturamento soma os 2 itens sem duplicar por causa do JOIN com
    Payment, Recebido bate, sem pendência/excedente."""
    session, org_id = org_session
    actor = _actor(session, org_id)
    branch = _branch(session, org_id)
    client = _client(session, org_id)
    prof = _professional(session, org_id, branch.id)
    cr = _cash_register(session, org_id, branch.id, actor.user_id)
    corte_id = _service(session, org_id, name="Corte").id
    coloracao_id = _service(session, org_id, name="Coloração").id

    appt = _appointment(session, org_id, branch.id, client.id, prof.id, corte_id, start_at=_dt(2026, 8, 10, 9))
    _closed_order(
        session, org_id, branch.id, client.id, appt.id, closed_at=_dt(2026, 8, 10, 11),
        items=[
            {"service_id": corte_id, "professional_id": prof.id, "price": Decimal("120"), "service_name": "Corte"},
            {"service_id": coloracao_id, "professional_id": prof.id, "price": Decimal("680"), "service_name": "Coloração"},
        ],
        payments=[{"method": PaymentMethod.PIX, "amount": Decimal("800")}],
        cash_register_id=cr.id,
    )

    detail = _revenue_detail(session, actor)
    assert detail.kpi.value == Decimal("800")
    assert detail.reconciliation.revenue == Decimal("800")
    assert detail.reconciliation.received == Decimal("800")
    assert detail.reconciliation.pending_amount == Decimal("0")
    assert detail.reconciliation.overpaid_amount == Decimal("0")


def test_reconciliacao_nao_faz_netting_entre_comandas_diferentes(org_session):
    """Uma comanda paga R$50 A MAIS e outra paga R$30 A MENOS não podem
    se cancelar num único "diferença líquida" — cada uma é uma
    inconsistência distinta, calculada POR COMANDA (item explícito:
    "não misture essas granularidades")."""
    session, org_id = org_session
    actor = _actor(session, org_id)
    branch = _branch(session, org_id)
    prof = _professional(session, org_id, branch.id)
    cr = _cash_register(session, org_id, branch.id, actor.user_id)
    service_id = _service(session, org_id).id

    client_over = _client(session, org_id, name="Cliente Pagou a Mais")
    appt_over = _appointment(session, org_id, branch.id, client_over.id, prof.id, service_id, start_at=_dt(2026, 8, 10, 9))
    _closed_order(
        session, org_id, branch.id, client_over.id, appt_over.id, closed_at=_dt(2026, 8, 10, 11),
        items=[{"service_id": service_id, "professional_id": prof.id, "price": Decimal("200")}],
        payments=[{"method": PaymentMethod.CASH, "amount": Decimal("250")}],
        cash_register_id=cr.id,
    )

    client_under = _client(session, org_id, name="Cliente Pagou a Menos")
    appt_under = _appointment(session, org_id, branch.id, client_under.id, prof.id, service_id, start_at=_dt(2026, 8, 12, 9))
    _closed_order(
        session, org_id, branch.id, client_under.id, appt_under.id, closed_at=_dt(2026, 8, 12, 11),
        items=[{"service_id": service_id, "professional_id": prof.id, "price": Decimal("200")}],
        payments=[{"method": PaymentMethod.CASH, "amount": Decimal("170")}],
        cash_register_id=cr.id,
    )

    detail = _revenue_detail(session, actor)
    assert detail.kpi.value == Decimal("400")  # 200 + 200, Faturamento nunca lê Payment.
    assert detail.reconciliation.revenue == Decimal("400")
    assert detail.reconciliation.received == Decimal("420")  # 250 + 170
    # Nunca (420 - 400) = 20 líquido: são R$30 pendentes de uma comanda
    # e R$50 excedentes de outra, cada um pertence à sua granularidade.
    assert detail.reconciliation.pending_amount == Decimal("30")
    assert detail.reconciliation.overpaid_amount == Decimal("50")


def test_reconciliacao_so_aparece_no_drill_down_de_revenue(org_session):
    """Nenhum outro KPI carrega `reconciliation` — é específico do
    drill-down de Faturamento."""
    session, org_id = org_session
    actor = _actor(session, org_id)
    branch = _branch(session, org_id)
    client = _client(session, org_id)
    prof = _professional(session, org_id, branch.id)
    cr = _cash_register(session, org_id, branch.id, actor.user_id)
    service_id = _service(session, org_id).id
    _sale(session, org_id, branch.id, client.id, prof.id, service_id, cr.id, closed_at=_dt(2026, 8, 10), price=Decimal("100"))

    ticket_detail = dashboard_service.get_kpi_detail(
        session, actor, key="ticket_average", branch_id=None, date_from=_dt(2026, 8, 1, 0), date_to=_dt(2026, 9, 1, 0),
        compare_from=None, compare_to=None,
    )
    assert ticket_detail.reconciliation is None

    received_detail = dashboard_service.get_kpi_detail(
        session, actor, key="received", branch_id=None, date_from=_dt(2026, 8, 1, 0), date_to=_dt(2026, 9, 1, 0),
        compare_from=None, compare_to=None,
    )
    assert received_detail.kpi.value == Decimal("100")
    assert received_detail.reconciliation is None


def test_desempenho_por_profissional_agrega_clientes_servicos_faturamento_e_ticket(org_session):
    session, org_id = org_session
    actor = _actor(session, org_id)
    branch = _branch(session, org_id)
    prof1 = _professional(session, org_id, branch.id, name="Ianka")
    prof2 = _professional(session, org_id, branch.id, name="Duda")
    cr = _cash_register(session, org_id, branch.id, actor.user_id)
    service_id = _service(session, org_id).id

    for i in range(2):
        client = _client(session, org_id, name=f"Cliente Ianka {i}")
        _sale(
            session, org_id, branch.id, client.id, prof1.id, service_id, cr.id, closed_at=_dt(2026, 8, 5 + i),
            price=Decimal("150"), professional_name="Ianka",
        )
    client_duda = _client(session, org_id, name="Cliente Duda")
    _sale(
        session, org_id, branch.id, client_duda.id, prof2.id, service_id, cr.id, closed_at=_dt(2026, 8, 8),
        price=Decimal("90"), professional_name="Duda",
    )

    overview = dashboard_service.get_overview(
        session, actor, branch_id=None, date_from=_dt(2026, 8, 1, 0), date_to=_dt(2026, 9, 1, 0),
        compare_from=None, compare_to=None,
    )
    by_name = {row.professional_name: row for row in overview.professionals}
    assert by_name["Ianka"].clients_served == 2
    assert by_name["Ianka"].services_count == 2
    assert by_name["Ianka"].revenue == Decimal("300")
    assert by_name["Ianka"].ticket_average == Decimal("150.00")
    assert by_name["Duda"].revenue == Decimal("90")
    assert by_name["Duda"].ticket_average == Decimal("90.00")


def test_desempenho_por_profissional_continua_apos_desativacao(org_session):
    """Etapa "Arquivamento de Profissional" — teste de regressão
    explícito do exemplo do pedido: John produz R$12.500 em setembro,
    é desativado em outubro, e o Dashboard de setembro continua
    mostrando John normalmente. `_professionals`/`get_overview` nunca
    fazem JOIN com `Professional` nem filtram `is_active` — leem
    inteiramente de `OrderItem.professional_id`/`professional_name`
    (snapshot), então isto precisa continuar valendo mesmo depois da
    desativação real (não só na ausência de filtro)."""
    session, org_id = org_session
    actor = _actor(session, org_id)
    branch = _branch(session, org_id)
    john = _professional(session, org_id, branch.id, name="John")
    cr = _cash_register(session, org_id, branch.id, actor.user_id)
    service_id = _service(session, org_id).id
    client = _client(session, org_id, name="Cliente do John")
    _sale(
        session, org_id, branch.id, client.id, john.id, service_id, cr.id,
        closed_at=_dt(2026, 9, 15), price=Decimal("12500"), professional_name="John",
    )

    professionals.set_professional_active(session, org_id, john.id, False)

    overview = dashboard_service.get_overview(
        session, actor, branch_id=None, date_from=_dt(2026, 9, 1, 0), date_to=_dt(2026, 10, 1, 0),
        compare_from=None, compare_to=None,
    )
    by_name = {row.professional_name: row for row in overview.professionals}
    assert by_name["John"].revenue == Decimal("12500")

    detail = dashboard_service.get_professional_detail(
        session, actor, john.id, branch_id=None, date_from=_dt(2026, 9, 1, 0), date_to=_dt(2026, 10, 1, 0),
    )
    assert detail.professional_name == "John"


def test_formas_de_pagamento_agrupa_metodos_pouco_usados_em_outros(org_session):
    session, org_id = org_session
    actor = _actor(session, org_id)
    branch = _branch(session, org_id)
    client = _client(session, org_id)
    prof = _professional(session, org_id, branch.id)
    cr = _cash_register(session, org_id, branch.id, actor.user_id)
    service_id = _service(session, org_id).id

    _sale(session, org_id, branch.id, client.id, prof.id, service_id, cr.id, closed_at=_dt(2026, 8, 5), price=Decimal("100"), method=PaymentMethod.PIX)
    _sale(session, org_id, branch.id, client.id, prof.id, service_id, cr.id, closed_at=_dt(2026, 8, 6), price=Decimal("50"), method=PaymentMethod.VOUCHER)
    _sale(session, org_id, branch.id, client.id, prof.id, service_id, cr.id, closed_at=_dt(2026, 8, 7), price=Decimal("50"), method=PaymentMethod.LOYALTY_CARD)

    overview = dashboard_service.get_overview(
        session, actor, branch_id=None, date_from=_dt(2026, 8, 1, 0), date_to=_dt(2026, 9, 1, 0),
        compare_from=None, compare_to=None,
    )
    by_bucket = {row.bucket.value: row for row in overview.payment_methods}
    assert by_bucket["pix"].amount == Decimal("100")
    assert by_bucket["other"].amount == Decimal("100")  # voucher (50) + loyalty_card (50)
    assert "credit" not in by_bucket  # método sem nenhum uso não aparece.
    total_percent = round(sum(r.percent for r in overview.payment_methods), 2)
    assert total_percent == pytest.approx(100.0, abs=0.01)


# ---------------------------------------------------------------------------
# Novos x recorrentes / retenção / status
# ---------------------------------------------------------------------------


def test_novos_x_recorrentes_classifica_por_bucket_da_primeira_visita(org_session):
    session, org_id = org_session
    actor = _actor(session, org_id)
    branch = _branch(session, org_id)
    prof = _professional(session, org_id, branch.id)
    cr = _cash_register(session, org_id, branch.id, actor.user_id)
    service_id = _service(session, org_id).id

    client = _client(session, org_id, name="Cliente")
    _sale(session, org_id, branch.id, client.id, prof.id, service_id, cr.id, closed_at=_dt(2026, 8, 2), price=Decimal("50"))
    _sale(session, org_id, branch.id, client.id, prof.id, service_id, cr.id, closed_at=_dt(2026, 8, 20), price=Decimal("50"))

    overview = dashboard_service.get_overview(
        session, actor, branch_id=None, date_from=_dt(2026, 8, 1, 0), date_to=_dt(2026, 9, 1, 0),
        compare_from=None, compare_to=None,
    )
    total_new = sum(p.new_clients for p in overview.new_vs_recurring)
    total_recurring = sum(p.recurring_clients for p in overview.new_vs_recurring)
    assert total_new == 1  # só no bucket da primeira visita (02/08).
    assert total_recurring == 1  # a visita de 20/08 é recorrente.


def test_retencao_90_dias_censura_temporal_exclui_quem_ainda_nao_completou_a_janela(org_session):
    session, org_id = org_session
    actor = _actor(session, org_id)
    branch = _branch(session, org_id)
    cr = _cash_register(session, org_id, branch.id, actor.user_id)
    service_id = _service(session, org_id).id
    now = datetime.now(timezone.utc)

    # Profissionais DISTINTOS por cliente — evita colisão no trigger de
    # overlap (`check_appointment_item_overlap`), que trava por
    # profissional; aqui vários clientes têm o MESMO instante de
    # "primeira visita" de propósito (todos "há 200 dias"), o que
    # colidiria se dividissem o mesmo profissional.
    prof_a = _professional(session, org_id, branch.id, name="Prof A")
    prof_b = _professional(session, org_id, branch.id, name="Prof B")
    prof_c = _professional(session, org_id, branch.id, name="Prof C")

    # Cliente A: primeira visita há 200 dias (bem mais que 90) — elegível
    # — e retornou dentro da janela de 90 dias -> RETORNOU.
    client_a = _client(session, org_id, name="A - retornou")
    first_a = now - timedelta(days=200)
    _sale(session, org_id, branch.id, client_a.id, prof_a.id, service_id, cr.id, closed_at=first_a, price=Decimal("50"))
    _sale(session, org_id, branch.id, client_a.id, prof_a.id, service_id, cr.id, closed_at=first_a + timedelta(days=30), price=Decimal("50"))

    # Cliente B: primeira visita há 200 dias, NUNCA mais voltou -> NÃO RETORNOU (elegível).
    client_b = _client(session, org_id, name="B - nao retornou")
    first_b = now - timedelta(days=200)
    _sale(session, org_id, branch.id, client_b.id, prof_b.id, service_id, cr.id, closed_at=first_b, price=Decimal("50"))

    # Cliente C: primeira visita há só 10 dias — NÃO teve tempo de
    # completar 90 dias ainda -> NÃO deve entrar no denominador (censura).
    client_c = _client(session, org_id, name="C - visita recente demais")
    first_c = now - timedelta(days=10)
    _sale(session, org_id, branch.id, client_c.id, prof_c.id, service_id, cr.id, closed_at=first_c, price=Decimal("50"))

    date_from = now - timedelta(days=365)
    date_to = now + timedelta(days=1)
    overview = dashboard_service.get_overview(
        session, actor, branch_id=None, date_from=date_from, date_to=date_to, compare_from=None, compare_to=None,
    )
    retention = overview.retention
    assert retention.eligible_clients == 2  # A e B só — C fica de fora (censura temporal).
    assert retention.returned_clients == 1  # só A retornou.
    assert retention.rate_percent == pytest.approx(50.0)
    assert retention.note  # limitação/definição sempre documentada, nunca um número sem explicação.


def test_retencao_sem_clientes_elegiveis_nao_inventa_taxa(org_session):
    session, org_id = org_session
    actor = _actor(session, org_id)
    overview = dashboard_service.get_overview(
        session, actor, branch_id=None, date_from=_dt(2026, 8, 1, 0), date_to=_dt(2026, 9, 1, 0),
        compare_from=None, compare_to=None,
    )
    assert overview.retention.eligible_clients == 0
    assert overview.retention.rate_percent is None  # nunca 0% fabricado sem base.


def test_status_distribution_usa_codigos_internos_oficiais(org_session):
    session, org_id = org_session
    actor = _actor(session, org_id)
    branch = _branch(session, org_id)
    client = _client(session, org_id)
    prof = _professional(session, org_id, branch.id)
    service_id = _service(session, org_id).id
    _appointment(session, org_id, branch.id, client.id, prof.id, service_id, start_at=_dt(2026, 8, 5, 9), status=AppointmentStatus.NO_SHOW)
    _appointment(session, org_id, branch.id, client.id, prof.id, service_id, start_at=_dt(2026, 8, 6, 9), status=AppointmentStatus.CONFIRMED)

    overview = dashboard_service.get_overview(
        session, actor, branch_id=None, date_from=_dt(2026, 8, 1, 0), date_to=_dt(2026, 9, 1, 0),
        compare_from=None, compare_to=None,
    )
    by_status = {row.status: row.count for row in overview.status_distribution}
    assert by_status[AppointmentStatus.NO_SHOW] == 1
    assert by_status[AppointmentStatus.CONFIRMED] == 1
    assert by_status[AppointmentStatus.PAID] == 0
    # todos os 8 status oficiais aparecem (mesmo com contagem 0) — nunca um rótulo customizado aqui.
    assert {row.status for row in overview.status_distribution} == set(AppointmentStatus)


# ---------------------------------------------------------------------------
# Drill-down por KPI
# ---------------------------------------------------------------------------


def test_drill_down_de_kpi_usa_a_mesma_definicao_do_overview(org_session):
    session, org_id = org_session
    actor = _actor(session, org_id)
    branch = _branch(session, org_id)
    client = _client(session, org_id)
    prof = _professional(session, org_id, branch.id)
    cr = _cash_register(session, org_id, branch.id, actor.user_id)
    service_id = _service(session, org_id).id
    _sale(session, org_id, branch.id, client.id, prof.id, service_id, cr.id, closed_at=_dt(2026, 8, 10), price=Decimal("120"))

    overview = dashboard_service.get_overview(
        session, actor, branch_id=None, date_from=_dt(2026, 8, 1, 0), date_to=_dt(2026, 9, 1, 0),
        compare_from=None, compare_to=None,
    )
    detail = dashboard_service.get_kpi_detail(
        session, actor, key="revenue", branch_id=None, date_from=_dt(2026, 8, 1, 0), date_to=_dt(2026, 9, 1, 0),
        compare_from=None, compare_to=None,
    )
    assert detail.kpi.value == overview.kpis.revenue.value == Decimal("120")
    assert sum((p.current_value for p in detail.series), Decimal("0")) == Decimal("120")


def test_drill_down_de_kpi_desconhecido_da_not_found(org_session):
    from nexasalon_api.core.exceptions import NotFoundError

    session, org_id = org_session
    actor = _actor(session, org_id)
    with pytest.raises(NotFoundError):
        dashboard_service.get_kpi_detail(
            session, actor, key="inexistente", branch_id=None, date_from=_dt(2026, 8, 1, 0), date_to=_dt(2026, 9, 1, 0),
            compare_from=None, compare_to=None,
        )


# ---------------------------------------------------------------------------
# Etapa N4 — Faturamento Bruto/Taxa/Líquido do período
# (`DashboardOverviewResponse.revenue_fee_summary`). `gross_revenue`
# sempre igual a `kpis.revenue.value` (soma de `OrderItem`, nunca de
# `Payment`); taxa/líquido calculados a partir dos `Payment` das MESMAS
# comandas, via `services/payment_fees.py` (mesma leitura de
# `fee_status` do Extrato — nunca uma segunda interpretação).
# ---------------------------------------------------------------------------


def test_fee_summary_periodo_so_com_pix_sem_taxa(org_session):
    session, org_id = org_session
    actor = _actor(session, org_id)
    branch = _branch(session, org_id)
    client = _client(session, org_id)
    prof = _professional(session, org_id, branch.id)
    cr = _cash_register(session, org_id, branch.id, actor.user_id)
    service_id = _service(session, org_id).id
    _sale(session, org_id, branch.id, client.id, prof.id, service_id, cr.id, closed_at=_dt(2026, 8, 10), price=Decimal("300"), method=PaymentMethod.PIX)

    summary = _overview(session, actor).revenue_fee_summary
    assert summary.gross_revenue == Decimal("300")
    assert summary.known_fee_total == Decimal("0")
    assert summary.known_net_revenue == Decimal("300")
    assert summary.unconfigured_card_amount == Decimal("0")
    assert summary.has_unconfigured_fee is False


def test_fee_summary_pix_com_taxa_calculada(org_session):
    """Etapa N3.1 — Pix com regra ativa entra em `known_fee_total`
    exatamente como débito/crédito: `_revenue_fee_summary` consome o
    snapshot já congelado no `Payment` (`fee_status=calculated`), nunca
    recalcula a partir da configuração atual nem trata Pix como caso
    especial (mesmo mecanismo genérico de `breakdown_for_display`)."""
    session, org_id = org_session
    actor = _actor(session, org_id)
    branch = _branch(session, org_id)
    client = _client(session, org_id)
    prof = _professional(session, org_id, branch.id)
    cr = _cash_register(session, org_id, branch.id, actor.user_id)
    service_id = _service(session, org_id).id
    appt = _appointment(session, org_id, branch.id, client.id, prof.id, service_id, start_at=_dt(2026, 8, 10, 9))
    _closed_order(
        session, org_id, branch.id, client.id, appt.id, closed_at=_dt(2026, 8, 10, 11),
        items=[{"service_id": service_id, "professional_id": prof.id, "price": Decimal("600")}],
        payments=[{
            "method": PaymentMethod.PIX, "amount": Decimal("600"),
            "fee_status": PaymentFeeStatus.CALCULATED, "fee_percent_snapshot": Decimal("0.99"),
            "fee_amount_snapshot": Decimal("5.94"), "net_amount_snapshot": Decimal("594.06"),
        }],
        cash_register_id=cr.id,
    )

    summary = _overview(session, actor).revenue_fee_summary
    assert summary.gross_revenue == Decimal("600")
    assert summary.known_fee_total == Decimal("5.94")
    assert summary.known_net_revenue == Decimal("594.06")
    assert summary.unconfigured_card_amount == Decimal("0")
    assert summary.has_unconfigured_fee is False


def test_fee_summary_periodo_so_com_dinheiro_sem_taxa(org_session):
    session, org_id = org_session
    actor = _actor(session, org_id)
    branch = _branch(session, org_id)
    client = _client(session, org_id)
    prof = _professional(session, org_id, branch.id)
    cr = _cash_register(session, org_id, branch.id, actor.user_id)
    service_id = _service(session, org_id).id
    _sale(session, org_id, branch.id, client.id, prof.id, service_id, cr.id, closed_at=_dt(2026, 8, 10), price=Decimal("150"), method=PaymentMethod.CASH)

    summary = _overview(session, actor).revenue_fee_summary
    assert summary.gross_revenue == Decimal("150")
    assert summary.known_fee_total == Decimal("0")
    assert summary.known_net_revenue == Decimal("150")
    assert summary.has_unconfigured_fee is False


def test_fee_summary_credito_com_taxa_calculada(org_session):
    """Pagamento de crédito com regra já resolvida no fechamento
    (snapshot congelado, `fee_status=calculated`) — a taxa entra em
    `known_fee_total`, líquido = bruto - taxa."""
    session, org_id = org_session
    actor = _actor(session, org_id)
    branch = _branch(session, org_id)
    client = _client(session, org_id)
    prof = _professional(session, org_id, branch.id)
    cr = _cash_register(session, org_id, branch.id, actor.user_id)
    service_id = _service(session, org_id).id
    appt = _appointment(session, org_id, branch.id, client.id, prof.id, service_id, start_at=_dt(2026, 8, 10, 9))
    _closed_order(
        session, org_id, branch.id, client.id, appt.id, closed_at=_dt(2026, 8, 10, 11),
        items=[{"service_id": service_id, "professional_id": prof.id, "price": Decimal("1000")}],
        payments=[{
            "method": PaymentMethod.CREDIT, "amount": Decimal("1000"), "card_brand": CardBrand.VISA,
            "fee_status": PaymentFeeStatus.CALCULATED, "fee_percent_snapshot": Decimal("2.99"),
            "fee_amount_snapshot": Decimal("29.90"), "net_amount_snapshot": Decimal("970.10"),
        }],
        cash_register_id=cr.id,
    )

    summary = _overview(session, actor).revenue_fee_summary
    assert summary.gross_revenue == Decimal("1000")
    assert summary.known_fee_total == Decimal("29.90")
    assert summary.known_net_revenue == Decimal("970.10")
    assert summary.unconfigured_card_amount == Decimal("0")
    assert summary.has_unconfigured_fee is False


def test_fee_summary_debito_com_taxa_calculada(org_session):
    session, org_id = org_session
    actor = _actor(session, org_id)
    branch = _branch(session, org_id)
    client = _client(session, org_id)
    prof = _professional(session, org_id, branch.id)
    cr = _cash_register(session, org_id, branch.id, actor.user_id)
    service_id = _service(session, org_id).id
    appt = _appointment(session, org_id, branch.id, client.id, prof.id, service_id, start_at=_dt(2026, 8, 10, 9))
    _closed_order(
        session, org_id, branch.id, client.id, appt.id, closed_at=_dt(2026, 8, 10, 11),
        items=[{"service_id": service_id, "professional_id": prof.id, "price": Decimal("500")}],
        payments=[{
            "method": PaymentMethod.DEBIT, "amount": Decimal("500"), "card_brand": CardBrand.MASTERCARD,
            "fee_status": PaymentFeeStatus.CALCULATED, "fee_percent_snapshot": Decimal("1.50"),
            "fee_amount_snapshot": Decimal("7.50"), "net_amount_snapshot": Decimal("492.50"),
        }],
        cash_register_id=cr.id,
    )

    summary = _overview(session, actor).revenue_fee_summary
    assert summary.known_fee_total == Decimal("7.50")
    assert summary.known_net_revenue == Decimal("492.50")


def test_fee_summary_venda_com_pagamento_misto_taxa_so_no_cartao(org_session):
    """R$300 Pix + R$500 Crédito (com taxa) numa comanda de R$800 — a
    taxa incide só sobre o Payment de cartão, nunca sobre o total da
    comanda (item explícito do pedido: pagamento dividido)."""
    session, org_id = org_session
    actor = _actor(session, org_id)
    branch = _branch(session, org_id)
    client = _client(session, org_id)
    prof = _professional(session, org_id, branch.id)
    cr = _cash_register(session, org_id, branch.id, actor.user_id)
    service_id = _service(session, org_id).id
    appt = _appointment(session, org_id, branch.id, client.id, prof.id, service_id, start_at=_dt(2026, 8, 10, 9))
    _closed_order(
        session, org_id, branch.id, client.id, appt.id, closed_at=_dt(2026, 8, 10, 11),
        items=[{"service_id": service_id, "professional_id": prof.id, "price": Decimal("800")}],
        payments=[
            {"method": PaymentMethod.PIX, "amount": Decimal("300")},
            {
                "method": PaymentMethod.CREDIT, "amount": Decimal("500"), "card_brand": CardBrand.VISA,
                "fee_status": PaymentFeeStatus.CALCULATED, "fee_percent_snapshot": Decimal("2.99"),
                "fee_amount_snapshot": Decimal("14.95"), "net_amount_snapshot": Decimal("485.05"),
            },
        ],
        cash_register_id=cr.id,
    )

    summary = _overview(session, actor).revenue_fee_summary
    assert summary.gross_revenue == Decimal("800")
    assert summary.known_fee_total == Decimal("14.95")
    assert summary.known_net_revenue == Decimal("785.05")


def test_fee_summary_duas_taxas_diferentes_no_mesmo_periodo_somam(org_session):
    session, org_id = org_session
    actor = _actor(session, org_id)
    branch = _branch(session, org_id)
    client = _client(session, org_id)
    prof = _professional(session, org_id, branch.id)
    cr = _cash_register(session, org_id, branch.id, actor.user_id)
    service_id = _service(session, org_id).id

    for i, (price, fee) in enumerate([(Decimal("1000"), Decimal("29.90")), (Decimal("500"), Decimal("7.50"))]):
        appt = _appointment(session, org_id, branch.id, client.id, prof.id, service_id, start_at=_dt(2026, 8, 10 + i, 9))
        _closed_order(
            session, org_id, branch.id, client.id, appt.id, closed_at=_dt(2026, 8, 10 + i, 11),
            items=[{"service_id": service_id, "professional_id": prof.id, "price": price}],
            payments=[{
                "method": PaymentMethod.CREDIT, "amount": price, "card_brand": CardBrand.VISA,
                "fee_status": PaymentFeeStatus.CALCULATED, "fee_percent_snapshot": Decimal("2.99"),
                "fee_amount_snapshot": fee, "net_amount_snapshot": price - fee,
            }],
            cash_register_id=cr.id,
        )

    summary = _overview(session, actor).revenue_fee_summary
    assert summary.gross_revenue == Decimal("1500")
    assert summary.known_fee_total == Decimal("37.40")
    assert summary.known_net_revenue == Decimal("1462.60")


def test_fee_summary_cartao_com_taxa_nao_configurada_nunca_vira_liquido_zero_por_cento(org_session):
    """Pagamento de crédito sem regra correspondente no momento da
    venda (`fee_status=unconfigured`, snapshots `None`) — NUNCA tratado
    como taxa zero: `known_net_revenue` continua calculável (não
    desconta nada do pagamento não configurado), mas
    `has_unconfigured_fee` sinaliza que ele não pode ser apresentado
    como líquido definitivo, e o valor bruto do pagamento aparece à
    parte em `unconfigured_card_amount`."""
    session, org_id = org_session
    actor = _actor(session, org_id)
    branch = _branch(session, org_id)
    client = _client(session, org_id)
    prof = _professional(session, org_id, branch.id)
    cr = _cash_register(session, org_id, branch.id, actor.user_id)
    service_id = _service(session, org_id).id
    appt = _appointment(session, org_id, branch.id, client.id, prof.id, service_id, start_at=_dt(2026, 8, 10, 9))
    _closed_order(
        session, org_id, branch.id, client.id, appt.id, closed_at=_dt(2026, 8, 10, 11),
        items=[{"service_id": service_id, "professional_id": prof.id, "price": Decimal("400")}],
        payments=[{
            "method": PaymentMethod.CREDIT, "amount": Decimal("400"), "card_brand": CardBrand.ELO,
            "fee_status": PaymentFeeStatus.UNCONFIGURED,
        }],
        cash_register_id=cr.id,
    )

    summary = _overview(session, actor).revenue_fee_summary
    assert summary.gross_revenue == Decimal("400")
    assert summary.known_fee_total == Decimal("0")
    assert summary.known_net_revenue == Decimal("400")  # "conhecido" = bruto - taxas conhecidas (nenhuma aqui) — não é o líquido definitivo.
    assert summary.unconfigured_card_amount == Decimal("400")
    assert summary.has_unconfigured_fee is True


def test_fee_summary_periodo_misturando_taxa_conhecida_e_desconhecida(org_session):
    """Uma comanda com taxa calculada + outra com taxa não configurada
    no MESMO período — `known_fee_total` soma só a conhecida,
    `known_net_revenue` reflete só esse desconto conhecido (não pode
    fingir que o desconhecido é zero, por isso `has_unconfigured_fee`
    marca o número como não-definitivo) e `unconfigured_card_amount`
    reflete só o pagamento realmente desconhecido."""
    session, org_id = org_session
    actor = _actor(session, org_id)
    branch = _branch(session, org_id)
    client = _client(session, org_id)
    prof = _professional(session, org_id, branch.id)
    cr = _cash_register(session, org_id, branch.id, actor.user_id)
    service_id = _service(session, org_id).id

    appt1 = _appointment(session, org_id, branch.id, client.id, prof.id, service_id, start_at=_dt(2026, 8, 10, 9))
    _closed_order(
        session, org_id, branch.id, client.id, appt1.id, closed_at=_dt(2026, 8, 10, 11),
        items=[{"service_id": service_id, "professional_id": prof.id, "price": Decimal("1000")}],
        payments=[{
            "method": PaymentMethod.CREDIT, "amount": Decimal("1000"), "card_brand": CardBrand.VISA,
            "fee_status": PaymentFeeStatus.CALCULATED, "fee_percent_snapshot": Decimal("2.99"),
            "fee_amount_snapshot": Decimal("29.90"), "net_amount_snapshot": Decimal("970.10"),
        }],
        cash_register_id=cr.id,
    )
    appt2 = _appointment(session, org_id, branch.id, client.id, prof.id, service_id, start_at=_dt(2026, 8, 11, 9))
    _closed_order(
        session, org_id, branch.id, client.id, appt2.id, closed_at=_dt(2026, 8, 11, 11),
        items=[{"service_id": service_id, "professional_id": prof.id, "price": Decimal("400")}],
        payments=[{
            "method": PaymentMethod.DEBIT, "amount": Decimal("400"), "card_brand": CardBrand.ELO,
            "fee_status": PaymentFeeStatus.UNCONFIGURED,
        }],
        cash_register_id=cr.id,
    )

    summary = _overview(session, actor).revenue_fee_summary
    assert summary.gross_revenue == Decimal("1400")
    assert summary.known_fee_total == Decimal("29.90")
    assert summary.known_net_revenue == Decimal("1370.10")
    assert summary.unconfigured_card_amount == Decimal("400")
    assert summary.has_unconfigured_fee is True


def test_fee_summary_pagamento_historico_fee_status_null_cartao_vira_unconfigured(org_session):
    """Pagamento anterior à migration 0034 (`fee_status IS NULL`
    simulado) de cartão — deriva pra `unconfigured` (nunca 0%), MESMA
    regra usada pelo Extrato (`derive_fee_status`)."""
    session, org_id = org_session
    actor = _actor(session, org_id)
    branch = _branch(session, org_id)
    client = _client(session, org_id)
    prof = _professional(session, org_id, branch.id)
    cr = _cash_register(session, org_id, branch.id, actor.user_id)
    service_id = _service(session, org_id).id
    appt = _appointment(session, org_id, branch.id, client.id, prof.id, service_id, start_at=_dt(2026, 8, 10, 9))
    _closed_order(
        session, org_id, branch.id, client.id, appt.id, closed_at=_dt(2026, 8, 10, 11),
        items=[{"service_id": service_id, "professional_id": prof.id, "price": Decimal("250")}],
        payments=[{"method": PaymentMethod.CREDIT, "amount": Decimal("250"), "card_brand": CardBrand.VISA}],
        cash_register_id=cr.id,
    )

    summary = _overview(session, actor).revenue_fee_summary
    assert summary.known_net_revenue == Decimal("250")
    assert summary.unconfigured_card_amount == Decimal("250")
    assert summary.has_unconfigured_fee is True


def test_fee_summary_pagamento_historico_fee_status_null_pix_vira_not_applicable(org_session):
    """Mesmo cenário histórico, mas Pix — nunca teve incidência de
    taxa, então deriva pra `not_applicable` mesmo sem o snapshot
    explícito (nunca fica preso como `unconfigured`)."""
    session, org_id = org_session
    actor = _actor(session, org_id)
    branch = _branch(session, org_id)
    client = _client(session, org_id)
    prof = _professional(session, org_id, branch.id)
    cr = _cash_register(session, org_id, branch.id, actor.user_id)
    service_id = _service(session, org_id).id
    appt = _appointment(session, org_id, branch.id, client.id, prof.id, service_id, start_at=_dt(2026, 8, 10, 9))
    _closed_order(
        session, org_id, branch.id, client.id, appt.id, closed_at=_dt(2026, 8, 10, 11),
        items=[{"service_id": service_id, "professional_id": prof.id, "price": Decimal("180")}],
        payments=[{"method": PaymentMethod.PIX, "amount": Decimal("180")}],
        cash_register_id=cr.id,
    )

    summary = _overview(session, actor).revenue_fee_summary
    assert summary.known_fee_total == Decimal("0")
    assert summary.known_net_revenue == Decimal("180")
    assert summary.has_unconfigured_fee is False


def test_fee_summary_mudanca_de_regra_nao_altera_numeros_historicos(org_session):
    """Duas vendas de cartão com percentuais DIFERENTES congelados no
    snapshot (como se a regra tivesse mudado entre uma e outra) — o
    Dashboard nunca recalcula a partir de uma regra "atual", só soma os
    snapshots já congelados de cada `Payment`."""
    session, org_id = org_session
    actor = _actor(session, org_id)
    branch = _branch(session, org_id)
    client = _client(session, org_id)
    prof = _professional(session, org_id, branch.id)
    cr = _cash_register(session, org_id, branch.id, actor.user_id)
    service_id = _service(session, org_id).id

    appt1 = _appointment(session, org_id, branch.id, client.id, prof.id, service_id, start_at=_dt(2026, 8, 10, 9))
    _closed_order(
        session, org_id, branch.id, client.id, appt1.id, closed_at=_dt(2026, 8, 10, 11),
        items=[{"service_id": service_id, "professional_id": prof.id, "price": Decimal("1000")}],
        payments=[{
            "method": PaymentMethod.CREDIT, "amount": Decimal("1000"), "card_brand": CardBrand.VISA,
            "fee_status": PaymentFeeStatus.CALCULATED, "fee_percent_snapshot": Decimal("2.99"),
            "fee_amount_snapshot": Decimal("29.90"), "net_amount_snapshot": Decimal("970.10"),
        }],
        cash_register_id=cr.id,
    )
    appt2 = _appointment(session, org_id, branch.id, client.id, prof.id, service_id, start_at=_dt(2026, 8, 15, 9))
    _closed_order(
        session, org_id, branch.id, client.id, appt2.id, closed_at=_dt(2026, 8, 15, 11),
        items=[{"service_id": service_id, "professional_id": prof.id, "price": Decimal("1000")}],
        payments=[{
            "method": PaymentMethod.CREDIT, "amount": Decimal("1000"), "card_brand": CardBrand.VISA,
            "fee_status": PaymentFeeStatus.CALCULATED, "fee_percent_snapshot": Decimal("3.20"),
            "fee_amount_snapshot": Decimal("32.00"), "net_amount_snapshot": Decimal("968.00"),
        }],
        cash_register_id=cr.id,
    )

    summary = _overview(session, actor).revenue_fee_summary
    assert summary.gross_revenue == Decimal("2000")
    assert summary.known_fee_total == Decimal("61.90")  # 29.90 (2.99%) + 32.00 (3.20%) — cada um seu próprio snapshot.
    assert summary.known_net_revenue == Decimal("1938.10")


def test_fee_summary_dois_servicos_na_mesma_comanda_nao_duplica_bruto(org_session):
    """Comanda com Manutenção R$230 + Corte R$100 — `gross_revenue`
    soma R$330 uma única vez (granularidade N2 nunca infla KPI
    financeiro)."""
    session, org_id = org_session
    actor = _actor(session, org_id)
    branch = _branch(session, org_id)
    client = _client(session, org_id)
    prof = _professional(session, org_id, branch.id)
    cr = _cash_register(session, org_id, branch.id, actor.user_id)
    service_id = _service(session, org_id).id
    appt = _appointment(session, org_id, branch.id, client.id, prof.id, service_id, start_at=_dt(2026, 8, 10, 9))
    _closed_order(
        session, org_id, branch.id, client.id, appt.id, closed_at=_dt(2026, 8, 10, 11),
        items=[
            {"service_id": service_id, "professional_id": prof.id, "price": Decimal("230"), "service_name": "Manutenção"},
            {"service_id": service_id, "professional_id": prof.id, "price": Decimal("100"), "service_name": "Corte"},
        ],
        payments=[{"method": PaymentMethod.PIX, "amount": Decimal("330")}],
        cash_register_id=cr.id,
    )

    summary = _overview(session, actor).revenue_fee_summary
    assert summary.gross_revenue == Decimal("330")


def test_fee_summary_respeita_o_periodo_selecionado(org_session):
    session, org_id = org_session
    actor = _actor(session, org_id)
    branch = _branch(session, org_id)
    client = _client(session, org_id)
    prof = _professional(session, org_id, branch.id)
    cr = _cash_register(session, org_id, branch.id, actor.user_id)
    service_id = _service(session, org_id).id
    appt = _appointment(session, org_id, branch.id, client.id, prof.id, service_id, start_at=_dt(2026, 8, 10, 9))
    _closed_order(
        session, org_id, branch.id, client.id, appt.id, closed_at=_dt(2026, 8, 10, 11),
        items=[{"service_id": service_id, "professional_id": prof.id, "price": Decimal("300")}],
        payments=[{
            "method": PaymentMethod.CREDIT, "amount": Decimal("300"), "card_brand": CardBrand.VISA,
            "fee_status": PaymentFeeStatus.UNCONFIGURED,
        }],
        cash_register_id=cr.id,
    )

    dentro = _overview(session, actor, date_from=_dt(2026, 8, 1, 0), date_to=_dt(2026, 9, 1, 0)).revenue_fee_summary
    fora = _overview(session, actor, date_from=_dt(2026, 9, 1, 0), date_to=_dt(2026, 10, 1, 0)).revenue_fee_summary

    assert dentro.gross_revenue == Decimal("300")
    assert dentro.has_unconfigured_fee is True
    assert fora.gross_revenue == Decimal("0")
    assert fora.has_unconfigured_fee is False


def test_fee_summary_taxa_de_comanda_fora_do_periodo_nao_entra_no_calculo(org_session):
    """Duas comandas — uma fechada ANTES do período consultado (com
    taxa conhecida), outra DENTRO do período (com taxa desconhecida) —
    o período fora não contamina nem `known_fee_total` nem
    `unconfigured_card_amount` do período consultado."""
    session, org_id = org_session
    actor = _actor(session, org_id)
    branch = _branch(session, org_id)
    client = _client(session, org_id)
    prof = _professional(session, org_id, branch.id)
    cr = _cash_register(session, org_id, branch.id, actor.user_id)
    service_id = _service(session, org_id).id

    appt_fora = _appointment(session, org_id, branch.id, client.id, prof.id, service_id, start_at=_dt(2026, 7, 10, 9))
    _closed_order(
        session, org_id, branch.id, client.id, appt_fora.id, closed_at=_dt(2026, 7, 10, 11),
        items=[{"service_id": service_id, "professional_id": prof.id, "price": Decimal("1000")}],
        payments=[{
            "method": PaymentMethod.CREDIT, "amount": Decimal("1000"), "card_brand": CardBrand.VISA,
            "fee_status": PaymentFeeStatus.CALCULATED, "fee_percent_snapshot": Decimal("2.99"),
            "fee_amount_snapshot": Decimal("29.90"), "net_amount_snapshot": Decimal("970.10"),
        }],
        cash_register_id=cr.id,
    )
    appt_dentro = _appointment(session, org_id, branch.id, client.id, prof.id, service_id, start_at=_dt(2026, 8, 10, 9))
    _closed_order(
        session, org_id, branch.id, client.id, appt_dentro.id, closed_at=_dt(2026, 8, 10, 11),
        items=[{"service_id": service_id, "professional_id": prof.id, "price": Decimal("400")}],
        payments=[{
            "method": PaymentMethod.DEBIT, "amount": Decimal("400"), "card_brand": CardBrand.ELO,
            "fee_status": PaymentFeeStatus.UNCONFIGURED,
        }],
        cash_register_id=cr.id,
    )

    summary = _overview(session, actor, date_from=_dt(2026, 8, 1, 0), date_to=_dt(2026, 9, 1, 0)).revenue_fee_summary
    assert summary.gross_revenue == Decimal("400")
    assert summary.known_fee_total == Decimal("0")
    assert summary.unconfigured_card_amount == Decimal("400")


def test_fee_summary_isolamento_entre_organizacoes(org_session):
    session, org_a = org_session
    actor_a = _actor(session, org_a)
    branch_a = _branch(session, org_a)
    client_a = _client(session, org_a)
    prof_a = _professional(session, org_a, branch_a.id)
    cr_a = _cash_register(session, org_a, branch_a.id, actor_a.user_id)
    service_a = _service(session, org_a)
    appt_a = _appointment(session, org_a, branch_a.id, client_a.id, prof_a.id, service_a.id, start_at=_dt(2026, 8, 10, 9))
    _closed_order(
        session, org_a, branch_a.id, client_a.id, appt_a.id, closed_at=_dt(2026, 8, 10, 11),
        items=[{"service_id": service_a.id, "professional_id": prof_a.id, "price": Decimal("500")}],
        payments=[{
            "method": PaymentMethod.CREDIT, "amount": Decimal("500"), "card_brand": CardBrand.VISA,
            "fee_status": PaymentFeeStatus.UNCONFIGURED,
        }],
        cash_register_id=cr_a.id,
    )

    org_b = uuid.uuid4()
    session.execute(text("SELECT set_config('app.current_org_id', :oid, false)"), {"oid": str(org_b)})
    session.add(Organization(id=org_b, name="Org B fee", slug=f"org-b-fee-{org_b.hex[:8]}"))
    session.flush()
    actor_b = _actor(session, org_b)
    branch_b = _branch(session, org_b)
    client_b = _client(session, org_b)
    prof_b = _professional(session, org_b, branch_b.id)
    cr_b = _cash_register(session, org_b, branch_b.id, actor_b.user_id)
    service_b = _service(session, org_b)
    _sale(session, org_b, branch_b.id, client_b.id, prof_b.id, service_b.id, cr_b.id, closed_at=_dt(2026, 8, 10), price=Decimal("200"), method=PaymentMethod.PIX)

    session.execute(text("SELECT set_config('app.current_org_id', :oid, false)"), {"oid": str(org_b)})
    summary_b = _overview(session, actor_b).revenue_fee_summary
    assert summary_b.gross_revenue == Decimal("200")
    assert summary_b.has_unconfigured_fee is False  # taxa/UNCONFIGURED da org A não vaza pra org B.

    session.execute(text("SELECT set_config('app.current_org_id', :oid, false)"), {"oid": str(org_a)})
    summary_a = _overview(session, actor_a).revenue_fee_summary
    assert summary_a.gross_revenue == Decimal("500")
    assert summary_a.has_unconfigured_fee is True


# ---------------------------------------------------------------------------
# Faturamento Bruto/Líquido x Benefícios (decisão de negócio confirmada:
# Fidelidade/Cortesia NÃO são Faturamento do estabelecimento). `gross_revenue`
# (o Bruto EXIBIDO no Dashboard) já vem líquido de benefício —
# `_gross_revenue_after_benefits(data) = _revenue(data) - _benefits_granted(data)`
# — e `known_net_revenue = gross_revenue - known_fee_total`, SEM subtrair
# benefício uma segunda vez (evita o desconto duplo 260-100-100=60).
# `_revenue()`/`OrderItem.price`/comissão continuam intocados — só o que é
# EXIBIDO como Faturamento no Dashboard muda.
# ---------------------------------------------------------------------------


def test_fee_summary_beneficio_integral_zera_bruto_e_liquido_no_dashboard(org_session):
    """Cenário A — econômico 130, Fidelidade 130, sem Payment nenhum
    (amount_due=0): Bruto Dashboard = 0 e Líquido = 0 (nunca 130 em
    nenhum dos dois — o serviço continua registrado por R$130 só
    internamente, base de comissão/histórico, nunca no que é EXIBIDO
    como Faturamento).

    `start_at` do agendamento deliberadamente em junho/2026, FORA da
    janela consultada (agosto) — limitação conhecida e pré-existente do
    Postgres embarcado do `pgserver` (tzdata incompleto: o heatmap do
    Dashboard lança "America/Sao_Paulo not recognized" quando processa
    algum `Appointment.starts_at` dentro do período consultado; nunca
    acontece com `Order.closed_at`, que é o único campo que importa
    pra Faturamento/Líquido — mesma técnica já usada em
    `tests/test_order_reopen.py`)."""
    session, org_id = org_session
    actor = _actor(session, org_id)
    branch = _branch(session, org_id)
    client = _client(session, org_id)
    prof = _professional(session, org_id, branch.id)
    _cash_register(session, org_id, branch.id, actor.user_id)
    service_id = _service(session, org_id).id
    appt = _appointment(session, org_id, branch.id, client.id, prof.id, service_id, start_at=_dt(2026, 6, 1, 9))
    _closed_order(
        session, org_id, branch.id, client.id, appt.id, closed_at=_dt(2026, 8, 10, 11),
        items=[{
            "service_id": service_id, "professional_id": prof.id, "price": Decimal("130.00"),
            "benefit_type": BenefitType.LOYALTY, "benefit_amount": Decimal("130.00"),
        }],
        payments=[],
        cash_register_id=None,
    )

    overview = _overview(session, actor)
    summary = overview.revenue_fee_summary
    assert summary.gross_revenue == Decimal("0")  # Bruto Dashboard = econômico(130) - benefício(130) = 0.
    assert summary.known_fee_total == Decimal("0")
    assert summary.known_net_revenue == Decimal("0")  # NUNCA 130 — nenhum dinheiro foi recebido.
    assert summary.unconfigured_card_amount == Decimal("0")
    assert summary.has_unconfigured_fee is False
    # kpis.revenue (o card "Faturamento Bruto" da Visão Geral) reflete o
    # MESMO valor — nunca um número diferente do que aparece em
    # `revenue_fee_summary` pra "Faturamento Bruto".
    assert overview.kpis.revenue.value == Decimal("0")


def test_fee_summary_beneficio_parcial_sem_taxa(org_session):
    """Cenário B — econômico 260, Cortesia 100, restante (160) pago em
    Pix sem taxa: Bruto Dashboard = 260 - 100 = 160; Líquido = 160 - 0
    = 160 (nunca 60 = 260-100-100, o desconto duplo que este teste
    existe pra prevenir)."""
    session, org_id = org_session
    actor = _actor(session, org_id)
    branch = _branch(session, org_id)
    client = _client(session, org_id)
    prof = _professional(session, org_id, branch.id)
    cr = _cash_register(session, org_id, branch.id, actor.user_id)
    service_id = _service(session, org_id).id
    appt = _appointment(session, org_id, branch.id, client.id, prof.id, service_id, start_at=_dt(2026, 6, 1, 9))  # fora da janela consultada (ver comentário do Cenário A) — evita bug de tzdata no heatmap.
    _closed_order(
        session, org_id, branch.id, client.id, appt.id, closed_at=_dt(2026, 8, 10, 11),
        items=[{
            "service_id": service_id, "professional_id": prof.id, "price": Decimal("260.00"),
            "benefit_type": BenefitType.COURTESY, "benefit_amount": Decimal("100.00"),
        }],
        payments=[{"method": PaymentMethod.PIX, "amount": Decimal("160.00")}],
        cash_register_id=cr.id,
    )

    summary = _overview(session, actor).revenue_fee_summary
    assert summary.gross_revenue == Decimal("160.00")  # Bruto Dashboard = econômico(260) - benefício(100).
    assert summary.known_fee_total == Decimal("0")
    assert summary.known_net_revenue == Decimal("160.00")  # NUNCA 60 (260-100-100).


def test_fee_summary_beneficio_parcial_com_taxa_conhecida(org_session):
    """Cenário C — econômico 260, Fidelidade 100, restante (160) pago em
    Crédito com taxa CONHECIDA de R$5: Bruto Dashboard = 160; Líquido =
    160 - 5 = 155 (nunca 55 = 260-100-5-100, desconto duplo)."""
    session, org_id = org_session
    actor = _actor(session, org_id)
    branch = _branch(session, org_id)
    client = _client(session, org_id)
    prof = _professional(session, org_id, branch.id)
    cr = _cash_register(session, org_id, branch.id, actor.user_id)
    service_id = _service(session, org_id).id
    appt = _appointment(session, org_id, branch.id, client.id, prof.id, service_id, start_at=_dt(2026, 6, 1, 9))  # fora da janela consultada (ver comentário do Cenário A) — evita bug de tzdata no heatmap.
    _closed_order(
        session, org_id, branch.id, client.id, appt.id, closed_at=_dt(2026, 8, 10, 11),
        items=[{
            "service_id": service_id, "professional_id": prof.id, "price": Decimal("260.00"),
            "benefit_type": BenefitType.LOYALTY, "benefit_amount": Decimal("100.00"),
        }],
        payments=[{
            "method": PaymentMethod.CREDIT, "amount": Decimal("160.00"), "card_brand": CardBrand.VISA,
            "fee_status": PaymentFeeStatus.CALCULATED, "fee_percent_snapshot": Decimal("3.13"),
            "fee_amount_snapshot": Decimal("5.00"), "net_amount_snapshot": Decimal("155.00"),
        }],
        cash_register_id=cr.id,
    )

    summary = _overview(session, actor).revenue_fee_summary
    assert summary.gross_revenue == Decimal("160.00")  # Bruto Dashboard = econômico(260) - benefício(100).
    assert summary.known_fee_total == Decimal("5.00")
    assert summary.known_net_revenue == Decimal("155.00")  # NUNCA 55 (260-100-5-100).
    assert summary.unconfigured_card_amount == Decimal("0")
    assert summary.has_unconfigured_fee is False


def test_fee_summary_sem_beneficio_comportamento_anterior_preservado(org_session):
    """Cenário D — regressão explícita: SEM benefício nenhum, o
    resultado tem que continuar EXATAMENTE igual ao de antes da
    correção (Líquido = Bruto - taxa, nada mais)."""
    session, org_id = org_session
    actor = _actor(session, org_id)
    branch = _branch(session, org_id)
    client = _client(session, org_id)
    prof = _professional(session, org_id, branch.id)
    cr = _cash_register(session, org_id, branch.id, actor.user_id)
    service_id = _service(session, org_id).id
    appt = _appointment(session, org_id, branch.id, client.id, prof.id, service_id, start_at=_dt(2026, 6, 1, 9))  # fora da janela consultada (ver comentário do Cenário A) — evita bug de tzdata no heatmap.
    _closed_order(
        session, org_id, branch.id, client.id, appt.id, closed_at=_dt(2026, 8, 10, 11),
        items=[{"service_id": service_id, "professional_id": prof.id, "price": Decimal("260.00")}],
        payments=[{
            "method": PaymentMethod.CREDIT, "amount": Decimal("260.00"), "card_brand": CardBrand.VISA,
            "fee_status": PaymentFeeStatus.CALCULATED, "fee_percent_snapshot": Decimal("1.92"),
            "fee_amount_snapshot": Decimal("5.00"), "net_amount_snapshot": Decimal("255.00"),
        }],
        cash_register_id=cr.id,
    )

    summary = _overview(session, actor).revenue_fee_summary
    assert summary.gross_revenue == Decimal("260.00")
    assert summary.known_fee_total == Decimal("5.00")
    assert summary.known_net_revenue == Decimal("255.00")


def test_fee_summary_comparativo_desconta_beneficio_de_cada_periodo_independentemente(org_session):
    """Cenário E — período atual (com Fidelidade integral) e período
    comparativo (sem benefício) precisam descontar cada um o SEU
    próprio benefício, nunca a mesma base pros dois."""
    session, org_id = org_session
    actor = _actor(session, org_id)
    branch = _branch(session, org_id)
    client = _client(session, org_id)
    prof = _professional(session, org_id, branch.id)
    cr = _cash_register(session, org_id, branch.id, actor.user_id)
    service_id = _service(session, org_id).id

    # Período comparativo (julho/2026) — sem benefício, R$200 recebidos em Pix.
    _sale(
        session, org_id, branch.id, client.id, prof.id, service_id, cr.id,
        closed_at=_dt(2026, 7, 10), price=Decimal("200.00"), method=PaymentMethod.PIX,
    )
    # Período atual (agosto/2026) — Fidelidade integral, sem Payment.
    appt_current = _appointment(session, org_id, branch.id, client.id, prof.id, service_id, start_at=_dt(2026, 6, 1, 9))  # fora da janela consultada (ver comentário do Cenário A) — evita bug de tzdata no heatmap.
    _closed_order(
        session, org_id, branch.id, client.id, appt_current.id, closed_at=_dt(2026, 8, 10, 11),
        items=[{
            "service_id": service_id, "professional_id": prof.id, "price": Decimal("130.00"),
            "benefit_type": BenefitType.LOYALTY, "benefit_amount": Decimal("130.00"),
        }],
        payments=[],
        cash_register_id=cr.id,
    )

    overview = dashboard_service.get_overview(
        session, actor, branch_id=None, date_from=_dt(2026, 8, 1, 0), date_to=_dt(2026, 9, 1, 0),
        compare_from=_dt(2026, 7, 1, 0), compare_to=_dt(2026, 8, 1, 0),
    )
    assert overview.kpis.net_revenue.value == Decimal("0")  # atual: 130 - 130 (benefício) - 0.
    assert overview.kpis.net_revenue.comparison_value == Decimal("200")  # comparativo: 200 - 0 (sem benefício) - 0.


def test_fee_summary_sparkline_beneficio_reduz_so_o_bucket_da_propria_comanda(org_session):
    """Cenário F — o benefício do Dia 1 nunca pode "vazar" pro bucket
    do Dia 2 (nem o inverso): cada comanda desconta só no bucket do seu
    próprio `closed_at`."""
    session, org_id = org_session
    actor = _actor(session, org_id)
    branch = _branch(session, org_id)
    client = _client(session, org_id)
    prof = _professional(session, org_id, branch.id)
    cr = _cash_register(session, org_id, branch.id, actor.user_id)
    service_id = _service(session, org_id).id

    # `start_at` dos dois agendamentos deliberadamente FORA da janela
    # consultada (Aug10-Aug12) — limitação conhecida e pré-existente do
    # Postgres embarcado do `pgserver` usado nos testes (tzdata
    # incompleto: `timezone(...)` lança "America/Sao_Paulo not
    # recognized" quando o heatmap do Dashboard processa algum
    # `Appointment.starts_at` dentro do período consultado; nunca
    # acontece com `Order.closed_at`, que nunca passa por `timezone()`
    # — mesmo raciocínio já aplicado em `tests/test_order_reopen.py`).
    # Dia 1 (10/08): Bruto 130, Fidelidade 130, sem Payment -> Líquido 0.
    appt_1 = _appointment(session, org_id, branch.id, client.id, prof.id, service_id, start_at=_dt(2026, 6, 1, 9))
    _closed_order(
        session, org_id, branch.id, client.id, appt_1.id, closed_at=_dt(2026, 8, 10, 11),
        items=[{
            "service_id": service_id, "professional_id": prof.id, "price": Decimal("130.00"),
            "benefit_type": BenefitType.LOYALTY, "benefit_amount": Decimal("130.00"),
        }],
        payments=[],
        cash_register_id=cr.id,
    )
    # Dia 2 (11/08): Bruto 200, sem benefício, pago em Pix -> Líquido 200.
    appt_2 = _appointment(session, org_id, branch.id, client.id, prof.id, service_id, start_at=_dt(2026, 6, 1, 10))
    _closed_order(
        session, org_id, branch.id, client.id, appt_2.id, closed_at=_dt(2026, 8, 11, 11),
        items=[{"service_id": service_id, "professional_id": prof.id, "price": Decimal("200.00")}],
        payments=[{"method": PaymentMethod.PIX, "amount": Decimal("200.00")}],
        cash_register_id=cr.id,
    )

    overview = dashboard_service.get_overview(
        session, actor, branch_id=None, date_from=_dt(2026, 8, 10, 0), date_to=_dt(2026, 8, 12, 0),
        compare_from=None, compare_to=None,
    )
    # Bruto Dashboard (Faturamento Bruto) e Líquido reduzidos SÓ no
    # bucket do Dia 1 — o benefício nunca vaza pro Dia 2.
    assert overview.kpis.revenue.sparkline == [Decimal("0"), Decimal("200.00")]
    assert overview.kpis.net_revenue.sparkline == [Decimal("0"), Decimal("200.00")]


def test_reconciliacao_beneficio_integral_nao_gera_pendencia_ficticia(org_session):
    """Cenário G (parte 1) — econômico 130, Fidelidade 130, recebido 0:
    a pendência tem que ser 0 (o dinheiro nunca vai ser cobrado, por
    desenho — não é uma inadimplência real), nunca R$130."""
    session, org_id = org_session
    actor = _actor(session, org_id)
    branch = _branch(session, org_id)
    client = _client(session, org_id)
    prof = _professional(session, org_id, branch.id)
    _cash_register(session, org_id, branch.id, actor.user_id)
    service_id = _service(session, org_id).id
    appt = _appointment(session, org_id, branch.id, client.id, prof.id, service_id, start_at=_dt(2026, 6, 1, 9))
    _closed_order(
        session, org_id, branch.id, client.id, appt.id, closed_at=_dt(2026, 8, 10, 11),
        items=[{
            "service_id": service_id, "professional_id": prof.id, "price": Decimal("130.00"),
            "benefit_type": BenefitType.LOYALTY, "benefit_amount": Decimal("130.00"),
        }],
        payments=[],
        cash_register_id=None,
    )

    detail = _revenue_detail(session, actor)
    assert detail.reconciliation is not None
    assert detail.reconciliation.revenue == Decimal("0")  # mesmo Bruto exibido no card/drill-down.
    assert detail.reconciliation.received == Decimal("0")
    assert detail.reconciliation.pending_amount == Decimal("0")  # NUNCA 130.
    assert detail.reconciliation.overpaid_amount == Decimal("0")


def test_reconciliacao_beneficio_parcial_nao_gera_pendencia_ficticia(org_session):
    """Cenário G (parte 2) — econômico 260, Cortesia 100, recebido 160
    (exatamente o valor a cobrar): pendência 0, nunca R$100."""
    session, org_id = org_session
    actor = _actor(session, org_id)
    branch = _branch(session, org_id)
    client = _client(session, org_id)
    prof = _professional(session, org_id, branch.id)
    cr = _cash_register(session, org_id, branch.id, actor.user_id)
    service_id = _service(session, org_id).id
    appt = _appointment(session, org_id, branch.id, client.id, prof.id, service_id, start_at=_dt(2026, 6, 1, 9))
    _closed_order(
        session, org_id, branch.id, client.id, appt.id, closed_at=_dt(2026, 8, 10, 11),
        items=[{
            "service_id": service_id, "professional_id": prof.id, "price": Decimal("260.00"),
            "benefit_type": BenefitType.COURTESY, "benefit_amount": Decimal("100.00"),
        }],
        payments=[{"method": PaymentMethod.PIX, "amount": Decimal("160.00")}],
        cash_register_id=cr.id,
    )

    detail = _revenue_detail(session, actor)
    assert detail.reconciliation is not None
    assert detail.reconciliation.revenue == Decimal("160.00")
    assert detail.reconciliation.received == Decimal("160.00")
    assert detail.reconciliation.pending_amount == Decimal("0")  # NUNCA 100.
    assert detail.reconciliation.overpaid_amount == Decimal("0")


def test_ticket_medio_comanda_100_porcento_beneficio_nao_conta_no_denominador(org_session):
    """Correção priorizada (Fase E, prioridade 3) — Ticket Médio agora
    usa a MESMA base após-benefício do card de Faturamento
    (`_gross_revenue_after_benefits`), e uma comanda 100% coberta por
    Fidelidade/Cortesia (receita após benefício = 0) sai do
    DENOMINADOR também — nunca infla a contagem de "vendas" sem
    contribuir nada ao numerador. Antes desta correção, esta mesma
    comanda produzia Ticket Médio = R$130,00 ao lado de um Faturamento
    de R$0 — inconsistência real de auditoria (numerador e denominador
    de bases diferentes). Agora os dois cards concordam: R$0 nos dois."""
    session, org_id = org_session
    actor = _actor(session, org_id)
    branch = _branch(session, org_id)
    client = _client(session, org_id)
    prof = _professional(session, org_id, branch.id)
    _cash_register(session, org_id, branch.id, actor.user_id)
    service_id = _service(session, org_id).id
    appt = _appointment(session, org_id, branch.id, client.id, prof.id, service_id, start_at=_dt(2026, 6, 1, 9))
    _closed_order(
        session, org_id, branch.id, client.id, appt.id, closed_at=_dt(2026, 8, 10, 11),
        items=[{
            "service_id": service_id, "professional_id": prof.id, "price": Decimal("130.00"),
            "benefit_type": BenefitType.LOYALTY, "benefit_amount": Decimal("130.00"),
        }],
        payments=[],
        cash_register_id=None,
    )

    overview = _overview(session, actor)
    assert overview.kpis.ticket_average.value == Decimal("0")
    assert overview.kpis.revenue.value == Decimal("0")


def test_ticket_medio_exclui_comanda_100_porcento_beneficio_do_denominador_mas_nao_as_demais(org_session):
    """Mesma correção acima, agora com UMA comanda normal ao lado de uma
    100% cortesia no mesmo período — prova que só a comanda sem receita
    após benefício sai do denominador, a outra continua contando
    normalmente (nunca um "tudo ou nada")."""
    session, org_id = org_session
    actor = _actor(session, org_id)
    branch = _branch(session, org_id)
    client = _client(session, org_id)
    prof = _professional(session, org_id, branch.id)
    cr = _cash_register(session, org_id, branch.id, actor.user_id)
    service_id = _service(session, org_id).id

    appt = _appointment(session, org_id, branch.id, client.id, prof.id, service_id, start_at=_dt(2026, 8, 5, 9))
    _closed_order(
        session, org_id, branch.id, client.id, appt.id, closed_at=_dt(2026, 8, 5, 11),
        items=[{
            "service_id": service_id, "professional_id": prof.id, "price": Decimal("130.00"),
            "benefit_type": BenefitType.LOYALTY, "benefit_amount": Decimal("130.00"),
        }],
        payments=[],
        cash_register_id=None,
    )
    _sale(session, org_id, branch.id, client.id, prof.id, service_id, cr.id, closed_at=_dt(2026, 8, 20), price=Decimal("200.00"))

    overview = dashboard_service.get_overview(
        session, actor, branch_id=None, date_from=_dt(2026, 8, 1, 0), date_to=_dt(2026, 9, 1, 0),
        compare_from=None, compare_to=None,
    )
    # Faturamento após benefício = 0 (cortesia) + 200 (venda normal) = 200.
    assert overview.kpis.revenue.value == Decimal("200")
    # Ticket Médio = 200 / 1 comanda (só a que teve receita > 0 após benefício) = 200,00 — nunca 200/2=100,00.
    assert overview.kpis.ticket_average.value == Decimal("200.00")


# ---------------------------------------------------------------------------
# Etapa N4.1 — Faturamento passa a incluir PRODUTO (`OrderProductItem`).
# Corrige um bug: `gross_revenue` (e `kpis.revenue`) somavam só
# `OrderItem.price`, excluindo produto vendido — mesmo que produto
# gere baixa REAL de estoque no fechamento (venda de verdade, não uma
# anotação). Fórmula agora é a canônica compartilhada
# (`services/order_totals.py::order_total`), a MESMA já usada por
# `close_order`/`OrderRead`/histórico de compras do cliente.
# ---------------------------------------------------------------------------


def _product(session, org_id, name="Produto") -> Product:
    p = Product(organization_id=org_id, name=name)
    session.add(p)
    session.flush()
    return p


def _add_product_item(session, org_id, order, product, *, quantity, unit_price, name=None):
    session.add(
        OrderProductItem(
            organization_id=org_id, order_id=order.id, product_id=product.id,
            quantity=quantity, unit_price=unit_price, product_name=name or product.name,
        )
    )
    session.flush()


def test_faturamento_somente_servico_sem_produto(org_session):
    session, org_id = org_session
    actor = _actor(session, org_id)
    branch = _branch(session, org_id)
    client = _client(session, org_id)
    prof = _professional(session, org_id, branch.id)
    cr = _cash_register(session, org_id, branch.id, actor.user_id)
    service_id = _service(session, org_id).id
    _sale(session, org_id, branch.id, client.id, prof.id, service_id, cr.id, closed_at=_dt(2026, 8, 10), price=Decimal("300"), method=PaymentMethod.PIX)

    overview = _overview(session, actor)
    assert overview.kpis.revenue.value == Decimal("300")
    assert overview.revenue_fee_summary.gross_revenue == Decimal("300")


def test_faturamento_servico_mais_produto_soma_os_dois(org_session):
    """Serviço R$300 + Produto R$100 numa MESMA comanda de R$400 — o
    Dashboard não pode mostrar só R$300 (bug corrigido na N4.1)."""
    session, org_id = org_session
    actor = _actor(session, org_id)
    branch = _branch(session, org_id)
    client = _client(session, org_id)
    prof = _professional(session, org_id, branch.id)
    cr = _cash_register(session, org_id, branch.id, actor.user_id)
    service_id = _service(session, org_id).id
    product = _product(session, org_id, "Shampoo")

    appt = _appointment(session, org_id, branch.id, client.id, prof.id, service_id, start_at=_dt(2026, 8, 10, 9))
    order = _closed_order(
        session, org_id, branch.id, client.id, appt.id, closed_at=_dt(2026, 8, 10, 11),
        items=[{"service_id": service_id, "professional_id": prof.id, "price": Decimal("300")}],
        payments=[{"method": PaymentMethod.PIX, "amount": Decimal("400")}],
        cash_register_id=cr.id,
    )
    _add_product_item(session, org_id, order, product, quantity=Decimal("1"), unit_price=Decimal("100"))

    overview = _overview(session, actor)
    assert overview.kpis.revenue.value == Decimal("400")
    assert overview.revenue_fee_summary.gross_revenue == Decimal("400")


def test_faturamento_comanda_somente_produto_sem_nenhum_servico(org_session):
    """Comanda sem NENHUM `OrderItem` (só produto) — hoje não é um
    estado alcançável pelo fluxo real (`create_order` exige pelo menos
    1 serviço vindo do Appointment, e não existe remoção de OrderItem
    depois de criado), mas a query do Dashboard não pode depender de
    JOIN direto com `OrderItem`/`OrderProductItem` pra listar comandas
    do período — um INNER JOIN faria essa comanda (construída direto
    via ORM, como este teste faz) sumir silenciosamente do Faturamento.
    Este teste protege a estrutura da query, não um fluxo de UI."""
    session, org_id = org_session
    actor = _actor(session, org_id)
    branch = _branch(session, org_id)
    client = _client(session, org_id)
    prof = _professional(session, org_id, branch.id)
    cr = _cash_register(session, org_id, branch.id, actor.user_id)
    service_id = _service(session, org_id).id
    product = _product(session, org_id, "Shampoo")

    appt = _appointment(session, org_id, branch.id, client.id, prof.id, service_id, start_at=_dt(2026, 8, 10, 9))
    order = _closed_order(
        session, org_id, branch.id, client.id, appt.id, closed_at=_dt(2026, 8, 10, 11),
        items=[], payments=[{"method": PaymentMethod.PIX, "amount": Decimal("50")}],
        cash_register_id=cr.id,
    )
    _add_product_item(session, org_id, order, product, quantity=Decimal("1"), unit_price=Decimal("50"))

    overview = _overview(session, actor)
    assert overview.kpis.revenue.value == Decimal("50")
    assert overview.revenue_fee_summary.gross_revenue == Decimal("50")
    assert overview.kpis.clients_served.value == Decimal("1")  # a comanda conta normalmente, mesmo sem serviço.


def test_faturamento_dois_servicos_mais_produto_nao_duplica_nenhum_item(org_session):
    """Manutenção R$230 + Corte R$100 + Shampoo R$50 = R$380 exatos —
    nunca duplicando serviço (bug de join cartesiano) nem somando
    produto mais de uma vez."""
    session, org_id = org_session
    actor = _actor(session, org_id)
    branch = _branch(session, org_id)
    client = _client(session, org_id)
    prof = _professional(session, org_id, branch.id)
    cr = _cash_register(session, org_id, branch.id, actor.user_id)
    service_id = _service(session, org_id).id
    product = _product(session, org_id, "Shampoo")

    appt = _appointment(session, org_id, branch.id, client.id, prof.id, service_id, start_at=_dt(2026, 8, 10, 9))
    order = _closed_order(
        session, org_id, branch.id, client.id, appt.id, closed_at=_dt(2026, 8, 10, 11),
        items=[
            {"service_id": service_id, "professional_id": prof.id, "price": Decimal("230"), "service_name": "Manutenção"},
            {"service_id": service_id, "professional_id": prof.id, "price": Decimal("100"), "service_name": "Corte"},
        ],
        payments=[{"method": PaymentMethod.PIX, "amount": Decimal("380")}],
        cash_register_id=cr.id,
    )
    _add_product_item(session, org_id, order, product, quantity=Decimal("1"), unit_price=Decimal("50"))

    overview = _overview(session, actor)
    assert overview.kpis.revenue.value == Decimal("380")
    assert overview.revenue_fee_summary.gross_revenue == Decimal("380")


def test_faturamento_com_produto_taxa_continua_vindo_so_do_payment(org_session):
    """Serviço R$300 + Produto R$100 (comanda R$400), paga em crédito
    com taxa calculada sobre o Payment inteiro (R$400) — incluir
    produto no Bruto não muda de onde vem a taxa: `known_fee_total`
    continua vindo exclusivamente do snapshot do `Payment`, nunca de um
    rateio por item de serviço/produto."""
    session, org_id = org_session
    actor = _actor(session, org_id)
    branch = _branch(session, org_id)
    client = _client(session, org_id)
    prof = _professional(session, org_id, branch.id)
    cr = _cash_register(session, org_id, branch.id, actor.user_id)
    service_id = _service(session, org_id).id
    product = _product(session, org_id, "Shampoo")

    appt = _appointment(session, org_id, branch.id, client.id, prof.id, service_id, start_at=_dt(2026, 8, 10, 9))
    order = _closed_order(
        session, org_id, branch.id, client.id, appt.id, closed_at=_dt(2026, 8, 10, 11),
        items=[{"service_id": service_id, "professional_id": prof.id, "price": Decimal("300")}],
        payments=[{
            "method": PaymentMethod.CREDIT, "amount": Decimal("400"), "card_brand": CardBrand.VISA,
            "fee_status": PaymentFeeStatus.CALCULATED, "fee_percent_snapshot": Decimal("2.99"),
            "fee_amount_snapshot": Decimal("11.96"), "net_amount_snapshot": Decimal("388.04"),
        }],
        cash_register_id=cr.id,
    )
    _add_product_item(session, org_id, order, product, quantity=Decimal("1"), unit_price=Decimal("100"))

    summary = _overview(session, actor).revenue_fee_summary
    assert summary.gross_revenue == Decimal("400")
    assert summary.known_fee_total == Decimal("11.96")  # taxa calculada sobre o Payment (R$400), não sobre item algum.
    assert summary.known_net_revenue == Decimal("388.04")
    assert summary.has_unconfigured_fee is False


# ---------------------------------------------------------------------------
# Rodada de interatividade analítica — auditoria pré-push. Testes ESCRITOS
# aqui não podem ser EXECUTADOS neste ambiente Windows (mesma limitação
# de `pgserver` já documentada no topo do arquivo/README) — servem pra
# rodar em CI/Linux antes do push, cobrindo exatamente os pontos
# levantados na segunda revisão: isolamento de `top_clients`/
# `payment-method detail` (org/unidade/status/período) e RBAC de
# comissão no drill-down de profissional.
# ---------------------------------------------------------------------------


def test_top_clients_isolamento_entre_organizacoes(org_session):
    session, org_a = org_session
    actor_a = _actor(session, org_a)
    branch_a = _branch(session, org_a)
    client_a = _client(session, org_a, name="Cliente A")
    prof_a = _professional(session, org_a, branch_a.id)
    cr_a = _cash_register(session, org_a, branch_a.id, actor_a.user_id)
    service_a = _service(session, org_a)
    _sale(
        session, org_a, branch_a.id, client_a.id, prof_a.id, service_a.id, cr_a.id,
        closed_at=_dt(2026, 8, 10), price=Decimal("100"),
    )

    org_b = uuid.uuid4()
    session.execute(text("SELECT set_config('app.current_org_id', :oid, false)"), {"oid": str(org_b)})
    session.add(Organization(id=org_b, name="Org B top_clients", slug=f"org-b-tc-{org_b.hex[:8]}"))
    session.flush()
    actor_b = _actor(session, org_b)
    branch_b = _branch(session, org_b)
    client_b = _client(session, org_b, name="Cliente B")
    prof_b = _professional(session, org_b, branch_b.id)
    cr_b = _cash_register(session, org_b, branch_b.id, actor_b.user_id)
    service_b = _service(session, org_b)
    _sale(
        session, org_b, branch_b.id, client_b.id, prof_b.id, service_b.id, cr_b.id,
        closed_at=_dt(2026, 8, 10), price=Decimal("500"),
    )

    # volta pro contexto de RLS da org A antes de consultar (mesma
    # mecânica de `test_isolamento_entre_organizacoes` acima).
    session.execute(text("SELECT set_config('app.current_org_id', :oid, false)"), {"oid": str(org_a)})

    overview = dashboard_service.get_overview(
        session, actor_a, branch_id=None, date_from=_dt(2026, 8, 1, 0), date_to=_dt(2026, 9, 1, 0),
        compare_from=None, compare_to=None,
    )
    client_names = {row.client_name for row in overview.top_clients}
    assert client_names == {"Cliente A"}
    assert "Cliente B" not in client_names  # org B nunca vaza pro ranking de clientes da org A.


def test_top_clients_isolamento_por_unidade(org_session):
    session, org_id = org_session
    actor = _actor(session, org_id)
    branch1 = _branch(session, org_id, "Unidade 1")
    branch2 = _branch(session, org_id, "Unidade 2")
    client1 = _client(session, org_id, name="Cliente Unidade 1")
    client2 = _client(session, org_id, name="Cliente Unidade 2")
    prof1 = _professional(session, org_id, branch1.id)
    prof2 = _professional(session, org_id, branch2.id)
    cr1 = _cash_register(session, org_id, branch1.id, actor.user_id)
    cr2 = _cash_register(session, org_id, branch2.id, actor.user_id)
    service_id = _service(session, org_id).id
    _sale(session, org_id, branch1.id, client1.id, prof1.id, service_id, cr1.id, closed_at=_dt(2026, 8, 10), price=Decimal("100"))
    _sale(session, org_id, branch2.id, client2.id, prof2.id, service_id, cr2.id, closed_at=_dt(2026, 8, 10), price=Decimal("250"))

    overview_branch1 = dashboard_service.get_overview(
        session, actor, branch_id=branch1.id, date_from=_dt(2026, 8, 1, 0), date_to=_dt(2026, 9, 1, 0),
        compare_from=None, compare_to=None,
    )
    names = {row.client_name for row in overview_branch1.top_clients}
    assert names == {"Cliente Unidade 1"}
    assert "Cliente Unidade 2" not in names  # unidade 2 não vaza pro ranking filtrado pela unidade 1.


def test_top_clients_conta_so_comanda_fechada(org_session):
    session, org_id = org_session
    actor = _actor(session, org_id)
    branch = _branch(session, org_id)
    client = _client(session, org_id, name="Cliente Comanda Aberta")
    prof = _professional(session, org_id, branch.id)
    service_id = _service(session, org_id).id

    appt = _appointment(session, org_id, branch.id, client.id, prof.id, service_id, start_at=_dt(2026, 8, 10, 9))
    order = Order(
        organization_id=org_id, order_number=_next_order_number(), appointment_id=appt.id, branch_id=branch.id,
        client_id=client.id, status=OrderStatus.OPEN,
    )
    session.add(order)
    session.flush()
    session.add(
        OrderItem(
            organization_id=org_id, order_id=order.id, service_id=service_id, professional_id=prof.id,
            duration_minutes=60, price=Decimal("100"), service_name="Serviço", professional_name="Profissional",
        )
    )
    session.flush()

    overview = dashboard_service.get_overview(
        session, actor, branch_id=None, date_from=_dt(2026, 8, 1, 0), date_to=_dt(2026, 9, 1, 0),
        compare_from=None, compare_to=None,
    )
    assert overview.top_clients == []  # comanda ABERTA nunca conta no ranking de clientes.


def test_top_clients_respeita_periodo(org_session):
    session, org_id = org_session
    actor = _actor(session, org_id)
    branch = _branch(session, org_id)
    client = _client(session, org_id, name="Cliente Periodo")
    prof = _professional(session, org_id, branch.id)
    cr = _cash_register(session, org_id, branch.id, actor.user_id)
    service_id = _service(session, org_id).id
    _sale(session, org_id, branch.id, client.id, prof.id, service_id, cr.id, closed_at=_dt(2026, 7, 31, 23), price=Decimal("10"))  # antes
    _sale(session, org_id, branch.id, client.id, prof.id, service_id, cr.id, closed_at=_dt(2026, 8, 15), price=Decimal("100"))  # dentro
    _sale(session, org_id, branch.id, client.id, prof.id, service_id, cr.id, closed_at=_dt(2026, 9, 1), price=Decimal("10"))  # depois (exclusive)

    overview = dashboard_service.get_overview(
        session, actor, branch_id=None, date_from=_dt(2026, 8, 1, 0), date_to=_dt(2026, 9, 1, 0),
        compare_from=None, compare_to=None,
    )
    assert len(overview.top_clients) == 1
    assert overview.top_clients[0].revenue == Decimal("100")  # só a venda DENTRO do período.


def test_top_clients_soma_servico_e_produto_no_faturamento_total(org_session):
    """Auditoria complementar (Fase E, item 4) — Ranking de Clientes
    deve somar serviço + produto (consumo TOTAL), nunca só serviço
    como Top Serviços/Profissionais."""
    session, org_id = org_session
    actor = _actor(session, org_id)
    branch = _branch(session, org_id)
    client = _client(session, org_id, name="Cliente Servico Produto")
    prof = _professional(session, org_id, branch.id)
    cr = _cash_register(session, org_id, branch.id, actor.user_id)
    service_id = _service(session, org_id).id
    product = _product(session, org_id, "Shampoo")
    order = _sale(session, org_id, branch.id, client.id, prof.id, service_id, cr.id, closed_at=_dt(2026, 8, 10), price=Decimal("100"))
    _add_product_item(session, org_id, order, product, quantity=Decimal("1"), unit_price=Decimal("50"))

    overview = dashboard_service.get_overview(
        session, actor, branch_id=None, date_from=_dt(2026, 8, 1, 0), date_to=_dt(2026, 9, 1, 0),
        compare_from=None, compare_to=None,
    )
    assert len(overview.top_clients) == 1
    assert overview.top_clients[0].revenue == Decimal("150")  # R$100 servico + R$50 produto.
    assert overview.top_clients[0].orders_count == 1


def test_top_clients_conta_comanda_somente_produto_sem_servico(org_session):
    """Mesma correção da Fase E, prioridade 1 (comanda só-produto conta
    como atendimento) estendida ao Ranking de Clientes — a query não
    pode depender de JOIN com `OrderItem` pra listar a comanda/cliente."""
    session, org_id = org_session
    actor = _actor(session, org_id)
    branch = _branch(session, org_id)
    client = _client(session, org_id, name="Cliente So Produto")
    prof = _professional(session, org_id, branch.id)
    cr = _cash_register(session, org_id, branch.id, actor.user_id)
    service_id = _service(session, org_id).id
    product = _product(session, org_id, "Condicionador")
    appt = _appointment(session, org_id, branch.id, client.id, prof.id, service_id, start_at=_dt(2026, 8, 10, 9))
    order = _closed_order(
        session, org_id, branch.id, client.id, appt.id, closed_at=_dt(2026, 8, 10, 11),
        items=[], payments=[{"method": PaymentMethod.PIX, "amount": Decimal("50")}],
        cash_register_id=cr.id,
    )
    _add_product_item(session, org_id, order, product, quantity=Decimal("1"), unit_price=Decimal("50"))

    overview = dashboard_service.get_overview(
        session, actor, branch_id=None, date_from=_dt(2026, 8, 1, 0), date_to=_dt(2026, 9, 1, 0),
        compare_from=None, compare_to=None,
    )
    assert len(overview.top_clients) == 1
    assert overview.top_clients[0].client_name == "Cliente So Produto"
    assert overview.top_clients[0].revenue == Decimal("50")
    assert overview.top_clients[0].orders_count == 1


def test_payment_method_detail_isolamento_entre_organizacoes(org_session):
    session, org_a = org_session
    actor_a = _actor(session, org_a)
    branch_a = _branch(session, org_a)
    client_a = _client(session, org_a)
    prof_a = _professional(session, org_a, branch_a.id)
    cr_a = _cash_register(session, org_a, branch_a.id, actor_a.user_id)
    service_a = _service(session, org_a)
    _sale(
        session, org_a, branch_a.id, client_a.id, prof_a.id, service_a.id, cr_a.id,
        closed_at=_dt(2026, 8, 10), price=Decimal("100"), method=PaymentMethod.PIX,
    )

    org_b = uuid.uuid4()
    session.execute(text("SELECT set_config('app.current_org_id', :oid, false)"), {"oid": str(org_b)})
    session.add(Organization(id=org_b, name="Org B pagamento", slug=f"org-b-pay-{org_b.hex[:8]}"))
    session.flush()
    actor_b = _actor(session, org_b)
    branch_b = _branch(session, org_b)
    client_b = _client(session, org_b)
    prof_b = _professional(session, org_b, branch_b.id)
    cr_b = _cash_register(session, org_b, branch_b.id, actor_b.user_id)
    service_b = _service(session, org_b)
    _sale(
        session, org_b, branch_b.id, client_b.id, prof_b.id, service_b.id, cr_b.id,
        closed_at=_dt(2026, 8, 10), price=Decimal("900"), method=PaymentMethod.PIX,
    )

    session.execute(text("SELECT set_config('app.current_org_id', :oid, false)"), {"oid": str(org_a)})

    detail = dashboard_service.get_payment_method_detail(
        session, actor_a, PaymentMethodBucket.PIX, branch_id=None,
        date_from=_dt(2026, 8, 1, 0), date_to=_dt(2026, 9, 1, 0),
    )
    assert detail.total_amount == Decimal("100")  # nunca 1000 (100+900) — org B não vaza pro drawer.
    assert detail.payments_count == 1


def test_payment_method_detail_isolamento_por_unidade(org_session):
    session, org_id = org_session
    actor = _actor(session, org_id)
    branch1 = _branch(session, org_id, "Unidade 1")
    branch2 = _branch(session, org_id, "Unidade 2")
    client = _client(session, org_id)
    prof1 = _professional(session, org_id, branch1.id)
    prof2 = _professional(session, org_id, branch2.id)
    cr1 = _cash_register(session, org_id, branch1.id, actor.user_id)
    cr2 = _cash_register(session, org_id, branch2.id, actor.user_id)
    service_id = _service(session, org_id).id
    _sale(session, org_id, branch1.id, client.id, prof1.id, service_id, cr1.id, closed_at=_dt(2026, 8, 10), price=Decimal("100"), method=PaymentMethod.PIX)
    _sale(session, org_id, branch2.id, client.id, prof2.id, service_id, cr2.id, closed_at=_dt(2026, 8, 10), price=Decimal("250"), method=PaymentMethod.PIX)

    detail_branch1 = dashboard_service.get_payment_method_detail(
        session, actor, PaymentMethodBucket.PIX, branch_id=branch1.id,
        date_from=_dt(2026, 8, 1, 0), date_to=_dt(2026, 9, 1, 0),
    )
    assert detail_branch1.total_amount == Decimal("100")
    assert detail_branch1.payments_count == 1


def test_payment_method_detail_respeita_periodo(org_session):
    session, org_id = org_session
    actor = _actor(session, org_id)
    branch = _branch(session, org_id)
    client = _client(session, org_id)
    prof = _professional(session, org_id, branch.id)
    cr = _cash_register(session, org_id, branch.id, actor.user_id)
    service_id = _service(session, org_id).id
    _sale(session, org_id, branch.id, client.id, prof.id, service_id, cr.id, closed_at=_dt(2026, 7, 31, 23), price=Decimal("10"), method=PaymentMethod.PIX)
    _sale(session, org_id, branch.id, client.id, prof.id, service_id, cr.id, closed_at=_dt(2026, 8, 15), price=Decimal("100"), method=PaymentMethod.PIX)
    _sale(session, org_id, branch.id, client.id, prof.id, service_id, cr.id, closed_at=_dt(2026, 9, 1), price=Decimal("10"), method=PaymentMethod.PIX)

    detail = dashboard_service.get_payment_method_detail(
        session, actor, PaymentMethodBucket.PIX, branch_id=None,
        date_from=_dt(2026, 8, 1, 0), date_to=_dt(2026, 9, 1, 0),
    )
    assert detail.total_amount == Decimal("100")
    assert detail.payments_count == 1


def test_payment_method_detail_soma_bate_com_o_bucket_do_overview(org_session):
    """soma(transações do drawer) == valor do segmento do donut — mesma
    base de dados/condições WHERE, prova estrutural pedida na 2ª
    revisão (não é coincidência, é o mesmo filtro em ambos os lados)."""
    session, org_id = org_session
    actor = _actor(session, org_id)
    branch = _branch(session, org_id)
    client = _client(session, org_id)
    prof = _professional(session, org_id, branch.id)
    cr = _cash_register(session, org_id, branch.id, actor.user_id)
    service_id = _service(session, org_id).id
    _sale(session, org_id, branch.id, client.id, prof.id, service_id, cr.id, closed_at=_dt(2026, 8, 5), price=Decimal("100"), method=PaymentMethod.PIX)
    _sale(session, org_id, branch.id, client.id, prof.id, service_id, cr.id, closed_at=_dt(2026, 8, 6), price=Decimal("50"), method=PaymentMethod.PIX)
    _sale(session, org_id, branch.id, client.id, prof.id, service_id, cr.id, closed_at=_dt(2026, 8, 7), price=Decimal("200"), method=PaymentMethod.CREDIT)

    overview = dashboard_service.get_overview(
        session, actor, branch_id=None, date_from=_dt(2026, 8, 1, 0), date_to=_dt(2026, 9, 1, 0),
        compare_from=None, compare_to=None,
    )
    detail = dashboard_service.get_payment_method_detail(
        session, actor, PaymentMethodBucket.PIX, branch_id=None,
        date_from=_dt(2026, 8, 1, 0), date_to=_dt(2026, 9, 1, 0),
    )
    pix_row = next(r for r in overview.payment_methods if r.bucket == PaymentMethodBucket.PIX)
    transactions_sum = sum((p.amount for p in detail.payments), Decimal("0"))
    assert transactions_sum == pix_row.amount == Decimal("150")


def test_professional_detail_view_all_ve_comissao_de_qualquer_profissional(org_session):
    from dataclasses import replace

    session, org_id = org_session
    branch = _branch(session, org_id)
    prof1 = _professional(session, org_id, branch.id, name="Ianka")
    prof2 = _professional(session, org_id, branch.id, name="Duda")
    base_actor = _actor(session, org_id)
    admin = replace(base_actor, permissions=frozenset({"dashboard.view", "commissions.view_all"}))
    cr = _cash_register(session, org_id, branch.id, admin.user_id)
    client = _client(session, org_id)
    service_id = _service(session, org_id).id
    _sale(
        session, org_id, branch.id, client.id, prof1.id, service_id, cr.id,
        closed_at=_dt(2026, 8, 10), price=Decimal("100"), professional_name="Ianka",
    )

    detail = dashboard_service.get_professional_detail(
        session, admin, prof1.id, branch_id=None, date_from=_dt(2026, 8, 1, 0), date_to=_dt(2026, 9, 1, 0),
    )
    assert detail.commission_available is True

    detail_outro = dashboard_service.get_professional_detail(
        session, admin, prof2.id, branch_id=None, date_from=_dt(2026, 8, 1, 0), date_to=_dt(2026, 9, 1, 0),
    )
    assert detail_outro.commission_available is True  # view_all vê qualquer profissional da org.


def test_professional_detail_view_own_ve_a_propria_comissao(org_session):
    from dataclasses import replace

    session, org_id = org_session
    branch = _branch(session, org_id)
    prof = _professional(session, org_id, branch.id, name="Ianka")
    base_actor = _actor(session, org_id)
    actor = replace(
        base_actor, permissions=frozenset({"dashboard.view", "commissions.view_own"}), professional_id=prof.id,
    )
    cr = _cash_register(session, org_id, branch.id, actor.user_id)
    client = _client(session, org_id)
    service_id = _service(session, org_id).id
    _sale(
        session, org_id, branch.id, client.id, prof.id, service_id, cr.id,
        closed_at=_dt(2026, 8, 10), price=Decimal("100"), professional_name="Ianka",
    )

    detail = dashboard_service.get_professional_detail(
        session, actor, prof.id, branch_id=None, date_from=_dt(2026, 8, 1, 0), date_to=_dt(2026, 9, 1, 0),
    )
    assert detail.commission_available is True  # professional_id do drill-down == professional_id do próprio ator.


def test_professional_detail_view_own_nunca_ve_comissao_de_outro_profissional(org_session):
    from dataclasses import replace

    session, org_id = org_session
    branch = _branch(session, org_id)
    prof_mine = _professional(session, org_id, branch.id, name="Ianka")
    prof_other = _professional(session, org_id, branch.id, name="Duda")
    base_actor = _actor(session, org_id)
    actor = replace(
        base_actor, permissions=frozenset({"dashboard.view", "commissions.view_own"}), professional_id=prof_mine.id,
    )
    cr = _cash_register(session, org_id, branch.id, actor.user_id)
    client = _client(session, org_id)
    service_id = _service(session, org_id).id
    _sale(
        session, org_id, branch.id, client.id, prof_other.id, service_id, cr.id,
        closed_at=_dt(2026, 8, 10), price=Decimal("100"), professional_name="Duda",
    )

    detail = dashboard_service.get_professional_detail(
        session, actor, prof_other.id, branch_id=None, date_from=_dt(2026, 8, 1, 0), date_to=_dt(2026, 9, 1, 0),
    )
    assert detail.commission_available is False
    assert detail.commission_calculated is None  # nunca R$0 fingido — "sem acesso" de verdade, campo fica None.


# ---------------------------------------------------------------------------
# Permissão (HTTP) — dashboard.view.
# ---------------------------------------------------------------------------


def test_http_sem_dashboard_view_recebe_403(org_a_actor, client_as):
    from dataclasses import replace

    restricted = replace(org_a_actor, permissions=frozenset({"agenda.view_own"}))
    client = client_as(restricted)
    resp = client.get(
        "/api/v1/dashboard/overview",
        params={"date_from": "2026-08-01T00:00:00-03:00", "date_to": "2026-09-01T00:00:00-03:00"},
    )
    assert resp.status_code == 403


def test_http_com_dashboard_view_funciona(org_a_actor, client_as):
    client = client_as(org_a_actor)  # fixture já concede TODAS as permissions (Owner de teste).
    resp = client.get(
        "/api/v1/dashboard/overview",
        params={"date_from": "2026-08-01T00:00:00-03:00", "date_to": "2026-09-01T00:00:00-03:00"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["kpis"]["revenue"]["value"] == "0"
    assert body["granularity"] == "day"


# ---------------------------------------------------------------------------
# Correção de competência de venda (item priorizado) — `Order.created_at`,
# NUNCA `CashRegister.opened_at`/`Order.closed_at`. Usa `get_kpi_detail`
# (nunca `get_overview`/`_overview`) de propósito: `get_overview` sempre
# calcula o heatmap, que quebra neste sandbox por limitação de tzdata do
# Postgres embarcado (`pgserver`, ver comentário em
# `test_fee_summary_cartao_com_taxa_nao_configurada_nunca_vira_liquido_
# zero_por_cento`) — `get_kpi_detail` nunca toca heatmap, então estes
# testes rodam e provam o comportamento de verdade neste ambiente.
# ---------------------------------------------------------------------------


def _series_by_local_date(detail) -> dict:
    """`{date(): valor}` a partir de `detail.series` — facilita
    asserções "dia X tem valor Y, dia Z tem valor 0"."""
    return {p.current_bucket_start.date(): p.current_value for p in detail.series}


def test_competencia_de_venda_usa_created_at_da_comanda_nunca_a_data_de_abertura_do_caixa(org_session):
    """Cenário exato do bug relatado: caixa aberto em 12/09 e ainda
    aberto (nunca fechado) em 24/09. Três comandas, criadas em dias
    diferentes, TODAS fechadas/pagas em 24/09 no MESMO caixa. O fato de
    todos os pagamentos estarem vinculados ao mesmo `CashRegister` NUNCA
    pode fazer as três aparecerem no dia de abertura do caixa (12/09) —
    cada uma pertence ao dia em que sua PRÓPRIA comanda foi criada."""
    session, org_id = org_session
    actor = _actor(session, org_id)
    branch = _branch(session, org_id)
    client = _client(session, org_id)
    prof = _professional(session, org_id, branch.id)
    service_id = _service(session, org_id).id
    # Caixa aberto em 12/09 — nunca fechado (status continua OPEN),
    # exatamente o cenário relatado ("caixa aberto 12 dias").
    cr = _cash_register(session, org_id, branch.id, actor.user_id)

    def order_created_and_closed(order_number_price, created_day):
        price = order_number_price
        appt = _appointment(
            session, org_id, branch.id, client.id, prof.id, service_id,
            start_at=_dt(2026, 9, created_day, 8), price=price,
        )
        return _closed_order(
            session, org_id, branch.id, client.id, appt.id,
            closed_at=_dt(2026, 9, 24, 15),  # TODAS fecham no mesmo dia, no mesmo caixa.
            created_at=_dt(2026, 9, created_day, 9),
            items=[{"service_id": service_id, "professional_id": prof.id, "price": price}],
            payments=[{"method": PaymentMethod.PIX, "amount": price}],
            cash_register_id=cr.id,
        )

    order_created_and_closed(Decimal("100"), 12)  # Comanda A
    order_created_and_closed(Decimal("200"), 20)  # Comanda B
    order_created_and_closed(Decimal("300"), 24)  # Comanda C

    detail = dashboard_service.get_kpi_detail(
        session, actor, key="revenue", branch_id=None,
        date_from=_dt(2026, 9, 12, 0), date_to=_dt(2026, 9, 25, 0),
        compare_from=None, compare_to=None,
    )
    by_day = _series_by_local_date(detail)
    assert by_day[date(2026, 9, 12)] == Decimal("100")  # SOMENTE A.
    assert by_day[date(2026, 9, 20)] == Decimal("200")  # SOMENTE B.
    assert by_day[date(2026, 9, 24)] == Decimal("300")  # SOMENTE C — NUNCA 600.
    assert detail.kpi.value == Decimal("600")  # total do período continua correto.


def test_recebido_usa_payment_created_at_faturamento_usa_competencia_da_comanda(org_session):
    """Implementação da decisão "Recebido = Payment.created_at" —
    Faturamento e Recebido deixaram de compartilhar população/
    competência (ao contrário da versão anterior deste teste). Cenário
    obrigatório do pedido: comanda 20/09, paga (Payment.created_at)
    25/09 (aqui simulado como 24/09) → Faturamento em 20/09, Recebido
    em 24/09, nunca os dois juntos no mesmo dia."""
    session, org_id = org_session
    actor = _actor(session, org_id)
    branch = _branch(session, org_id)
    client = _client(session, org_id)
    prof = _professional(session, org_id, branch.id)
    service_id = _service(session, org_id).id
    cr = _cash_register(session, org_id, branch.id, actor.user_id)

    appt = _appointment(session, org_id, branch.id, client.id, prof.id, service_id, start_at=_dt(2026, 9, 20, 9))
    _closed_order(
        session, org_id, branch.id, client.id, appt.id,
        closed_at=_dt(2026, 9, 24, 15),
        created_at=_dt(2026, 9, 20, 9),
        items=[{"service_id": service_id, "professional_id": prof.id, "price": Decimal("150")}],
        # Pagamento REGISTRADO (created_at) em dia posterior ao da comanda
        # — item 4 do pedido: "Payment continua com sua própria data".
        payments=[{"method": PaymentMethod.PIX, "amount": Decimal("150"), "created_at": _dt(2026, 9, 24, 16)}],
        cash_register_id=cr.id,
    )

    revenue_detail = dashboard_service.get_kpi_detail(
        session, actor, key="revenue", branch_id=None,
        date_from=_dt(2026, 9, 20, 0), date_to=_dt(2026, 9, 25, 0),
        compare_from=None, compare_to=None,
    )
    received_detail = dashboard_service.get_kpi_detail(
        session, actor, key="received", branch_id=None,
        date_from=_dt(2026, 9, 20, 0), date_to=_dt(2026, 9, 25, 0),
        compare_from=None, compare_to=None,
    )
    revenue_by_day = _series_by_local_date(revenue_detail)
    received_by_day = _series_by_local_date(received_detail)
    # Faturamento: 20/09 (competência = created_at da comanda) — nunca
    # duplicado no dia do pagamento.
    assert revenue_by_day[date(2026, 9, 20)] == Decimal("150")
    assert revenue_by_day[date(2026, 9, 24)] == Decimal("0")
    # Recebido: 24/09 (data REAL do Payment.created_at) — nunca no dia
    # da comanda.
    assert received_by_day[date(2026, 9, 20)] == Decimal("0")
    assert received_by_day[date(2026, 9, 24)] == Decimal("150")
    # Reconciliação por comanda (drill-down de "revenue") continua
    # olhando o total pago da Order, INDEPENDENTE da data — a comanda
    # está 100% quitada, então não pode aparecer pendência nem excedente
    # mesmo com Faturamento/Recebido em dias diferentes.
    assert revenue_detail.reconciliation is not None
    assert revenue_detail.reconciliation.pending_amount == Decimal("0")
    assert revenue_detail.reconciliation.overpaid_amount == Decimal("0")


def test_virada_de_dia_horario_local_proximo_da_meia_noite_fica_no_dia_local_correto(org_session):
    """Comanda criada às 23h30 (horário local, UTC-3) do dia 12/09 —
    precisa ficar no bucket de 12/09, nunca "vazar" pro dia 13/09 por
    conversão incorreta pra UTC. `_dt()` já usa um offset fixo -03:00
    (mesmo padrão de todo o arquivo) — o teste prova que a comparação
    de buckets (`_generate_buckets`/`_bucket_index`, aritmética pura de
    `datetime` com tzinfo) preserva o instante exato, não desloca dia
    silenciosamente."""
    session, org_id = org_session
    actor = _actor(session, org_id)
    branch = _branch(session, org_id)
    client = _client(session, org_id)
    prof = _professional(session, org_id, branch.id)
    service_id = _service(session, org_id).id
    cr = _cash_register(session, org_id, branch.id, actor.user_id)

    appt = _appointment(session, org_id, branch.id, client.id, prof.id, service_id, start_at=_dt(2026, 9, 12, 23))
    near_midnight = datetime(2026, 9, 12, 23, 30, tzinfo=_TZ)
    _closed_order(
        session, org_id, branch.id, client.id, appt.id,
        closed_at=near_midnight,
        created_at=near_midnight,
        items=[{"service_id": service_id, "professional_id": prof.id, "price": Decimal("80")}],
        payments=[{"method": PaymentMethod.PIX, "amount": Decimal("80")}],
        cash_register_id=cr.id,
    )

    detail = dashboard_service.get_kpi_detail(
        session, actor, key="revenue", branch_id=None,
        date_from=_dt(2026, 9, 12, 0), date_to=_dt(2026, 9, 14, 0),
        compare_from=None, compare_to=None,
    )
    by_day = _series_by_local_date(detail)
    assert by_day[date(2026, 9, 12)] == Decimal("80")
    assert by_day[date(2026, 9, 13)] == Decimal("0")


def test_pagamento_revertido_nao_reduz_faturamento_mas_zera_recebido(org_session):
    """Faturamento é `OrderItem.price` (nunca `Payment`) — um pagamento
    revertido (`reopen_order`) não pode reduzir o Faturamento já
    reconhecido daquela comanda. "Recebido" SIM cai a zero (já filtra
    `Payment.reversed_at IS NULL`, comportamento preservado, nunca
    tocado nesta correção)."""
    session, org_id = org_session
    actor = _actor(session, org_id)
    branch = _branch(session, org_id)
    client = _client(session, org_id)
    prof = _professional(session, org_id, branch.id)
    service_id = _service(session, org_id).id
    cr = _cash_register(session, org_id, branch.id, actor.user_id)

    appt = _appointment(session, org_id, branch.id, client.id, prof.id, service_id, start_at=_dt(2026, 9, 15, 9))
    order = _closed_order(
        session, org_id, branch.id, client.id, appt.id,
        closed_at=_dt(2026, 9, 15, 11), created_at=_dt(2026, 9, 15, 9),
        items=[{"service_id": service_id, "professional_id": prof.id, "price": Decimal("90")}],
        payments=[{"method": PaymentMethod.PIX, "amount": Decimal("90")}],
        cash_register_id=cr.id,
    )
    payment = order.payments[0]
    payment.reversed_at = _dt(2026, 9, 16, 10)
    session.flush()

    revenue_detail = dashboard_service.get_kpi_detail(
        session, actor, key="revenue", branch_id=None,
        date_from=_dt(2026, 9, 15, 0), date_to=_dt(2026, 9, 16, 0),
        compare_from=None, compare_to=None,
    )
    received_detail = dashboard_service.get_kpi_detail(
        session, actor, key="received", branch_id=None,
        date_from=_dt(2026, 9, 15, 0), date_to=_dt(2026, 9, 16, 0),
        compare_from=None, compare_to=None,
    )
    assert revenue_detail.kpi.value == Decimal("90")  # Faturamento intocado.
    assert received_detail.kpi.value == Decimal("0")  # Recebido zera (pagamento revertido).


def test_comanda_reaberta_desaparece_do_faturamento_independente_da_data(org_session):
    """`reopen_order` volta `Order.status` pra `OPEN` — Faturamento
    filtra `status == CLOSED` (nunca mudado nesta correção), então a
    comanda simplesmente some do período até ser refechada, qualquer
    que seja sua competência."""
    session, org_id = org_session
    actor = _actor(session, org_id)
    branch = _branch(session, org_id)
    client = _client(session, org_id)
    prof = _professional(session, org_id, branch.id)
    service_id = _service(session, org_id).id
    cr = _cash_register(session, org_id, branch.id, actor.user_id)

    appt = _appointment(session, org_id, branch.id, client.id, prof.id, service_id, start_at=_dt(2026, 9, 18, 9))
    order = _closed_order(
        session, org_id, branch.id, client.id, appt.id,
        closed_at=_dt(2026, 9, 18, 11), created_at=_dt(2026, 9, 18, 9),
        items=[{"service_id": service_id, "professional_id": prof.id, "price": Decimal("70")}],
        payments=[{"method": PaymentMethod.PIX, "amount": Decimal("70")}],
        cash_register_id=cr.id,
    )
    # Simula `reopen_order` (mesma transição de estado, sem chamar o
    # service inteiro — foco é o efeito no Dashboard, já coberto por
    # `tests/test_order_reopen.py`).
    order.status = OrderStatus.OPEN
    order.closed_at = None
    session.flush()

    detail = dashboard_service.get_kpi_detail(
        session, actor, key="revenue", branch_id=None,
        date_from=_dt(2026, 9, 18, 0), date_to=_dt(2026, 9, 19, 0),
        compare_from=None, compare_to=None,
    )
    assert detail.kpi.value == Decimal("0")


def test_comanda_cancelada_nunca_conta_em_faturamento_mesmo_com_created_at_no_periodo(org_session):
    session, org_id = org_session
    actor = _actor(session, org_id)
    branch = _branch(session, org_id)
    client = _client(session, org_id)
    prof = _professional(session, org_id, branch.id)
    service_id = _service(session, org_id).id

    appt = _appointment(session, org_id, branch.id, client.id, prof.id, service_id, start_at=_dt(2026, 9, 19, 9))
    order = Order(
        organization_id=org_id, order_number=_next_order_number(), appointment_id=appt.id, branch_id=branch.id,
        client_id=client.id, status=OrderStatus.CANCELLED, created_at=_dt(2026, 9, 19, 9),
    )
    session.add(order)
    session.flush()
    session.add(OrderItem(
        organization_id=org_id, order_id=order.id, service_id=service_id, professional_id=prof.id,
        duration_minutes=60, price=Decimal("60"), service_name="Serviço", professional_name="Profissional",
    ))
    session.flush()

    detail = dashboard_service.get_kpi_detail(
        session, actor, key="revenue", branch_id=None,
        date_from=_dt(2026, 9, 19, 0), date_to=_dt(2026, 9, 20, 0),
        compare_from=None, compare_to=None,
    )
    assert detail.kpi.value == Decimal("0")


def test_beneficio_cortesia_nao_muda_a_competencia_so_reduz_o_valor_exibido(org_session):
    """Um item com Cortesia/Fidelidade continua pertencendo ao dia em
    que a COMANDA foi criada — o benefício reduz o Bruto EXIBIDO
    (`_gross_revenue_after_benefits`, já existente, nunca redesenhado
    aqui), nunca desloca a comanda pra outro bucket."""
    session, org_id = org_session
    actor = _actor(session, org_id)
    branch = _branch(session, org_id)
    client = _client(session, org_id)
    prof = _professional(session, org_id, branch.id)
    service_id = _service(session, org_id).id
    cr = _cash_register(session, org_id, branch.id, actor.user_id)

    appt = _appointment(session, org_id, branch.id, client.id, prof.id, service_id, start_at=_dt(2026, 9, 21, 9))
    _closed_order(
        session, org_id, branch.id, client.id, appt.id,
        closed_at=_dt(2026, 9, 23, 15),  # fechada em dia diferente do de criação.
        created_at=_dt(2026, 9, 21, 9),
        items=[{
            "service_id": service_id, "professional_id": prof.id, "price": Decimal("130"),
            "benefit_type": BenefitType.COURTESY, "benefit_amount": Decimal("50"),
        }],
        payments=[{"method": PaymentMethod.PIX, "amount": Decimal("80")}],
        cash_register_id=cr.id,
    )

    detail = dashboard_service.get_kpi_detail(
        session, actor, key="revenue", branch_id=None,
        date_from=_dt(2026, 9, 21, 0), date_to=_dt(2026, 9, 24, 0),
        compare_from=None, compare_to=None,
    )
    by_day = _series_by_local_date(detail)
    # 130 (econômico) - 50 (cortesia) = 80, no dia de CRIAÇÃO (21/09) —
    # nunca no dia de fechamento (23/09).
    assert by_day[date(2026, 9, 21)] == Decimal("80")
    assert by_day[date(2026, 9, 23)] == Decimal("0")


def test_produto_segue_a_mesma_competencia_de_criacao_da_comanda_que_o_servico(org_session):
    """`OrderProductItem` (produto vendido) precisa respeitar a MESMA
    competência (`Order.created_at`) que `OrderItem` (serviço) — os
    dois compõem o mesmo Faturamento, nunca competências diferentes
    pra linhas da mesma comanda."""
    session, org_id = org_session
    actor = _actor(session, org_id)
    branch = _branch(session, org_id)
    client = _client(session, org_id)
    prof = _professional(session, org_id, branch.id)
    service_id = _service(session, org_id).id
    product = _product(session, org_id, "Shampoo")
    cr = _cash_register(session, org_id, branch.id, actor.user_id)

    appt = _appointment(session, org_id, branch.id, client.id, prof.id, service_id, start_at=_dt(2026, 9, 22, 9))
    order = _closed_order(
        session, org_id, branch.id, client.id, appt.id,
        closed_at=_dt(2026, 9, 23, 15),  # fechada num dia diferente.
        created_at=_dt(2026, 9, 22, 9),
        items=[],
        payments=[{"method": PaymentMethod.PIX, "amount": Decimal("50")}],
        cash_register_id=cr.id,
    )
    _add_product_item(session, org_id, order, product, quantity=Decimal("1"), unit_price=Decimal("50"))

    detail = dashboard_service.get_kpi_detail(
        session, actor, key="revenue", branch_id=None,
        date_from=_dt(2026, 9, 22, 0), date_to=_dt(2026, 9, 24, 0),
        compare_from=None, compare_to=None,
    )
    by_day = _series_by_local_date(detail)
    assert by_day[date(2026, 9, 22)] == Decimal("50")  # dia de CRIAÇÃO, não de fechamento (23/09).
    assert by_day[date(2026, 9, 23)] == Decimal("0")
