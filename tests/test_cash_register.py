"""Testes do Caixa Diário (`services/cash_register.py`) — abertura,
sangria/suprimento, resumo (faturamento x saldo físico) e fechamento.
Mesma abordagem de `test_orders.py`: direto no service layer via
`SessionLocal`."""
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import text

from nexasalon_api.core.actor import ActorContext
from nexasalon_api.core.db import SessionLocal
from nexasalon_api.core.exceptions import ConflictError, NotFoundError, ValidationDomainError
from nexasalon_api.models.enums import CashMovementType, CashRegisterStatus, PaymentMethod
from nexasalon_api.models.identity import User
from nexasalon_api.models.organization import Branch, Organization
from nexasalon_api.services import cash_register

_TZ = timezone(timedelta(hours=-3))


@pytest.fixture()
def org_session():
    org_id = uuid.uuid4()
    with SessionLocal() as session:
        session.execute(text("SELECT set_config('app.current_org_id', :oid, false)"), {"oid": str(org_id)})
        session.add(Organization(id=org_id, name="Org caixa", slug=f"org-caixa-{org_id.hex[:8]}"))
        session.flush()
        yield session, org_id
        session.rollback()


def _actor(session, org_id, *, name="Rafael") -> ActorContext:
    user = User(email=f"user-{uuid.uuid4().hex[:8]}@nexasalon.local", name=name)
    session.add(user)
    session.flush()
    return ActorContext(
        organization_id=org_id, user_id=user.id, membership_id=uuid.uuid4(), role_id=uuid.uuid4(),
        role_name="Owner", permissions=frozenset({"finance.view", "finance.manage"}),
    )


def _branch(session, org_id) -> uuid.UUID:
    b = Branch(organization_id=org_id, name="Unidade", slug=f"unidade-{uuid.uuid4().hex[:8]}")
    session.add(b)
    session.flush()
    return b.id


# ---------------------------------------------------------------------
# Abertura — responsável é sempre o usuário autenticado
# ---------------------------------------------------------------------


def test_abrir_caixa_usa_usuario_autenticado_como_responsavel(org_session):
    session, org_id = org_session
    actor = _actor(session, org_id, name="Rafael")
    branch = _branch(session, org_id)

    register = cash_register.open_register(session, actor, branch, Decimal("100.00"), "Troco inicial")

    assert register.opened_by == actor.user_id
    assert register.opened_by_name == "Rafael"
    assert register.initial_amount == Decimal("100.00")
    assert register.opening_notes == "Troco inicial"
    assert register.status == CashRegisterStatus.OPEN
    assert register.closed_at is None


def test_mesma_unidade_nao_pode_ter_dois_caixas_abertos(org_session):
    """Regra desta rodada: 1 caixa aberto POR UNIDADE (mudou da 0014,
    que era por usuário) — nem o MESMO usuário consegue abrir um
    segundo caixa na mesma unidade."""
    session, org_id = org_session
    actor = _actor(session, org_id)
    branch = _branch(session, org_id)
    cash_register.open_register(session, actor, branch, Decimal("0"), None)

    with pytest.raises(ConflictError):
        cash_register.open_register(session, actor, branch, Decimal("0"), None)


def test_unidades_diferentes_podem_ter_caixas_abertos_ao_mesmo_tempo(org_session):
    """Arquitetura precisa suportar múltiplos caixas simultâneos na
    mesma organização — desde que sejam de UNIDADES diferentes."""
    session, org_id = org_session
    rafael = _actor(session, org_id, name="Rafael")
    clara = _actor(session, org_id, name="Clara")
    branch_a = _branch(session, org_id)
    branch_b = _branch(session, org_id)

    r1 = cash_register.open_register(session, rafael, branch_a, Decimal("0"), None)
    r2 = cash_register.open_register(session, clara, branch_b, Decimal("0"), None)

    assert r1.id != r2.id
    open_registers = cash_register.list_open_registers(session, rafael)
    assert {r.id for r in open_registers} == {r1.id, r2.id}


# ---------------------------------------------------------------------
# Sangria / Suprimento — afetam saldo físico, nunca o faturamento
# ---------------------------------------------------------------------


