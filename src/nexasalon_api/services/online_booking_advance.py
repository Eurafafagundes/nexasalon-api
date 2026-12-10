"""Antecedência mínima para NOVOS agendamentos online — leitura/escrita
da tela "Antecedência de agendamento" (Configurações > Agendamento
Online). Ver docstring de `schemas/online_booking_advance.py` pro
porquê deste módulo ser dedicado em vez de estender `services/organizations.py`/
`services/professionals.py`."""
import uuid

from sqlalchemy.orm import Session

from nexasalon_api.core.exceptions import NotFoundError, ValidationDomainError
from nexasalon_api.repositories import organization_repo, professional_repo
from nexasalon_api.schemas.online_booking_advance import (
    OnlineBookingAdvanceRead,
    OnlineBookingAdvanceUpdate,
    ProfessionalAdvanceRead,
)
from nexasalon_api.services.availability import effective_min_advance_hours


def _build_read(session: Session, organization_id: uuid.UUID) -> OnlineBookingAdvanceRead:
    organization = organization_repo.get(session, organization_id)
    if organization is None:
        raise NotFoundError("Organização do contexto atual não encontrada.")
    professionals = professional_repo.list_all(session, organization_id)
    return OnlineBookingAdvanceRead(
        min_advance_hours=organization.online_booking_min_advance_hours,
        professionals=[
            ProfessionalAdvanceRead(
                id=p.id,
                name=p.name,
                photo_url=p.photo_url,
                min_advance_hours_override=p.online_booking_min_advance_hours_override,
                effective_min_advance_hours=effective_min_advance_hours(organization, p),
            )
            for p in professionals
        ],
    )


def get_settings(session: Session, organization_id: uuid.UUID) -> OnlineBookingAdvanceRead:
    return _build_read(session, organization_id)


def update_settings(
    session: Session, organization_id: uuid.UUID, payload: OnlineBookingAdvanceUpdate
) -> OnlineBookingAdvanceRead:
    """Transação única (item explícito do pedido): toda validação roda
    ANTES de qualquer `setattr` — nenhuma mutação acontece até confirmar
    que todo `professional_id` do payload pertence a ESTA organização
    (`professional_repo.list_by_ids` já filtra por `organization_id`,
    então um id de outra organização nunca aparece no resultado, nunca
    sofre bypass por RLS/FK). O commit real só acontece no fim da
    requisição (`api/deps.py::get_db`) — se esta função levantar
    exceção em qualquer ponto, nada do que já foi `setattr`ado chega a
    ser persistido.

    Profissional OMITIDO do payload mantém o override atual intocado —
    a tela sempre reenvia a lista completa de profissionais visíveis
    (mesmo padrão de `BusinessHoursReplaceRequest`, que também substitui
    tudo de uma vez); um profissional novo criado depois do carregamento
    da tela simplesmente não é tocado nesta gravação."""
    organization = organization_repo.get(session, organization_id)
    if organization is None:
        raise NotFoundError("Organização do contexto atual não encontrada.")

    professional_ids = [item.professional_id for item in payload.professional_overrides]
    professionals_by_id = {
        p.id: p for p in professional_repo.list_by_ids(session, organization_id, professional_ids)
    }
    missing = set(professional_ids) - set(professionals_by_id)
    if missing:
        raise ValidationDomainError(
            "Um ou mais profissionais informados não pertencem a esta organização."
        )

    organization.online_booking_min_advance_hours = payload.min_advance_hours
    for item in payload.professional_overrides:
        professionals_by_id[item.professional_id].online_booking_min_advance_hours_override = (
            item.min_advance_hours_override
        )

    organization_repo.save(session, organization)
    for professional in professionals_by_id.values():
        professional_repo.save(session, professional)

    return _build_read(session, organization_id)
