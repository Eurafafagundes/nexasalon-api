"""Rotas PÚBLICAS do Agendamento Online (Etapa K) — SEM autenticação,
prefixo `/public/booking/{organization_slug}`. Nenhuma rota aqui usa
`get_current_actor`/`get_db`/`require_permission` — a única dependency é
`get_public_context` (resolve a organização pelo slug, aplica rate
limit, ver `api/deps.py`)."""
import uuid
from datetime import date as date_type

from fastapi import APIRouter, Depends, Query, Request

from nexasalon_api.api.deps import (
    CustomerActor,
    PublicBookingContext,
    get_current_customer,
    get_public_context,
    rate_limit_public_booking_create,
)
from nexasalon_api.core.config import settings
from nexasalon_api.core.exceptions import UnauthorizedError
from nexasalon_api.repositories import (
    branch_repo,
    customer_account_repo,
    professional_repo,
    service_repo,
)
from nexasalon_api.schemas.customer_account import (
    PublicAppointmentCancelRequest,
    PublicAppointmentRescheduleRequest,
    PublicMyAppointmentRead,
)
from nexasalon_api.schemas.public_booking import (
    PublicAvailabilitySlotRead,
    PublicBookingCreate,
    PublicBookingRead,
    PublicOrganizationRead,
    PublicProfessionalRead,
    PublicServiceCategoryRead,
    PublicServiceRead,
)
from nexasalon_api.services import appointments as appointments_service
from nexasalon_api.services import customer_accounts as customer_accounts_service
from nexasalon_api.services import public_booking as public_booking_service
from nexasalon_api.services import public_page_events as public_page_events_service

router = APIRouter(prefix="/public/booking/{organization_slug}", tags=["public-booking"])


def _to_booking_read(session, organization_id: uuid.UUID, appointment) -> PublicBookingRead:
    """Monta a resposta de confirmação (id/status/horário/serviço/
    profissional) — usada por `create_booking` e pelas ações da Etapa
    N5 (`cancel_my_appointment`/`reschedule_my_appointment`), nunca
    reimplementada em cada rota."""
    item = appointment.items[0]
    service = service_repo.get(session, organization_id, item.service_id)
    professional = professional_repo.get(session, organization_id, item.professional_id)
    return PublicBookingRead(
        id=appointment.id,
        status=appointment.status,
        starts_at=appointment.starts_at,
        ends_at=appointment.ends_at,
        service_name=service.name if service is not None else "Serviço",
        professional_name=professional.name if professional is not None else "Profissional",
    )


@router.get("", response_model=PublicOrganizationRead, summary="Dados públicos da organização")
def get_organization(ctx: PublicBookingContext = Depends(get_public_context)) -> PublicOrganizationRead:
    result = PublicOrganizationRead.model_validate(ctx.organization)
    # Use the same first active branch as public availability, even for browsers abroad.
    branches = branch_repo.list_all(ctx.session, ctx.organization.id)
    if branches and branches[0].timezone:
        result.timezone = branches[0].timezone
    return result


@router.get(
    "/categories",
    response_model=list[PublicServiceCategoryRead],
    summary="Categorias com serviços disponíveis online (Categoria → Serviço)",
)
def list_categories(ctx: PublicBookingContext = Depends(get_public_context)) -> list[PublicServiceCategoryRead]:
    categories, has_uncategorized = public_booking_service.list_public_categories(ctx.session, ctx.organization.id)
    result = [PublicServiceCategoryRead.model_validate(c) for c in categories]
    if has_uncategorized:
        result.append(
            PublicServiceCategoryRead(id=None, name="Outros serviços", color=None, display_order=len(result) + 1000)
        )
    return result


@router.get("/services", response_model=list[PublicServiceRead], summary="Serviços habilitados para online")
def list_services(
    category_id: uuid.UUID | None = Query(default=None),
    uncategorized: bool = Query(default=False, description="Filtra pela pseudo-categoria 'Outros serviços'"),
    ctx: PublicBookingContext = Depends(get_public_context),
) -> list[PublicServiceRead]:
    services = public_booking_service.list_public_services(
        ctx.session, ctx.organization.id, category_id=category_id, uncategorized_only=uncategorized
    )
    return [PublicServiceRead.model_validate(s) for s in services]


