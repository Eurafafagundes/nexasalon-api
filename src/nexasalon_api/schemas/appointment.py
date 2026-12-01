import uuid
from datetime import datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from nexasalon_api.models.enums import AppointmentSource, AppointmentStatus


class AppointmentItemCreate(BaseModel):
    """Entrada do cliente por item: profissional, serviço, início e
    (opcionais) `price_override`/`duration_override`. Fim continua
    SEMPRE calculado no servidor (nunca aceito do cliente) — a partir da
    duração efetiva, catálogo ou `duration_override`. `price_override` e
    `duration_override` são as ÚNICAS exceções deliberadas — evolução do
    Novo Agendamento, itens "valor editável por serviço" e "duração
    editável por serviço": quando informados, substituem o preço/duração
    efetivos do catálogo (`Service.default_price`/`default_duration_minutes`
    ou `ProfessionalService.price_override`/`duration_override_minutes`)
    SÓ para este item, sem escrever de volta em nenhum dos dois. Mesmo
    desenho de `OrderItem.price`/`duration_minutes` (camada 3 da cadeia,
    ver docstring de `models/order.py`) e o MESMO campo/validação já
    usados por `AppointmentItemUpdate.duration_override` (edição pós-
    criação) — reaproveita o padrão de snapshot já existente, não cria
    um valor "duplicado" novo. A duração efetiva (override ou catálogo)
    continua 100% validada contra jornada/horário de funcionamento/
    bloqueio/conflito no servidor — um `duration_override` que ainda
    ultrapasse a jornada é recusado do mesmo jeito que a duração padrão
    seria."""

    professional_id: uuid.UUID
    service_id: uuid.UUID
    start_at: datetime
    price_override: Decimal | None = Field(default=None, ge=0, max_digits=10, decimal_places=2)
    duration_override: int | None = Field(default=None, gt=0, le=1440)

    @field_validator("start_at")
    @classmethod
    def _require_tz(cls, value: datetime) -> datetime:
        if value.tzinfo is None:
            raise ValueError("start_at deve incluir informação de fuso horário (ISO 8601 com offset).")
        return value


class AppointmentCreate(BaseModel):
    branch_id: uuid.UUID
    client_id: uuid.UUID
    notes: str | None = Field(default=None, max_length=255)
    items: list[AppointmentItemCreate] = Field(min_length=1)
    force_overlap: bool = False
    # Encaixe (migration 0016) — característica do agendamento,
    # independente de `status` (ver docstring de `models/appointment.py`).
    # NÃO pula nenhuma validação de disponibilidade nesta versão.
    fit_in: bool = False


class AppointmentItemAdd(AppointmentItemCreate):
    """`POST /appointments/{id}/items` (Etapa "Múltiplos serviços por
    atendimento") — adiciona UM serviço a uma reserva JÁ EXISTENTE, sem
    tocar nos itens atuais (nunca passa por `delete_for_appointment`/
    `replace_appointment` — item explícito "nunca usar replace para
    isso", necessário porque um item já pode ter `OrderItem` linkado,
    `ondelete=RESTRICT`). Mesmos campos de `AppointmentItemCreate`
    (profissional, serviço, início, price_override/duration_override
    opcionais) + `force_overlap`, mesmo padrão de `AppointmentCreate`."""

    force_overlap: bool = False


class AppointmentReplace(AppointmentCreate):
    """PUT — substitui a reserva inteira (unidade, cliente, notas e TODOS
    os itens). Semântica idempotente, igual a `WorkingHoursReplaceRequest`."""


class AppointmentCustomStatusAssign(BaseModel):
    """`PATCH /appointments/{id}/custom-status` — `None` remove a
    etiqueta do agendamento (nunca é o mesmo que "sem etiqueta nenhuma
    ainda existir", só desassocia). Ortogonal a `AppointmentStatusUpdate`
    — nunca muda `Appointment.status`."""

    custom_status_id: uuid.UUID | None = None


class AppointmentNotesUpdate(BaseModel):
    """`PATCH /appointments/{id}/notes` — edição PONTUAL da observação
    da visita, criada especificamente pra permitir registrar essa
    observação ANTES da Comanda existir (quando ela existe,
    `Order.observation` já tem seu próprio endpoint dedicado,
    `PATCH /orders/{id}/observation`, nunca este). Deliberadamente NÃO
    reaproveita `AppointmentReplace` (PUT completo, que exige
    revalidar branch/cliente/TODOS os itens/disponibilidade — desenhado
    pro fluxo de Reagendar, não pra uma edição pontual de texto livre).
    `notes=""` (ou só espaços) limpa a observação — mesmo tratamento
    dado a `Order.observation`.

    `expected_notes_version` OBRIGATÓRIO (migration 0058, central de
    observações do cliente) — mesmo padrão de concorrência otimista de
    `OrderObservationUpdate.expected_observation_version`: o service
    recusa com 409 se não bater com `Appointment.notes_version` atual."""

    notes: str = Field(default="", max_length=255)
    expected_notes_version: int = Field(ge=0)


