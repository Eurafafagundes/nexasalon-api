"""Caixa Diário — abertura, sangria/suprimento, resumo e fechamento.

Fluxo: Comanda -> Pagamento -> Caixa -> Fechamento diário. `Payment`
(`models/order.py`) já carrega `cash_register_id` obrigatório — é ele
quem alimenta o resumo por forma de pagamento e o faturamento total
(`build_summary`, chamado tanto pelo detalhe do caixa quanto pela
prévia de fechamento). `CashMovement` guarda só sangria/suprimento
(e, reservado pro futuro, estorno) — pagamento nunca é duplicado numa
segunda tabela.
"""
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, time, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.orm import Session

from nexasalon_api.core.actor import ActorContext
from nexasalon_api.core.exceptions import (
    ConflictError,
    ForbiddenError,
    NotFoundError,
    ValidationDomainError,
)
from nexasalon_api.models.cash_register import CashMovement, CashRegister
from nexasalon_api.models.enums import (
    AuditAction,
    CashMovementType,
    CashRegisterStatus,
    ExpenseNature,
    PaymentMethod,
)
from nexasalon_api.repositories import (
    audit_log_repo,
    cash_movement_repo,
    cash_register_repo,
    financial_category_repo,
    fixed_expense_repo,
    order_repo,
    payment_repo,
    user_repo,
)
from nexasalon_api.services import cash_register_config as cash_register_config_service
from nexasalon_api.services import order_totals
from nexasalon_api.services.availability import effective_timezone


def _resolve_user_name(session: Session, user_id: uuid.UUID) -> str:
    user = user_repo.get(session, user_id)
    return user.name if user is not None else "Usuário removido"


def _get_register_or_404(session: Session, organization_id: uuid.UUID, register_id: uuid.UUID) -> CashRegister:
    register = cash_register_repo.get(session, organization_id, register_id)
    if register is None:
        raise NotFoundError("Caixa não encontrado.")
    return register


def _get_register_or_404_for_update(session: Session, organization_id: uuid.UUID, register_id: uuid.UUID) -> CashRegister:
    """Mesmo 404 de `_get_register_or_404`, mas travando a linha
    (`get_for_update`) — usado só por `close_register`, nunca pelo
    resumo/detalhe (consulta pura, travar lá seria contenção sem
    ganho nenhum). Ver `cash_register_repo.get_for_update` pra a
    corrida que isto evita."""
    register = cash_register_repo.get_for_update(session, organization_id, register_id)
    if register is None:
        raise NotFoundError("Caixa não encontrado.")
    return register


def _reload(session: Session, organization_id: uuid.UUID, register_id: uuid.UUID) -> CashRegister:
    session.flush()
    register = cash_register_repo.get(session, organization_id, register_id)
    assert register is not None
    return register


def _operational_date(moment: datetime, tz: ZoneInfo):
    return moment.astimezone(tz).date()


def movement_competence(movement: CashMovement) -> datetime:
    """Fonte CANÔNICA (Python, pra código que já tem a `CashMovement`
    carregada — ex. `services/extract.py`) da "Data da despesa" EFETIVA:
    `competence_override` quando preenchido (usuário escolheu uma data
    diferente ao registrar), senão `created_at` (o padrão, sempre). Todo
    consumidor que precisar de "em que dia esta entrada/despesa conta"
    deve chamar esta função (ou `cash_movement_competence_expr` em SQL),
    nunca ler `movement.created_at` direto. Mesmo padrão de
    `services/order_totals.py::sale_competence`."""
    return movement.competence_override or movement.created_at


def _is_stale(register: CashRegister, tz: ZoneInfo) -> bool:
    """Um caixa é "de dia anterior" quando sua ABERTURA aconteceu num
    dia operacional anterior a hoje, no fuso efetivo da organização/
    unidade (nunca UTC puro). Fonte única pra `_stale_open_register`
    (varre os caixas abertos da unidade) e `register_movement`
    (já tem o caixa específico carregado, não precisa varrer nada)."""
    today = _operational_date(datetime.now(timezone.utc), tz)
    return _operational_date(register.created_at, tz) < today


