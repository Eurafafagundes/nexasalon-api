# NexaSalon API — Contexto de Desenvolvimento (Backend)

## 1. Projeto

Este repositório (`nexasalon-api`) é o backend (FastAPI / Python / PostgreSQL /
Alembic) do NexaSalon, parte do MESMO sistema que o frontend `nexasalon`
(Next.js / React / TypeScript).

O documento mestre completo, com todas as regras que valem para os DOIS
repositórios (filosofia de desenvolvimento, multi-tenancy, UX, testes,
relatório final etc.), vive em `nexasalon/CLAUDE.md`
(`C:\Users\rafaf\nexasalon\CLAUDE.md`). Este arquivo existe para que uma
sessão iniciada diretamente aqui também tenha, de imediato, as regras mais
críticas de segurança/produção — nunca o substitui.

Sempre que uma alteração puder envolver contrato de API, banco de dados,
autenticação, permissões/RBAC, regras de negócio, cálculos financeiros,
estoque, comanda, agenda ou Dashboard: **analisar os dois repositórios**
antes de implementar. Não assumir que o problema pertence só ao backend.

---

## 2. Credenciais locais

As credenciais reais NÃO ficam neste arquivo versionado.

Claude Code está autorizado a utilizar credenciais presentes no ambiente
LOCAL de desenvolvimento (`.env`, `.env.local`, `AGENTS.local.md`,
`CLAUDE.local.md` — todos ignorados pelo Git) para iniciar aplicações,
testar conexão, executar queries de diagnóstico, rodar testes locais e
validar configuração.

Nunca colocar secrets em código, commits, testes, logs ou documentação
versionada. Se precisar indicar uma credencial num relatório, mascarar:
`postgresql://usuario:***@host/database`.

**O `.env` local deste repositório pode apontar para um banco DIFERENTE do
de produção** (ex.: um projeto Neon antigo/outra região) — nunca assumir
que a `NEXASALON_DATABASE_URL` local é a de produção sem confirmação
explícita. Produção roda em Render, conectado ao Neon Virginia
(`us-east-1`); a credencial correta para qualquer operação em produção é
a configurada no próprio ambiente do serviço em produção, nunca a local.

---

## 3. Git e produção — PROIBIDO sem autorização

NUNCA executar sem autorização explícita do usuário: `git push`, deploy,
migration no Neon/produção, alteração de secrets de produção,
alteração/exclusão de dados reais, comandos destrutivos, reset
destrutivo, rebase destrutivo, force push, drop, truncate, alteração
destrutiva de schema.

Pode autonomamente: `git status`/`git diff`/`git log`, criar branch
local, editar arquivos, rodar testes/lint/typecheck/build, criar
migrations localmente, preparar commits locais.

Antes de push/deploy/migration produção: PARAR. Mostrar o que será
enviado, hashes, migrations envolvidas, riscos, comando/operação
necessária. Esperar autorização.

---

## 4. Migrations

Nunca editar migration já existente/aplicada.

Nova alteração de schema:

1. descobrir HEAD real (`alembic heads`, nunca assumir pela
   documentação nem por migrations locais não commitadas — ex.:
   Comissão Condicional);
2. criar nova migration linear a partir do HEAD real;
3. revisar upgrade/downgrade/constraints/índices/RLS/dados existentes;
4. testar quando o ambiente permitir; se não puder, documentar.

Não aplicar automaticamente no Neon.

### 4.1 Coordenação obrigatória entre Migration e Deploy

Regra de segurança OBRIGATÓRIA para qualquer mudança que envolva schema
(nova coluna, nova tabela, nova constraint, novo índice, nova permissão
seedada por migration):

1. Identificar ANTECIPADAMENTE, ainda durante a implementação, se a
   mudança altera schema — nunca descobrir isso só depois do deploy.
2. Verificar a cadeia de migrations e o HEAD real publicado em
   `origin/main` antes de criar uma migration nova.
3. Confirmar explicitamente qual é o banco de produção correto antes de
   qualquer operação (Neon Virginia, `us-east-1`) — nunca assumir,
   nunca usar `.env`/credencial local de outro projeto/região para
   operação em produção.
4. Garantir um ponto de recuperação (backup/branch/PITR confirmado) no
   Neon antes de qualquer migration em produção.
5. Solicitar autorização explícita do usuário para QUALQUER operação em
   produção — migration, deploy, ou as duas.
