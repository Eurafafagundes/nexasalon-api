"""Criação/edição/cancelamento de Appointment — Etapa 3A.

Camada de VALIDAÇÃO DE APLICAÇÃO (erro limpo e rápido). O trigger
`check_appointment_item_overlap` (migration 0004) continua sendo a
última barreira real contra concorrência — ver `_maybe_allow_overlap`.
"""
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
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
from nexasalon_api.core.normalize import normalize_phone
from nexasalon_api.models.appointment import Appointment
from nexasalon_api.models.enums import (
    AppointmentSource,
    AppointmentStatus,
    AuditAction,
    OrderStatus,
)
from nexasalon_api.models.organization import Organization
from nexasalon_api.models.professional import Professional
from nexasalon_api.repositories import (
    appointment_custom_status_repo,
    appointment_item_repo,
    appointment_repo,
    audit_log_repo,
    branch_repo,
    client_repo,
    customer_account_repo,
    order_item_repo,
    order_repo,
    professional_repo,
    professional_service_repo,
    schedule_block_repo,
    service_repo,
    user_repo,
)
from nexasalon_api.schemas.appointment import (
    AppointmentCreate,
    AppointmentItemAdd,
    AppointmentItemCreate,
    AppointmentItemUpdate,
    AppointmentReplace,
)
from nexasalon_api.services import agenda_access, availability, public_booking
from nexasalon_api.services import cash_register as cash_register_service
from nexasalon_api.services import client_recovery as client_recovery_service
from nexasalon_api.services.appointment_state_machine import (
    OPERATIONAL_STATUSES,
    assert_cancellable,
    assert_online_change_window,
    assert_reschedulable,
    demote_paid_for_reopen,
    is_cancellable_via_linked_order,
    next_status,
)
from nexasalon_api.services.appointment_state_machine import (
    mark_paid as _mark_paid_transition,
)

FORCE_OVERLAP_PERMISSION = "agenda.force_overlap"


def _assert_can_edit(actor: ActorContext, professional_ids: set[uuid.UUID]) -> None:
    """Portão de EDIÇÃO por profissional (item explícito do pedido:
    "visualizar" e "editar" são permissões diferentes) — chamado depois
    que o ator já passou pelo portão de VISUALIZAÇÃO (`get_appointment`)
    em toda operação que de fato MUDA um agendamento. `mark_paid` fica
    de fora de propósito: é consequência do fechamento da Comanda
    (domínio financeiro), não uma edição direta de agenda."""
    for professional_id in professional_ids:
        if not agenda_access.can_edit_professional(actor, professional_id):
            raise ForbiddenError(
                "Você não tem permissão para editar a agenda de um ou mais profissionais deste agendamento."
            )


@dataclass
class _ItemSnapshot:
    professional_id: uuid.UUID
    service_id: uuid.UUID
    start_at: datetime
    end_at: datetime
    duration_minutes: int
    price: Decimal
    has_conflict: bool
    # Etapa "Agendar mesmo assim" — preenchidos SÓ quando `has_conflict`
    # nasceu de uma regra que `force_overlap` pode ignorar (jornada do
    # profissional, horário de funcionamento, bloqueio de agenda OU
    # conflito de horário — as 4 regras do pedido). Usado por
    # `_audit_force_overlap` pra registrar "motivo/regra ignorada" no
    # AuditLog, nunca só um booleano genérico.
    conflict_reason: str | None = None
    conflict_message: str | None = None


def _format_windows(windows: list[tuple[datetime, datetime]], tz: ZoneInfo) -> str:
    return " e ".join(
        f"{w_start.astimezone(tz).strftime('%H:%M')} às {w_end.astimezone(tz).strftime('%H:%M')}"
        for w_start, w_end in windows
    )


def _containing_window(
    windows: list[tuple[datetime, datetime]], start_at: datetime
) -> tuple[datetime, datetime] | None:
    """A janela cujo INÍCIO já cobre `start_at` (ainda que o FIM não
    cubra) — sinal de que o problema é a DURAÇÃO estourando o fim da
    janela, não o horário de início escolhido em si. `None` quando
    `start_at` já cai fora de toda janela (início inválido, não duração)."""
    return next((w for w in windows if w[0] <= start_at < w[1]), None)