def test_sangria_reduz_saldo_fisico_mas_nao_afeta_faturamento(org_session):
    session, org_id = org_session
    actor = _actor(session, org_id)
    branch = _branch(session, org_id)
    register = cash_register.open_register(session, actor, branch, Decimal("100.00"), None)

    cash_register.register_movement(
        session, actor, register.id, CashMovementType.WITHDRAWAL, Decimal("40.00"), "Retirada para depósito"
    )

    summary = cash_register.get_register_summary(session, actor, register.id)
    assert summary.withdrawals_total == Decimal("40.00")
    assert summary.expected_cash_balance == Decimal("60.00")  # 100 - 40
    assert summary.total_revenue == Decimal("0")  # sangria não é faturamento


def test_suprimento_aumenta_saldo_fisico_mas_nao_afeta_faturamento(org_session):
    session, org_id = org_session
    actor = _actor(session, org_id)
    branch = _branch(session, org_id)
    register = cash_register.open_register(session, actor, branch, Decimal("100.00"), None)

    cash_register.register_movement(
        session, actor, register.id, CashMovementType.SUPPLY, Decimal("50.00"), "Troco adicionado"
    )

    summary = cash_register.get_register_summary(session, actor, register.id)
    assert summary.supplies_total == Decimal("50.00")
    assert summary.expected_cash_balance == Decimal("150.00")  # 100 + 50
    assert summary.total_revenue == Decimal("0")


def test_nao_registra_movimentacao_em_caixa_fechado(org_session):
    session, org_id = org_session
    actor = _actor(session, org_id)
    branch = _branch(session, org_id)
    register = cash_register.open_register(session, actor, branch, Decimal("0"), None)
    cash_register.close_register(session, actor, register.id, None, None)

    with pytest.raises(ValidationDomainError):
        cash_register.register_movement(session, actor, register.id, CashMovementType.SUPPLY, Decimal("10.00"), "Teste")


def test_movimentacao_registra_usuario_e_motivo(org_session):
    session, org_id = org_session
    actor = _actor(session, org_id, name="Clara")
    branch = _branch(session, org_id)
    register = cash_register.open_register(session, actor, branch, Decimal("0"), None)

    cash_register.register_movement(
        session, actor, register.id, CashMovementType.WITHDRAWAL, Decimal("500.00"), "Retirada para depósito bancário"
    )

    summary = cash_register.get_register_summary(session, actor, register.id)
    assert len(summary.movements) == 1
    movement = summary.movements[0]
    assert movement.type == CashMovementType.WITHDRAWAL
    assert movement.amount == Decimal("500.00")
    assert movement.description == "Retirada para depósito bancário"
    assert movement.created_by == actor.user_id
    assert movement.created_by_name == "Clara"


# ---------------------------------------------------------------------
# Resumo por forma de pagamento — nunca hardcoded a um subconjunto
# ---------------------------------------------------------------------


def test_resumo_inclui_todo_o_catalogo_de_metodos_mesmo_sem_transacao(org_session):
    """Item 'não deixar métodos de pagamento importantes hardcoded': o
    resumo cobre TODO `PaymentMethod`, não só um subconjunto fixo — um
    método sem nenhum pagamento ainda aparece com total 0 / 0
    transações, nunca simplesmente ausente."""
    session, org_id = org_session
    actor = _actor(session, org_id)
    branch = _branch(session, org_id)
    register = cash_register.open_register(session, actor, branch, Decimal("0"), None)

    summary = cash_register.get_register_summary(session, actor, register.id)

    assert set(summary.totals_by_method.keys()) == set(PaymentMethod)
    for method in PaymentMethod:
        total, count = summary.totals_by_method[method]
        assert total == Decimal("0")
        assert count == 0


# ---------------------------------------------------------------------
# Fechamento — diferença = contado - esperado
# ---------------------------------------------------------------------


def test_fechar_caixa_com_contagem_fisica_calcula_diferenca(org_session):
    session, org_id = org_session
    actor = _actor(session, org_id, name="Rafael")
    branch = _branch(session, org_id)
    register = cash_register.open_register(session, actor, branch, Decimal("100.00"), None)
    cash_register.register_movement(session, actor, register.id, CashMovementType.SUPPLY, Decimal("1150.00"), "Fechamento simulado")
    # esperado = 100 + 1150 = 1250

    closed = cash_register.close_register(session, actor, register.id, Decimal("1240.00"), "Fechamento do dia")

    assert closed.status == CashRegisterStatus.CLOSED
    assert closed.closed_by == actor.user_id
    assert closed.closed_by_name == "Rafael"
    assert closed.closing_notes == "Fechamento do dia"
    assert closed.expected_amount == Decimal("1250.00")
    assert closed.counted_amount == Decimal("1240.00")
    assert closed.difference == Decimal("-10.00")


