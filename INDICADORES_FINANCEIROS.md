# Dicionário oficial de indicadores financeiros

Fonte única de verdade de cada métrica financeira do NexaSalon. O
Dashboard/BI (`services/dashboard.py`), o Financeiro/Extrato
(`services/extract.py`) e o fechamento de caixa (`services/
cash_register.py`) NUNCA recalculam essas definições de forma
independente — todos leem (direta ou indiretamente) as mesmas funções
canônicas listadas aqui. Se dois lugares do produto mostram o mesmo
nome de indicador com valores diferentes, é bug: uma das duas pontas
não está usando a fonte canônica.

Este documento existe porque não havia, antes dele, um lugar único
reunindo as três granularidades abaixo fora do corpo dos docstrings de
`services/dashboard.py`. Ele não substitui esses docstrings (que
continuam a documentação linha-a-linha de cada query) — ele é o
resumo de referência rápida.

---

## 1. As três granularidades — nunca misturar

| Granularidade | O que mede | Fonte |
|---|---|---|
| **Faturamento/Venda** | O que foi efetivamente VENDIDO em comandas fechadas válidas, independente de quando/como o dinheiro entrou | `OrderItem.price` + `OrderProductItem.quantity * unit_price`, `services/order_totals.py::order_total` |
| **Recebido** | O que de fato entrou via `Payment`, independente de bater com o total vendido da comanda | `Payment.amount` (`reversed_at IS NULL`) |
| **Movimento de caixa** | Tesouraria — abertura, sangria, suprimento, fechamento do caixa físico | `CashRegister`/`CashMovement`, `services/cash_register.py` |

Faturamento e Recebido nunca se misturam dentro de uma mesma métrica:
nenhuma função de Faturamento soma `Payment.amount`; nenhuma função de
Recebido soma `OrderItem.price`. Movimento de caixa é uma granularidade
própria de tesouraria, calculada só em `services/cash_register.py` —
o Dashboard não duplica essa conta.

---

## 2. Competência de venda — regra central (correção #661)

```
sale_competence_expr()  (models/order.py)
    = COALESCE(Order.sale_competence_override, Order.created_at)
```

- **Default**: `Order.created_at` — a comanda é atribuída ao dia em
  que foi criada, não ao dia em que foi fechada/paga.
- **Override opcional**: `sale_competence_override` (migration 0055,
  "regularização temporária de vendas antigas") — preenchido SÓ quando
  o usuário escolhe conscientemente uma "Data da venda" diferente no
  fechamento (`OrderClose.sale_date`, `services/orders.py::
  close_order`; no fechamento consolidado, `ConsolidatedOrderClose.
  sale_dates` — um MAPA esparso `order_id -> date`, nunca uma data
  única pro lote inteiro, cada comanda ausente do mapa preserva sua
  própria competência). Nunca em massa automaticamente, sempre
  auditado via `AuditLog` (um registro por comanda alterada).
- **Permissão dedicada** (`orders.edit_sale_date`, migration 0068,
  concedida de fábrica só a OWNER/ADMIN): quem só tem `payments.
  register` fecha comandas normalmente, mas NUNCA altera a
  competência — `sale_date`/`sale_dates` preenchido sem essa permissão
  é 403, mesmo tendo `payments.register`. Gerenciável em Equipe e
  acessos (`ManageAccessDrawer`), independente dos 3 níveis de
  Comandas (mesmo padrão de `orders.reopen`).
- **Nunca usar**: `Order.closed_at` (quando foi fechada/paga — mistura
  competência com evento de caixa) nem `CashRegister.opened_at`/
  `closed_at` (sessão de caixa, não é competência de venda nenhuma).
- Mudar a competência **nunca** altera o valor de uma venda (preço,
  comissão, taxa) — só a data a que ela é atribuída em séries/relatórios
  por dia.