def is_register_stale(session: Session, organization_id: uuid.UUID, register: CashRegister) -> bool:
    """Wrapper PÚBLICO de `_is_stale` pra consumo da API (seção 8 —
    "aviso de caixa pendente"): o frontend precisa saber, por caixa,
    se ele já é "de dia anterior" SEM reimplementar a comparação de
    fuso horário em JS. `False` pra qualquer caixa fechado ou sem
    `branch_id` (legado) — nada "pendente" nesses dois casos."""
    if register.status != CashRegisterStatus.OPEN or register.branch_id is None:
        return False
    tz = effective_timezone(session, organization_id, register.branch_id)
    return _is_stale(register, tz)


def _stale_open_register(
    session: Session, organization_id: uuid.UUID, branch_id: uuid.UUID, tz: ZoneInfo
) -> CashRegister | None:
    """Caixa aberto desta unidade cuja ABERTURA aconteceu num dia
    operacional anterior a hoje. Usado tanto por `open_register` (item
    "exigir fechamento do caixa anterior antes de abrir o de hoje")
    quanto por `assert_operational_prerequisites` (item "bloquear
    pagamento se existir caixa aberto de dia anterior")."""
    for register in cash_register_repo.list_open(session, organization_id):
        if register.branch_id == branch_id and _is_stale(register, tz):
            return register
    return None


def _previous_day_open_message(register: CashRegister, tz: ZoneInfo) -> str:
    opened_local = register.created_at.astimezone(tz)
    return (
        f"Existe um caixa de {opened_local.strftime('%d/%m/%Y')} ainda aberto. "
        "Feche o caixa anterior antes de iniciar as operações de hoje."
    )


def _assert_role_allowed_to_open_close(
    actor: ActorContext, config: cash_register_config_service.EffectiveConfig
) -> None:
    """Proprietário nunca é bloqueado por este toggle — só os dois
    perfis de sistema explicitamente configuráveis (Administrador/
    Recepção). Perfis Personalizados/Profissional não são afetados
    aqui (continuam regidos só por `finance.manage`, RBAC padrão)."""
    role = (actor.role_name or "").upper()
    if role == "ADMIN" and not config.allow_admin_open_close:
        raise ForbiddenError("As Configurações do Caixa não permitem que Administradores abram/fechem caixa.")
    if role == "RECEPTIONIST" and not config.allow_receptionist_open_close:
        raise ForbiddenError("As Configurações do Caixa não permitem que a Recepção abra/feche caixa.")


def _acquire_branch_open_lock(session: Session, organization_id: uuid.UUID, branch_id: uuid.UUID) -> None:
    """Serializa aberturas CONCORRENTES da mesma unidade dentro da
    transação atual (`pg_advisory_xact_lock` — liberado sozinho no
    commit/rollback da request, nunca precisa de unlock explícito).
    Necessário porque, quando não existe NENHUM caixa aberto ainda,
    não há linha nenhuma pra um `SELECT ... FOR UPDATE` travar — sem
    este lock, duas requisições de abertura concorrentes fariam a
    MESMA leitura "nenhum caixa aberto" antes de qualquer uma
    commitar, e as duas abririam caixa (exatamente o cenário que a
    Etapa H pede pra impedir "quando a configuração proibir")."""
    key = f"cash_register_open:{organization_id}:{branch_id}"
    session.execute(text("SELECT pg_advisory_xact_lock(hashtext(:key))"), {"key": key})


def assert_operational_prerequisites(
    session: Session, actor: ActorContext, branch_id: uuid.UUID, *, purpose: str
) -> None:
    """Reaproveitado por `services/orders.py::create_order`/`close_order`
    e `services/appointments.py::create_appointment` (Etapa H,
    `Financeiro > Caixa > Configurações do Caixa`). Nunca fecha nada
    sozinho — só barra a operação com uma mensagem acionável.

    Correção (auditoria "fechamento diário obrigatório do caixa",
    seção 7 — "bloqueio exclusivamente financeiro"): o bloqueio de
    caixa de dia anterior (`block_if_previous_day_open`) ANTES rodava
    pra qualquer `purpose`, inclusive "order" (criar comanda) e
    "appointment" (criar agendamento) — bloqueando Agenda/Comandas por
    um problema que é só do Caixa, o que o pedido de negócio proíbe
    explicitamente ("Preserve: criação e edição de agendamentos;
    criação de comandas"). Só `purpose="payment"` (receber pagamento —
    fechamento de comanda com recebimento, registro de pagamento) é
    verdadeiramente financeiro o bastante pra justificar o bloqueio."""
    config = cash_register_config_service.get_effective_config(session, actor.organization_id)

    if purpose == "payment" and config.block_if_previous_day_open:
        tz = effective_timezone(session, actor.organization_id, branch_id)
        stale = _stale_open_register(session, actor.organization_id, branch_id, tz)
        if stale is not None:
            raise ConflictError(_previous_day_open_message(stale, tz))

    require_open, action_description = {
        "order": (config.require_open_register_for_order, "criar uma comanda"),
        "payment": (config.require_open_register_for_payment, "receber um pagamento"),
        "appointment": (config.require_open_register_for_appointment, "criar um agendamento"),
    }[purpose]
    if require_open and cash_register_repo.get_open_for_branch(session, actor.organization_id, branch_id) is None:
        raise ValidationDomainError(f"É necessário abrir o caixa desta unidade para {action_description}.")


