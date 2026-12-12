"""Schemas da Comanda/Pagamento — ver `models/order.py` para o
raciocínio de domínio (3 camadas de preço, `Payment` como lista)."""
import uuid
from datetime import date, datetime
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from nexasalon_api.core.client_privacy import mask_receipt_contact
from nexasalon_api.models.client import Client
from nexasalon_api.models.enums import (
    BenefitType,
    CardBrand,
    OrderProductItemKind,
    OrderStatus,
    PaymentFeeStatus,
    PaymentMethod,
    ProductUnit,
)
from nexasalon_api.models.order import Order
from nexasalon_api.services import order_totals
from nexasalon_api.models.organization import Organization
from nexasalon_api.services import order_totals

_CARD_METHODS = frozenset({PaymentMethod.DEBIT, PaymentMethod.CREDIT})


class OrderCreate(BaseModel):
    appointment_id: uuid.UUID


class OrderObservationUpdate(BaseModel):
    """`PATCH /orders/{id}/observation` — único endpoint deste módulo que
    NÃO exige `status == OPEN` (ver docstring de
    `services/orders.py::update_observation`): a observação é conteúdo
    operacional, não financeiro, e continua editável com a comanda
    fechada.

    `expected_observation_version` é OBRIGATÓRIO — o frontend sempre
    manda a versão que tinha carregado (`0` pra uma comanda cuja
    observação nunca foi editada). Contador inteiro explícito, nunca
    timestamp: um timestamp `NULL` inicial não distingue "nunca editada"
    de "sem controle de versão", o que deixava passar duas primeiras
    edições concorrentes sem 409 (auditoria "última correção pré-push",
    item 2) — `0` é um valor real e comparável desde o início. O
    service recusa com 409 se não bater com o valor atual em banco, e
    incrementa em 1 a cada edição bem-sucedida (ver docstring da
    migration 0039).

    `visible_on_receipt` (rodada "Observação no comprovante", migration
    0065) controla se ESTA observação aparece no Comprovante de
    Atendimento (`OrderReceiptRead.build()`). `None` (default) significa
    "não alterar" — preserva o valor atual em banco, nunca reseta pra
    `false` só porque quem chamou este endpoint não conhece esse campo
    (ex.: `components/clientes/observation-card.tsx`, editor simplificado
    da Central de Observações, que edita o texto sem ter a UI do
    checkbox). Só o editor completo (`OrderObservationEditor`) manda
    `true`/`false` explícito, sempre refletindo o estado atual do
    checkbox."""

    observation: str = Field(max_length=4000)
    expected_observation_version: int = Field(ge=0)
    visible_on_receipt: bool | None = None


class OrderCancel(BaseModel):
    """`POST /orders/{id}/cancel` (Etapa F, item "Cancelar Comanda").

    Etapa I supersede deliberado: o pedido original tratava `reason`
    como opcional; a rodada "Comandas relacionadas e fechamento
    consolidado" pede explicitamente "motivo obrigatório" pro
    cancelamento lógico — a partir daqui `reason` é required (nunca
    apagamos a linha, só viramos `CANCELLED`; o motivo entra no
    `AuditLog` junto com quem/quando, já cobertos por
    `AuditLog.user_id`/`created_at`)."""

    reason: str = Field(min_length=3, max_length=255)


class OrderReopen(BaseModel):
    """`POST /orders/{id}/reopen` — reabrir uma comanda FECHADA (desfaz
    pagamento/estoque/promoção do Appointment, ver
    `services/orders.py::reopen_order`). Mesmo padrão de `OrderCancel`
    — motivo sempre obrigatório, nunca opcional, porque essa é a única
    explicação que fica registrada de por que um pagamento já recebido
    deixou de contar."""

    reason: str = Field(min_length=3, max_length=255)