def test_fechar_caixa_sem_contagem_fisica_deixa_diferenca_nula(org_session):
    session, org_id = org_session
    actor = _actor(session, org_id)
    branch = _branch(session, org_id)
    register = cash_register.open_register(session, actor, branch, Decimal("0"), None)

    closed = cash_register.close_register(session, actor, register.id, None, None)

    assert closed.counted_amount is None
    assert closed.difference is None
    assert closed.expected_amount == Decimal("0")


def test_nao_fecha_caixa_ja_fechado(org_session):
    session, org_id = org_session
    actor = _actor(session, org_id)
    branch = _branch(session, org_id)
    register = cash_register.open_register(session, actor, branch, Decimal("0"), None)
    cash_register.close_register(session, actor, register.id, None, None)

    with pytest.raises(ConflictError):
        cash_register.close_register(session, actor, register.id, None, None)


# ---------------------------------------------------------------------
# Histórico / filtros
# ---------------------------------------------------------------------


def test_historico_filtra_por_status_e_responsavel(org_session):
    session, org_id = org_session
    rafael = _actor(session, org_id, name="Rafael")
    clara = _actor(session, org_id, name="Clara")
    branch_a = _branch(session, org_id)
    branch_b = _branch(session, org_id)
    r1 = cash_register.open_register(session, rafael, branch_a, Decimal("0"), None)
    cash_register.close_register(session, rafael, r1.id, None, None)
    r2 = cash_register.open_register(session, clara, branch_b, Decimal("0"), None)

    open_only = cash_register.list_registers(session, rafael, status=CashRegisterStatus.OPEN)
    assert {r.id for r in open_only} == {r2.id}

    closed_only = cash_register.list_registers(session, rafael, status=CashRegisterStatus.CLOSED)
    assert {r.id for r in closed_only} == {r1.id}

    from_rafael = cash_register.list_registers(session, rafael, opened_by=rafael.user_id)
    assert {r.id for r in from_rafael} == {r1.id}


# ---------------------------------------------------------------------
# Isolamento multiempresa (RLS)
# ---------------------------------------------------------------------


def test_isolamento_multiempresa_caixa_de_outra_org_nao_aparece(org_session):
    session, org_id = org_session
    actor = _actor(session, org_id)
    branch = _branch(session, org_id)
    register = cash_register.open_register(session, actor, branch, Decimal("0"), None)

    other_org_id = uuid.uuid4()
    with SessionLocal() as other_session:
        other_session.execute(text("SELECT set_config('app.current_org_id', :oid, false)"), {"oid": str(other_org_id)})
        other_session.add(Organization(id=other_org_id, name="Outra org", slug=f"outra-{other_org_id.hex[:8]}"))
        other_session.flush()
        other_actor = _actor(other_session, other_org_id)

        with pytest.raises(NotFoundError):
            cash_register.get_register(other_session, other_actor, register.id)
        assert cash_register.list_open_registers(other_session, other_actor) == []
        other_session.rollback()


# ---------------------------------------------------------------------
# Entrada/Despesa com método não-dinheiro (item 8/21/22)
# ---------------------------------------------------------------------


def test_despesa_paga_em_pix_nao_afeta_saldo_fisico_mas_conta_como_saida(org_session):
    """Item 8 'faturamento não é a mesma coisa que dinheiro', aplicado
    também a Entrada/Despesa manual: uma despesa paga em Pix reduz
    "Saídas" (totais gerais) mas NÃO mexe no saldo físico esperado —
    só despesa em DINHEIRO faz isso."""
    session, org_id = org_session
    actor = _actor(session, org_id)
    branch = _branch(session, org_id)
    register = cash_register.open_register(session, actor, branch, Decimal("100.00"), None)

    cash_register.register_movement(
        session, actor, register.id, CashMovementType.WITHDRAWAL, Decimal("50.00"), "Compra de produtos",
        category="Produtos", method=PaymentMethod.PIX,
    )

    summary = cash_register.get_register_summary(session, actor, register.id)
    assert summary.withdrawals_total == Decimal("50.00")  # conta como saída "geral"
    assert summary.expected_cash_balance == Decimal("100.00")  # saldo físico intacto (não foi em dinheiro)
    assert summary.movements[0].category == "Produtos"
    assert summary.movements[0].method == PaymentMethod.PIX


