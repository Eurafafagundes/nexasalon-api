import uuid
from datetime import date as date_type
from datetime import datetime, time, timedelta

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from nexasalon_api.api.deps import get_db, require_any_permission
from nexasalon_api.core.actor import ActorContext
from nexasalon_api.core.exceptions import ValidationDomainError
from nexasalon_api.models.enums import AppointmentStatus
from nexasalon_api.repositories import (
    branch_repo,
    client_repo,
    organization_repo,
    working_hours_repo,
)
from nexasalon_api.schemas.agenda import AgendaItemRead, AvailabilityCheckRead, AvailabilitySlotRead
from nexasalon_api.schemas.professional import ProfessionalRead, WorkingHourRead
from nexasalon_api.services import agenda as agenda_service
from nexasalon_api.services import appointments as appointments_service
from nexasalon_api.services import availability as availability_service

router = APIRouter(prefix="/agenda", tags=["agenda"])

# Leitura da agenda: quem tem QUALQUER uma das duas permissions de
# visualização entra na rota — o ESCOPO (só os próprios itens x todos)
# é resolvido dentro de `services/agenda.py`, não aqui.
_view_agenda = require_any_permission("agenda.view_own", "agenda.view_all")
# Consultar disponibilidade é um passo normal de quem VAI criar um
# agendamento — inclui `agenda.create` além das duas de visualização.
_view_availability = require_any_permission("agenda.view_own", "agenda.view_all", "agenda.create")


def _resolve_day_range(
    session: Session, organization_id: uuid.UUID, branch_id: uuid.UUID | None, target_date: date_type
) -> tuple[datetime, datetime]:
    if branch_id is not None and branch_repo.exists(session, organization_id, branch_id):
        tz = availability_service.effective_timezone(session, organization_id, branch_id)
    else:
        organization = organization_repo.get(session, organization_id)
        from zoneinfo import ZoneInfo

        tz = ZoneInfo(organization.timezone)
    start = datetime.combine(target_date, time.min, tzinfo=tz)
    end = start + timedelta(days=1)
    return start, end


def _to_agenda_item_read(item, client_name: str) -> AgendaItemRead:
    return AgendaItemRead(
        id=item.id,
        appointment_id=item.appointment_id,
        branch_id=item.appointment.branch_id,
        client_id=item.appointment.client_id,
        client_name=client_name,
        service_id=item.service_id,
        professional_id=item.professional_id,
        start_at=item.start_at,
        end_at=item.end_at,
        duration_minutes=item.duration_minutes,
        price=item.price,
        status=item.status or item.appointment.status,
        source=item.appointment.source,
    )


@router.get("", response_model=list[AgendaItemRead], summary="Listar agenda (itens de agendamento no período)")
def get_agenda(
    date: date_type | None = Query(None, description="Atalho: dia inteiro, no fuso da unidade/organização."),
    date_from: datetime | None = Query(None),
    date_to: datetime | None = Query(None),
    branch_id: uuid.UUID | None = Query(None),
    professional_id: uuid.UUID | None = Query(None),
    service_id: uuid.UUID | None = Query(None),
    status: AppointmentStatus | None = Query(None),
    session: Session = Depends(get_db),
    actor: ActorContext = Depends(_view_agenda),
) -> list[AgendaItemRead]:
    if date is not None:
        range_start, range_end = _resolve_day_range(session, actor.organization_id, branch_id, date)
    elif date_from is not None and date_to is not None:
        range_start, range_end = date_from, date_to
    else:
        raise ValidationDomainError("Informe 'date', ou o par 'date_from' e 'date_to'.")

    items = agenda_service.list_agenda(
        session, actor, date_from=range_start, date_to=range_end, branch_id=branch_id,
        professional_id=professional_id, service_id=service_id, status=status,
    )
    # Resolve o nome de TODAS as clientes da página numa única consulta
    # em lote (nunca uma query por item) — ver docstring de
    # `client_repo.list_by_ids`.
    client_ids = {item.appointment.client_id for item in items}
    client_names = {c.id: c.name for c in client_repo.list_by_ids(session, actor.organization_id, client_ids)}
    return [
        _to_agenda_item_read(item, client_names.get(item.appointment.client_id, "Cliente"))
        for item in items
    ]