class OrderItemUpdate(BaseModel):
    """Campos editáveis de uma linha de SERVIÇO da comanda — `price`
    (já existia) e `duration_minutes` (Etapa C — item "edição auditada
    de valor/duração"). Nunca reescreve `AppointmentItem.price`/
    `.duration_minutes` nem `Service.default_price`/`.duration_minutes`
    (ver `services/orders.py`) — a edição fica inteiramente contida
    neste snapshot da comanda, então nunca reescreve silenciosamente
    nenhum histórico consolidado que leia do Appointment/catálogo
    original. Os dois campos são opcionais, mas pelo menos um precisa
    vir preenchido (payload `{}` não faz sentido); cada campo alterado
    gera sua PRÓPRIA linha de auditoria (ver
    `services/orders.py::update_order_item`)."""

    price: Decimal | None = Field(default=None, ge=0, max_digits=10, decimal_places=2)
    duration_minutes: int | None = Field(default=None, gt=0, le=1440)

    @model_validator(mode="after")
    def _check_at_least_one_field(self) -> "OrderItemUpdate":
        if self.price is None and self.duration_minutes is None:
            raise ValueError("Informe price e/ou duration_minutes para editar.")
        return self


# Nome anterior, mantido como alias só pra não quebrar nenhum import
# direto da classe que já exista fora deste módulo — o contrato HTTP
# (`PATCH /orders/{id}/items/{item_id}` aceitando `{"price": ...}`)
# nunca mudou, `duration_minutes` é aditivo.
OrderItemPriceUpdate = OrderItemUpdate


class OrderItemBenefitUpdate(BaseModel):
    """`PATCH /orders/{id}/items/{item_id}/benefit` — endpoint
    DEDICADO, nunca reaproveita `OrderItemUpdate` (o lápis de preço):
    são ações conceitualmente diferentes. Editar `price` é uma
    alteração comercial real do valor do item (ex.: negociou R$230 em
    vez de R$260 de catálogo). Aplicar um benefício NUNCA toca em
    `price` — reduz o valor cobrado preservando o valor econômico
    (base de Faturamento e comissão), ver `services/order_totals.py::
    item_charged_amount`.

    `benefit_type=None` limpa o benefício (os dois campos voltam a
    NULL) — os dois vêm juntos: ou os dois `None` (limpar), ou os dois
    preenchidos (aplicar)."""

    benefit_type: BenefitType | None = None
    benefit_amount: Decimal | None = Field(default=None, ge=0, max_digits=10, decimal_places=2)

    @model_validator(mode="after")
    def _check_both_or_neither(self) -> "OrderItemBenefitUpdate":
        if (self.benefit_type is None) != (self.benefit_amount is None):
            raise ValueError("Informe benefit_type e benefit_amount juntos, ou nenhum dos dois (pra limpar).")
        return self


class PaymentCreate(BaseModel):
    method: PaymentMethod
    # `gt=0` — Payment representa dinheiro que de fato mudou de mão;
    # ver docstring de `models/order.py::Payment`. Uma comanda gratuita
    # (total 0) fecha com `OrderClose.payments=[]`, nunca com um
    # lançamento artificial de R$0 (nem Fidelidade, nem nenhum método).
    amount: Decimal = Field(gt=0, max_digits=10, decimal_places=2)
    # Obrigatório sempre (item "Caixa Diário") — pagamento nunca é
    # criado sem um caixa aberto explicitamente selecionado. Validado
    # no service (`services/cash_register.py::assert_register_open_and_in_org`),
    # não só aqui: o schema só garante que o campo veio, não que aquele
    # caixa específico existe/está aberto.
    cash_register_id: uuid.UUID
    # Obrigatório só pra débito/crédito (bandeira) — validado abaixo,
    # mesmo padrão de consistência condicional do `ScheduleBlockCreate`.
    card_brand: CardBrand | None = None
    # Preparado pro futuro (parcelas de crédito) — só aceito quando
    # method=credit, nunca usado pra calcular nada nesta versão.
    installments: int | None = Field(default=None, ge=1)

    @model_validator(mode="after")
    def _check_card_brand(self) -> "PaymentCreate":
        needs_brand = self.method in _CARD_METHODS
        if needs_brand and self.card_brand is None:
            raise ValueError("card_brand é obrigatório para pagamento em débito ou crédito.")
        if not needs_brand and self.card_brand is not None:
            raise ValueError("card_brand só é aceito para pagamento em débito ou crédito.")
        return self

    @model_validator(mode="after")
    def _check_installments(self) -> "PaymentCreate":
        if self.installments is not None and self.method != PaymentMethod.CREDIT:
            raise ValueError("installments só é aceito para pagamento em crédito.")
        return self


