import uuid

from fastapi import APIRouter, Depends, status
from sqlalchemy.orm import Session

from nexasalon_api.api.deps import get_db, require_any_permission, require_permission
from nexasalon_api.core.actor import ActorContext
from nexasalon_api.repositories import client_repo
from nexasalon_api.schemas.appointment import (
    AppointmentCreate,
    AppointmentCustomStatusAssign,
    AppointmentItemAdd,
    AppointmentItemUpdate,
    AppointmentNotesUpdate,
    AppointmentRead,
    AppointmentRelatedRead,
    AppointmentReplace,
    AppointmentStatusUpdate,
)
from nexasalon_api.services import appointments as appointments_service

router = APIRouter(prefix="/appointments", tags=["appointments"])

_create = require_permission("agenda.create")
_edit = require_permission("agenda.edit")
_cancel = require_permission("agenda.cancel")
_view = require_any_permission("agenda.view_own", "agenda.view_all")


def _to_appointment_read(session: Session, actor: ActorContext, appointment) -> AppointmentRead:
    """Preenche `client_name` a partir de `Client.name` (nunca mascarado
    — ver `core/client_privacy.py`), guardado só pela mesma permissão de
    agenda que já protege a rota, nunca `clients.view`/`clients.lookup`."""
    client = client_repo.get(session, actor.organization_id, appointment.client_id)
    return AppointmentRead.model_validate(appointment).model_copy(
        update={"client_name": client.name if client is not None else "Cliente"}
    )


@router.post("", response_model=AppointmentRead, status_code=status.HTTP_201_CREATED, summary="Criar agendamento")
def create_appointment(
    payload: AppointmentCreate,
    session: Session = Depends(get_db),
    actor: ActorContext = Depends(_create),
) -> AppointmentRead:
    appointment = appointments_service.create_appointment(session, actor, payload)
    return _to_appointment_read(session, actor, appointment)


@router.get("/{appointment_id}", response_model=AppointmentRead, summary="Detalhar agendamento")
def get_appointment(
    appointment_id: uuid.UUID,
    session: Session = Depends(get_db),
    actor: ActorContext = Depends(_view),
) -> AppointmentRead:
    appointment = appointments_service.get_appointment(session, actor, appointment_id)
    return _to_appointment_read(session, actor, appointment)


@router.put("/{appointment_id}", response_model=AppointmentRead, summary="Editar agendamento (substitui itens)")
def replace_appointment(
    appointment_id: uuid.UUID,
    payload: AppointmentReplace,
    session: Session = Depends(get_db),
    actor: ActorContext = Depends(_edit),
) -> AppointmentRead:
    appointment = appointments_service.replace_appointment(session, actor, appointment_id, payload)
    return _to_appointment_read(session, actor, appointment)


@router.patch(
    "/{appointment_id}/items/{item_id}",
    response_model=AppointmentRead,
    summary="Editar serviço/preço/duração/profissional/horário de UM item (drawer da Agenda + drag-and-drop)",
)
def update_appointment_item(
    appointment_id: uuid.UUID,
    item_id: uuid.UUID,
    payload: AppointmentItemUpdate,
    session: Session = Depends(get_db),
    actor: ActorContext = Depends(_edit),
) -> AppointmentRead:
    appointment = appointments_service.update_appointment_item(session, actor, appointment_id, item_id, payload)
    return _to_appointment_read(session, actor, appointment)


@router.post(
    "/{appointment_id}/items",
    response_model=AppointmentRead,
    status_code=status.HTTP_201_CREATED,
    summary="Adicionar um novo serviço a um agendamento já existente (sem tocar nos itens atuais)",
)
def add_appointment_item(
    appointment_id: uuid.UUID,
    payload: AppointmentItemAdd,
    session: Session = Depends(get_db),
    actor: ActorContext = Depends(_edit),
) -> AppointmentRead:
    appointment = appointments_service.add_appointment_item(session, actor, appointment_id, payload)
    return _to_appointment_read(session, actor, appointment)


@router.get(
    "/{appointment_id}/related",
    response_model=AppointmentRelatedRead,
    summary="Agendamentos relacionados (mesma cliente, mesmo dia) — Etapa I",
)
def get_related_appointments(
    appointment_id: uuid.UUID,
    session: Session = Depends(get_db),
    actor: ActorContext = Depends(_view),
) -> AppointmentRelatedRead:
    appointment = appointments_service.get_appointment(session, actor, appointment_id)
    related = appointments_service.get_related_appointments(session, actor, appointment_id)
    client = client_repo.get(session, actor.organization_id, appointment.client_id)
    client_name = client.name if client is not None else "Cliente"
    return AppointmentRelatedRead(
        client_name=client_name,
        # Mesma cliente em todos os itens, por definição desta rota
        # ("mesma cliente, mesmo dia") — reaproveita o `client` já
        # buscado acima, nunca uma query por item relacionado.
        related=[
            AppointmentRead.model_validate(a).model_copy(update={"client_name": client_name}) for a in related
        ],
    )


@router.patch(
    "/{appointment_id}/notes",
    response_model=AppointmentRead,
    summary="Editar pontualmente a observação da visita (Appointment.notes) — antes da Comanda existir",
)
def update_appointment_notes(
    appointment_id: uuid.UUID,
    payload: AppointmentNotesUpdate,
    session: Session = Depends(get_db),
    actor: ActorContext = Depends(_edit),
) -> AppointmentRead:
    appointment = appointments_service.update_notes(
        session, actor, appointment_id, payload.notes, payload.expected_notes_version
    )
    return _to_appointment_read(session, actor, appointment)


@router.patch(
    "/{appointment_id}/status", response_model=AppointmentRead, summary="Mudar status do agendamento"
)
def update_status(
    appointment_id: uuid.UUID,
    payload: AppointmentStatusUpdate,
    session: Session = Depends(get_db),
    actor: ActorContext = Depends(_edit),
) -> AppointmentRead:
    appointment = appointments_service.update_status(
        session, actor, appointment_id, payload.status, scope=payload.scope
    )
    return _to_appointment_read(session, actor, appointment)


@router.patch(
    "/{appointment_id}/custom-status", response_model=AppointmentRead,
    summary="Atribuir/trocar/remover status personalizado do agendamento",
)
def set_appointment_custom_status(
    appointment_id: uuid.UUID,
    payload: AppointmentCustomStatusAssign,
    session: Session = Depends(get_db),
    actor: ActorContext = Depends(_edit),
) -> AppointmentRead:
    appointment = appointments_service.set_custom_status(
        session, actor, appointment_id, payload.custom_status_id
    )
    return _to_appointment_read(session, actor, appointment)


@router.post("/{appointment_id}/cancel", response_model=AppointmentRead, summary="Cancelar agendamento")
def cancel_appointment(
    appointment_id: uuid.UUID,
    session: Session = Depends(get_db),
    actor: ActorContext = Depends(_cancel),
) -> AppointmentRead:
    appointment = appointments_service.cancel_appointment(session, actor, appointment_id)
    return _to_appointment_read(session, actor, appointment)