6. Coordenar migration e deploy de modo que código incompatível com o
   schema NUNCA fique rodando em produção, mesmo que brevemente:
   - Migration aditiva e retrocompatível (nova coluna nullable/com
     default, nova tabela, novo índice, nova permissão): aplicar a
     migration ANTES do deploy do código que depende dela.
   - Migration que remove/renomeia algo que o código antigo ainda usa:
     deploy do código que para de usar o campo ANTES da migration que
     o remove.
   - Nunca fazer push do código dependente e deixar a migration "para
     depois" sem coordenação explícita — foi exatamente isso que
     causou o incidente de 24/11/2026 (ver precedente abaixo).
7. Migration NUNCA roda automaticamente no startup da aplicação —
   permanece operação administrativa explícita, mesmo quando aditiva e
   de baixo risco.
8. Após qualquer deploy/migration em produção, validar os ENDPOINTS
   REAIS afetados pela mudança (requisição/consulta funcional de
   verdade, contra dado real, inclusive casos antigos/históricos) —
   nunca considerar `healthz`/`readyz` suficientes; eles não exercitam
   o código que mudou.
9. Uma implementação NUNCA é considerada concluída em produção enquanto
   houver migration pendente de aplicação — "commitado e com push" não
   é "funcionando em produção".
10. A Comissão Condicional (migrations locais 0053/0054, ainda não
    commitadas) nunca pode ser aplicada/deployada como efeito colateral
    de nenhuma operação acima — sempre preservada isolada.

#### Precedente técnico: incidente das migrations 0058/0059 (24/11/2026)

A Central de Observações do Cliente foi publicada (push do backend
alterando `Appointment`/`AuditLog` e adicionando `client_observations`)
sem que as migrations 0058/0059 tivessem sido aplicadas em produção como
passo separado. O Render fez deploy automático do código novo a partir
do push em `main`; o ORM passou a declarar colunas (`notes_version`,
`notes_updated_at`, `notes_updated_by_name`) inexistentes no banco real
— toda consulta de `Appointment` (inclusive a Agenda) passou a falhar,
dando a impressão de que agendamentos históricos haviam desaparecido.
Nenhum dado foi perdido; o problema era puramente código-vs-schema fora
de sincronia.

Diagnóstico e correção (mesmo dia): confirmado via SSH no Render que o
commit deployado era o esperado e que `alembic_version` ainda apontava
para a revisão anterior (`0057`); criado um ponto de recuperação (branch
Neon a partir de `production`, com dado e schema) antes de qualquer
ação; aplicado `alembic upgrade 0059` diretamente no ambiente do Render
(mesma conexão administrativa já usada em runtime); validado `alembic
current`, as colunas/tabela/RLS/permissão novas, a contagem de
agendamentos antes/depois (sem perda), a serialização real de
agendamentos antigos e recentes, e a leitura da Central de Observações
— só então a Agenda foi confirmada restabelecida.

Lição fixada nas regras acima: migration e deploy do código dependente
precisam ser tratados como UMA operação coordenada, nunca dois passos
independentes que podem ficar dessincronizados.

---

## 5. Banco de dados

Runtime usa o role de aplicação (`NEXASALON_DATABASE_URL`);
migration/administração usa role administrativo/owner
(`NEXASALON_MIGRATIONS_DATABASE_URL`). Nunca usar o owner como conexão
normal da aplicação sem necessidade. Multi-tenant: toda query nova revisa
isolamento por `organization_id`/RLS; nunca aceitar `organization_id`
arbitrário vindo do frontend.

---

## 6. Qualidade

Antes de concluir, conforme disponível: `ruff`, `mypy`,
`py_compile`/import sanity, `pytest`. Não atribuir erros antigos à
implementação nova — distinguir erro novo de baseline pré-existente.

Para o restante das regras (filosofia de desenvolvimento, estoque,
comandas, financeiro, comissões, UX, formato do relatório final etc.),
ver `nexasalon/CLAUDE.md`.

---

## 7. Integridade financeira — competência e fechamento de caixa

Definição completa de cada indicador (Faturamento/Venda, Recebido,
Movimento de caixa, Faturamento Líquido, Resultado Disponível) e das
regras de competência de venda/fechamento de caixa: ver
`INDICADORES_FINANCEIROS.md` (fonte oficial, não duplicar aqui).

Resumo das regras que todo código novo precisa respeitar:

- Competência de venda = `sale_competence_expr()` =
  `COALESCE(Order.sale_competence_override, Order.created_at)` —
  nunca `Order.closed_at`. Dashboard e Financeiro/Extrato sempre
  concordam nessa fonte.
- Um caixa `OPEN` aberto em dia operacional anterior (`is_register_
  stale`) bloqueia SÓ pagamento/sangria/suprimento
  (`purpose="payment"`) — NUNCA criação de comanda, criação de
  agendamento ou acesso à Agenda.