def test_entrada_em_dinheiro_aumenta_saldo_fisico_entrada_em_pix_nao(org_session):
    session, org_id = org_session
    actor = _actor(session, org_id)
    branch = _branch(session, org_id)
    register = cash_register.open_register(session, actor, branch, Decimal("0"), None)

    cash_register.register_movement(
        session, actor, register.id, CashMovementType.SUPPLY, Decimal("100.00"), "Aporte em dinheiro",
        method=PaymentMethod.CASH,
    )
    cash_register.register_movement(
        session, actor, register.id, CashMovementType.SUPPLY, Decimal("200.00"), "Aporte via Pix",
        method=PaymentMethod.PIX,
    )

    summary = cash_register.get_register_summary(session, actor, register.id)
    assert summary.supplies_total == Decimal("300.00")  # entradas "gerais" (qualquer método)
    assert summary.expected_cash_balance == Decimal("100.00")  # só a parte em dinheiro
    assert summary.total_entries == summary.total_revenue + Decimal("300.00")


# ---------------------------------------------------------------------
# Ticket médio (item 30) — por COMANDA paga, nunca por pagamento/item
# ---------------------------------------------------------------------


def test_ticket_medio_conta_por_comanda_paga_nao_por_pagamento(org_session):
    """Uma comanda com pagamento misto (2 lançamentos de Payment) conta
    UMA vez só no ticket médio, nunca duas."""
    from nexasalon_api.models.client import Client
    from nexasalon_api.repositories import order_repo, order_item_repo, payment_repo

    session, org_id = org_session
    actor = _actor(session, org_id)
    branch = _branch(session, org_id)
    register = cash_register.open_register(session, actor, branch, Decimal("0"), None)

    from nexasalon_api.models.appointment import Appointment
    from nexasalon_api.models.enums import AppointmentStatus, AppointmentSource
    from nexasalon_api.models.professional import Professional
    from nexasalon_api.models.service import Service

    client = Client(organization_id=org_id, name="Cliente Ticket")
    session.add(client)
    prof = Professional(organization_id=org_id, branch_id=branch, name="Profissional")
    session.add(prof)
    service = Service(organization_id=org_id, name="Serviço", default_duration_minutes=60, default_price=Decimal("100"))
    session.add(service)
    session.flush()

    appt = Appointment(
        organization_id=org_id, branch_id=branch, client_id=client.id, source=AppointmentSource.INTERNAL,
        status=AppointmentStatus.FINISHED,
    )
    session.add(appt)
    session.flush()

    order = order_repo.create(session, org_id, appointment_id=appt.id, branch_id=branch, client_id=client.id, created_by=actor.user_id)
    order_item_repo.create(
        session, org_id, order_id=order.id, appointment_item_id=None, service_id=service.id,
        professional_id=prof.id, duration_minutes=60, price=Decimal("800.00"),
        service_name="Serviço", professional_name="Profissional",
    )
    session.flush()
    payment_repo.create(
        session, org_id, order_id=order.id, cash_register_id=register.id, method=PaymentMethod.PIX,
        card_brand=None, installments=None, amount=Decimal("300.00"), created_by=actor.user_id, created_by_name="Rafael",
    )
    payment_repo.create(
        session, org_id, order_id=order.id, cash_register_id=register.id, method=PaymentMethod.CREDIT,
        card_brand=None, installments=None, amount=Decimal("500.00"), created_by=actor.user_id, created_by_name="Rafael",
    )
    session.flush()

    summary = cash_register.get_register_summary(session, actor, register.id)
    assert summary.orders_count == 1  # não 2, mesmo com 2 pagamentos
    assert summary.total_revenue == Decimal("800.00")
    assert summary.average_ticket == Decimal("800.00")


# ---------------------------------------------------------------------
# "Data da despesa" (migration 0057) — competência da Entrada/Despesa
# manual, separada de `created_at` (quando foi registrada). Mesmo
# padrão de `Order.sale_competence_override`.
# ---------------------------------------------------------------------


def test_despesa_sem_data_informada_usa_created_at_como_competencia(org_session):
    session, org_id = org_session
    actor = _actor(session, org_id)
    branch = _branch(session, org_id)
    register = cash_register.open_register(session, actor, branch, Decimal("0"), None)

    cash_register.register_movement(
        session, actor, register.id, CashMovementType.WITHDRAWAL, Decimal("50.00"), "Compra de produtos",
    )

    summary = cash_register.get_register_summary(session, actor, register.id)
    movement = summary.movements[0]
    assert movement.competence_override is None
    assert cash_register.movement_competence(movement) == movement.created_at