class OrderProductItemCreate(BaseModel):
    """`unit_price` NUNCA vem do payload pra `item_type=SALE` — é sempre
    resolvido a partir de `Product.sale_price` no momento da criação
    (ver `services/orders.py::add_product_item`), exatamente como
    `OrderItem.price` nasce igual ao `AppointmentItem.price`. Editar o
    valor depois é uma ação separada e auditada
    (`OrderProductItemUpdate`).

    `item_type=CONSUMPTION` (migration 0039, "Comanda → Consumo de
    estoque") aceita `unit_price` opcional no payload — consumo sem
    cobrança separada (o caso comum, ex.: cabelo usado no serviço) fica
    `0`; um valor explícito é aceito quando o consumo É cobrado à parte
    da cliente. Nunca aceito para `item_type=SALE` (preço de venda
    continua vindo só do catálogo)."""

    product_id: uuid.UUID
    quantity: Decimal = Field(gt=0, max_digits=12, decimal_places=3)
    # Mesmo raciocínio de `StockMovementCreate.input_unit` — unidade em
    # que `quantity` foi DIGITADA (seletor g/kg da seção "Produtos /
    # Consumo de Estoque" da comanda); `None` preserva compatibilidade
    # total, conversão sempre no backend (`services/orders.py::
    # add_product_item`).
    input_unit: ProductUnit | None = None
    item_type: OrderProductItemKind = OrderProductItemKind.SALE
    unit_price: Decimal | None = Field(default=None, ge=0, max_digits=10, decimal_places=2)

    @model_validator(mode="after")
    def _check_unit_price_only_for_consumption(self) -> "OrderProductItemCreate":
        if self.item_type == OrderProductItemKind.SALE and self.unit_price is not None:
            raise ValueError("unit_price só é aceito para item_type=consumption — venda usa o preço do catálogo.")
        return self


class OrderConsumptionCorrection(BaseModel):
    """`POST /orders/{id}/product-items/{item_id}/correct-consumption` —
    corrige um consumo (`item_type=CONSUMPTION`) já registrado numa
    comanda FECHADA, SEM editar/deletar o `OrderProductItem` congelado
    nem o `StockMovement` original (ledger append-only — ver docstring
    de `services/stock.py::record_consumption_correction`).

    `quantity_delta` positivo = consumo real foi MAIOR que o registrado
    (gera uma saída adicional); negativo = foi MENOR (devolve ao
    estoque). Nunca zero — não existe "correção" que não corrige nada.

    `idempotency_key` OBRIGATÓRIO (auditoria "última correção
    pré-push", item 1) — o frontend gera um UUID novo uma vez por
    TENTATIVA de correção (quando o formulário é aberto, nunca a cada
    clique) e reenvia a MESMA chave em qualquer retry/double-click; o
    backend nunca cria uma segunda movimentação compensatória pra uma
    chave já usada (proteção TRANSACIONAL — índice único parcial em
    `stock_movements.idempotency_key`, nunca dependente só de um botão
    desabilitado no frontend)."""

    quantity_delta: Decimal = Field(max_digits=12, decimal_places=3)
    reason: str = Field(min_length=3, max_length=500)
    idempotency_key: uuid.UUID

    @field_validator("quantity_delta")
    @classmethod
    def _check_not_zero(cls, value: Decimal) -> Decimal:
        if value == 0:
            raise ValueError("quantity_delta não pode ser zero.")
        return value


class OrderProductItemUpdate(BaseModel):
    """`quantity`/`unit_price` editáveis (auditado), mesmo espírito de
    `OrderItemUpdate` — pelo menos um precisa vir preenchido."""

    quantity: Decimal | None = Field(default=None, gt=0, max_digits=12, decimal_places=3)
    unit_price: Decimal | None = Field(default=None, ge=0, max_digits=10, decimal_places=2)

    @model_validator(mode="after")
    def _check_at_least_one_field(self) -> "OrderProductItemUpdate":
        if self.quantity is None and self.unit_price is None:
            raise ValueError("Informe quantity e/ou unit_price para editar.")
        return self


class OrderProductItemRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    order_id: uuid.UUID
    product_id: uuid.UUID
    product_name: str
    quantity: Decimal
    unit_price: Decimal
    item_type: OrderProductItemKind
    # Preenchido só depois do fechamento — ver docstring de
    # `models/order.py::OrderProductItem`. Nunca inclui custo (o custo
    # do produto mora só em `Product.cost_price`/`StockMovement.unit_cost`,
    # já protegidos por `inventory.view_cost` — esta linha nunca duplica
    # nem vaza esse dado por um caminho novo).
    stock_movement_id: uuid.UUID | None
    created_at: datetime
    updated_at: datetime


class OrderClose(BaseModel):
    """`payments` é uma LISTA — mesmo com a UI desta primeira versão só
    criando um lançamento por fechamento, o domínio já suporta
    pagamento misto (ex.: parte Pix + parte Crédito) sem precisar de
    outra migration depois.

    Lista VAZIA é aceita (nunca `min_length=1`) — é o único jeito
    correto de fechar uma comanda com total R$0 (cortesia/gratuita):
    nenhum Payment artificial só pra satisfazer um mínimo (ver
    `services/orders.py::close_order` — soma 0 de uma lista vazia
    nunca deixa saldo positivo em aberto quando o total já é 0).

    `sale_date` (migration 0055, regularização temporária de vendas
    antigas) — OPCIONAL, `None` (o normal, todo fechamento do fluxo do
    dia-a-dia) preserva o comportamento de sempre (competência =
    `created_at`). Só é enviado quando o usuário conscientemente
    escolhe uma "Data da venda" diferente da data real do fechamento —
    grava em `Order.sale_competence_override`, NUNCA em `created_at`/
    `closed_at`/`Payment.created_at` (ver `services/orders.py::
    close_order`)."""

    payments: list[PaymentCreate] = Field(default_factory=list)
    sale_date: date | None = None


class ConsolidatedOrderClose(BaseModel):
    """`POST /orders/{order_id}/close-consolidated` (Etapa I, item
    "Fechamento consolidado") — `order_ids` é a lista COMPLETA das
    comandas a fechar juntas (a da URL pode ou não estar incluída
    explicitamente; o service garante que ela participa). `payments` é
    uma lista ÚNICA que cobre o TOTAL somado de todas as comandas — o
    pagamento pode ser dividido normalmente entre Pix/cartão/dinheiro
    etc.; o service distribui cada valor entre as comandas (ver
    `services/orders.py::close_orders_consolidated`)."""

    order_ids: list[uuid.UUID] = Field(min_length=1)
    # Lista VAZIA aceita, mesmo raciocínio de `OrderClose.payments`
    # (lote onde a soma de todas as comandas dá R$0).
    payments: list[PaymentCreate] = Field(default_factory=list)
    # `sale_dates` (rodada "Gestão de comandas abertas e competência
    # financeira no fechamento") — MAPA esparso `order_id -> nova data da
    # venda`, nunca uma data única pro lote inteiro: cada comanda do
    # fechamento consolidado preserva sua PRÓPRIA competência
    # (`sale_competence_override` individual) por padrão. Só a comanda
    # cuja chave aparece aqui recebe o ajuste explícito — as demais do
    # lote nunca são tocadas automaticamente, mesmo fechando juntas no
    # mesmo lote/mesmo dia. Mesma semântica/gate de permissão
    # (`orders.edit_sale_date`) e mesma auditoria POR comanda que
    # `OrderClose.sale_date` já tem — ver `services/orders.py::
    # close_orders_consolidated`. Chave fora de `order_ids` é erro de
    # validação (não existe "ajustar a competência de uma comanda que
    # não está sendo fechada neste lote").
    sale_dates: dict[uuid.UUID, date] = Field(default_factory=dict)


class OrderItemRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    order_id: uuid.UUID
    appointment_item_id: uuid.UUID | None
    service_id: uuid.UUID
    professional_id: uuid.UUID
    duration_minutes: int
    price: Decimal
    service_name: str
    professional_name: str
    # Etapa "Benefício por Item" — `price` acima NUNCA muda por causa
    # de benefício (continua o valor econômico/base de comissão).
    # `benefit_type`/`benefit_amount` são `None` quando não há
    # benefício aplicado. `charged_amount` é DERIVADO (nunca no
    # frontend): `price - (benefit_amount or 0)`, ver
    # `services/order_totals.py::item_charged_amount`.
    benefit_type: BenefitType | None
    benefit_amount: Decimal | None
    charged_amount: Decimal
    created_at: datetime
    updated_at: datetime

    @classmethod
    def from_item(cls, item) -> "OrderItemRead":
        return cls(
            id=item.id,
            order_id=item.order_id,
            appointment_item_id=item.appointment_item_id,
            service_id=item.service_id,
            professional_id=item.professional_id,
            duration_minutes=item.duration_minutes,
            price=item.price,
            service_name=item.service_name,
            professional_name=item.professional_name,
            benefit_type=item.benefit_type,
            benefit_amount=item.benefit_amount,
            charged_amount=order_totals.item_charged_amount(item),
            created_at=item.created_at,
            updated_at=item.updated_at,
        )


class PaymentRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    order_id: uuid.UUID
    cash_register_id: uuid.UUID
    method: PaymentMethod
    card_brand: CardBrand | None
    installments: int | None
    amount: Decimal
    created_by: uuid.UUID | None
    created_by_name: str | None
    created_at: datetime
    # Etapa N3 — snapshot da taxa aplicada NO MOMENTO desta venda (nunca
    # recalculado se a regra mudar depois). `fee_status=None` = pagamento
    # criado antes da migration 0034 (histórico, sem informação de taxa
    # — ver `services/payment_fees.py::derive_fee_status` pra como
    # interpretar isso corretamente, nunca como "taxa zero").
    payment_fee_rule_id: uuid.UUID | None = None
    fee_percent_snapshot: Decimal | None = None
    fee_amount_snapshot: Decimal | None = None
    net_amount_snapshot: Decimal | None = None
    fee_status: PaymentFeeStatus | None = None
    # Reabertura de comanda (migration 0044) — `reversed_at` preenchido
    # = este lançamento foi desfeito (`services/orders.py::reopen_order`)
    # e não conta mais em nenhum total, mas continua na lista pra
    # sempre (histórico consultável, nunca escondido/apagado). O
    # frontend usa isto pra mostrar "Estornado" na linha, nunca infere
    # isso do valor/método.
    reversed_at: datetime | None = None
    reversed_by_name: str | None = None


