import uuid
from datetime import datetime

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from nexasalon_api.api.deps import get_db, require_permission
from nexasalon_api.core.actor import ActorContext
from nexasalon_api.core.exceptions import NotFoundError
from nexasalon_api.models.appointment import Appointment
from nexasalon_api.models.enums import OrderStatus
from nexasalon_api.schemas.order import (
    ConsolidatedOrderClose,
    OrderCancel,
    OrderClose,
    OrderConsumptionCorrection,
    OrderCreate,
    OrderItemBenefitUpdate,
    OrderItemUpdate,
    OrderObservationUpdate,
    OrderProductItemCreate,
    OrderProductItemUpdate,
    OrderRead,
    OrderReceiptRead,
    OrderRelatedRead,
    OrderReopen,
)
from nexasalon_api.services import appointments as appointments_service
from nexasalon_api.services import orders as orders_service

router = APIRouter(prefix="/orders", tags=["orders"])

_view = require_permission("orders.view")
_manage = require_permission("orders.manage")
_edit_price = require_permission("orders.edit_price")
# Decisão de produto (3 níveis de acesso a Comandas — "Visualizar" /
# "Criar e editar" / "Finalizar comandas e pagamentos"): finalizar é
# de novo PERMISSION-based, reaproveitando `payments.register`
# (migration 0013 — já concedida por padrão a OWNER/ADMIN/RECEPTIONIST,
# mesmo texto "registrar pagamento(s) e fechar a comanda" que se
# precisaria pra uma chave nova; nenhuma duplicação). Reverte a rodada
# anterior (`require_role("OWNER", "RECEPTIONIST")`), que virou role-
# based por engano — o pedido real sempre foi RBAC granular: qualquer
# perfil customizado pode receber "Finalizar" explicitamente (ver
# `ManageAccessDrawer`), não só os dois roles de sistema.
_register_payment = require_permission("payments.register")
_cancel = require_permission("orders.cancel")
# Rodada "Reabertura e Cancelamento de Comandas" — permission SEPARADA
# de `orders.cancel` (migration 0045, só OWNER/ADMIN por padrão):
# reabrir desfaz uma venda já recebida (pagamento/estoque/comissão),
# operação bem mais sensível que cancelar uma comanda ainda sem
# pagamento — ver `services/orders.py::reopen_order`.
_reopen = require_permission("orders.reopen")


def _appointment_starts_at(session: Session, actor: ActorContext, appointment_id: uuid.UUID) -> datetime | None:
    """Seção 4 ("comandas criadas posteriormente ao atendimento") — só
    pra alimentar o aviso discreto do frontend, NUNCA pra decidir se o
    ator pode ver a comanda (isso já foi resolvido antes de chegar
    aqui). `appointments_service.get_appointment` aplica uma checagem de
    agenda MAIS granular (`agenda_access.can_view_professional`) do que
    `orders.view`/`orders.manage` — um ator sem escopo de agenda para o
    profissional do agendamento, mas com acesso à comanda, nunca deve
    perder a comanda por causa só deste dado informativo."""
    try:
        return appointments_service.get_appointment(session, actor, appointment_id).starts_at
    except NotFoundError:
        return None

# Produto na comanda reaproveita as MESMAS fronteiras de autorização de
# serviço na comanda — adicionar/remover produto é "gerenciar a
# comanda" (`orders.manage`), editar quantidade/preço de uma linha já
# adicionada é "editar valor da comanda" (`orders.edit_price`, mesma
# permission que já protege editar preço de serviço). Nenhuma
# permission nova (ver docstring da migration 0021).


@router.get(
    "",
    response_model=list[OrderRead],
    summary="Listar comandas (Abertas/Finalizadas) com filtros",
)
def list_orders(
    status_filter: OrderStatus | None = Query(None, alias="status"),
    client_id: uuid.UUID | None = Query(None),
    professional_id: uuid.UUID | None = Query(None),
    order_number: int | None = Query(None),
    date_from: datetime | None = Query(None),
    date_to: datetime | None = Query(None),
    session: Session = Depends(get_db),
    actor: ActorContext = Depends(_view),
) -> list[OrderRead]:
    orders = orders_service.list_orders(
        session, actor, status=status_filter, client_id=client_id, professional_id=professional_id,
        order_number=order_number, date_from=date_from, date_to=date_to,
    )
    # Seção 1 ("Comandas Abertas" — data do atendimento vinculado) — UMA
    # query em lote pros `Appointment.starts_at` de todas as comandas da
    # página, nunca N chamadas de `_appointment_starts_at` (que existe só
    # pros endpoints de item único). Só informativo (mesmo raciocínio da
    # docstring de `_appointment_starts_at`): `appointment_id` é FK
    # RESTRICT pra dentro da MESMA organização do `Order`, então o filtro
    # por `organization_id` aqui é suficiente, sem precisar repetir a
    # checagem de escopo de agenda que `get_appointment` faz pro item
    # único.
    appointment_ids = {o.appointment_id for o in orders}
    starts_at_by_appointment: dict[uuid.UUID, datetime] = {}
    if appointment_ids:
        rows = session.execute(
            select(Appointment.id, Appointment.starts_at).where(
                Appointment.organization_id == actor.organization_id,
                Appointment.id.in_(appointment_ids),
            )
        ).all()
        starts_at_by_appointment = {row.id: row.starts_at for row in rows}
    return [
        OrderRead.from_order(o, appointment_starts_at=starts_at_by_appointment.get(o.appointment_id))
        for o in orders
    ]