def test_despesa_com_data_anterior_grava_competence_override_sem_alterar_created_at(org_session):
    """Hoje cadastrando uma despesa que ocorreu há 6 dias: `created_at`
    continua sendo AGORA (auditoria — quando foi de fato registrada no
    sistema, nunca a data escolhida); `competence_override`/
    `movement_competence(...)` passam a refletir a data escolhida,
    meio-dia LOCAL da unidade (nunca meia-noite/UTC puro, pra nunca
    deslocar o dia escolhido por causa do fuso)."""
    session, org_id = org_session
    actor = _actor(session, org_id)
    branch = _branch(session, org_id)
    register = cash_register.open_register(session, actor, branch, Decimal("0"), None)
    expense_date = (datetime.now(timezone.utc) - timedelta(days=6)).date()

    cash_register.register_movement(
        session, actor, register.id, CashMovementType.WITHDRAWAL, Decimal("75.00"), "Compra de shampoo",
        competence_date=expense_date,
    )

    summary = cash_register.get_register_summary(session, actor, register.id)
    movement = summary.movements[0]
    # created_at NUNCA falsificado — continua "hoje" (o dia real de
    # criação), nunca o dia da despesa escolhida (6 dias atrás).
    assert movement.created_at.date() != expense_date
    assert movement.competence_override is not None
    competence = cash_register.movement_competence(movement)
    assert competence.date() == expense_date  # competência EFETIVA é o dia escolhido.
    # Meio-dia LOCAL da unidade (América/São_Paulo, padrão da
    # organização) — nunca meia-noite/UTC puro. O valor volta do banco
    # rotulado em GMT (equivalente a UTC), então reconvertemos pro fuso
    # local antes de comparar a hora.
    assert competence.astimezone(ZoneInfo("America/Sao_Paulo")).hour == 12


def test_despesa_com_data_de_hoje_e_aceita(org_session):
    """Hoje não é "futuro" — só datas estritamente posteriores a hoje
    (no fuso da unidade) são recusadas."""
    session, org_id = org_session
    actor = _actor(session, org_id)
    branch = _branch(session, org_id)
    register = cash_register.open_register(session, actor, branch, Decimal("0"), None)
    today_local = datetime.now(timezone.utc).date()

    cash_register.register_movement(
        session, actor, register.id, CashMovementType.WITHDRAWAL, Decimal("10.00"), "Despesa de hoje",
        competence_date=today_local,
    )

    summary = cash_register.get_register_summary(session, actor, register.id)
    assert cash_register.movement_competence(summary.movements[0]).date() == today_local


def test_despesa_com_data_futura_e_recusada(org_session):
    session, org_id = org_session
    actor = _actor(session, org_id)
    branch = _branch(session, org_id)
    register = cash_register.open_register(session, actor, branch, Decimal("0"), None)
    tomorrow = (datetime.now(timezone.utc) + timedelta(days=1)).date()

    with pytest.raises(ValidationDomainError, match="não pode ser no futuro"):
        cash_register.register_movement(
            session, actor, register.id, CashMovementType.WITHDRAWAL, Decimal("10.00"), "Despesa inválida",
            competence_date=tomorrow,
        )

    summary = cash_register.get_register_summary(session, actor, register.id)
    assert summary.movements == []  # nada foi persistido.


def test_entrada_tambem_aceita_data_informada_mesmo_mecanismo_da_despesa(org_session):
    """O campo vive na `CashMovement` genérica (Entrada OU Despesa) —
    uma Entrada regularizada usa exatamente o mesmo mecanismo."""
    session, org_id = org_session
    actor = _actor(session, org_id)
    branch = _branch(session, org_id)
    register = cash_register.open_register(session, actor, branch, Decimal("0"), None)
    past_date = (datetime.now(timezone.utc) - timedelta(days=2)).date()

    cash_register.register_movement(
        session, actor, register.id, CashMovementType.SUPPLY, Decimal("20.00"), "Aporte atrasado",
        competence_date=past_date,
    )

    summary = cash_register.get_register_summary(session, actor, register.id)
    assert cash_register.movement_competence(summary.movements[0]).date() == past_date


# ---------------------------------------------------------------------
# "Caixa pendente de fechamento" — `is_register_stale` (seção 8) e
# prévia de comandas pendentes no fechamento — `pending_orders_preview`
# (seção 9)
# ---------------------------------------------------------------------


def _make_stale(session, register_id):
    session.execute(
        text("UPDATE cash_registers SET created_at = created_at - interval '2 days' WHERE id = :id"),
        {"id": register_id},
    )
    session.flush()
    session.expire_all()