class AppointmentStatusUpdate(BaseModel):
    status: AppointmentStatus
    # Etapa I, item "Alteração de status" — quando existem outros
    # agendamentos relacionados (mesma cliente, mesmo dia), o frontend
    # oferece "Somente este atendimento" (padrão) vs. "Todos os
    # atendimentos de [cliente] hoje". Nunca pergunta quando só existe
    # um atendimento (ver `GET /appointments/{id}/related`).
    scope: Literal["only_this", "all_related"] = "only_this"


class AppointmentItemUpdate(BaseModel):
    """PATCH parcial de UM item já existente (Etapa F — item "editar
    valor e duração no agendamento" + "drag and drop"). Diferente do PUT
    `AppointmentReplace` (que apaga e recria TODOS os itens), esta edita
    o `AppointmentItem` EM PLACE — necessário porque, uma vez que existe
    uma Comanda aberta linkada (`OrderItem.appointment_item_id`,
    `ondelete=RESTRICT`), apagar o item quebraria essa referência.

    Cada campo é opcional e `None` significa "não mexer neste campo"
    (diferente de `AppointmentItemCreate.price_override`, onde `None`
    significa "usar o preço do catálogo" — schemas diferentes de
    propósito, para não colidir as duas semânticas). Serve tanto pra:

      - editar preço/duração no drawer da Agenda (`price_override`
        e/ou `duration_override`, com `reason` obrigatório quando o
        preço muda de fato — `services/appointments.py::
        update_appointment_item` valida isso, nunca só o frontend);
      - mover pelo drag-and-drop (`professional_id` e/ou `start_at`);
      - trocar o SERVIÇO do item (`service_id` — Etapa "Editar serviço
        do item"): revalida vínculo `ProfessionalService` ativo com o
        profissional (atual ou novo, se os dois vierem juntos),
        recusado se a Comanda linkada já estiver `CLOSED` (mesma trava
        de `price_override`, nunca uma alteração financeira silenciosa
        depois do fechamento) — preço/duração do catálogo NUNCA são
        recalculados sozinhos quando só o serviço muda; use
        `price_override`/`duration_override` juntos se o valor também
        precisar mudar.

    Pelo menos um campo precisa vir preenchido."""

    professional_id: uuid.UUID | None = None
    service_id: uuid.UUID | None = None
    start_at: datetime | None = None
    price_override: Decimal | None = Field(default=None, ge=0, max_digits=10, decimal_places=2)
    duration_override: int | None = Field(default=None, gt=0, le=1440)
    reason: str | None = Field(default=None, max_length=255)
    force_overlap: bool = False

    @field_validator("start_at")
    @classmethod
    def _require_tz(cls, value: datetime | None) -> datetime | None:
        if value is not None and value.tzinfo is None:
            raise ValueError("start_at deve incluir informação de fuso horário (ISO 8601 com offset).")
        return value

    @model_validator(mode="after")
    def _check_at_least_one_field(self) -> "AppointmentItemUpdate":
        if all(
            f is None
            for f in (self.professional_id, self.service_id, self.start_at, self.price_override, self.duration_override)
        ):
            raise ValueError(
                "Informe ao menos um campo para editar (professional_id, service_id, start_at, "
                "price_override ou duration_override)."
            )
        return self


class AppointmentItemRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    service_id: uuid.UUID
    professional_id: uuid.UUID
    start_at: datetime
    end_at: datetime
    duration_minutes: int
    price: Decimal
    status: AppointmentStatus | None


class AppointmentRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    organization_id: uuid.UUID
    branch_id: uuid.UUID
    client_id: uuid.UUID
    # Rodada "Nome da cliente na Agenda": não existe como atributo do
    # `Appointment` ORM (por isso o default) — sempre preenchido
    # explicitamente via `.model_copy(update={...})` em `api/v1/
    # appointments.py::_to_appointment_read`, nunca mascarado (ver
    # `core/client_privacy.py`, que nunca mascara `name`).
    client_name: str = "Cliente"
    status: AppointmentStatus
    source: AppointmentSource
    notes: str | None
    notes_version: int
    notes_updated_at: datetime | None
    notes_updated_by_name: str | None
    fit_in: bool
    starts_at: datetime | None
    ends_at: datetime | None
    custom_status_id: uuid.UUID | None
    created_at: datetime
    updated_at: datetime
    items: list[AppointmentItemRead]


class AppointmentRelatedRead(BaseModel):
    """`GET /appointments/{id}/related` (Etapa I, item "Alteração de
    status") — `related` nunca inclui o próprio agendamento consultado.
    O frontend só oferece o diálogo "Somente este / Todos os
    atendimentos de X hoje" quando `related` não está vazio."""

    model_config = ConfigDict(from_attributes=False)

    client_name: str
    related: list[AppointmentRead]