def open_register(
    session: Session, actor: ActorContext, branch_id: uuid.UUID, initial_amount: Decimal, notes: str | None
) -> CashRegister:
    # Regra desta rodada ("evolução funcional" — Clientes/Financeiro/
    # Caixa), MUDOU da 0014: lá, um MESMO usuário não podia ter dois
    # caixas abertos ao mesmo tempo (mas vários responsáveis diferentes
    # podiam, um cada). O pedido explícito agora é "uma unidade pode
    # ter apenas um caixa aberto por vez" — trocamos o filtro de
    # usuário pra unidade (`branch_id`). Qualquer usuário com
    # `finance.manage` continua podendo abrir/fechar; só não é possível
    # abrir um SEGUNDO caixa na mesma unidade enquanto o primeiro
    # estiver aberto.
    #
    # Etapa H acrescenta, sem mudar o que já existia: (a) os dois
    # toggles acima também podem restringir POR PERFIL quem abre/fecha;
    # (b) "apenas um caixa aberto por unidade" virou configurável (era
    # sempre-ligado); (c) checagem de caixa de dia anterior ainda
    # aberto ANTES de abrir um novo; (d) lock de transação pra duas
    # aberturas concorrentes nunca passarem as duas quando a regra "um
    # por unidade" estiver ligada.
    config = cash_register_config_service.get_effective_config(session, actor.organization_id)
    _assert_role_allowed_to_open_close(actor, config)

    tz = effective_timezone(session, actor.organization_id, branch_id)
    if config.require_close_previous_before_opening_today:
        stale = _stale_open_register(session, actor.organization_id, branch_id, tz)
        if stale is not None:
            raise ConflictError(_previous_day_open_message(stale, tz))

    if config.single_open_register_per_branch:
        _acquire_branch_open_lock(session, actor.organization_id, branch_id)
        existing = cash_register_repo.get_open_for_branch(session, actor.organization_id, branch_id)
        if existing is not None:
            raise ConflictError("Esta unidade já tem um caixa aberto. Feche-o antes de abrir outro.")

    name = _resolve_user_name(session, actor.user_id)
    register = cash_register_repo.create(
        session,
        actor.organization_id,
        branch_id=branch_id,
        opened_by=actor.user_id,
        opened_by_name=name,
        initial_amount=initial_amount,
        opening_notes=notes,
    )
    session.flush()

    audit_log_repo.create(
        session,
        organization_id=actor.organization_id,
        user_id=actor.user_id,
        entity_type="cash_register",
        entity_id=register.id,
        action=AuditAction.CREATE,
        new_values={"initial_amount": str(initial_amount), "opened_by": str(actor.user_id), "branch_id": str(branch_id)},
    )
    return _reload(session, actor.organization_id, register.id)


def list_open_registers(session: Session, actor: ActorContext) -> list[CashRegister]:
    return cash_register_repo.list_open(session, actor.organization_id)


def list_registers(
    session: Session,
    actor: ActorContext,
    *,
    status: CashRegisterStatus | None = None,
    date_from: datetime | None = None,
    date_to: datetime | None = None,
    opened_by: uuid.UUID | None = None,
) -> list[CashRegister]:
    return cash_register_repo.list_for_org(
        session, actor.organization_id, status=status, date_from=date_from, date_to=date_to, opened_by=opened_by
    )


def get_register(session: Session, actor: ActorContext, register_id: uuid.UUID) -> CashRegister:
    return _get_register_or_404(session, actor.organization_id, register_id)