def _professional_hours_rejection(
    windows: list[tuple[datetime, datetime]], tz: ZoneInfo, start_at: datetime, end_at: datetime, professional_name: str,
) -> tuple[str, dict]:
    """Jornada do PRÓPRIO profissional (`working_windows_utc`, sem o
    recorte do horário de funcionamento) não comporta `[start_at,
    end_at)` — usado quando nem a jornada individual, isolada, cobriria
    o horário (então não adianta culpar o estabelecimento)."""
    containing = _containing_window(windows, start_at)
    if containing is not None:
        # Bug real relatado: serviço longo (ex. 150min) além do fim da
        # jornada (ex. 18h) mostrava só "não está mais disponível", sem
        # dizer PORQUÊ — parecia bug. Mensagem específica com os números
        # que o usuário já vê na tela (duração escolhida, fim real).
        window_end = containing[1].astimezone(tz).strftime("%H:%M")
        computed_end = end_at.astimezone(tz).strftime("%H:%M")
        duration_minutes = int((end_at - start_at).total_seconds() // 60)
        message = (
            f"Este serviço termina após o horário de atendimento da profissional. {professional_name} atende até "
            f"{window_end} e, com duração de {duration_minutes} min, este atendimento terminaria às {computed_end}. "
            "Ajuste o horário de início ou a duração do atendimento."
        )
        return message, {
            "reason": "professional_hours", "professional_name": professional_name,
            "window_end": window_end, "computed_end": computed_end, "duration_minutes": duration_minutes,
        }
    if not windows:
        # Mensagem/formato IDÊNTICOS ao texto original (pré-existente) —
        # sem jornada nenhuma cadastrada pro dia, não há horário pra
        # mostrar; só ganha o `reason` estruturado, nunca muda de texto.
        return (
            "Este horário está fora da jornada de trabalho do profissional. Escolha outro horário.",
            {"reason": "professional_hours"},
        )
    ranges = _format_windows(windows, tz)
    # Mesmo texto original — só ganha `reason` estruturado.
    return (
        f"Este profissional não atende nesse horário. Horário de atendimento: {ranges}.",
        {"reason": "professional_hours", "windows": ranges},
    )


def _business_hours_rejection(
    windows: list[tuple[datetime, datetime]], tz: ZoneInfo, start_at: datetime, end_at: datetime,
) -> tuple[str, dict]:
    """A jornada do profissional, ISOLADA, comportaria `[start_at,
    end_at)` — quem está recusando é o horário de funcionamento do
    ESTABELECIMENTO (`windows` aqui já é `effective_working_windows_utc`,
    a jornada recortada por `business_hours`). Nunca confundir com a
    jornada do profissional na mensagem (item explícito do pedido:
    diferenciar as duas causas)."""
    containing = _containing_window(windows, start_at)
    if containing is not None:
        window_end = containing[1].astimezone(tz).strftime("%H:%M")
        computed_end = end_at.astimezone(tz).strftime("%H:%M")
        duration_minutes = int((end_at - start_at).total_seconds() // 60)
        message = (
            f"Este serviço termina após o horário de atendimento do estabelecimento. O estabelecimento atende até "
            f"{window_end} e, com duração de {duration_minutes} min, este atendimento terminaria às {computed_end}. "
            "Ajuste o horário de início ou a duração do atendimento."
        )
        return message, {
            "reason": "business_hours", "window_end": window_end, "computed_end": computed_end,
            "duration_minutes": duration_minutes,
        }
    if not windows:
        return (
            "O estabelecimento está fechado neste dia. Escolha outra data.",
            {"reason": "business_hours"},
        )
    ranges = _format_windows(windows, tz)
    return (
        f"Fora do horário de funcionamento do estabelecimento. Horário de atendimento: {ranges}.",
        {"reason": "business_hours", "windows": ranges},
    )


def _assert_within_working_hours(
    session: Session, organization_id: uuid.UUID, branch_id: uuid.UUID, professional_id: uuid.UUID,
    professional_name: str, start_at: datetime, end_at: datetime,
) -> None:
    """Reaproveita `effective_working_windows_utc` (jornada do
    profissional JÁ recortada pelo horário de funcionamento do
    estabelecimento, camada superior — Etapa M) — a MESMA função usada
    por `compute_availability`, nunca uma segunda checagem. Isso garante
    que nem a Agenda interna consegue criar um agendamento fora do
    horário de funcionamento, mesmo que o profissional tenha jornada
    cadastrada naquele dia.

    Item "mensagens específicas de indisponibilidade": quando a janela
    efetiva recusa o horário, recalcula a jornada do profissional
    ISOLADA (`working_windows_utc`, já pública, sem alterar
    `availability.py`) só pra decidir QUAL camada é a responsável —
    cabe na jornada isolada = quem recusou foi o horário de
    funcionamento (`business_hours`); não cabe nem isolada = a própria
    jornada do profissional (`professional_hours`). Nunca duas fontes
    de verdade: a decisão de ACEITAR/RECUSAR continua vindo 100% de
    `effective_working_windows_utc`, igual sempre foi — isto só
    enriquece a MENSAGEM do que já foi recusado."""
    tz = availability.effective_timezone(session, organization_id, branch_id)
    local_date = start_at.astimezone(tz).date()
    effective_windows = availability.effective_working_windows_utc(
        session, organization_id, professional_id, local_date, tz
    )
    if any(w_start <= start_at and end_at <= w_end for w_start, w_end in effective_windows):
        return
    professional_windows = availability.working_windows_utc(session, organization_id, professional_id, local_date, tz)
    fits_professional_alone = any(w_start <= start_at and end_at <= w_end for w_start, w_end in professional_windows)
    if fits_professional_alone:
        message, details = _business_hours_rejection(effective_windows, tz, start_at, end_at)
    else:
        message, details = _professional_hours_rejection(professional_windows, tz, start_at, end_at, professional_name)
    raise ValidationDomainError(message, details)


def _assert_no_schedule_block(
    session: Session, organization_id: uuid.UUID, branch_id: uuid.UUID, professional_id: uuid.UUID,
    start_at: datetime, end_at: datetime,
) -> None:
    blocks = schedule_block_repo.list_overlapping(
        session, organization_id, professional_id=professional_id, branch_id=branch_id,
        range_start=start_at, range_end=end_at,
    )
    if blocks:
        raise ValidationDomainError(
            "Horário coincide com um bloqueio de agenda do profissional/unidade.", {"reason": "schedule_block"}
        )


def _build_item_snapshot(
    session: Session,
    organization_id: uuid.UUID,
    branch_id: uuid.UUID,
    item_in: AppointmentItemCreate,
    *,
    exclude_appointment_id: uuid.UUID | None,
    siblings: list["_ItemSnapshot"],
    force_overlap: bool = False,
) -> _ItemSnapshot:
    professional = professional_repo.get(session, organization_id, item_in.professional_id)
    if professional is None:
        raise NotFoundError("Profissional não encontrado.")
    if not professional.is_active:
        raise ValidationDomainError("Profissional está inativo.")
    if professional.branch_id is not None and professional.branch_id != branch_id:
        raise ValidationDomainError("Profissional não atende nesta unidade.")

    service = service_repo.get(session, organization_id, item_in.service_id)
    if service is None:
        raise NotFoundError("Serviço não encontrado.")
    if not service.is_active:
        raise ValidationDomainError("Serviço está inativo.")

    professional_service = professional_service_repo.get_for_pair(
        session, organization_id, item_in.professional_id, item_in.service_id
    )
    if professional_service is None or not professional_service.is_active:
        raise ValidationDomainError("Este profissional não executa este serviço.")

    duration_minutes, catalog_price = availability.effective_duration_and_price(service, professional_service)
    # `price_override`/`duration_override` (itens "valor editável por
    # serviço"/"duração editável por serviço") substituem só o
    # PREÇO/DURAÇÃO efetivos deste item — nunca escrevem de volta em
    # `Service.default_price`/`default_duration_minutes` nem em
    # `ProfessionalService.price_override`/`duration_override_minutes`.
    # Mesmo padrão de snapshot já usado por `OrderItem.price`/
    # `duration_minutes` (ver docstring de `AppointmentItemCreate`).
    price = item_in.price_override if item_in.price_override is not None else catalog_price
    if item_in.duration_override is not None:
        duration_minutes = item_in.duration_override
    start_at = item_in.start_at
    end_at = start_at + timedelta(minutes=duration_minutes)

    # Etapa "Agendar mesmo assim" — jornada/bloqueio de agenda eram
    # travas DURAS (levantavam na hora, nunca passavam por
    # `force_overlap`). Agora, quando `force_overlap=True` (já
    # autorizado pelo chamador via `_resolve_force_overlap` ANTES desta
    # função rodar — nunca checado aqui dentro), a exceção é capturada
    # em vez de propagada: vira só mais um "motivo de conflito" no
    # snapshot, decidido junto com o conflito de horário por
    # `_apply_conflict_policy`, exatamente como já acontecia só pra
    # conflito de agendamento. Quando `force_overlap=False` (caminho
    # de sempre, imensa maioria das chamadas), o comportamento é
    # IDÊNTICO ao de antes — levanta na hora, mesma mensagem.
    conflict_reason: str | None = None
    conflict_message: str | None = None
    try:
        _assert_within_working_hours(
            session, organization_id, branch_id, item_in.professional_id, professional.name, start_at, end_at
        )
        _assert_no_schedule_block(session, organization_id, branch_id, item_in.professional_id, start_at, end_at)
    except ValidationDomainError as exc:
        if not force_overlap:
            raise
        details = exc.details if isinstance(exc.details, dict) else {}
        conflict_reason = details.get("reason") or "availability"
        conflict_message = str(exc)

    db_conflicts = appointment_item_repo.list_conflicts(
        session, organization_id, professional_id=item_in.professional_id, start_at=start_at, end_at=end_at,
        exclude_appointment_id=exclude_appointment_id,
    )
    sibling_conflict = any(
        s.professional_id == item_in.professional_id and s.start_at < end_at and s.end_at > start_at
        for s in siblings
    )
    if (bool(db_conflicts) or sibling_conflict) and conflict_reason is None:
        conflict_reason = "conflict"
        conflict_message = "Profissional já tem um atendimento nesse horário. Escolha outro horário."
    has_conflict = conflict_reason is not None

    return _ItemSnapshot(
        professional_id=item_in.professional_id,
        service_id=item_in.service_id,
        start_at=start_at,
        end_at=end_at,
        duration_minutes=duration_minutes,
        price=price,
        has_conflict=has_conflict,
        conflict_reason=conflict_reason,
        conflict_message=conflict_message,
    )


def _build_all_item_snapshots(
    session: Session,
    organization_id: uuid.UUID,
    branch_id: uuid.UUID,
    items_in: list[AppointmentItemCreate],
    *,
    exclude_appointment_id: uuid.UUID | None,
    force_overlap: bool = False,
) -> list[_ItemSnapshot]:
    snapshots: list[_ItemSnapshot] = []
    for item_in in items_in:
        snapshot = _build_item_snapshot(
            session, organization_id, branch_id, item_in,
            exclude_appointment_id=exclude_appointment_id, siblings=snapshots,
            force_overlap=force_overlap,
        )
        snapshots.append(snapshot)
    return snapshots


@dataclass
class AvailabilityCheckResult:
    """Resultado de `check_item_availability` — espelha
    `schemas/agenda.py::AvailabilityCheckRead` campo a campo (a rota só
    faz `AvailabilityCheckRead(**dataclasses.asdict(result))`, sem
    tradução nenhuma no meio)."""

    available: bool
    reason: str | None = None
    message: str | None = None
    professional_name: str | None = None
    window_end: str | None = None
    computed_end: str | None = None
    duration_minutes: int | None = None


def check_item_availability(
    session: Session,
    organization_id: uuid.UUID,
    *,
    branch_id: uuid.UUID,
    professional_id: uuid.UUID,
    service_id: uuid.UUID,
    start_at: datetime,
    duration_override: int | None,
) -> AvailabilityCheckResult:
    """Diagnóstico de disponibilidade de UM horário específico
    (profissional+serviço+início+duração), sem criar nada — item
    "mensagens específicas de indisponibilidade" do Novo Agendamento.

    Reaproveita `_build_item_snapshot` — a MESMA validação usada por
    `create_appointment` (jornada/horário de funcionamento/bloqueio/
    conflito) — só traduz a exceção que ela levantaria (ou o
    `has_conflict` que ela devolveria) num resultado estruturado, em
    vez de propagar/persistir. Nunca uma segunda regra de
    disponibilidade: se a validação real algum dia mudar, este
    diagnóstico muda junto automaticamente, porque é a MESMA função.
    100% leitura — `_build_item_snapshot` não faz nenhum `session.add`/
    `flush`, só `.get()`/`.list_overlapping()`/`.list_conflicts()`."""
    item_in = AppointmentItemCreate(
        professional_id=professional_id, service_id=service_id, start_at=start_at, duration_override=duration_override,
    )
    try:
        snapshot = _build_item_snapshot(
            session, organization_id, branch_id, item_in, exclude_appointment_id=None, siblings=[],
        )
    except (NotFoundError, ValidationDomainError) as exc:
        details = exc.details if isinstance(exc.details, dict) else {}
        return AvailabilityCheckResult(
            available=False,
            reason=details.get("reason"),
            message=str(exc),
            professional_name=details.get("professional_name"),
            window_end=details.get("window_end"),
            computed_end=details.get("computed_end"),
            duration_minutes=details.get("duration_minutes"),
        )
    if snapshot.has_conflict:
        return AvailabilityCheckResult(
            available=False,
            reason="conflict",
            message="Profissional já tem um atendimento nesse horário. Escolha outro horário.",
        )
    return AvailabilityCheckResult(available=True)


def _resolve_force_overlap(actor: ActorContext, requested: bool) -> bool:
    """`force_overlap=true` exige `agenda.force_overlap` OU `agenda.edit`.

    Rodada "Encaixe disponível pra quem edita a agenda, não só pra
    Master" — auditoria encontrou que os 4 roles de sistema (migration
    0007, JÁ aplicada em produção — nunca editada) dão `agenda.edit`
    pra RECEPTIONIST e PROFESSIONAL, mas `agenda.force_overlap` só pra
    OWNER/ADMIN. Resultado: quem já tem autorização de editar a agenda
    (mover/trocar profissional/criar com conflito) ficava bloqueado
    especificamente na EXCEÇÃO de sobreposição (conflito de horário,
    fora da jornada, fora do horário de funcionamento, bloqueio de
    agenda — as 4 regras que esta função cobre), tendo que depender do
    Usuário Master pra concluir um encaixe que o próprio sistema já
    deixa ele fazer em qualquer outro aspecto. `agenda.force_overlap`
    continua existindo como permission própria (quem só tem ELA, sem
    `agenda.edit`, também seria capaz de forçar — hoje nenhum role de
    sistema cria esse caso, mas a checagem permanece correta pra roles
    personalizadas) — isto só AMPLIA quem já pode, nunca restringe.
    Nenhuma permissão financeira/administrativa nova é concedida: a
    checagem continua sendo só sobre as duas permissions de agenda já
    existentes, nunca `organization.manage`/`finance.*`/etc.

    Ajuste pós-revisão (mantido): NÃO ignora mais em silêncio quando o
    ator não tem nenhuma das duas — levanta 403 explícito. Um pedido de
    encaixe sem autorização é uma tentativa de burlar uma trava de
    negócio, não um "no-op" inofensivo que deveria só cair de volta pro
    caminho normal; o cliente precisa saber que o pedido foi recusado
    por falta de permissão, não descobrir isso indiretamente via um 409
    de conflito (que também aconteceria mesmo sem nenhum `force_overlap`
    envolvido)."""
    if not requested:
        return False
    if FORCE_OVERLAP_PERMISSION not in actor.permissions and "agenda.edit" not in actor.permissions:
        raise ForbiddenError(
            f"Permissão '{FORCE_OVERLAP_PERMISSION}' ou 'agenda.edit' é necessária para usar force_overlap=true."
        )
    return True


def _apply_conflict_policy(snapshots: list[_ItemSnapshot], effective_force_overlap: bool) -> bool:
    """Levanta 409 se houver conflito e o encaixe não for permitido.
    Devolve True se algum conflito real foi (legitimamente) ignorado —
    sinal pra registrar auditoria de force_overlap.

    Na prática, quando `effective_force_overlap` é `False` (caminho de
    sempre), `_build_item_snapshot` já levantou na hora pra jornada/
    bloqueio — só sobra o conflito de horário puro pra decidir aqui.
    Ainda assim usa `snapshot.conflict_message`/`reason` quando vierem
    preenchidos (nunca um texto genérico por cima de um motivo já
    conhecido) — `ConflictError` continua o tipo (409), igual sempre foi."""
    any_forced = False
    for snapshot in snapshots:
        if snapshot.has_conflict:
            if not effective_force_overlap:
                # Bug real corrigido: mostrava o timestamp ISO cru
                # (`snapshot.start_at.isoformat()`) — o usuário já está
                # olhando pro horário que acabou de escolher, não
                # precisa dele repetido tecnicamente na mensagem.
                raise ConflictError(
                    snapshot.conflict_message
                    or "Profissional já tem um atendimento nesse horário. Escolha outro horário.",
                    {"reason": snapshot.conflict_reason or "conflict"},
                )
            any_forced = True
    return any_forced


def _maybe_allow_overlap(session: Session, any_forced: bool) -> None:
    """`SET LOCAL` — vale só até o fim desta transação, nunca vaza pra
    fora dela. O trigger de overlap (migration 0004) é quem realmente
    decide; isto só é o sinal que ele lê."""
    if any_forced:
        session.execute(text("SET LOCAL app.allow_overlap = 'true'"))


def _insert_items(session: Session, organization_id: uuid.UUID, appointment_id: uuid.UUID, snapshots: list[_ItemSnapshot]) -> None:
    for snapshot in snapshots:
        appointment_item_repo.create(
            session,
            organization_id,
            appointment_id=appointment_id,
            service_id=snapshot.service_id,
            professional_id=snapshot.professional_id,
            start_at=snapshot.start_at,
            end_at=snapshot.end_at,
            duration_minutes=snapshot.duration_minutes,
            price=snapshot.price,
        )


def _audit_force_overlap(session: Session, actor: ActorContext, appointment_id: uuid.UUID, snapshots: list[_ItemSnapshot]) -> None:
    # Usuário/horário já vêm de `AuditLog.user_id`/`created_at`
    # (padrão do módulo) — aqui só o que falta: item/profissional e o
    # motivo/regra especificamente ignorado (item explícito do pedido
    # "Agendar mesmo assim").
    forced_items = [
        {
            "professional_id": str(s.professional_id),
            "service_id": str(s.service_id),
            "start_at": s.start_at.isoformat(),
            "end_at": s.end_at.isoformat(),
            "reason": s.conflict_reason,
            "message": s.conflict_message,
        }
        for s in snapshots
        if s.has_conflict
    ]
    audit_log_repo.create(
        session,
        organization_id=actor.organization_id,
        user_id=actor.user_id,
        entity_type="appointment",
        entity_id=appointment_id,
        action=AuditAction.UPDATE,
        new_values={"change_type": "force_overlap", "items": forced_items},
    )


def _assert_branch_and_client(session: Session, organization_id: uuid.UUID, branch_id: uuid.UUID, client_id: uuid.UUID) -> None:
    if not branch_repo.exists(session, organization_id, branch_id):
        raise NotFoundError("Unidade não encontrada.")
    client = client_repo.get(session, organization_id, client_id)
    if client is None:
        raise NotFoundError("Cliente não encontrado.")
    if not client.is_active:
        raise ValidationDomainError("Este cliente está arquivado. Restaure o cadastro para agendar.")


def create_appointment(session: Session, actor: ActorContext, data: AppointmentCreate) -> Appointment:
    organization_id = actor.organization_id
    # Checagem de permissão de force_overlap primeiro — falha rápido e
    # barato (403) antes de gastar validação de branch/cliente/itens.
    effective_force_overlap = _resolve_force_overlap(actor, data.force_overlap)
    _assert_branch_and_client(session, organization_id, data.branch_id, data.client_id)

    # Etapa H (`Financeiro > Caixa > Configurações do Caixa`) — "exigir
    # caixa aberto para criar agendamento" (padrão OFF, ao contrário de
    # Comanda/Pagamento) e "bloquear operações se existir caixa aberto
    # de dia anterior" (padrão ON).
    cash_register_service.assert_operational_prerequisites(session, actor, data.branch_id, purpose="appointment")

    snapshots = _build_all_item_snapshots(
        session, organization_id, data.branch_id, data.items, exclude_appointment_id=None,
        force_overlap=effective_force_overlap,
    )
    _assert_can_edit(actor, {s.professional_id for s in snapshots})
    any_forced = _apply_conflict_policy(snapshots, effective_force_overlap)
    _maybe_allow_overlap(session, any_forced)

    appointment = appointment_repo.create(
        session, organization_id, branch_id=data.branch_id, client_id=data.client_id,
        notes=data.notes, created_by=actor.user_id, fit_in=data.fit_in,
    )
    _insert_items(session, organization_id, appointment.id, snapshots)
    session.flush()

    audit_log_repo.create(
        session, organization_id=organization_id, user_id=actor.user_id, entity_type="appointment",
        entity_id=appointment.id, action=AuditAction.CREATE,
        new_values={
            "branch_id": str(data.branch_id), "client_id": str(data.client_id),
            "items": [
                {"professional_id": str(s.professional_id), "service_id": str(s.service_id),
                 "start_at": s.start_at.isoformat(), "end_at": s.end_at.isoformat()}
                for s in snapshots
            ],
        },
    )
    if any_forced:
        _audit_force_overlap(session, actor, appointment.id, snapshots)

    return _reload(session, organization_id, appointment.id)


def _reload(session: Session, organization_id: uuid.UUID, appointment_id: uuid.UUID) -> Appointment:
    session.flush()
    appointment = appointment_repo.get(session, organization_id, appointment_id)
    assert appointment is not None
    return appointment


def get_appointment(session: Session, actor: ActorContext, appointment_id: uuid.UUID) -> Appointment:
    """404 (nunca 403) quando o ator não pode VER nenhum profissional
    envolvido neste agendamento — mesmo padrão anti-leak usado no resto
    da API pra recursos fora do escopo do ator. Delega a regra completa
    (view_all / view_own / escopo granular SELECTED) a
    `agenda_access.can_view_professional`, a mesma função usada pela
    listagem em `services/agenda.py`."""
    appointment = appointment_repo.get(session, actor.organization_id, appointment_id)
    if appointment is None:
        raise NotFoundError("Agendamento não encontrado.")
    if not any(agenda_access.can_view_professional(actor, item.professional_id) for item in appointment.items):
        raise NotFoundError("Agendamento não encontrado.")
    return appointment


def replace_appointment(
    session: Session, actor: ActorContext, appointment_id: uuid.UUID, data: AppointmentReplace
) -> Appointment:
    """PUT — substitui unidade/cliente/notas e TODOS os itens. Reaproveita
    a mesma validação/snapshot do create; item antigo nunca é reciclado
    (sempre apagado e recriado), o que também é o que garante que o
    histórico de preço/duração dos itens ANTERIORES (se filtrado por
    AuditLog) não é tocado — só o estado atual muda."""
    organization_id = actor.organization_id
    appointment = get_appointment(session, actor, appointment_id)
    # Mesma ordem do create: 403 de force_overlap antes de qualquer
    # outra validação, inclusive antes de recalcular os itens antigos.
    effective_force_overlap = _resolve_force_overlap(actor, data.force_overlap)

    old_items_summary = [
        {"professional_id": str(i.professional_id), "service_id": str(i.service_id),
         "start_at": i.start_at.isoformat(), "end_at": i.end_at.isoformat()}
        for i in appointment.items
    ]

    _assert_branch_and_client(session, organization_id, data.branch_id, data.client_id)
    snapshots = _build_all_item_snapshots(
        session, organization_id, data.branch_id, data.items, exclude_appointment_id=appointment_id,
        force_overlap=effective_force_overlap,
    )
    # Edição precisa valer tanto para os profissionais que JÁ estavam no
    # agendamento (pode estar reduzindo/removendo o item deles) quanto
    # para os NOVOS profissionais sendo atribuídos (pode estar
    # reatribuindo pra alguém que o ator não tem permissão de editar).
    _assert_can_edit(
        actor,
        {item.professional_id for item in appointment.items} | {s.professional_id for s in snapshots},
    )
    any_forced = _apply_conflict_policy(snapshots, effective_force_overlap)
    _maybe_allow_overlap(session, any_forced)

    appointment_item_repo.delete_for_appointment(session, organization_id, appointment_id)
    session.flush()
    _insert_items(session, organization_id, appointment_id, snapshots)

    appointment.branch_id = data.branch_id
    appointment.client_id = data.client_id
    appointment.notes = data.notes
    appointment.fit_in = data.fit_in
    appointment.updated_by = actor.user_id
    session.flush()

    change_types = _diff_change_types(old_items_summary, snapshots)
    audit_log_repo.create(
        session, organization_id=organization_id, user_id=actor.user_id, entity_type="appointment",
        entity_id=appointment_id, action=AuditAction.UPDATE,
        old_values={"items": old_items_summary},
        new_values={
            "change_type": change_types,
            "items": [
                {"professional_id": str(s.professional_id), "service_id": str(s.service_id),
                 "start_at": s.start_at.isoformat(), "end_at": s.end_at.isoformat()}
                for s in snapshots
            ],
        },
    )
    if any_forced:
        _audit_force_overlap(session, actor, appointment_id, snapshots)

    return _reload(session, organization_id, appointment_id)


def _online_booking_lead_time_bounds(
    organization: Organization, now: datetime, professional: Professional | None
) -> tuple[datetime, datetime]:
    advance_hours = availability.effective_min_advance_hours(organization, professional)
    earliest = availability.earliest_public_booking_start(organization, now, min_advance_hours=advance_hours)
    latest = now + timedelta(days=organization.online_booking_max_lead_days)
    return earliest, latest


def _assert_online_booking_lead_time(
    organization: Organization, start_at: datetime, professional: Professional | None = None
) -> None:
    """"Antecedência mínima"/"antecedência máxima" (Etapa K,
    Configurações > Agendamento Online) — regra de UX/negócio SÓ do
    fluxo público; nunca se aplica a agendamento interno (que continua
    sem nenhuma janela mínima/máxima). A disponibilidade REAL do horário
    (jornada/bloqueio/conflito) continua vindo inteiramente do motor
    existente (`_build_all_item_snapshots` -> `services/availability.py`)
    — isto aqui só recorta a janela de datas aceita antes de chegar lá.

    `professional` — Etapa "Antecedência de agendamento": quando o
    profissional já foi resolvido (reserva direta, reagendamento),
    aplica o override individual dele; `None` (ex.: "Qualquer
    profissional" ainda não resolvido) usa só o padrão da organização —
    ver `create_public_appointment`/`create_public_appointment_for_customer`,
    que filtram os candidatos ANTES de chegar aqui nesse caso."""
    now = datetime.now(timezone.utc)
    earliest, latest = _online_booking_lead_time_bounds(organization, now, professional)
    if start_at < earliest:
        raise ValidationDomainError(
            "Este horário está muito próximo — escolha um horário com mais antecedência."
        )
    if start_at > latest:
        raise ValidationDomainError(
            "Este horário está muito distante — escolha uma data mais próxima."
        )


def _assert_within_online_booking_max_lead(organization: Organization, start_at: datetime, now: datetime) -> None:
    """Checagem de "antecedência máxima" (`online_booking_max_lead_days`)
    isolada do piso MÍNIMO — este limite nunca varia por profissional,
    então é checado uma única vez, nunca repetido por candidato no
    fluxo "Qualquer profissional" (ver chamadores abaixo)."""
    latest = now + timedelta(days=organization.online_booking_max_lead_days)
    if start_at > latest:
        raise ValidationDomainError(
            "Este horário está muito distante — escolha uma data mais próxima."
        )


def _professional_meets_online_booking_min_advance(
    organization: Organization, start_at: datetime, now: datetime, professional: Professional
) -> bool:
    """Só o piso MÍNIMO (override individual incluso), sem exceção —
    usada pra FILTRAR candidatos no fluxo "Qualquer profissional" (ver
    `create_public_appointment`/`create_public_appointment_for_customer`
    abaixo). Item explícito: se um profissional não respeita a
    antecedência mas outro respeita, o horário continua sendo
    oferecido/confirmado através do segundo, nunca rejeitado à toa."""
    advance_hours = availability.effective_min_advance_hours(organization, professional)
    earliest = availability.earliest_public_booking_start(organization, now, min_advance_hours=advance_hours)
    return start_at >= earliest


def _get_or_create_public_client(
    session: Session, organization_id: uuid.UUID, *, name: str, phone: str, email: str | None
) -> uuid.UUID:
    """"Procurar cliente existente pelo telefone dentro da organização;
    se não existir, criar cadastro" (item explícito do pedido) — nunca
    pede CPF/endereço, mesmo cadastro universal de `Client`, só com
    menos campos preenchidos. `phone` já chega normalizado (só dígitos)
    de `schemas/public_booking.py::PublicBookingCreate`.

    Mesma correção de identidade de
    `services/customer_accounts.py::resolve_client_for_customer_account`
    (Bloco 8): busca por `phone` OU `whatsapp`, e só reusa quando existe
    EXATAMENTE UM candidato — nunca escolhe arbitrariamente entre dois
    cadastros antigos que por acaso compartilham o mesmo número."""
    candidates = client_repo.list_candidates_by_identity(session, organization_id, phone)
    if len(candidates) == 1:
        return candidates[0].id
    client = client_repo.create(session, organization_id, name=name, phone=phone, whatsapp=phone, email=email)
    return client.id


def resolve_public_professional_for_slot(
    session: Session,
    organization_id: uuid.UUID,
    *,
    branch_id: uuid.UUID,
    service_id: uuid.UUID,
    start_at: datetime,
    eligible_professional_ids: list[uuid.UUID],
) -> uuid.UUID:
    """"Qualquer profissional" (item explícito do pedido) — o cliente só
    escolhe SERVIÇO + horário; o profissional de fato é resolvido aqui,
    reaproveitando o MESMO motor de disponibilidade (nunca uma segunda
    lógica de agenda): o primeiro elegível cuja disponibilidade real
    inclui exatamente este `start_at` é quem atende. Corrida entre duas
    clientes pro mesmo profissional/horário continua coberta pela
    mesma barreira transacional de sempre (trigger da migration 0004,
    via `_build_all_item_snapshots`/`_apply_conflict_policy` logo
    depois) — isto aqui só escolhe QUEM tentar primeiro."""
    tz = availability.effective_timezone(session, organization_id, branch_id)
    target_date = start_at.astimezone(tz).date()
    for professional_id in eligible_professional_ids:
        slots = availability.compute_availability(
            session,
            organization_id,
            branch_id=branch_id,
            professional_id=professional_id,
            service_id=service_id,
            target_date=target_date,
        )
        if any(slot.start_at == start_at for slot in slots):
            return professional_id
    raise ConflictError("Nenhum profissional disponível para este horário — escolha outro horário.")


def create_public_appointment(
    session: Session,
    organization: Organization,
    *,
    branch_id: uuid.UUID,
    professional_id: uuid.UUID | None,
    service_id: uuid.UUID,
    start_at: datetime,
    client_name: str,
    client_phone: str,
    client_email: str | None,
) -> Appointment:
    """Orquestração da Etapa K (Agendamento Online público) —
    equivalente a `create_appointment`, mas SEM `ActorContext` (não há
    login de cliente, item explícito do pedido) e com um único item
    (Serviço -> Profissional -> Horário, fluxo linear obrigatório, "não
    inverter profissional/horário"). Reaproveita DIRETAMENTE
    `_build_all_item_snapshots`/`_apply_conflict_policy`/`_insert_items`
    — a MESMA validação de jornada/bloqueio/conflito/duração/timezone do
    agendamento interno, nunca uma segunda lógica de agenda. `force_overlap`
    nunca é oferecido aqui (nem no schema de entrada, ver
    `schemas/public_booking.py`) — o portão de `_resolve_force_overlap`
    simplesmente não é chamado.

    Chamada SEMPRE dentro do contexto RLS já resolvido pra esta
    organização (`api/deps.py::get_public_context` já setou
    `app.current_org_id` antes desta função ser invocada) — o trigger
    `check_appointment_item_overlap` (migration 0004) continua sendo a
    barreira TRANSACIONAL final contra duas clientes reservando o mesmo
    horário ("Backend deve revalidar disponibilidade de forma
    transacional na confirmação", item explícito do pedido) — nenhum
    lock/código novo foi necessário pra isso, o trigger já cobre
    qualquer INSERT em `appointment_items`, não importa quem chamou."""
    organization_id = organization.id

    service = service_repo.get(session, organization_id, service_id)
    if service is None or not service.is_active or not service.allow_online_booking:
        raise ValidationDomainError("Este serviço não está disponível para agendamento online.")

    if professional_id is not None:
        professional = professional_repo.get(session, organization_id, professional_id)
        if professional is None or not professional.is_active:
            raise ValidationDomainError("Este profissional não está disponível para agendamento online.")
        link = professional_service_repo.get_for_pair(session, organization_id, professional_id, service_id)
        if not public_booking.is_online_booking_eligible(professional, service, link):
            raise ValidationDomainError("Este profissional não está disponível para agendamento online.")
        eligible_professional_ids = [professional_id]
        _assert_online_booking_lead_time(organization, start_at, professional)
    else:
        # "Qualquer profissional": mesma regra CANÔNICA de elegibilidade
        # (`is_online_booking_eligible`) usada em `list_public_professionals`
        # — nunca uma segunda cópia divergente.
        links_by_professional = {
            link.professional_id: link
            for link in professional_service_repo.list_for_service(session, organization_id, service_id)
        }
        eligible_professionals = [
            p
            for p in professional_repo.list_all(session, organization_id)
            if public_booking.is_online_booking_eligible(p, service, links_by_professional.get(p.id))
        ]
        if not eligible_professionals:
            raise ValidationDomainError("Nenhum profissional disponível para este serviço no momento.")
        now = datetime.now(timezone.utc)
        _assert_within_online_booking_max_lead(organization, start_at, now)
        # Antecedência MÍNIMA é POR PROFISSIONAL (override individual) —
        # se um não respeita mas outro respeita, o horário continua
        # sendo ofertado através do segundo, nunca rejeitado à toa.
        eligible_professional_ids = [
            p.id
            for p in eligible_professionals
            if _professional_meets_online_booking_min_advance(organization, start_at, now, p)
        ]
        if not eligible_professional_ids:
            raise ValidationDomainError(
                "Este horário está muito próximo — escolha um horário com mais antecedência."
            )

    # Não reaproveita `_assert_branch_and_client` (valida os dois juntos)
    # porque a cliente ainda não existe neste ponto — só é
    # criada/encontrada mais abaixo, depois da resolução do profissional.
    if not branch_repo.exists(session, organization_id, branch_id):
        raise NotFoundError("Unidade não encontrada.")

    resolved_professional_id = (
        professional_id
        if professional_id is not None
        else resolve_public_professional_for_slot(
            session,
            organization_id,
            branch_id=branch_id,
            service_id=service_id,
            start_at=start_at,
            eligible_professional_ids=eligible_professional_ids,
        )
    )

    client_id = _get_or_create_public_client(
        session, organization_id, name=client_name, phone=normalize_phone(client_phone), email=client_email
    )

    return _finalize_public_appointment(
        session,
        organization,
        branch_id=branch_id,
        professional_id=resolved_professional_id,
        service_id=service_id,
        start_at=start_at,
        client_id=client_id,
    )


def create_public_appointment_for_customer(
    session: Session,
    organization: Organization,
    *,
    branch_id: uuid.UUID,
    professional_id: uuid.UUID | None,
    service_id: uuid.UUID,
    start_at: datetime,
    client_id: uuid.UUID,
) -> Appointment:
    """Etapa L, Blocos 4/5/8 — evolução do fluxo público: a "Identificação"
    do pedido original virou um GATE de autenticação (`get_current_customer`,
    ver `api/v1/public_booking.py`), então esta função já recebe o
    `client_id` PRONTO (resolvido por
    `services/customer_accounts.py::resolve_client_for_customer_account`,
    o passo a passo do Bloco 8 — reusar o mesmo `Client` sempre) em vez de
    nome/telefone/e-mail avulsos. Todo o resto (validação de
    serviço/profissional, antecedência, resolução de "qualquer
    profissional", conflito transacional) é EXATAMENTE o mesmo motor de
    `create_public_appointment` — não uma segunda lógica de agenda."""
    organization_id = organization.id

    client = client_repo.get(session, organization_id, client_id)
    if client is None or not client.is_active:
        raise ValidationDomainError("Seu cadastro não está disponível para agendamento online. Fale com o salão.")

    service = service_repo.get(session, organization_id, service_id)
    if service is None or not service.is_active or not service.allow_online_booking:
        raise ValidationDomainError("Este serviço não está disponível para agendamento online.")

    if professional_id is not None:
        professional = professional_repo.get(session, organization_id, professional_id)
        if professional is None or not professional.is_active:
            raise ValidationDomainError("Este profissional não está disponível para agendamento online.")
        link = professional_service_repo.get_for_pair(session, organization_id, professional_id, service_id)
        if not public_booking.is_online_booking_eligible(professional, service, link):
            raise ValidationDomainError("Este profissional não está disponível para agendamento online.")
        eligible_professional_ids = [professional_id]
        _assert_online_booking_lead_time(organization, start_at, professional)
    else:
        # Mesma regra CANÔNICA de `create_public_appointment` — nunca uma
        # segunda cópia divergente.
        links_by_professional = {
            link.professional_id: link
            for link in professional_service_repo.list_for_service(session, organization_id, service_id)
        }
        eligible_professionals = [
            p
            for p in professional_repo.list_all(session, organization_id)
            if public_booking.is_online_booking_eligible(p, service, links_by_professional.get(p.id))
        ]
        if not eligible_professionals:
            raise ValidationDomainError("Nenhum profissional disponível para este serviço no momento.")
        now = datetime.now(timezone.utc)
        _assert_within_online_booking_max_lead(organization, start_at, now)
        eligible_professional_ids = [
            p.id
            for p in eligible_professionals
            if _professional_meets_online_booking_min_advance(organization, start_at, now, p)
        ]
        if not eligible_professional_ids:
            raise ValidationDomainError(
                "Este horário está muito próximo — escolha um horário com mais antecedência."
            )

    if not branch_repo.exists(session, organization_id, branch_id):
        raise NotFoundError("Unidade não encontrada.")

    resolved_professional_id = (
        professional_id
        if professional_id is not None
        else resolve_public_professional_for_slot(
            session,
            organization_id,
            branch_id=branch_id,
            service_id=service_id,
            start_at=start_at,
            eligible_professional_ids=eligible_professional_ids,
        )
    )

    return _finalize_public_appointment(
        session,
        organization,
        branch_id=branch_id,
        professional_id=resolved_professional_id,
        service_id=service_id,
        start_at=start_at,
        client_id=client_id,
    )


def _finalize_public_appointment(
    session: Session,
    organization: Organization,
    *,
    branch_id: uuid.UUID,
    professional_id: uuid.UUID,
    service_id: uuid.UUID,
    start_at: datetime,
    client_id: uuid.UUID,
) -> Appointment:
    """Parte final COMPARTILHADA por `create_public_appointment` (fluxo
    legado/anônimo, mantido só para não quebrar quem ainda chama a
    função diretamente — a ROTA pública não usa mais este caminho, ver
    Bloco 5) e `create_public_appointment_for_customer` (fluxo atual, com
    conta obrigatória) — monta o snapshot do item, aplica a MESMA
    checagem de conflito transacional, grava o Appointment e o AuditLog.
    Nunca oferece `force_overlap` (o fluxo público nunca oferece encaixe
    forçado)."""
    organization_id = organization.id
    item_in = AppointmentItemCreate(professional_id=professional_id, service_id=service_id, start_at=start_at)
    snapshots = _build_all_item_snapshots(
        session, organization_id, branch_id, [item_in], exclude_appointment_id=None
    )
    _apply_conflict_policy(snapshots, effective_force_overlap=False)

    appointment = appointment_repo.create(
        session,
        organization_id,
        branch_id=branch_id,
        client_id=client_id,
        notes=None,
        created_by=None,
        source=AppointmentSource.PUBLIC_BOOKING,
    )
    _insert_items(session, organization_id, appointment.id, snapshots)

    if organization.online_booking_auto_confirm:
        appointment.status = AppointmentStatus.CONFIRMED
    # else: nasce `AppointmentStatus.SCHEDULED` (server_default da
    # coluna, nunca sobrescrito aqui) — "Agendado", nunca "Confirmado"
    # automaticamente. `SCHEDULED` já está em `OCCUPYING_STATUSES`
    # (`appointment_item_repo.py`), então o horário continua ocupando a
    # agenda normalmente — ver `organization_repo.create` pro novo
    # padrão (`online_booking_auto_confirm=False` pra organização nova).
    session.flush()

    audit_log_repo.create(
        session,
        organization_id=organization_id,
        user_id=None,
        entity_type="appointment",
        entity_id=appointment.id,
        action=AuditAction.CREATE,
        new_values={
            "source": AppointmentSource.PUBLIC_BOOKING.value,
            "branch_id": str(branch_id),
            "client_id": str(client_id),
            "items": [
                {
                    "professional_id": str(s.professional_id),
                    "service_id": str(s.service_id),
                    "start_at": s.start_at.isoformat(),
                    "end_at": s.end_at.isoformat(),
                }
                for s in snapshots
            ],
        },
    )

    return _reload(session, organization_id, appointment.id)


def _diff_change_types(old_items: list[dict], new_snapshots: list[_ItemSnapshot]) -> list[str]:
    """Comparação posicional best-effort (o PUT não manda IDs de item) —
    o objetivo é dar contexto útil no AuditLog, não uma reconciliação
    perfeita item-a-item."""
    if len(old_items) != len(new_snapshots):
        return ["items_replaced"]
    change_types: set[str] = set()
    for old, new in zip(old_items, new_snapshots):
        if old["professional_id"] != str(new.professional_id):
            change_types.add("professional_change")
        if old["service_id"] != str(new.service_id):
            change_types.add("service_change")
        if old["start_at"] != new.start_at.isoformat() or old["end_at"] != new.end_at.isoformat():
            change_types.add("reschedule")
    return sorted(change_types) or ["no_op"]


def get_related_appointments(session: Session, actor: ActorContext, appointment_id: uuid.UUID) -> list[Appointment]:
    """Outros agendamentos NÃO cancelados da MESMA cliente no MESMO dia
    operacional (fuso da unidade de cada agendamento) — item "Comandas
    relacionadas" / "Alteração de status" (Etapa I). Baseado em
    `starts_at` (cache derivado dos itens, ver `models/appointment.py`),
    nunca inclui o próprio `appointment_id`. Aplica a MESMA trava
    anti-leak de `get_appointment`: um candidato só entra se o ator
    conseguir ver pelo menos um profissional dele."""
    organization_id = actor.organization_id
    appointment = get_appointment(session, actor, appointment_id)
    if appointment.starts_at is None:
        return []
    tz = availability.effective_timezone(session, organization_id, appointment.branch_id)
    target_day = appointment.starts_at.astimezone(tz).date()

    candidates = appointment_repo.list_active_for_client(session, organization_id, appointment.client_id)
    related: list[Appointment] = []
    for candidate in candidates:
        if candidate.id == appointment.id or candidate.starts_at is None:
            continue
        if not any(agenda_access.can_view_professional(actor, item.professional_id) for item in candidate.items):
            continue
        c_tz = availability.effective_timezone(session, organization_id, candidate.branch_id)
        if candidate.starts_at.astimezone(c_tz).date() == target_day:
            related.append(candidate)
    return related


def _auto_cancel_order_for_no_show(session: Session, actor: ActorContext, appointment_id: uuid.UUID) -> None:
    """Item 6 (Etapa I, "Faltou") — ao marcar `NO_SHOW`, se existir uma
    Comanda ABERTA ligada a ESTE agendamento (e só a ele — `Order` é
    1:1 com `Appointment` enquanto não cancelada, ver
    `uq_orders_appointment_id_active`), cancela-a automaticamente: sem
    pagamento, sem baixa de estoque (mesma trava de `orders.cancel_order`
    — só sai de `OPEN`). NUNCA toca em comandas de OUTROS agendamentos
    relacionados (mesma cliente/dia) — item explícito "não cancelar
    silenciosamente todas". Mesmo lock-antes-de-checar-status de
    `close_order`/`cancel_order` pra ficar retry-safe."""
    organization_id = actor.organization_id
    order = order_repo.get_by_appointment(session, organization_id, appointment_id)
    if order is None:
        return
    locked = order_repo.get_for_update(session, organization_id, order.id)
    if locked is None or locked.status != OrderStatus.OPEN:
        return
    locked.status = OrderStatus.CANCELLED
    session.flush()
    audit_log_repo.create(
        session, organization_id=organization_id, user_id=actor.user_id, entity_type="order",
        entity_id=locked.id, action=AuditAction.UPDATE,
        old_values={"status": "open"},
        new_values={
            "status": "cancelled", "change_type": "auto_cancel_no_show",
            "reason": "Agendamento marcado como Faltou — comanda vinculada exclusivamente a ele.",
            "appointment_id": str(appointment_id),
        },
    )


def _apply_status_change(
    session: Session, actor: ActorContext, appointment_id: uuid.UUID, target_status: AppointmentStatus
) -> None:
    appointment = get_appointment(session, actor, appointment_id)
    _assert_can_edit(actor, {item.professional_id for item in appointment.items})
    old_status = appointment.status
    new_status = next_status(old_status, target_status)
    appointment.status = new_status
    appointment.updated_by = actor.user_id
    session.flush()

    audit_log_repo.create(
        session, organization_id=actor.organization_id, user_id=actor.user_id, entity_type="appointment",
        entity_id=appointment_id, action=AuditAction.UPDATE,
        old_values={"status": old_status.value},
        new_values={"status": new_status.value, "change_type": "manual_status_change"},
    )
    if new_status == AppointmentStatus.NO_SHOW:
        _auto_cancel_order_for_no_show(session, actor, appointment_id)
        client_recovery_service.reopen_cycle_if_linked_appointment_cancelled(
            session, actor.organization_id, appointment_id
        )


def update_notes(
    session: Session,
    actor: ActorContext,
    appointment_id: uuid.UUID,
    notes: str,
    expected_notes_version: int,
) -> Appointment:
    """PATCH pontual — altera EXCLUSIVAMENTE `Appointment.notes`, sem
    revalidar serviços/disponibilidade/profissional/data/horário (item
    explícito do pedido: nunca reaproveitar o PUT completo de
    `replace_appointment` só pra isto). Existe especificamente pra
    permitir editar a observação da visita ANTES da Comanda existir —
    depois que a Order existe, o frontend para de chamar isto e passa a
    usar exclusivamente `orders.update_observation`/`Order.observation`
    (este endpoint continua tecnicamente utilizável depois disso, mas
    deixa de ser a fonte exibida em qualquer lugar — nunca sincronizado
    de volta pra `Order.observation`, nem o inverso).

    Concorrência (migration 0058, central de observações do cliente):
    `expected_notes_version` OBRIGATÓRIO, mesmo padrão de
    `orders.update_observation`/`expected_observation_version` — recusa
    com 409 ANTES de qualquer outra decisão (inclusive antes do atalho
    "nada mudou" abaixo), mesmo quando o texto enviado coincide por
    acaso com o valor atual."""
    appointment = get_appointment(session, actor, appointment_id)
    _assert_can_edit(actor, {item.professional_id for item in appointment.items})

    if expected_notes_version != appointment.notes_version:
        raise ConflictError(
            "Esta observação foi alterada por outro usuário. Atualize o conteúdo antes de salvar novamente."
        )

    old_notes = appointment.notes
    new_notes = notes.strip() or None
    if new_notes == old_notes:
        return appointment

    actor_user = user_repo.get(session, actor.user_id)
    actor_name = actor_user.name if actor_user is not None else None
    now = datetime.now(timezone.utc)

    appointment.notes = new_notes
    appointment.updated_by = actor.user_id
    appointment.notes_version = appointment.notes_version + 1
    appointment.notes_updated_at = now
    appointment.notes_updated_by = actor.user_id
    appointment.notes_updated_by_name = actor_name
    session.flush()

    audit_log_repo.create(
        session, organization_id=actor.organization_id, user_id=actor.user_id, user_name=actor_name,
        entity_type="appointment",
        entity_id=appointment_id, action=AuditAction.UPDATE,
        old_values={"notes": old_notes},
        new_values={"notes": new_notes, "change_type": "notes_edit"},
    )
    return _reload(session, actor.organization_id, appointment_id)


def update_status(
    session: Session,
    actor: ActorContext,
    appointment_id: uuid.UUID,
    target_status: AppointmentStatus,
    *,
    scope: str = "only_this",
) -> Appointment:
    """PATCH genérico de status — grafo LIVRE entre os 6 status
    operacionais (avançar ou regredir manualmente, sem sequência
    obrigatória). `CANCELLED` e `PAID` nunca são destino aqui (ver
    `appointment_state_machine.next_status`).

    `scope="all_related"` (Etapa I, item "Alteração de status") aplica
    a MESMA mudança também a todo agendamento relacionado (mesma
    cliente, mesmo dia — `get_related_appointments`) que ainda esteja
    num status OPERACIONAL (nunca força um relacionado já `PAID`/
    `CANCELLED`, que fica de fora silenciosamente — item "não cancelar/
    alterar silenciosamente" aplicado aqui também). O frontend só deve
    perguntar "somente este / todos" quando `get_related_appointments`
    devolver pelo menos um resultado; com zero relacionados, `scope` é
    irrelevante (nada pra propagar)."""
    _apply_status_change(session, actor, appointment_id, target_status)
    if scope == "all_related":
        for related in get_related_appointments(session, actor, appointment_id):
            if related.status in OPERATIONAL_STATUSES and related.status != target_status:
                _apply_status_change(session, actor, related.id, target_status)
    return _reload(session, actor.organization_id, appointment_id)


def set_custom_status(
    session: Session, actor: ActorContext, appointment_id: uuid.UUID, custom_status_id: uuid.UUID | None
) -> Appointment:
    """Atribui/troca/remove a etiqueta personalizada (migration 0039) —
    ORTOGONAL a `update_status`: nunca toca `appointment.status`, então
    reaproveita a mesma permissão `agenda.edit` (mesma fronteira de
    autorização de qualquer outra edição de agendamento), nunca uma
    permission nova. `custom_status_id=None` remove a etiqueta — SEMPRE
    permitido, mesmo quando o status atual está desativado (item
    "trocar/remover continua permitido").

    Enforcement de `is_active` no BACKEND (auditoria "última correção
    pré-push", item 3) — antes só a UI escondia status inativos da
    lista de seleção; uma chamada direta à API ainda conseguia atribuir
    um `custom_status_id` desativado. Agora qualquer ATRIBUIÇÃO nova
    (`custom_status_id is not None`) exige `is_active=True`. Isto NUNCA
    invalida um agendamento que já tinha a etiqueta ANTES dela ser
    desativada — este código só roda quando alguém tenta ATRIBUIR de
    novo, nunca ao simplesmente carregar/exibir o agendamento (que
    continua lendo `appointment.custom_status_id` direto, sem passar
    por aqui)."""
    appointment = get_appointment(session, actor, appointment_id)
    _assert_can_edit(actor, {item.professional_id for item in appointment.items})

    if custom_status_id is not None:
        custom_status = appointment_custom_status_repo.get(session, actor.organization_id, custom_status_id)
        if custom_status is None:
            raise NotFoundError("Status personalizado não encontrado.")
        if not custom_status.is_active:
            raise ValidationDomainError(
                "Este status personalizado está desativado e não pode ser atribuído a um agendamento."
            )

    old_custom_status_id = appointment.custom_status_id
    appointment.custom_status_id = custom_status_id
    appointment.updated_by = actor.user_id
    session.flush()

    audit_log_repo.create(
        session, organization_id=actor.organization_id, user_id=actor.user_id, entity_type="appointment",
        entity_id=appointment_id, action=AuditAction.UPDATE,
        old_values={"custom_status_id": str(old_custom_status_id) if old_custom_status_id else None},
        new_values={
            "custom_status_id": str(custom_status_id) if custom_status_id else None,
            "change_type": "custom_status_change",
        },
    )
    return _reload(session, actor.organization_id, appointment_id)


def mark_paid(session: Session, actor: ActorContext, appointment_id: uuid.UUID) -> Appointment:
    """Promove pra `PAID` — chamado SÓ por `services/orders.py::close_order`
    (e `close_orders_consolidated`) ao registrar o pagamento que fecha a
    Comanda, nunca pelo PATCH genérico de status (item "não misture
    status operacional com status financeiro"). Funciona a partir de
    QUALQUER status operacional — a Comanda não exige ter passado por
    `FINISHED` antes (item "não condicione a Comanda a ter passado por
    todos os status").

    Bug real corrigido: usava `get_appointment` (escopo de VISIBILIDADE
    de Agenda — `agenda.view_all`/`agenda.view_own`/escopo granular),
    fazendo um funcionário com `orders.manage`/`payments.register` mas
    sem nenhuma permission de Agenda levar 404 ("Agendamento não
    encontrado", mensagem enganosa — o agendamento existe) ao tentar
    fechar uma comanda que já estava autorizado a fechar pela dependency
    HTTP. Este é o ÚNICO ponto de entrada de `mark_paid` no sistema
    inteiro (nunca uma ação autônoma do usuário) — quem chega aqui já
    foi autorizado a fechar ESTA comanda especificamente; exigir de novo
    visibilidade de Agenda pra um efeito colateral interno (promover o
    status do Appointment vinculado) era uma dependência desnecessária
    entre módulos que deveriam ser independentes. Troca pra
    `appointment_repo.get` (mesmo padrão de `_reload` neste arquivo) —
    preserva isolamento por `organization_id` e 404 real quando o
    agendamento não existe/é de outra organização, só não reaplica o
    escopo de visibilidade de Agenda. `get_appointment` em si (usada por
    `GET /appointments/{id}` e por toda outra mutação de agendamento)
    continua 100% protegida — não foi tocada."""
    appointment = appointment_repo.get(session, actor.organization_id, appointment_id)
    if appointment is None:
        raise NotFoundError("Agendamento não encontrado.")
    old_status = appointment.status
    new_status = _mark_paid_transition(old_status)
    appointment.status = new_status
    appointment.updated_by = actor.user_id
    session.flush()

    audit_log_repo.create(
        session, organization_id=actor.organization_id, user_id=actor.user_id, entity_type="appointment",
        entity_id=appointment_id, action=AuditAction.UPDATE,
        old_values={"status": old_status.value},
        new_values={"status": new_status.value, "change_type": "payment_settled"},
    )
    return _reload(session, actor.organization_id, appointment_id)


def cancel_appointment(session: Session, actor: ActorContext, appointment_id: uuid.UUID) -> Appointment:
    appointment = get_appointment(session, actor, appointment_id)
    _assert_can_edit(actor, {item.professional_id for item in appointment.items})
    assert_cancellable(appointment.status)
    old_status = appointment.status
    appointment.status = AppointmentStatus.CANCELLED
    appointment.updated_by = actor.user_id
    session.flush()

    audit_log_repo.create(
        session, organization_id=actor.organization_id, user_id=actor.user_id, entity_type="appointment",
        entity_id=appointment_id, action=AuditAction.UPDATE,
        old_values={"status": old_status.value},
        new_values={"status": AppointmentStatus.CANCELLED.value, "change_type": "cancel"},
    )
    client_recovery_service.reopen_cycle_if_linked_appointment_cancelled(
        session, actor.organization_id, appointment_id
    )
    return _reload(session, actor.organization_id, appointment_id)


def cancel_appointment_for_order_cancel(session: Session, actor: ActorContext, appointment_id: uuid.UUID) -> None:
    """Rodada "Reabertura e Cancelamento de Comandas" — chamado SÓ por
    `services/orders.py::cancel_order` quando a Comanda cancelada
    (`OPEN`) tinha um Appointment vinculado, nunca uma ação autônoma do
    usuário (mesmo raciocínio de `mark_paid` acima: quem chegou aqui já
    foi autorizado por `orders.cancel`, então usa `appointment_repo.get`
    direto, não `get_appointment`/`_assert_can_edit`, que reaplicariam
    escopo de Agenda desnecessário pra um efeito colateral interno).

    Aceita cancelar a partir de `FINISHED` também (diferente do
    cancelamento manual via `POST /appointments/{id}/cancel`,
    `_CANCELLABLE_FROM`) — uma Comanda nasce sem exigir nenhum status
    específico do Appointment (`create_order`), e o caso mais comum é
    abri-la depois do atendimento já concluído; cancelar essa Comanda
    por engano precisa liberar o horário mesmo assim (ver
    `is_cancellable_via_linked_order`).

    NUNCA levanta erro se o Appointment não puder ser cancelado (já
    `CANCELLED` — idempotência, uma segunda tentativa de cancelar a
    mesma comanda não pode falhar aqui; ou `PAID`/`NO_SHOW` — não
    deveria ser alcançável pra uma Comanda `OPEN`, mas se acontecer por
    alguma inconsistência antiga, o cancelamento da COMANDA não pode
    travar por causa disso) — só não toca no Appointment nesses casos,
    silenciosamente, sem afetar o restante da transação."""
    appointment = appointment_repo.get(session, actor.organization_id, appointment_id)
    if appointment is None:
        return
    if not is_cancellable_via_linked_order(appointment.status):
        return
    old_status = appointment.status
    appointment.status = AppointmentStatus.CANCELLED
    appointment.updated_by = actor.user_id
    session.flush()

    audit_log_repo.create(
        session, organization_id=actor.organization_id, user_id=actor.user_id, entity_type="appointment",
        entity_id=appointment_id, action=AuditAction.UPDATE,
        old_values={"status": old_status.value},
        new_values={
            "status": AppointmentStatus.CANCELLED.value, "change_type": "cancel_via_order_cancel",
        },
    )
    client_recovery_service.reopen_cycle_if_linked_appointment_cancelled(
        session, actor.organization_id, appointment_id
    )


def demote_appointment_from_paid_for_order_reopen(
    session: Session, actor: ActorContext, appointment_id: uuid.UUID
) -> None:
    """Rodada "Reabertura e Cancelamento de Comandas" — chamado SÓ por
    `services/orders.py::reopen_order`, o inverso de `mark_paid`: a
    Comanda que promoveu o Appointment pra `PAID` está sendo reaberta,
    então o Appointment precisa voltar pra `FINISHED` (nunca continuar
    `PAID` com a Comanda `OPEN` de novo — os dois ficariam
    inconsistentes entre si). Mesmo padrão de acesso direto via
    `appointment_repo.get` de `mark_paid`/`cancel_appointment_for_order_cancel`
    acima (efeito colateral interno, já autorizado por `orders.reopen`
    na rota).

    Idempotente: se o Appointment não estiver `PAID` (reabertura
    chamada de novo, ou nunca chegou a ser promovido), não faz nada —
    ver `demote_paid_for_reopen`."""
    appointment = appointment_repo.get(session, actor.organization_id, appointment_id)
    if appointment is None:
        return
    new_status = demote_paid_for_reopen(appointment.status)
    if new_status is None:
        return
    old_status = appointment.status
    appointment.status = new_status
    appointment.updated_by = actor.user_id
    session.flush()

    audit_log_repo.create(
        session, organization_id=actor.organization_id, user_id=actor.user_id, entity_type="appointment",
        entity_id=appointment_id, action=AuditAction.UPDATE,
        old_values={"status": old_status.value},
        new_values={"status": new_status.value, "change_type": "reopen_via_order_reopen"},
    )


def update_appointment_item(
    session: Session, actor: ActorContext, appointment_id: uuid.UUID, item_id: uuid.UUID, data: AppointmentItemUpdate
) -> Appointment:
    """PATCH parcial de UM item, em vez do PUT que apaga+recria tudo
    (`replace_appointment`) — necessário assim que existe uma Comanda
    aberta linkada (`OrderItem.appointment_item_id`, RESTRICT: apagar o
    item quebraria a referência). Cobre estes itens do pedido com o
    MESMO código, porque no fundo são o mesmo tipo de edição:

      - "editar valor e duração no agendamento" (drawer da Agenda):
        `price_override`/`duration_override` (+ `reason` obrigatório
        quando o preço muda de fato — nunca só confiado ao frontend);
      - "drag and drop": `professional_id`/`start_at`;
      - "trocar o serviço do item" (Etapa "Múltiplos serviços por
        atendimento"): `service_id`.

    Regra ÚNICA pra Agenda/Comanda nunca divergirem silenciosamente
    (item explícito do pedido): se existe uma Comanda ATIVA
    (`order_repo.get_by_appointment`, já filtra cancelada) linkada a
    este agendamento —
      - `CLOSED` (paga): recusa qualquer mudança de PREÇO ou SERVIÇO
        (alteração financeira depois do fechamento exige um fluxo de
        estorno, não implementado). Duração/horário/profissional
        continuam livres (são só agenda, não tocam a comanda já
        fechada/congelada).
      - `OPEN`: a linha correspondente da comanda (`OrderItem` com o
        mesmo `appointment_item_id`) é sincronizada automaticamente —
        nada ainda está financeiramente comprometido, então as duas
        camadas continuam mostrando o MESMO número.

    `force_overlap` (Etapa "Agendar mesmo assim") resolvido CEDO, antes
    de qualquer validação de disponibilidade — mesmo padrão de
    `create_appointment`/`replace_appointment`, nunca ignora em
    silêncio um pedido sem a permission `agenda.force_overlap` mesmo
    quando o horário final não tem conflito nenhum. Cobre as 4 regras
    do pedido (jornada do profissional, horário de funcionamento,
    bloqueio de agenda, conflito de horário) — as duas primeiras
    (jornada/funcionamento) eram travas duras antes desta etapa."""
    organization_id = actor.organization_id
    appointment = get_appointment(session, actor, appointment_id)
    item = next((i for i in appointment.items if i.id == item_id), None)
    if item is None:
        raise NotFoundError("Item do agendamento não encontrado.")

    target_professional_id = data.professional_id if data.professional_id is not None else item.professional_id
    target_service_id = data.service_id if data.service_id is not None else item.service_id
    target_start_at = data.start_at if data.start_at is not None else item.start_at
    target_duration = data.duration_override if data.duration_override is not None else item.duration_minutes
    target_end_at = target_start_at + timedelta(minutes=target_duration)
    target_price = data.price_override if data.price_override is not None else item.price
    price_changing = data.price_override is not None and data.price_override != item.price
    service_changing = target_service_id != item.service_id

    _assert_can_edit(actor, {item.professional_id, target_professional_id})
    effective_force_overlap = _resolve_force_overlap(actor, data.force_overlap)

    if price_changing and not data.reason:
        raise ValidationDomainError(
            "Informe o motivo da alteração de valor (campo 'reason') — obrigatório sempre que o preço "
            "de um atendimento é editado pela Agenda."
        )

    # `AppointmentItem` nunca guarda nome de serviço (ao contrário de
    # `OrderItem`, que é snapshot histórico) — só `service_id`, sempre
    # resolvido AO VIVO contra o catálogo atual. `target_service_name`
    # só existe pra alimentar o snapshot do `OrderItem` sincronizado
    # (abaixo), nunca escrito de volta no `AppointmentItem` em si.
    target_service_name: str | None = None
    if service_changing:
        target_service = service_repo.get(session, organization_id, target_service_id)
        if target_service is None:
            raise NotFoundError("Serviço não encontrado.")
        if not target_service.is_active:
            raise ValidationDomainError("Serviço está inativo.")
        target_service_name = target_service.name

    professional_changing = target_professional_id != item.professional_id
    if professional_changing or service_changing:
        professional = professional_repo.get(session, organization_id, target_professional_id)
        if professional is None:
            raise NotFoundError("Profissional não encontrado.")
        if not professional.is_active:
            raise ValidationDomainError("Profissional está inativo.")
        if professional.branch_id is not None and professional.branch_id != appointment.branch_id:
            raise ValidationDomainError("Profissional não atende nesta unidade.")
        professional_service = professional_service_repo.get_for_pair(
            session, organization_id, target_professional_id, target_service_id
        )
        if professional_service is None or not professional_service.is_active:
            raise ValidationDomainError("Este profissional não executa este serviço.")
        target_professional_name = professional.name
    else:
        # Não trocou de profissional nem de serviço — busca só pelo NOME
        # (usado nas mensagens específicas de `_assert_within_working_hours`
        # abaixo), sem repetir as checagens de ativo/unidade/vínculo acima
        # (o item já existe assim, então elas já passaram antes).
        existing_professional = professional_repo.get(session, organization_id, target_professional_id)
        target_professional_name = existing_professional.name if existing_professional else "O profissional"

    # Já existe uma Comanda ATIVA linkada? Guarda financeira ANTES de
    # tocar em qualquer coisa — nunca aplica a mudança pra só depois
    # descobrir que precisava recusar (item "impedir alteração
    # financeira silenciosa" quando a comanda já está fechada).
    order = order_repo.get_by_appointment(session, organization_id, appointment_id)
    if order is not None and order.status == OrderStatus.CLOSED and (price_changing or service_changing):
        raise ValidationDomainError(
            "Esta comanda já foi fechada — não é possível alterar o valor/serviço deste atendimento "
            "silenciosamente. Use o fluxo financeiro de estorno/reversão."
        )

    # Etapa "Agendar mesmo assim" — mesmo padrão de `_build_item_snapshot`:
    # jornada/bloqueio só são engolidos (viram motivo de conflito, não
    # exceção imediata) quando `effective_force_overlap` já foi
    # autorizado acima; caso contrário levantam na hora, comportamento
    # idêntico ao de sempre.
    conflict_reason: str | None = None
    conflict_message: str | None = None
    try:
        _assert_within_working_hours(
            session, organization_id, appointment.branch_id, target_professional_id, target_professional_name,
            target_start_at, target_end_at,
        )
        _assert_no_schedule_block(
            session, organization_id, appointment.branch_id, target_professional_id, target_start_at, target_end_at
        )
    except ValidationDomainError as exc:
        if not effective_force_overlap:
            raise
        details = exc.details if isinstance(exc.details, dict) else {}
        conflict_reason = details.get("reason") or "availability"
        conflict_message = str(exc)

    sibling_conflict = any(
        sibling.id != item.id
        and sibling.professional_id == target_professional_id
        and sibling.start_at < target_end_at
        and sibling.end_at > target_start_at
        for sibling in appointment.items
    )
    db_conflicts = appointment_item_repo.list_conflicts(
        session, organization_id, professional_id=target_professional_id,
        start_at=target_start_at, end_at=target_end_at, exclude_appointment_id=appointment.id,
    )
    if (sibling_conflict or bool(db_conflicts)) and conflict_reason is None:
        conflict_reason = "conflict"
        conflict_message = "Profissional já tem um atendimento nesse horário. Escolha outro horário."
    has_conflict = conflict_reason is not None
    if has_conflict and not effective_force_overlap:
        # Bug real corrigido: mesma mensagem humana de
        # `_apply_conflict_policy` (sem ISO cru) — o usuário já
        # está olhando pro horário que acabou de escolher.
        raise ConflictError(
            conflict_message or "Profissional já tem um atendimento nesse horário. Escolha outro horário.",
            {"reason": conflict_reason or "conflict"},
        )
    any_forced = has_conflict and effective_force_overlap
    _maybe_allow_overlap(session, any_forced)

    old_professional_id = item.professional_id
    old_service_id = item.service_id
    old_start_at = item.start_at
    old_price = item.price
    old_duration = item.duration_minutes
    old_values = {
        "professional_id": str(old_professional_id),
        "service_id": str(old_service_id),
        "start_at": old_start_at.isoformat(),
        "price": str(old_price),
        "duration_minutes": str(old_duration),
    }

    item.professional_id = target_professional_id
    item.service_id = target_service_id
    item.start_at = target_start_at
    item.end_at = target_end_at
    item.duration_minutes = target_duration
    item.price = target_price
    appointment.updated_by = actor.user_id
    session.flush()  # dispara o trigger recalc_appointment_bounds (migration 0006)

    if order is not None and order.status == OrderStatus.OPEN:
        order_item = next((oi for oi in order.items if oi.appointment_item_id == item.id), None)
        if order_item is not None:
            order_item_changes: dict[str, tuple[str, str]] = {}
            if professional_changing:
                new_professional = professional_repo.get(session, organization_id, target_professional_id)
                order_item_changes["professional_id"] = (str(order_item.professional_id), str(target_professional_id))
                order_item.professional_id = target_professional_id
                order_item.professional_name = (
                    new_professional.name if new_professional is not None else "Profissional removido"
                )
            if service_changing and target_service_name is not None:
                order_item_changes["service_id"] = (str(order_item.service_id), str(target_service_id))
                order_item.service_id = target_service_id
                order_item.service_name = target_service_name
            if target_duration != order_item.duration_minutes:
                order_item_changes["duration_minutes"] = (str(order_item.duration_minutes), str(target_duration))
                order_item.duration_minutes = target_duration
            if target_price != order_item.price:
                order_item_changes["price"] = (str(order_item.price), str(target_price))
                order_item.price = target_price
            if order_item_changes:
                session.flush()
                audit_log_repo.create(
                    session, organization_id=organization_id, user_id=actor.user_id, entity_type="order_item",
                    entity_id=order_item.id, action=AuditAction.UPDATE,
                    old_values={k: v[0] for k, v in order_item_changes.items()},
                    new_values={
                        **{k: v[1] for k, v in order_item_changes.items()},
                        "change_type": "synced_from_appointment_edit", "order_id": str(order.id),
                    },
                )

    change_types: list[str] = []
    if professional_changing:
        change_types.append("professional_change")
    if service_changing:
        change_types.append("service_change")
    if target_start_at != old_start_at:
        change_types.append("reschedule")
    if price_changing:
        change_types.append("manual_price_edit")
    if target_duration != old_duration:
        change_types.append("manual_duration_edit")

    audit_log_repo.create(
        session, organization_id=organization_id, user_id=actor.user_id, entity_type="appointment_item",
        entity_id=item.id, action=AuditAction.UPDATE,
        old_values=old_values,
        new_values={
            "professional_id": str(target_professional_id),
            "service_id": str(target_service_id),
            "start_at": target_start_at.isoformat(),
            "price": str(target_price),
            "duration_minutes": str(target_duration),
            "reason": data.reason,
            "change_type": change_types or ["no_op"],
        },
    )
    if any_forced:
        _audit_force_overlap(
            session, actor, appointment_id,
            [
                _ItemSnapshot(
                    professional_id=target_professional_id, service_id=target_service_id,
                    start_at=target_start_at, end_at=target_end_at, duration_minutes=target_duration,
                    price=target_price, has_conflict=True,
                    conflict_reason=conflict_reason, conflict_message=conflict_message,
                )
            ],
        )

    return _reload(session, organization_id, appointment_id)


def add_appointment_item(
    session: Session, actor: ActorContext, appointment_id: uuid.UUID, data: AppointmentItemAdd
) -> Appointment:
    """`POST /appointments/{id}/items` (Etapa "Múltiplos serviços por
    atendimento") — adiciona UM `AppointmentItem` a uma reserva JÁ
    EXISTENTE. Reaproveita `_build_item_snapshot` (MESMA validação de
    catálogo/jornada/bloqueio/conflito de `create_appointment`, nunca
    uma segunda regra de disponibilidade) só pro item novo — os itens
    ATUAIS nunca são tocados, nunca passam por `delete_for_appointment`
    (item explícito do pedido: "nunca usar replace_appointment/
    delete_for_appointment para isso" — evita o `IntegrityError` de
    `OrderItem.appointment_item_id` RESTRICT quando já existe uma
    Comanda linkada a algum item anterior).

    Se existir uma Comanda ATIVA `OPEN` pra este agendamento, o novo
    item vira automaticamente um `OrderItem` novo NELA (nunca cria uma
    segunda Comanda) — mesmo raciocínio de granularidade de
    `create_order` (1 OrderItem por serviço/profissional). Se a Comanda
    já está `CLOSED`, o item é adicionado só na Agenda — a Comanda
    fechada continua congelada, exatamente como qualquer edição pós-
    fechamento (adicionar não é diferente de editar preço nesse
    sentido: precisa reabrir a comanda pra refletir lá, mesma regra já
    usada em `update_appointment_item`)."""
    organization_id = actor.organization_id
    appointment = get_appointment(session, actor, appointment_id)

    effective_force_overlap = _resolve_force_overlap(actor, data.force_overlap)

    existing_snapshots = [
        _ItemSnapshot(
            professional_id=i.professional_id, service_id=i.service_id, start_at=i.start_at, end_at=i.end_at,
            duration_minutes=i.duration_minutes, price=i.price, has_conflict=False,
        )
        for i in appointment.items
    ]
    snapshot = _build_item_snapshot(
        session, organization_id, appointment.branch_id, data,
        exclude_appointment_id=appointment_id, siblings=existing_snapshots,
        force_overlap=effective_force_overlap,
    )
    _assert_can_edit(actor, {snapshot.professional_id})
    any_forced = _apply_conflict_policy([snapshot], effective_force_overlap)
    _maybe_allow_overlap(session, any_forced)

    service = service_repo.get(session, organization_id, snapshot.service_id)
    professional = professional_repo.get(session, organization_id, snapshot.professional_id)
    new_item = appointment_item_repo.create(
        session,
        organization_id,
        appointment_id=appointment_id,
        service_id=snapshot.service_id,
        professional_id=snapshot.professional_id,
        start_at=snapshot.start_at,
        end_at=snapshot.end_at,
        duration_minutes=snapshot.duration_minutes,
        price=snapshot.price,
    )
    appointment.updated_by = actor.user_id
    session.flush()  # dispara o trigger recalc_appointment_bounds (migration 0006)

    audit_log_repo.create(
        session, organization_id=organization_id, user_id=actor.user_id, entity_type="appointment_item",
        entity_id=new_item.id, action=AuditAction.CREATE,
        new_values={
            "appointment_id": str(appointment_id), "professional_id": str(snapshot.professional_id),
            "service_id": str(snapshot.service_id), "start_at": snapshot.start_at.isoformat(),
            "price": str(snapshot.price), "duration_minutes": str(snapshot.duration_minutes),
            "change_type": "item_added",
        },
    )
    if any_forced:
        _audit_force_overlap(session, actor, appointment_id, [snapshot])

    # Comanda ABERTA linkada? O novo serviço vira um OrderItem novo na
    # MESMA comanda — nunca uma segunda comanda pro mesmo agendamento
    # (mesma unicidade de sempre, `uq_orders_appointment_id_active`).
    # Comanda `CLOSED` ou inexistente: o item fica só na Agenda por
    # enquanto, igual a qualquer edição pós-fechamento.
    order = order_repo.get_by_appointment(session, organization_id, appointment_id)
    if order is not None and order.status == OrderStatus.OPEN:
        order_item_repo.create(
            session,
            organization_id,
            order_id=order.id,
            appointment_item_id=new_item.id,
            service_id=snapshot.service_id,
            professional_id=snapshot.professional_id,
            duration_minutes=snapshot.duration_minutes,
            price=snapshot.price,
            service_name=service.name if service is not None else "Serviço removido",
            professional_name=professional.name if professional is not None else "Profissional removido",
        )
        session.flush()
        audit_log_repo.create(
            session, organization_id=organization_id, user_id=actor.user_id, entity_type="order",
            entity_id=order.id, action=AuditAction.UPDATE,
            new_values={
                "change_type": "item_added_from_appointment", "appointment_item_id": str(new_item.id),
                "service_id": str(snapshot.service_id), "professional_id": str(snapshot.professional_id),
                "price": str(snapshot.price),
            },
        )

    return _reload(session, organization_id, appointment_id)


# ---------------------------------------------------------------------------
# Etapa N5 — Cancelamento e Reagendamento pelo CLIENTE (área pública "Meus
# Agendamentos"). Nenhum motor novo: reusa a MESMA validação de
# jornada/bloqueio/conflito (`_assert_within_working_hours`/
# `_assert_no_schedule_block`/`appointment_item_repo.list_conflicts`) e a
# MESMA máquina de estados (`appointment_state_machine`) já usadas pela
# Agenda interna. `ActorContext` não existe aqui (não há login de staff)
# — a autorização vem inteiramente de `CustomerAccountLink`, nunca de um
# `appointment_id` isolado sem dono verificado.
# ---------------------------------------------------------------------------


def get_own_appointment_for_customer(
    session: Session, organization_id: uuid.UUID, account_id: uuid.UUID, appointment_id: uuid.UUID
) -> Appointment:
    """Resolve o `Appointment` só se ele pertencer ao `Client` vinculado
    a ESTA `CustomerAccount` NESTA organização (`CustomerAccountLink`,
    mesmo padrão de `services/customer_accounts.py::list_my_appointments`
    — nunca aceitar `appointment_id` sem essa verificação). Sempre 404
    (nunca 403) quando não pertence — não revela se o agendamento existe
    pra outra cliente."""
    link = customer_account_repo.get_link(session, account_id, organization_id)
    if link is None:
        raise NotFoundError("Agendamento não encontrado.")
    appointment = appointment_repo.get(session, organization_id, appointment_id)
    if appointment is None or appointment.client_id != link.client_id:
        raise NotFoundError("Agendamento não encontrado.")
    return appointment


def cancel_by_customer(
    session: Session,
    organization: Organization,
    account_id: uuid.UUID,
    appointment_id: uuid.UUID,
    *,
    reason: str | None,
) -> Appointment:
    organization_id = organization.id
    appointment = get_own_appointment_for_customer(session, organization_id, account_id, appointment_id)

    if not organization.online_cancel_enabled:
        raise ValidationDomainError("Cancelamento online não está disponível para este estabelecimento.")
    assert_cancellable(appointment.status)
    assert_online_change_window(organization, appointment.starts_at)

    old_status = appointment.status
    appointment.status = AppointmentStatus.CANCELLED
    session.flush()

    audit_log_repo.create(
        session, organization_id=organization_id, user_id=None, entity_type="appointment",
        entity_id=appointment_id, action=AuditAction.UPDATE,
        old_values={"status": old_status.value},
        new_values={
            "status": AppointmentStatus.CANCELLED.value, "change_type": "cancel_by_customer",
            "customer_account_id": str(account_id), "reason": reason,
        },
    )
    client_recovery_service.reopen_cycle_if_linked_appointment_cancelled(session, organization_id, appointment_id)
    return _reload(session, organization_id, appointment_id)


def _validate_reschedule_slot(
    session: Session,
    organization_id: uuid.UUID,
    branch_id: uuid.UUID,
    appointment_id: uuid.UUID,
    *,
    professional_id: uuid.UUID,
    start_at: datetime,
    end_at: datetime,
) -> None:
    """Reagendamento troca só DATA/HORÁRIO — serviço, profissional,
    duração e preço continuam exatamente os do item original (item
    explícito do pedido: "permanecem intactos"). Por isso reusa só a
    validação de DISPONIBILIDADE (jornada + bloqueio + conflito — as
    MESMAS funções de `_build_item_snapshot`, nunca uma segunda lógica
    de agenda), sem recalcular preço/duração do catálogo — o catálogo
    pode ter mudado desde a reserva original, mas isso nunca pode
    alterar silenciosamente o que a cliente já contratou.
    `exclude_appointment_id=appointment_id` garante que o PRÓPRIO
    horário atual do agendamento nunca conta como conflito contra ele
    mesmo (item explícito do pedido)."""
    professional = professional_repo.get(session, organization_id, professional_id)
    professional_name = professional.name if professional else "O profissional"
    _assert_within_working_hours(
        session, organization_id, branch_id, professional_id, professional_name, start_at, end_at
    )
    _assert_no_schedule_block(session, organization_id, branch_id, professional_id, start_at, end_at)
    conflicts = appointment_item_repo.list_conflicts(
        session, organization_id, professional_id=professional_id, start_at=start_at, end_at=end_at,
        exclude_appointment_id=appointment_id,
    )
    if conflicts:
        # Bug real corrigido: mesma razão das outras mensagens de
        # conflito neste arquivo — sem ISO cru, a cliente já está
        # olhando pro horário que acabou de escolher no reagendamento.
        raise ConflictError(
            "Este horário acabou de ficar indisponível. Escolha outro horário.", {"reason": "conflict"}
        )


def reschedule_by_customer(
    session: Session,
    organization: Organization,
    account_id: uuid.UUID,
    appointment_id: uuid.UUID,
    new_start_at: datetime,
) -> Appointment:
    """Item 9 do pedido (concorrência): esta função SEMPRE revalida
    disponibilidade no momento da confirmação (`_validate_reschedule_slot`,
    dentro da mesma transação da request) — nunca confia no horário que
    estava livre quando a tela de horários foi carregada. Se outra
    pessoa ocupou o slot nesse meio-tempo, `ConflictError` (409) aqui."""
    organization_id = organization.id
    appointment = get_own_appointment_for_customer(session, organization_id, account_id, appointment_id)

    if not organization.online_reschedule_enabled:
        raise ValidationDomainError("Reagendamento online não está disponível para este estabelecimento.")
    assert_reschedulable(appointment.status)
    if len(appointment.items) != 1:
        raise ValidationDomainError(
            "Este agendamento tem mais de um serviço e não pode ser reagendado pelo autoatendimento — "
            "entre em contato com o estabelecimento."
        )
    item = appointment.items[0]
    # Antecedência mínima é checada contra o horário ATUAL do
    # agendamento (a coisa que está sendo alterada) — checagem SEPARADA
    # da antecedência do NOVO horário (abaixo), que é a mesma regra que
    # qualquer reserva online nova precisa cumprir.
    assert_online_change_window(organization, item.start_at)
    # Profissional não muda no reagendamento (serviço/profissional/preço
    # permanecem intactos, ver docstring de `_validate_reschedule_slot`)
    # — aplica o override individual DELE no novo horário, nunca só o
    # padrão da organização.
    professional = professional_repo.get(session, organization_id, item.professional_id)
    _assert_online_booking_lead_time(organization, new_start_at, professional)

    new_end_at = new_start_at + timedelta(minutes=item.duration_minutes)
    _validate_reschedule_slot(
        session, organization_id, appointment.branch_id, appointment.id,
        professional_id=item.professional_id, start_at=new_start_at, end_at=new_end_at,
    )

    old_start_at, old_end_at = item.start_at, item.end_at
    item.start_at = new_start_at
    item.end_at = new_end_at
    session.flush()  # dispara o trigger recalc_appointment_bounds (migration 0006)

    audit_log_repo.create(
        session, organization_id=organization_id, user_id=None, entity_type="appointment",
        entity_id=appointment.id, action=AuditAction.UPDATE,
        old_values={"start_at": old_start_at.isoformat(), "end_at": old_end_at.isoformat()},
        new_values={
            "start_at": new_start_at.isoformat(), "end_at": new_end_at.isoformat(),
            "change_type": "reschedule_by_customer", "customer_account_id": str(account_id),
        },
    )
    return _reload(session, organization_id, appointment.id)