@router.post("", response_model=OrderRead, status_code=status.HTTP_201_CREATED, summary="Abrir comanda de um agendamento")
def create_order(
    payload: OrderCreate,
    session: Session = Depends(get_db),
    actor: ActorContext = Depends(_manage),
) -> OrderRead:
    order = orders_service.create_order(session, actor, payload.appointment_id)
    starts_at = _appointment_starts_at(session, actor, order.appointment_id)
    return OrderRead.from_order(order, appointment_starts_at=starts_at)


@router.get("/by-appointment/{appointment_id}", response_model=OrderRead | None, summary="Comanda de um agendamento, se existir")
def get_order_by_appointment(
    appointment_id: uuid.UUID,
    session: Session = Depends(get_db),
    actor: ActorContext = Depends(_view),
) -> OrderRead | None:
    order = orders_service.get_order_by_appointment(session, actor, appointment_id)
    if order is None:
        return None
    starts_at = _appointment_starts_at(session, actor, appointment_id)
    return OrderRead.from_order(order, appointment_starts_at=starts_at)


@router.get("/{order_id}", response_model=OrderRead, summary="Detalhe da comanda (itens, pagamentos, total)")
def get_order(
    order_id: uuid.UUID,
    session: Session = Depends(get_db),
    actor: ActorContext = Depends(_view),
) -> OrderRead:
    order = orders_service.get_order(session, actor, order_id)
    starts_at = _appointment_starts_at(session, actor, order.appointment_id)
    return OrderRead.from_order(order, appointment_starts_at=starts_at)


@router.get(
    "/{order_id}/related",
    response_model=OrderRelatedRead,
    summary="Comandas relacionadas (mesma cliente, mesmo dia) — Etapa I",
)
def get_related_orders(
    order_id: uuid.UUID,
    session: Session = Depends(get_db),
    actor: ActorContext = Depends(_view),
) -> OrderRelatedRead:
    _order, related, client_name = orders_service.get_order_related(session, actor, order_id)
    return OrderRelatedRead(
        client_name=client_name,
        total_today=len(related) + 1,
        related=[OrderRead.from_order(o) for o in related],
    )


@router.get(
    "/{order_id}/receipt",
    response_model=OrderReceiptRead,
    summary="Comprovante de Atendimento (não fiscal) — só comandas fechadas",
)
def get_order_receipt(
    order_id: uuid.UUID,
    session: Session = Depends(get_db),
    actor: ActorContext = Depends(_view),
) -> OrderReceiptRead:
    """Reusa `orders.view` — mesma permissão que já controla ver a
    Comanda (item do pedido "respeitar as permissões existentes...
    emitir/imprimir comprovante"). Ver docstring de
    `schemas/order.py::OrderReceiptRead` pra tudo que este endpoint
    deliberadamente NÃO retorna (observações internas, custo, dados
    administrativos)."""
    return orders_service.get_order_receipt(session, actor, order_id)


@router.patch(
    "/{order_id}/items/{item_id}",
    response_model=OrderRead,
    summary="Editar preço e/ou duração de uma linha de serviço da comanda",
)
def update_order_item(
    order_id: uuid.UUID,
    item_id: uuid.UUID,
    payload: OrderItemUpdate,
    session: Session = Depends(get_db),
    actor: ActorContext = Depends(_edit_price),
) -> OrderRead:
    order = orders_service.update_order_item(session, actor, order_id, item_id, payload)
    return OrderRead.from_order(order)


@router.patch(
    "/{order_id}/items/{item_id}/benefit",
    response_model=OrderRead,
    summary="Aplicar ou limpar benefício (Cartão Fidelidade/Cortesia) numa linha de serviço da comanda",
)
def update_order_item_benefit(
    order_id: uuid.UUID,
    item_id: uuid.UUID,
    payload: OrderItemBenefitUpdate,
    session: Session = Depends(get_db),
    actor: ActorContext = Depends(_edit_price),
) -> OrderRead:
    order = orders_service.update_order_item_benefit(session, actor, order_id, item_id, payload)
    return OrderRead.from_order(order)