class OrderRead(BaseModel):
    """`subtotal`/`total` são CALCULADOS (soma de `items[].price` +
    `product_items[].quantity * .unit_price`), nunca colunas persistidas
    — evita a comanda ficar com um total dessincronizado depois de uma
    edição de preço/quantidade. Hoje `total == subtotal` (sem desconto:
    nenhuma estrutura de desconto existia no domínio antes desta
    rodada, e criar uma do zero ficou fora do escopo pedido — "sem
    inventar Financeiro completo"). Os dois campos já existem separados
    pra não quebrar o schema quando desconto for modelado depois.

    Etapa C: `items` (serviço) e `product_items` (produto) são DUAS
    listas separadas — item explícito "separar claramente item de
    serviço e item de produto", nunca uma lista polimórfica única. O
    total soma as duas UMA vez cada (nunca duas contas de faturamento
    diferentes — ver `close_order`)."""

    model_config = ConfigDict(from_attributes=False)

    id: uuid.UUID
    organization_id: uuid.UUID
    order_number: int
    appointment_id: uuid.UUID
    branch_id: uuid.UUID
    client_id: uuid.UUID
    status: OrderStatus
    subtotal: Decimal
    total: Decimal
    # Etapa "Benefício por Item" — `total`/`subtotal` acima continuam
    # 100% econômicos (nunca reduzidos por benefício — é a base de
    # Faturamento). `amount_due` é o valor que REALMENTE falta pagar
    # pra fechar (ver `services/order_totals.py::order_charged_total`)
    # — pode ser menor que `total` quando algum item tem benefício.
    # `total_benefit_amount` é só a soma dos benefícios pra exibição
    # (0 quando nenhum item tem benefício — nunca aparece como "—").
    amount_due: Decimal
    total_benefit_amount: Decimal
    items: list[OrderItemRead]
    product_items: list[OrderProductItemRead]
    payments: list[PaymentRead]
    observation: str | None
    observation_updated_at: datetime | None
    observation_updated_by: uuid.UUID | None
    observation_updated_by_name: str | None
    observation_version: int
    # Rodada "Observação no comprovante" (migration 0065) — controla se
    # `observation` aparece em `OrderReceiptRead`. Default `false`.
    observation_visible_on_receipt: bool
    created_at: datetime
    updated_at: datetime
    closed_at: datetime | None
    created_by: uuid.UUID | None
    closed_by: uuid.UUID | None
    # Migration 0055 (regularização temporária de vendas antigas) —
    # `sale_competence_override` é o valor CRU salvo (`None` na
    # grande maioria das comandas, só preenchido quando alguém
    # regularizou manualmente no fechamento); `sale_competence` é a
    # competência EFETIVA já resolvida (`services/order_totals.py::
    # sale_competence` — o mesmo `COALESCE` usado por Faturamento/
    # Extrato/Dashboard), pra o frontend nunca precisar reimplementar
    # esse fallback sozinho (ex.: pré-preencher "Data da venda" no
    # fechamento).
    sale_competence_override: datetime | None
    sale_competence: datetime
    # Aviso discreto (seção 4, "comandas criadas posteriormente ao
    # atendimento") — só preenchido por `create_order` (API), quando o
    # agendamento de origem tem `starts_at`; demais chamadores de
    # `from_order` (listagens, detalhe, etc.) deixam `None` — o aviso só
    # faz sentido no MOMENTO da criação, nunca recalculado depois (a
    # comanda não guarda isto, é derivado do Appointment só nesse
    # instante). Frontend compara com "hoje" no fuso da unidade (já
    # disponível em outras telas) pra decidir se mostra o aviso.
    appointment_starts_at: datetime | None = None

    @classmethod
    def from_order(cls, order: Order, *, appointment_starts_at: datetime | None = None) -> "OrderRead":
        subtotal = order_totals.order_total(order)
        total_benefit_amount = sum(
            (item.benefit_amount for item in order.items if item.benefit_amount is not None), Decimal("0")
        )
        return cls(
            id=order.id,
            organization_id=order.organization_id,
            order_number=order.order_number,
            appointment_id=order.appointment_id,
            branch_id=order.branch_id,
            client_id=order.client_id,
            status=order.status,
            subtotal=subtotal,
            total=subtotal,
            amount_due=order_totals.order_charged_total(order),
            total_benefit_amount=total_benefit_amount,
            items=[OrderItemRead.from_item(item) for item in order.items],
            product_items=[OrderProductItemRead.model_validate(item) for item in order.product_items],
            payments=[PaymentRead.model_validate(payment) for payment in order.payments],
            observation=order.observation,
            observation_updated_at=order.observation_updated_at,
            observation_updated_by=order.observation_updated_by,
            observation_updated_by_name=order.observation_updated_by_name,
            observation_version=order.observation_version,
            observation_visible_on_receipt=order.observation_visible_on_receipt,
            created_at=order.created_at,
            updated_at=order.updated_at,
            closed_at=order.closed_at,
            created_by=order.created_by,
            closed_by=order.closed_by,
            sale_competence_override=order.sale_competence_override,
            sale_competence=order_totals.sale_competence(order),
            appointment_starts_at=appointment_starts_at,
        )


class ClientOrderPaymentSummary(BaseModel):
    """Um lançamento de pagamento dentro de `ClientOrderSummary` —
    `amount` vem `None` quando o ator não tem `finance.view` (ver
    docstring de `ClientOrderSummary`)."""

    model_config = ConfigDict(from_attributes=False)

    method: PaymentMethod
    amount: Decimal | None