@router.get(
    "/professionals",
    response_model=list[PublicProfessionalRead],
    summary="Profissionais habilitados para online (opcionalmente filtrado por serviço)",
)
def list_professionals(
    service_id: uuid.UUID | None = Query(default=None),
    ctx: PublicBookingContext = Depends(get_public_context),
) -> list[PublicProfessionalRead]:
    professionals = public_booking_service.list_public_professionals(
        ctx.session, ctx.organization.id, service_id=service_id
    )
    return [PublicProfessionalRead.model_validate(p) for p in professionals]


@router.get(
    "/availability",
    response_model=list[PublicAvailabilitySlotRead],
    summary="Horários disponíveis (professional_id ausente = Qualquer profissional)",
)
def get_availability(
    service_id: uuid.UUID,
    date: date_type,
    professional_id: uuid.UUID | None = Query(default=None),
    ctx: PublicBookingContext = Depends(get_public_context),
) -> list[PublicAvailabilitySlotRead]:
    branch = public_booking_service.get_default_branch(ctx.session, ctx.organization.id)
    slots = public_booking_service.get_public_availability(
        ctx.session,
        ctx.organization.id,
        branch_id=branch.id,
        service_id=service_id,
        professional_id=professional_id,
        target_date=date,
    )
    return [PublicAvailabilitySlotRead(start_at=s.start_at, end_at=s.end_at) for s in slots]


@router.post("", response_model=PublicBookingRead, status_code=201, summary="Confirmar agendamento online")
def create_booking(
    payload: PublicBookingCreate,
    request: Request,
    ctx: PublicBookingContext = Depends(get_public_context),
    customer: CustomerActor = Depends(get_current_customer),
) -> PublicBookingRead:
    """Etapa L, Blocos 4/5/8/11 — "Identificação" agora é um GATE de
    autenticação: só uma `CustomerAccount` válida (Bloco 9) confirma um
    agendamento, nunca mais um nome/telefone soltos no corpo da
    requisição (ver docstring de `PublicBookingCreate`). O `Client`
    usado é sempre resolvido/reaproveitado pela mesma conta na mesma
    organização (Bloco 8) — nunca um cadastro novo a cada reserva."""
    rate_limit_public_booking_create(request)
    account = customer_account_repo.get(ctx.session, customer.customer_account_id)
    if account is None or not account.is_active:
        raise UnauthorizedError("Conta inválida ou inativa.")

    client_id = customer_accounts_service.resolve_client_for_customer_account(
        ctx.session, ctx.organization, account
    )
    # Bloco 11 — anti-fake: teto de agendamentos FUTUROS ativos por
    # conta, checado ANTES de tentar reservar (nunca depois — não faz
    # sentido gastar o trabalho de resolver profissional/conflito só
    # pra rejeitar no fim).
    customer_accounts_service.assert_can_book_more(
        ctx.session,
        ctx.organization.id,
        client_id,
        limit=settings.max_active_future_appointments_per_customer,
    )

    branch = public_booking_service.get_default_branch(ctx.session, ctx.organization.id)
    appointment = appointments_service.create_public_appointment_for_customer(
        ctx.session,
        ctx.organization,
        branch_id=branch.id,
        professional_id=payload.professional_id,
        service_id=payload.service_id,
        start_at=payload.start_at,
        client_id=client_id,
    )
    # NexaLink — atribuição opcional, NUNCA bloqueia/afeta a criação do
    # agendamento em si (token ausente/inválido só não gera o evento de
    # conversão; ver `services/public_page_events.py::
    # record_booking_completed`, que valida o token antes de aceitar).
    public_page_events_service.record_booking_completed(
        ctx.session, ctx.organization.id, appointment.id, payload.attribution_token
    )
    # Item 3 da Etapa M — tela "Agendamento confirmado!" mostra
    # serviço/profissional de verdade, inclusive quando a cliente
    # escolheu "Qualquer profissional" (resolvido dentro do service
    # acima, não no payload) — resolve pelo item real gravado.
    return _to_booking_read(ctx.session, ctx.organization.id, appointment)