- Pagamento, sangria/suprimento e fechamento de caixa travam a linha
  do `CashRegister` (`SELECT ... FOR UPDATE`) antes de ler/alterar
  `status`, para nunca aceitar uma movimentação financeira fora do
  snapshot já congelado de um fechamento concorrente.
- Comissão usa snapshot histórico quando existir — nunca recalcula
  histórico com a regra vigente hoje.

---

## 8. Homologação visual/funcional via GitHub Actions + Playwright

Padrão ESTABELECIDO (Fase E, "Homologação Final") para validar uma
mudança full-stack contra um navegador real quando pytest/Vitest
isolados não bastam — fixado aqui pra não reabrir esta discussão a
cada rodada.

**Quando usar**: o pedido exige evidência visual (screenshot) e/ou um
fluxo real pelo navegador (login, cliques, formulários) contra
backend+frontend rodando de verdade, não só testes de componente/
unidade.

**Infra permitida** (confirmado nesta máquina: sem Docker, sem WSL,
`pgserver` já descartado por instabilidade no Windows):

- Postgres descartável SÓ via `services: postgres: image: postgres:16`
  de um job do GitHub Actions, numa branch isolada (ex.:
  `ci/homologacao-fase-e`) — nunca os bancos Neon reais (São Paulo dev
  ou Virginia produção), nunca instalar Postgres/pgserver no Windows
  local.
- `alembic upgrade head` roda DENTRO do job, contra esse Postgres
  efêmero — não é a mesma restrição de "nunca migration automática em
  produção" (seção 4), é um banco que morre com o job.

**Seed de dados fictícios**: um script Python (ver `scripts/
seed_homologacao_fase_e.py`) que usa a API HTTP REAL (signup → login →
branches/professionals/services/clients/appointments/orders/cash-
registers, mesma sequência já provada em `tests/test_orders_api.py`) —
nunca INSERT direto simulando o domínio. Só usa SQL direto
(`psycopg`) para o que a API não permite de propósito: retroagir
`created_at`/`starts_at` pra simular cenários históricos (caixa de dia
anterior, comanda criada em outro dia) — mesmo padrão já usado por
`tests/test_cash_register.py::_make_stale`. CPF fictício de checksum
válido já padronizado em toda a suíte: `11144477735`.

**Checkout cross-repo**: o workflow vive no `nexasalon-api` e faz
`actions/checkout` de um SEGUNDO repositório (`Eurafafagundes/
nexasalon`, também público) numa ref isolada própria (ex.: a mesma
branch de feature, nunca `main`), em subdiretório `frontend/`. Os dois
repositórios são públicos — não precisa de token extra pra isso.

**Playwright**: `@playwright/test` + Chromium (`npx playwright install
--with-deps chromium`), login real feito UMA vez em `global-setup.ts`
(storageState reaproveitado pelos demais testes) — evita bater no rate
limit de login (10 tentativas/5min, `core/config.py`). Regras
financeiras que são mais confiáveis de verificar via resposta JSON da
própria API (ex.: competência de venda, valor exato de um KPI) usam o
`request` context do Playwright direto contra o backend, sem depender
de seletor de UI frágil (calendário, date-picker); o que exige
navegador de verdade (banners, avisos, bloqueio de formulário,
responsividade, captura visual) usa `page`.

**Evidência sem precisar de token**: `GET .../actions/artifacts/{id}/
zip` retorna 401 mesmo em repositório público — o artifact
(screenshots + `playwright-report/`) fica disponível pro USUÁRIO
baixar pela UI do Actions, mas o agente não consegue abrir o zip
sozinho. Por isso cada cenário também vira uma anotação `::notice`/
`::error` PASS/FAIL (`e2e/report-annotations.js`, lendo o reporter
`json` do Playwright) — lido via `GET /repos/{owner}/{repo}/check-
runs/{id}/annotations`, sem autenticação, mesmo padrão já usado pra ler
resultado de pytest em CI.

**Achado permanente sobre dark mode**: NexaSalon NÃO tem um toggle
global de tema claro/escuro — é um app de tema único, com UMA seção
decorativa sempre-escura (hero do Dashboard, `.bg-dashboard-hero`,
`globals.css`, comentário explícito "não transformar todas as páginas
em dark"). `tone="dark"|"light"` em `filters-bar.tsx`/`select.tsx` é só
um prop de estilo pra esses componentes renderizarem sobre esse hero —
nunca inventar um teste de "alternar dark mode" que não corresponde a
nenhuma feature real.