class ClientOrderSummary(BaseModel):
    """Linha da aba "Comandas" da Ficha 360° do cliente (Etapa J) —
    versão enxuta de `OrderRead`, sem os IDs internos que a ficha não
    precisa. `total`/`payments[].amount` vêm `None` quando o ator não
    tem `finance.view` — mesmo padrão de `ProductRead`/
    `ProductReadWithCost` (`schemas/product.py`): o backend decide,
    nunca o frontend só esconde visualmente (ver
    `services/clients.py::get_client_profile`)."""

    model_config = ConfigDict(from_attributes=False)

    id: uuid.UUID
    order_number: int
    status: OrderStatus
    service_names: list[str]
    product_names: list[str]
    total: Decimal | None
    payments: list[ClientOrderPaymentSummary]
    observation: str | None
    observation_updated_at: datetime | None
    observation_updated_by_name: str | None
    observation_version: int
    observation_visible_on_receipt: bool
    created_at: datetime
    closed_at: datetime | None

    @classmethod
    def from_order(cls, order: Order, *, can_view_finance: bool) -> "ClientOrderSummary":
        # `dict.fromkeys` preserva a ordem de primeira aparição e
        # deduplica — mesmo espírito do `[...new Set(...)]` já usado no
        # frontend (`client-detail-drawer.tsx::HistoricoTab`).
        service_names = list(dict.fromkeys(item.service_name for item in order.items))
        product_names = list(dict.fromkeys(item.product_name for item in order.product_items))
        total = None
        if can_view_finance:
            services_total = sum((item.price for item in order.items), Decimal("0"))
            products_total = sum(
                (item.quantity * item.unit_price for item in order.product_items), Decimal("0")
            )
            total = services_total + products_total
        payments = [
            ClientOrderPaymentSummary(method=p.method, amount=p.amount if can_view_finance else None)
            for p in order.payments
        ]
        return cls(
            id=order.id,
            order_number=order.order_number,
            status=order.status,
            service_names=service_names,
            product_names=product_names,
            total=total,
            payments=payments,
            observation=order.observation,
            observation_updated_at=order.observation_updated_at,
            observation_updated_by_name=order.observation_updated_by_name,
            observation_version=order.observation_version,
            observation_visible_on_receipt=order.observation_visible_on_receipt,
            created_at=order.created_at,
            closed_at=order.closed_at,
        )


class OrderRelatedRead(BaseModel):
    """`GET /orders/{order_id}/related` (Etapa I, item "Comandas
    relacionadas") — `related` NUNCA inclui a própria comanda
    consultada; `total_today` = `len(related) + 1`, pronto pro texto
    discreto "Esta cliente possui N comandas hoje" no frontend."""

    model_config = ConfigDict(from_attributes=False)

    client_name: str
    total_today: int
    related: list[OrderRead]


# --- Comprovante de Atendimento (Etapa D) -----------------------------
#
# NÃO é nota fiscal / NFS-e — item explícito do pedido ("nunca chamar
# de NF"). É um documento não fiscal, construído inteiramente a partir
# dos SNAPSHOTS já existentes de `OrderItem`/`OrderProductItem`/
# `Payment` (preço/nome/profissional/forma de pagamento no momento da
# venda) — NUNCA consulta o catálogo atual (`Service.default_price`/
# `Product.sale_price`) pra reconstruir uma venda antiga. Se o catálogo
# mudar amanhã, um comprovante de uma comanda fechada hoje continua
# mostrando exatamente os valores que ela tinha no fechamento.
#
# Deliberadamente NÃO inclui: `Client.notes` (observações internas do
# estabelecimento — nunca aparecem no comprovante), custo de estoque
# (`Product.cost_price`/`StockMovement.unit_cost`), `created_by`/
# `created_by_name` de pagamento nem qualquer outro dado administrativo
# interno — só o que o cliente final pode legitimamente ver.
#
# Nenhuma permission nova: reusa `orders.view` (mesma permissão que já
# controla ver a Comanda) tanto pra visualizar quanto pra
# emitir/imprimir o comprovante — item do pedido "respeitar as
# permissões existentes", sem inventar uma chave nova sem necessidade
# comprovada (mesmo raciocínio já aplicado à CPF/unicidade na Etapa C.1).


class ReceiptClient(BaseModel):
    name: str
    phone: str | None
    email: str | None


class ReceiptEstablishment(BaseModel):
    """Todos os campos opcionais — "quando disponível" (item explícito
    do pedido). Um estabelecimento sem CNPJ/logo/endereço ainda emite
    comprovante normalmente, só com esses campos ausentes."""

    name: str
    legal_name: str | None
    document: str | None
    logo_url: str | None
    phone: str | None
    whatsapp: str | None
    email: str | None
    cep: str | None
    state: str | None
    city: str | None
    neighborhood: str | None
    address_line: str | None
    address_number: str | None
    complement: str | None