@router.get(
    "/me/appointments",
    response_model=list[PublicMyAppointmentRead],
    summary="Meus agendamentos (Bloco 10) — só os da CustomerAccount autenticada, nesta organização",
)
def list_my_appointments(
    ctx: PublicBookingContext = Depends(get_public_context),
    customer: CustomerActor = Depends(get_current_customer),
) -> list[PublicMyAppointmentRead]:
    account = customer_account_repo.get(ctx.session, customer.customer_account_id)
    if account is None or not account.is_active:
        raise UnauthorizedError("Conta inválida ou inativa.")
    return customer_accounts_service.list_my_appointments(ctx.session, ctx.organization, account)


@router.post(
    "/me/appointments/{appointment_id}/cancel",
    response_model=PublicBookingRead,
    summary="Etapa N5 — cancelar um agendamento próprio (autoatendimento)",
)
def cancel_my_appointment(
    appointment_id: uuid.UUID,
    payload: PublicAppointmentCancelRequest,
    ctx: PublicBookingContext = Depends(get_public_context),
    customer: CustomerActor = Depends(get_current_customer),
) -> PublicBookingRead:
    account = customer_account_repo.get(ctx.session, customer.customer_account_id)
    if account is None or not account.is_active:
        raise UnauthorizedError("Conta inválida ou inativa.")
    appointment = appointments_service.cancel_by_customer(
        ctx.session, ctx.organization, account.id, appointment_id, reason=payload.reason
    )
    return _to_booking_read(ctx.session, ctx.organization.id, appointment)


@router.patch(
    "/me/appointments/{appointment_id}/reschedule",
    response_model=PublicBookingRead,
    summary="Etapa N5 — reagendar (só data/horário) um agendamento próprio",
)
def reschedule_my_appointment(
    appointment_id: uuid.UUID,
    payload: PublicAppointmentRescheduleRequest,
    ctx: PublicBookingContext = Depends(get_public_context),
    customer: CustomerActor = Depends(get_current_customer),
) -> PublicBookingRead:
    account = customer_account_repo.get(ctx.session, customer.customer_account_id)
    if account is None or not account.is_active:
        raise UnauthorizedError("Conta inválida ou inativa.")
    appointment = appointments_service.reschedule_by_customer(
        ctx.session, ctx.organization, account.id, appointment_id, payload.start_at
    )
    return _to_booking_read(ctx.session, ctx.organization.id, appointment)


@router.get(
    "/me/appointments/{appointment_id}/availability",
    response_model=list[PublicAvailabilitySlotRead],
    summary="Etapa N5 — horários disponíveis pra reagendar UM agendamento próprio",
)
def get_my_appointment_availability(
    appointment_id: uuid.UUID,
    date: date_type,
    ctx: PublicBookingContext = Depends(get_public_context),
    customer: CustomerActor = Depends(get_current_customer),
) -> list[PublicAvailabilitySlotRead]:
    """Nunca recebe `service_id`/`professional_id`/`branch_id` do
    frontend (evita expor esses IDs internos na listagem de "Meus
    agendamentos" só pra poder montar esta chamada) — resolve tudo a
    partir do PRÓPRIO agendamento, já com ownership verificado."""
    account = customer_account_repo.get(ctx.session, customer.customer_account_id)
    if account is None or not account.is_active:
        raise UnauthorizedError("Conta inválida ou inativa.")
    appointment = appointments_service.get_own_appointment_for_customer(
        ctx.session, ctx.organization.id, account.id, appointment_id
    )
    item = appointment.items[0]
    slots = public_booking_service.get_public_availability(
        ctx.session,
        ctx.organization.id,
        branch_id=appointment.branch_id,
        service_id=item.service_id,
        professional_id=item.professional_id,
        target_date=date,
    )
    return [PublicAvailabilitySlotRead(start_at=s.start_at, end_at=s.end_at) for s in slots]