Usada por: Dashboard (todas as métricas de venda), Financeiro/Extrato
(`services/extract.py::_sale_item_rows` — corrigido nesta rodada para
parar de usar `closed_at`/`created_at` direto).

Exceções deliberadas que continuam em `Order.closed_at` (respondem uma
pergunta diferente de "qual a competência da venda"):
- **Novos clientes/retenção** (`_first_visit_by_client`,
  `_compute_retention_rate`) — quando o cliente foi de fato
  atendido/pagou pela primeira vez.
- **Comissão oficial** (`services/commissions.py`, tela Comissões,
  "Comissão Calculada") — decisão de negócio separada, não redesenhada.

## 3. Recebido — população própria

`Recebido` não compartilha a população de Faturamento. Soma
`Payment.amount` filtrando direto por `Payment.created_at` no período
(`_received_total`/`_received_series_values`). Uma comanda com
competência de venda em 20/09 mas paga em 25/09 aparece com Faturamento
em 20/09 e Recebido em 25/09 — dois eventos diferentes, cada um no seu
dia real.

Exceção: a Reconciliação Faturamento×Recebido (`RevenueReconciliation`,
drill-down de "revenue") usa `_received(data)` — o total pago da
comanda, qualquer data — porque responde "esta venda já foi paga?"
(por COMANDA), não "quanto entrou neste dia" (por PAGAMENTO).

## 4. Faturamento Líquido pós-taxas

`Faturamento Líquido = Faturamento - taxa da máquina/meio de
pagamento`. Métrica de VENDA, nunca "Recebido menos taxa" — a taxa por
bucket é lida de `Payment`, mas bucketizada pela competência de VENDA
da comanda, nunca por `Payment.created_at`.

Nunca descontar automaticamente comissões, despesas ou impostos desse
KPI (ver `nexasalon/CLAUDE.md` seção 15). "Resultado operacional"/
"lucro" só quando todas as fontes existirem e a semântica estiver
definida — ver Resultado operacional estimado abaixo.

## 5. Resultado operacional estimado — consistência de população

(Card do Dashboard, `available-result-card.tsx` — nome exibido
renomeado de "Resultado disponível"; o identificador interno
`_available_result` não muda.)

A Comissão OFICIAL (`services/commissions.py`, tela Comissões)
continua em `Order.closed_at` — decisão separada, nunca redesenhada
aqui. Mas dentro do Resultado operacional estimado, subtrair essa
comissão (população `closed_at`) de uma receita calculada em
população `sale_competence` seria matematicamente inconsistente mês a
mês. Por isso `_available_result` usa uma comissão ECONÔMICA PRÓPRIA
(`row.commission`), populada pela MESMA população de `data.orders` —
nunca uma segunda chamada a `commissions_service.get_overview`.
Receita e comissão do Resultado operacional estimado sempre somam a
mesma população. Isso é uma leitura deliberadamente diferente (mesmo
valor econômico por item, população diferente) da "Comissão
Calculada" oficial mostrada em outros lugares.

## 5.1 Caso real auditado — Atendimento vs. Competência de venda (`ingridmegahair`, 10/12/2026)

Auditoria encontrou 28 comandas da organização `ingridmegahair` com
competência efetiva (`COALESCE(sale_competence_override, created_at)`)
em 10/12/2026, somando R$ 14.280,00 — mas o ATENDIMENTO
(`Appointment.starts_at`) de 18 delas havia ocorrido em dias
ANTERIORES:

| Atendimento | Nº comandas | Valor após benefícios |
|---|---|---|
| 05/12 | 2 | R$ 980,00 |
| 08/12 | 6 | R$ 2.600,00 |
| 09/12 | 10 | R$ 8.120,00 |
| 10/12 | 10 | R$ 2.580,00 |
| **Total** | **28** | **R$ 14.280,00** |