class ReceiptItem(BaseModel):
    kind: str  # "service" | "product"
    name: str
    professional_name: str | None  # só serviços
    quantity: Decimal
    unit_price: Decimal
    total: Decimal


class ReceiptPayment(BaseModel):
    method: PaymentMethod
    card_brand: CardBrand | None
    installments: int | None
    amount: Decimal


class OrderReceiptRead(BaseModel):
    """Ver docstring da seção acima — construído 100% de snapshots já
    persistidos, nunca do catálogo vivo.

    `observation` (rodada "Observação no comprovante", migration 0065)
    só vem preenchida quando a equipe marcou explicitamente
    `Order.observation_visible_on_receipt=true` E a observação não está
    vazia — nunca por padrão. Continua valendo o raciocínio original
    desta seção: observações internas do CADASTRO DA CLIENTE (`notes`)
    nunca entram aqui, sob nenhuma condição; isto é só sobre a
    observação da COMANDA."""

    model_config = ConfigDict(from_attributes=False)

    order_number: int
    closed_at: datetime | None
    client: ReceiptClient
    establishment: ReceiptEstablishment
    items: list[ReceiptItem]
    observation: str | None
    payments: list[ReceiptPayment]
    subtotal: Decimal
    total: Decimal

    @classmethod
    def build(
        cls, order: Order, client: Client, organization: Organization, *, can_view_contact: bool = True
    ) -> "OrderReceiptRead":
        service_items = [
            ReceiptItem(
                kind="service",
                name=item.service_name,
                professional_name=item.professional_name,
                quantity=Decimal("1"),
                unit_price=item.price,
                total=item.price,
            )
            for item in order.items
        ]
        # Consumo interno sem cobrança (`item_type=CONSUMPTION`,
        # `unit_price=0`) nunca aparece no comprovante — não é algo que a
        # cliente comprou, é detalhe operacional do serviço (mesmo
        # raciocínio de nunca incluir observação interna aqui). Consumo
        # COBRADO (`unit_price > 0`) aparece normalmente, como qualquer
        # produto vendido.
        product_items = [
            ReceiptItem(
                kind="product",
                name=item.product_name,
                professional_name=None,
                quantity=item.quantity,
                unit_price=item.unit_price,
                total=item.quantity * item.unit_price,
            )
            for item in order.product_items
            if item.item_type == OrderProductItemKind.SALE or item.unit_price > 0
        ]
        items = service_items + product_items
        subtotal = sum((i.total for i in items), Decimal("0"))
        # Mesma regra de `core/client_privacy.py` — quem imprime/vê o
        # comprovante pela Comanda (gate: `orders.view`, sem exigir a
        # permission de contato) não pode usar este caminho pra recuperar
        # telefone/e-mail que não conseguiria ver em `GET /clients/{id}`.
        receipt_phone, receipt_email = mask_receipt_contact(
            phone=client.phone, email=client.email, can_view_contact=can_view_contact
        )
        return cls(
            order_number=order.order_number,
            closed_at=order.closed_at,
            client=ReceiptClient(name=client.name, phone=receipt_phone, email=receipt_email),
            establishment=ReceiptEstablishment(
                name=organization.name,
                legal_name=organization.legal_name,
                document=organization.document,
                logo_url=organization.logo_url,
                phone=organization.phone,
                whatsapp=organization.whatsapp,
                email=organization.email,
                cep=organization.cep,
                state=organization.state.value if organization.state else None,
                city=organization.city,
                neighborhood=organization.neighborhood,
                address_line=organization.address_line,
                address_number=organization.address_number,
                complement=organization.complement,
            ),
            items=items,
            observation=order.observation if order.observation_visible_on_receipt and order.observation else None,
            payments=[
                ReceiptPayment(
                    method=p.method, card_brand=p.card_brand, installments=p.installments, amount=p.amount
                )
                for p in order.payments if p.reversed_at is None
            ],
            subtotal=subtotal,
            total=subtotal,
        )