def assert_register_open_and_in_org(session: Session, organization_id: uuid.UUID, register_id: uuid.UUID) -> CashRegister:
    """Reaproveitado por `services/orders.py::close_order` — todo
    pagamento de comanda precisa de um caixa aberto, da mesma
    organização, pra ser concluído (item "pagamento obrigatoriamente
    vinculado ao caixa"). Nunca cria um caixa automaticamente.

    `get_for_update` (nunca `get` simples) — serializa contra
    `close_register` lendo/travando a MESMA linha (ver docstring de
    `cash_register_repo.get_for_update` pra a corrida real que isto
    evita: pagamento anexado no instante exato em que o caixa está
    sendo fechado, ficando fora do saldo físico já contado)."""
    register = cash_register_repo.get_for_update(session, organization_id, register_id)
    if register is None:
        raise NotFoundError("Caixa não encontrado.")
    if register.status != CashRegisterStatus.OPEN:
        raise ValidationDomainError("O caixa selecionado não está aberto.")
    return register


def register_movement(
    session: Session,
    actor: ActorContext,
    register_id: uuid.UUID,
    movement_type: CashMovementType,
    amount: Decimal,
    description: str,
    *,
    category: str | None = None,
    financial_category_id: uuid.UUID | None = None,
    fixed_expense_id: uuid.UUID | None = None,
    method: PaymentMethod = PaymentMethod.CASH,
    competence_date: date | None = None,
) -> CashRegister:
    # `_get_register_or_404_for_update` — mesma corrida de
    # `assert_register_open_and_in_org` vs. `close_register`: sem a
    # trava, uma sangria/suprimento podia ser anexada no instante exato
    # em que outra transação já lia o caixa como "aberto" e seguia pro
    # fechamento, ficando fora do saldo físico já contado.
    register = _get_register_or_404_for_update(session, actor.organization_id, register_id)
    if register.status != CashRegisterStatus.OPEN:
        raise ValidationDomainError("Só é possível registrar entrada/despesa em um caixa aberto.")

    # Correção (auditoria "fechamento diário obrigatório do caixa",
    # seção 7 — sangria/suprimento também são "bloqueio exclusivamente
    # financeiro"): ANTES desta correção, só `open_register` e
    # `assert_operational_prerequisites` (purpose="payment") checavam
    # caixa de dia anterior — uma sangria/suprimento num caixa já
    # stale passava direto, sem nenhum aviso.
    config = cash_register_config_service.get_effective_config(session, actor.organization_id)
    if config.block_if_previous_day_open:
        tz = effective_timezone(session, actor.organization_id, register.branch_id)
        if _is_stale(register, tz):
            raise ConflictError(_previous_day_open_message(register, tz))

    # "Data da despesa" — mesmo padrão de `Order.sale_competence_override`
    # (`services/orders.py::close_order`): combina a data escolhida com
    # MEIO-DIA local da unidade (nunca meia-noite, nunca UTC puro) —
    # evita a data cair na borda de um bucket por causa do fuso. NUNCA
    # permite data futura (ao contrário da venda, que é regularização de
    # dias PASSADOS, a despesa pode ser cadastrada só até hoje).
    competence_override: datetime | None = None
    if competence_date is not None:
        tz = effective_timezone(session, actor.organization_id, register.branch_id)
        today_local = datetime.now(timezone.utc).astimezone(tz).date()
        if competence_date > today_local:
            raise ValidationDomainError("A data da despesa não pode ser no futuro.")
        competence_override = datetime.combine(competence_date, time(12, 0), tzinfo=tz)

    resolved_category_name = category
    if fixed_expense_id is not None:
        if movement_type != CashMovementType.WITHDRAWAL:
            raise ValidationDomainError("Somente uma despesa pode ser vinculada a uma despesa fixa.")
        expense = fixed_expense_repo.get_with_versions(session, actor.organization_id, fixed_expense_id)
        if expense is None:
            raise NotFoundError("Despesa fixa não encontrada.")
        month = datetime.now(timezone.utc).date().replace(day=1)
        version = next((v for v in reversed(expense.versions) if v.effective_from <= month and (v.effective_to is None or month < v.effective_to)), None)
        if version is None or version.branch_id != register.branch_id or not version.is_active:
            raise ValidationDomainError("A despesa fixa não está ativa nesta unidade e competência.")
        if financial_category_id is not None and financial_category_id != version.financial_category_id:
            raise ValidationDomainError("A categoria deve corresponder à despesa fixa vinculada.")
        financial_category_id = version.financial_category_id
        resolved_category_name = version.category_name_snapshot
    elif financial_category_id is not None:
        financial_category = financial_category_repo.get(session, actor.organization_id, financial_category_id)
        if financial_category is None:
            raise NotFoundError("Categoria financeira não encontrada.")
        if movement_type == CashMovementType.WITHDRAWAL and financial_category.nature == ExpenseNature.FIXED:
            raise ValidationDomainError(
                "Para evitar dupla contagem, uma categoria fixa exige o vínculo com a despesa fixa provisionada."
            )
        # Denormaliza o nome pro campo legado `category`, exibido em
        # telas que ainda leem só texto livre — nunca sobrescreve o que
        # o usuário digitou manualmente quando NÃO escolheu uma
        # categoria estruturada.
        resolved_category_name = financial_category.name

    name = _resolve_user_name(session, actor.user_id)
    movement = cash_movement_repo.create(
        session,
        actor.organization_id,
        cash_register_id=register.id,
        type=movement_type,
        amount=amount,
        description=description,
        category=resolved_category_name,
        financial_category_id=financial_category_id,
        fixed_expense_id=fixed_expense_id,
        method=method,
        created_by=actor.user_id,
        created_by_name=name,
        competence_override=competence_override,
    )
    session.flush()

    audit_values = {
        "type": movement_type.value,
        "amount": str(amount),
        "description": description,
        "category": resolved_category_name,
        "financial_category_id": str(financial_category_id) if financial_category_id else None,
        "fixed_expense_id": str(fixed_expense_id) if fixed_expense_id else None,
        "method": method.value,
        "cash_register_id": str(register_id),
    }
    # Registro EXPLÍCITO do ajuste manual de competência (item "nunca
    # falsificar timestamp silenciosamente") — só aparece quando
    # `competence_date` foi de fato informado; nunca inventa uma entrada
    # de auditoria pro lançamento normal do dia a dia.
    if competence_override is not None:
        audit_values["competence_override"] = competence_override.isoformat()
        audit_values["competence_override_reason"] = "data_da_despesa_informada_manualmente"
    audit_log_repo.create(
        session,
        organization_id=actor.organization_id,
        user_id=actor.user_id,
        entity_type="cash_movement",
        entity_id=movement.id,
        action=AuditAction.CREATE,
        new_values=audit_values,
    )
    return _reload(session, actor.organization_id, register_id)