@router.patch(
    "/{order_id}/observation",
    response_model=OrderRead,
    summary="Editar a observação da comanda (funciona com a comanda aberta OU fechada)",
)
def update_order_observation(
    order_id: uuid.UUID,
    payload: OrderObservationUpdate,
    session: Session = Depends(get_db),
    actor: ActorContext = Depends(_manage),
) -> OrderRead:
    order = orders_service.update_observation(session, actor, order_id, payload)
    return OrderRead.from_order(order)


@router.post(
    "/{order_id}/products",
    response_model=OrderRead,
    status_code=status.HTTP_201_CREATED,
    summary="Adicionar produto à comanda aberta",
)
def add_product_item(
    order_id: uuid.UUID,
    payload: OrderProductItemCreate,
    session: Session = Depends(get_db),
    actor: ActorContext = Depends(_manage),
) -> OrderRead:
    order = orders_service.add_product_item(session, actor, order_id, payload)
    return OrderRead.from_order(order)


@router.patch(
    "/{order_id}/products/{item_id}",
    response_model=OrderRead,
    summary="Editar quantidade e/ou preço de uma linha de produto da comanda",
)
def update_product_item(
    order_id: uuid.UUID,
    item_id: uuid.UUID,
    payload: OrderProductItemUpdate,
    session: Session = Depends(get_db),
    actor: ActorContext = Depends(_edit_price),
) -> OrderRead:
    order = orders_service.update_product_item(session, actor, order_id, item_id, payload)
    return OrderRead.from_order(order)


@router.delete(
    "/{order_id}/products/{item_id}",
    response_model=OrderRead,
    summary="Remover produto da comanda aberta (nunca gera baixa de estoque)",
)
def remove_product_item(
    order_id: uuid.UUID,
    item_id: uuid.UUID,
    session: Session = Depends(get_db),
    actor: ActorContext = Depends(_manage),
) -> OrderRead:
    order = orders_service.remove_product_item(session, actor, order_id, item_id)
    return OrderRead.from_order(order)


@router.post(
    "/{order_id}/products/{item_id}/correct-consumption",
    response_model=OrderRead,
    summary="Corrigir um consumo interno já registrado numa comanda fechada (movimento compensatório)",
)
def correct_consumption(
    order_id: uuid.UUID,
    item_id: uuid.UUID,
    payload: OrderConsumptionCorrection,
    session: Session = Depends(get_db),
    actor: ActorContext = Depends(_manage),
) -> OrderRead:
    order = orders_service.correct_consumption(session, actor, order_id, item_id, payload)
    return OrderRead.from_order(order)


@router.post("/{order_id}/close", response_model=OrderRead, summary="Registrar pagamento(s) e fechar a comanda")
def close_order(
    order_id: uuid.UUID,
    payload: OrderClose,
    session: Session = Depends(get_db),
    actor: ActorContext = Depends(_register_payment),
) -> OrderRead:
    order = orders_service.close_order(session, actor, order_id, payload)
    return OrderRead.from_order(order)


@router.post(
    "/{order_id}/close-consolidated",
    response_model=list[OrderRead],
    summary="Fechar várias comandas relacionadas juntas (mesma cliente, mesmo dia) — Etapa I",
)
def close_orders_consolidated(
    order_id: uuid.UUID,
    payload: ConsolidatedOrderClose,
    session: Session = Depends(get_db),
    actor: ActorContext = Depends(_register_payment),
) -> list[OrderRead]:
    orders = orders_service.close_orders_consolidated(session, actor, order_id, payload)
    return [OrderRead.from_order(o) for o in orders]


@router.post("/{order_id}/cancel", response_model=OrderRead, summary="Cancelar uma comanda aberta (motivo obrigatório)")
def cancel_order(
    order_id: uuid.UUID,
    payload: OrderCancel,
    session: Session = Depends(get_db),
    actor: ActorContext = Depends(_cancel),
) -> OrderRead:
    order = orders_service.cancel_order(session, actor, order_id, payload)
    return OrderRead.from_order(order)


@router.post(
    "/{order_id}/reopen",
    response_model=OrderRead,
    summary="Reabrir uma comanda finalizada — desfaz pagamento/estoque/comissão (motivo obrigatório)",
)
def reopen_order(
    order_id: uuid.UUID,
    payload: OrderReopen,
    session: Session = Depends(get_db),
    actor: ActorContext = Depends(_reopen),
) -> OrderRead:
    order = orders_service.reopen_order(session, actor, order_id, payload)
    return OrderRead.from_order(order)