Nenhuma das 28 usava `sale_competence_override` (todas `NULL`) — não
houve regularização manual nem bug de query: é a regra padrão
("competência = data de criação da comanda") funcionando exatamente
como desenhado, aplicada a um lançamento retroativo em lote (as 28
comandas foram criadas E fechadas em 10/12, para atendimentos de até 5
dias antes). O problema real era de VISIBILIDADE: nada no produto, no
momento do lançamento, deixava claro que aquele atendimento era de um
dia anterior — motivou o aviso de "comanda criada para atendimento de
data passada" (seção 14.1 de `nexasalon/CLAUDE.md`) e a idade/data
completa nos cards de "Comandas Abertas".

Regularizar esse caso específico (aplicar `sale_competence_override` =
dia real do atendimento nas 18 comandas antigas) é uma decisão de
negócio separada, nunca automática — sujeita a autorização explícita
do usuário, nunca disparada como efeito colateral de outra mudança.

---

## 6. Fechamento diário obrigatório do caixa

### 6.1 Caixa "pendente" (stale)

```
is_register_stale(session, organization_id, register)
```

Um caixa `OPEN` é considerado **pendente** (stale) quando foi aberto em
um dia operacional ANTERIOR ao dia operacional atual, no timezone
efetivo da organização/unidade (nunca UTC). Caixa fechado nunca é
stale. Caixa sem `branch_id` nunca é stale.

### 6.2 O que um caixa pendente bloqueia — e o que NUNCA bloqueia

Regra de negócio explícita (reversão deliberada de uma restrição
anterior mais ampla):

- **Bloqueia** (via `assert_operational_prerequisites(..., purpose=
  "payment")`, quando `block_if_previous_day_open` estiver ativo):
  pagamento de comanda (fechamento) e sangria/suprimento — operações
  genuinamente financeiras/de tesouraria.
- **NUNCA bloqueia**: criação de comanda, criação de agendamento,
  acesso à Agenda — mesmo com um caixa pendente aberto. Um caixa
  esquecido aberto de ontem não pode impedir a operação do salão hoje.

### 6.3 Avisos não-bloqueantes (UX)

- Banner "Caixa pendente de fechamento" na seção Caixa (`is_stale` em
  `CashRegisterRead`) com atalho para regularizar.
- No fechamento de um caixa, aviso (não-bloqueante) de quantas comandas
  ainda estão abertas, valor devido total e a competência mais antiga
  entre elas (`PendingOrdersPreview`/`pending_orders_preview`) — o
  botão "Fechar caixa" nunca fica desabilitado por esse aviso; o
  usuário pode reconhecer e seguir, ou ir revisar as comandas primeiro.
- Na comanda, aviso discreto (nunca bloqueante, nunca automático) se o
  atendimento (`Appointment.starts_at`) ocorreu em um dia anterior ao
  da criação da comanda — orienta a usar a "Data da venda" no
  fechamento (`OrderClose.sale_date`) para a correção correta, nunca
  altera a data automaticamente.

### 6.4 Concorrência

Fechamento de caixa, pagamento (fechamento de comanda) e sangria/
suprimento usam `SELECT ... FOR UPDATE` (`cash_register_repo.
get_for_update`) sobre a linha do `CashRegister` antes de ler/alterar
seu `status` — evita que um pagamento seja aceito no exato instante em
que outra transação fecha o mesmo caixa, o que excluiria esse
pagamento do `expected_amount` já congelado no fechamento (divergência
na contagem física, nunca perda real de dinheiro). Abertura de novo
caixa usa `pg_advisory_xact_lock` (não há linha pra travar antes do
primeiro insert).

---

## 7. Dado histórico nunca é recalculado com regra atual

Comissão usa snapshot (`commission_amount_snapshot`,
`commission_status=CALCULATED`) quando existir — nunca recalcula
histórico com a regra vigente hoje. Mudança de competência de venda
(`sale_competence_override`) nunca altera comissão, taxa ou qualquer
valor histórico já registrado — só a data de atribuição em
relatórios por dia.