@dataclass
class RegisterSummary:
    register: CashRegister
    totals_by_method: dict[PaymentMethod, tuple[Decimal, int]] = field(default_factory=dict)
    total_revenue: Decimal = Decimal("0")  # Faturamento — soma de Payment, qualquer método.
    cash_payments_total: Decimal = Decimal("0")
    # Entradas/Despesas manuais (`CashMovement`), TODOS os métodos —
    # usadas pelos cards "Entradas"/"Saídas" e pelo Extrato. Distintas
    # das versões "_cash_total" abaixo, que só entram no saldo físico.
    supplies_total: Decimal = Decimal("0")
    withdrawals_total: Decimal = Decimal("0")
    supplies_cash_total: Decimal = Decimal("0")
    withdrawals_cash_total: Decimal = Decimal("0")
    expected_cash_balance: Decimal = Decimal("0")
    orders_count: int = 0
    average_ticket: Decimal = Decimal("0")
    # "Entradas" do resumo do caixa (item 6): tudo que entrou, venda ou
    # não, qualquer método — `total_revenue + supplies_total`. "Saídas"
    # é só `withdrawals_total` (não precisa de campo próprio).
    total_entries: Decimal = Decimal("0")
    movements: list[CashMovement] = field(default_factory=list)
    payments: list = field(default_factory=list)
    # Prévia de fechamento (seção 9, "comandas pendentes no fechamento
    # do caixa") — NUNCA bloqueia, só informa. Ver `pending_orders_preview`.
    pending_orders_count: int = 0
    pending_orders_amount_due: Decimal = Decimal("0")
    pending_orders_oldest_competence: datetime | None = None