@router.get(
    "/professionals",
    response_model=list[ProfessionalRead],
    summary="Colunas dinâmicas da Agenda principal (profissionais ativos com agenda habilitada)",
)
def get_schedule_columns(
    branch_id: uuid.UUID | None = Query(None),
    session: Session = Depends(get_db),
    actor: ActorContext = Depends(_view_agenda),
) -> list[ProfessionalRead]:
    """Monta a lista de colunas 100% a partir do banco (`is_active` +
    `has_schedule` + `show_on_main_schedule`, ordenado por
    `display_order`) — nunca uma lista fixa. Cadastrar um profissional
    novo e habilitar estas 3 flags é suficiente pra ele aparecer aqui
    sem qualquer alteração de código."""
    professionals = agenda_service.list_schedule_columns(session, actor, branch_id=branch_id)
    return [ProfessionalRead.model_validate(p) for p in professionals]


@router.get(
    "/professionals/working-hours",
    response_model=list[WorkingHourRead],
    summary="Jornadas das colunas visíveis da Agenda em lote",
)
def get_schedule_columns_working_hours(
    branch_id: uuid.UUID | None = Query(None),
    session: Session = Depends(get_db),
    actor: ActorContext = Depends(_view_agenda),
) -> list[WorkingHourRead]:
    professionals = agenda_service.list_schedule_columns(session, actor, branch_id=branch_id)
    rows = working_hours_repo.list_for_professionals(
        session, actor.organization_id, [professional.id for professional in professionals]
    )
    return [WorkingHourRead.model_validate(row) for row in rows]


@router.get(
    "/availability", response_model=list[AvailabilitySlotRead], summary="Horários disponíveis num dia"
)
def get_availability(
    branch_id: uuid.UUID,
    professional_id: uuid.UUID,
    service_id: uuid.UUID,
    date: date_type,
    slot_minutes: int = Query(15, description="Granularidade da grade de horários oferecidos (15 ou 30)."),
    duration_override_minutes: int | None = Query(
        None, gt=0, le=1440,
        description="Recalcula os horários pra uma duração diferente da do catálogo (item \"duração editável por "
        "serviço\" do Novo Agendamento) — omitido/`None` usa a duração efetiva normal do serviço.",
    ),
    session: Session = Depends(get_db),
    actor: ActorContext = Depends(_view_availability),
) -> list[AvailabilitySlotRead]:
    slots = availability_service.compute_availability(
        session, actor.organization_id, branch_id=branch_id, professional_id=professional_id,
        service_id=service_id, target_date=date, slot_minutes=slot_minutes,
        duration_override_minutes=duration_override_minutes,
    )
    return [AvailabilitySlotRead(start_at=s.start_at, end_at=s.end_at) for s in slots]


@router.get(
    "/availability-check",
    response_model=AvailabilityCheckRead,
    summary="Diagnóstico de disponibilidade de um horário específico (motivo estruturado)",
)
def get_availability_check(
    branch_id: uuid.UUID,
    professional_id: uuid.UUID,
    service_id: uuid.UUID,
    start_at: datetime,
    duration_override_minutes: int | None = Query(
        None, gt=0, le=1440,
        description="Mesmo campo de `duration_override` do Novo Agendamento — verifica o horário pra ESTA duração.",
    ),
    session: Session = Depends(get_db),
    actor: ActorContext = Depends(_view_availability),
) -> AvailabilityCheckRead:
    """Item "mensagens específicas de indisponibilidade" — usado pelo
    `TimePicker` só no momento em que um horário JÁ selecionado deixa
    de aparecer na lista de `GET /availability` (nunca chamado pra
    cada slot da lista, um-a-um) — pra descobrir o MOTIVO real
    (jornada da profissional, horário de funcionamento, bloqueio,
    conflito) em vez de uma mensagem genérica. Reaproveita 100% a
    mesma validação de `create_appointment`
    (`services/appointments.py::check_item_availability` ->
    `_build_item_snapshot`), nunca uma segunda regra."""
    result = appointments_service.check_item_availability(
        session, actor.organization_id, branch_id=branch_id, professional_id=professional_id,
        service_id=service_id, start_at=start_at, duration_override=duration_override_minutes,
    )
    return AvailabilityCheckRead(
        available=result.available,
        reason=result.reason,
        message=result.message,
        professional_name=result.professional_name,
        window_end=result.window_end,
        computed_end=result.computed_end,
        duration_minutes=result.duration_minutes,
    )