def _finished_appointment_order(session, org_id, actor, branch_id, *, price=Decimal("100.00")):
    """Comanda ABERTA (sem fechar) de um agendamento concluído — usada
    tanto pra "comandas pendentes no fechamento" quanto pro aviso de
    atendimento retroativo."""
    from nexasalon_api.models.appointment import Appointment, AppointmentItem
    from nexasalon_api.models.client import Client
    from nexasalon_api.models.enums import AppointmentSource, AppointmentStatus
    from nexasalon_api.models.professional import Professional
    from nexasalon_api.models.service import Service
    from nexasalon_api.services import orders

    client = Client(organization_id=org_id, name="Cliente")
    prof = Professional(organization_id=org_id, branch_id=branch_id, name="Profissional")
    session.add_all([client, prof])
    session.flush()
    service = Service(organization_id=org_id, name="Corte", default_duration_minutes=60, default_price=price)
    session.add(service)
    session.flush()
    appt = Appointment(
        organization_id=org_id, branch_id=branch_id, client_id=client.id, source=AppointmentSource.INTERNAL,
        status=AppointmentStatus.FINISHED,
    )
    session.add(appt)
    session.flush()
    session.add(
        AppointmentItem(
            organization_id=org_id, appointment_id=appt.id, professional_id=prof.id, service_id=service.id,
            start_at=datetime.now(timezone.utc), end_at=datetime.now(timezone.utc) + timedelta(hours=1),
            duration_minutes=60, price=price,
        )
    )
    session.flush()
    return orders.create_order(session, actor, appt.id)


def test_is_register_stale_true_so_para_caixa_aberto_de_dia_anterior(org_session):
    session, org_id = org_session
    actor = _actor(session, org_id)
    branch = _branch(session, org_id)

    today_register = cash_register.open_register(session, actor, branch, Decimal("0"), None)
    assert cash_register.is_register_stale(session, org_id, today_register) is False

    other_branch = _branch(session, org_id)
    stale_register = cash_register.open_register(session, actor, other_branch, Decimal("0"), None)
    _make_stale(session, stale_register.id)
    session.refresh(stale_register)
    assert cash_register.is_register_stale(session, org_id, stale_register) is True

    cash_register.close_register(session, actor, stale_register.id, None, None)
    closed = cash_register.get_register(session, actor, stale_register.id)
    assert cash_register.is_register_stale(session, org_id, closed) is False


def test_pending_orders_preview_soma_valor_devido_e_acha_a_competencia_mais_antiga(org_session):
    session, org_id = org_session
    actor = _actor(session, org_id)
    branch = _branch(session, org_id)
    register = cash_register.open_register(session, actor, branch, Decimal("0"), None)

    order1 = _finished_appointment_order(session, org_id, actor, branch, price=Decimal("100.00"))
    _finished_appointment_order(session, org_id, actor, branch, price=Decimal("50.00"))
    session.execute(
        text("UPDATE orders SET created_at = created_at - interval '3 days' WHERE id = :id"),
        {"id": order1.id},
    )
    session.flush()
    session.expire_all()

    preview = cash_register.pending_orders_preview(session, org_id, branch)
    assert preview.count == 2
    assert preview.amount_due_total == Decimal("150.00")
    assert preview.oldest_competence is not None
    assert preview.oldest_competence.date() == (datetime.now(timezone.utc) - timedelta(days=3)).date()

    # O fechamento NUNCA bloqueia por causa das comandas pendentes — só
    # regista a ciência na auditoria (seção 9, "nunca força fechar
    # todas as comandas").
    cash_register.close_register(session, actor, register.id, None, None)
    from nexasalon_api.repositories import audit_log_repo

    logs = audit_log_repo.list_for_entity(session, org_id, entity_type="cash_register", entity_id=register.id)
    close_log = next(log for log in logs if log.new_values.get("change_type") == "close_register")
    assert close_log.new_values["pending_orders_acknowledged"] == "true"
    assert close_log.new_values["pending_orders_count"] == "2"


def test_pending_orders_preview_zero_quando_nao_ha_comanda_aberta(org_session):
    session, org_id = org_session
    actor = _actor(session, org_id)
    branch = _branch(session, org_id)
    cash_register.open_register(session, actor, branch, Decimal("0"), None)

    preview = cash_register.pending_orders_preview(session, org_id, branch)
    assert preview.count == 0
    assert preview.amount_due_total == Decimal("0")
    assert preview.oldest_competence is None