@dataclass
class PendingOrdersPreview:
    count: int = 0
    amount_due_total: Decimal = Decimal("0")
    oldest_competence: datetime | None = None


def pending_orders_preview(session: Session, organization_id: uuid.UUID, branch_id: uuid.UUID) -> PendingOrdersPreview:
    """Comandas OPEN desta unidade, pra avisar ANTES do fechamento do
    caixa — quantidade, valor ainda a receber (`order_charged_total`,
    pós-benefício, igual ao que `close_order` cobraria) e a competência
    mais antiga entre elas (`order_totals.sale_competence`, nunca
    `closed_at`/`created_at` cru). Deliberadamente NÃO distingue
    "comanda vai ficar pendente por engano" de "cliente vai pagar
    depois" (seção 9: "não considere automaticamente... como dívida")
    — é só um número informativo, a decisão de prosseguir é sempre do
    responsável pelo fechamento."""
    orders = order_repo.list_open_for_branch(session, organization_id, branch_id)
    if not orders:
        return PendingOrdersPreview()
    amounts = [order_totals.order_charged_total(o) for o in orders]
    competences = [order_totals.sale_competence(o) for o in orders]
    return PendingOrdersPreview(
        count=len(orders),
        amount_due_total=sum(amounts, Decimal("0")),
        oldest_competence=min(competences),
    )


def build_summary(session: Session, organization_id: uuid.UUID, register: CashRegister) -> RegisterSummary:
    """Agregação NUNCA hardcoded a um subconjunto fixo de formas de
    pagamento (item "não deixar métodos de pagamento importantes
    hardcoded") — itera sobre TODO o catálogo `PaymentMethod`, então
    qualquer método novo adicionado ao enum aparece aqui automaticamente,
    mesmo com zero transações.

    Ticket médio (item "definições analíticas"): `total_revenue /
    comandas PAGAS`, nunca por quantidade de pagamentos ou de itens —
    uma comanda com pagamento misto (Pix + Crédito) é UMA venda, conta
    uma vez só (`orders_count` usa `order_id` distintos, não linhas de
    `Payment`)."""
    payments = payment_repo.list_for_register(session, organization_id, register.id)
    movements = cash_movement_repo.list_for_register(session, organization_id, register.id)

    totals_by_method: dict[PaymentMethod, tuple[Decimal, int]] = {m: (Decimal("0"), 0) for m in PaymentMethod}
    total_revenue = Decimal("0")
    cash_payments_total = Decimal("0")
    order_ids: set[uuid.UUID] = set()
    for p in payments:
        # Rodada "Reabertura de Comanda" (migration 0044) — pagamento
        # revertido (`Payment.reversed_at`) continua na lista devolvida
        # abaixo (`payments=payments`, histórico sempre consultável,
        # nunca escondido), mas nunca soma em NENHUM total daqui pra
        # baixo: diferente de faturamento/extrato/comissão (que já
        # param de contar sozinhos por filtrarem `Order.status ==
        # CLOSED`), o Caixa lê `Payment` direto por `cash_register_id`
        # sem olhar pro status da Order — sem esta exclusão explícita,
        # um pagamento revertido continuaria inflando o resumo ao vivo
        # de um caixa ainda aberto.
        if p.reversed_at is not None:
            continue
        total, count = totals_by_method[p.method]
        totals_by_method[p.method] = (total + p.amount, count + 1)
        total_revenue += p.amount
        order_ids.add(p.order_id)
        if p.method == PaymentMethod.CASH:
            cash_payments_total += p.amount

    supplies_total = sum((m.amount for m in movements if m.type == CashMovementType.SUPPLY), Decimal("0"))
    withdrawals_total = sum((m.amount for m in movements if m.type == CashMovementType.WITHDRAWAL), Decimal("0"))
    supplies_cash_total = sum(
        (m.amount for m in movements if m.type == CashMovementType.SUPPLY and m.method == PaymentMethod.CASH),
        Decimal("0"),
    )
    withdrawals_cash_total = sum(
        (m.amount for m in movements if m.type == CashMovementType.WITHDRAWAL and m.method == PaymentMethod.CASH),
        Decimal("0"),
    )

    # Fórmula item "Saldo físico em Caixa": inicial + dinheiro recebido
    # + entradas manuais EM DINHEIRO - despesas manuais EM DINHEIRO.
    # Pix/cartão/permuta/despesa paga em Pix etc. NÃO entram aqui — só
    # aumentam faturamento/entradas "de fato", nunca o dinheiro físico.
    expected_cash_balance = (
        register.initial_amount + cash_payments_total + supplies_cash_total - withdrawals_cash_total
    )

    orders_count = len(order_ids)
    average_ticket = (total_revenue / orders_count) if orders_count else Decimal("0")

    # Prévia de fechamento (seção 9) — só calculada quando o caixa ainda
    # está aberto E tem unidade definida (caixa legado sem `branch_id`
    # não tem "comandas desta unidade" pra avisar).
    pending = (
        pending_orders_preview(session, organization_id, register.branch_id)
        if register.status == CashRegisterStatus.OPEN and register.branch_id is not None
        else PendingOrdersPreview()
    )

    return RegisterSummary(
        register=register,
        totals_by_method=totals_by_method,
        total_revenue=total_revenue,
        cash_payments_total=cash_payments_total,
        supplies_total=supplies_total,
        withdrawals_total=withdrawals_total,
        supplies_cash_total=supplies_cash_total,
        withdrawals_cash_total=withdrawals_cash_total,
        expected_cash_balance=expected_cash_balance,
        orders_count=orders_count,
        average_ticket=average_ticket,
        total_entries=total_revenue + supplies_total,
        movements=movements,
        payments=payments,
        pending_orders_count=pending.count,
        pending_orders_amount_due=pending.amount_due_total,
        pending_orders_oldest_competence=pending.oldest_competence,
    )


def get_register_summary(session: Session, actor: ActorContext, register_id: uuid.UUID) -> RegisterSummary:
    """Resumo completo (item "Resumo do Caixa") — usado pelo detalhe do
    caixa, pela prévia de fechamento e pela resposta de sangria/
    suprimento/fechamento (pra frontend nunca precisar de uma segunda
    chamada só pra atualizar os totais)."""
    register = _get_register_or_404(session, actor.organization_id, register_id)
    return build_summary(session, actor.organization_id, register)


def close_register(
    session: Session,
    actor: ActorContext,
    register_id: uuid.UUID,
    counted_amount: Decimal | None,
    closing_notes: str | None,
) -> CashRegister:
    register = _get_register_or_404_for_update(session, actor.organization_id, register_id)
    if register.status != CashRegisterStatus.OPEN:
        raise ConflictError("Este caixa já está fechado.")

    config = cash_register_config_service.get_effective_config(session, actor.organization_id)
    _assert_role_allowed_to_open_close(actor, config)

    summary = build_summary(session, actor.organization_id, register)
    name = _resolve_user_name(session, actor.user_id)

    register.status = CashRegisterStatus.CLOSED
    register.closed_at = datetime.now(timezone.utc)
    register.closed_by = actor.user_id
    register.closed_by_name = name
    register.closing_notes = closing_notes
    register.expected_amount = summary.expected_cash_balance
    register.counted_amount = counted_amount
    register.difference = (counted_amount - summary.expected_cash_balance) if counted_amount is not None else None
    session.flush()

    close_values = {
        "status": "closed",
        "change_type": "close_register",
        "expected_amount": str(summary.expected_cash_balance),
        "counted_amount": str(counted_amount) if counted_amount is not None else None,
        "difference": str(register.difference) if register.difference is not None else None,
    }
    # Seção 9 ("comandas pendentes no fechamento do caixa") — nunca
    # bloqueia o fechamento, mas o próprio ato de fechar COM comandas
    # ainda abertas é a "ciência de pendências" que o pedido exige
    # registrar na auditoria — calculado a partir do MESMO `summary`
    # já obtido acima (register ainda OPEN nesse momento), sem query
    # duplicada.
    if summary.pending_orders_count > 0:
        close_values["pending_orders_acknowledged"] = "true"
        close_values["pending_orders_count"] = str(summary.pending_orders_count)
        close_values["pending_orders_amount_due"] = str(summary.pending_orders_amount_due)

    audit_log_repo.create(
        session,
        organization_id=actor.organization_id,
        user_id=actor.user_id,
        entity_type="cash_register",
        entity_id=register.id,
        action=AuditAction.UPDATE,
        old_values={"status": "open"},
        new_values=close_values,
    )
    return _reload(session, actor.organization_id, register_id)
