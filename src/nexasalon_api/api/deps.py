"""Dependencies compartilhadas das rotas.

`get_current_actor` decide, em tempo de execução, entre dois caminhos:

  - Autenticação REAL (padrão): decodifica o JWT de acesso do header
    `Authorization: Bearer <token>`, reconfirma no banco — a cada
    request, nunca a partir de um valor cacheado no token — que o
    usuário está ativo e a membership está ACTIVE, e recalcula as
    permissões efetivas do zero.
  - DEV ONLY (`core/dev_auth.py`): mantido apenas para testes/desenvolvimento
    local, exatamente como pedido ("mantendo o modo DEV apenas para
    testes locais"). Só é alcançável se `NEXASALON_DEV_AUTH_ENABLED=true`
    E `environment != production` — as mesmas duas barreiras da Etapa 2C
    continuam valendo, agora reforçadas por uma TERCEIRA: mesmo com a
    flag ligada, isso nunca é o caminho padrão — é preciso opt-in
    explícito no ambiente.

Nenhuma rota deve importar `dev_auth` ou `core.security` diretamente —
este módulo é o único seam de troca.
"""
import uuid
from collections.abc import Generator
from dataclasses import dataclass

from fastapi import Depends, Request, Security
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import text
from sqlalchemy.orm import Session

from nexasalon_api.core.actor import ActorContext
from nexasalon_api.core.config import settings
from nexasalon_api.core.db import SessionLocal
from nexasalon_api.core.dev_auth import get_current_actor_DEV_ONLY
from nexasalon_api.core.exceptions import (
    CsrfRequiredError,
    ForbiddenError,
    NotFoundError,
    TooManyRequestsError,
    UnauthorizedError,
)
from nexasalon_api.core.rate_limit import rate_limiter
from nexasalon_api.core.security import (
    InvalidTokenError,
    TokenType,
    decode_token,
    hash_opaque_token,
)
from nexasalon_api.models.enums import MembershipStatus
from nexasalon_api.models.organization import Organization
from nexasalon_api.repositories import (
    auth_event_repo,
    customer_account_repo,
    membership_repo,
    organization_repo,
    professional_repo,
    user_repo,
)
from nexasalon_api.services import agenda_access
from nexasalon_api.services.auth import compute_effective_permissions

_bearer_scheme = HTTPBearer(auto_error=False)


def _get_real_current_actor(
    credentials: HTTPAuthorizationCredentials | None,
) -> ActorContext:
    if credentials is None or not credentials.credentials:
        raise UnauthorizedError("Token de acesso ausente.")

    try:
        payload = decode_token(credentials.credentials)
    except InvalidTokenError as exc:
        raise UnauthorizedError("Token de acesso inválido ou expirado.") from exc

    if payload.get("type") != TokenType.ACCESS.value:
        raise UnauthorizedError("Tipo de token inválido para esta operação.")

    try:
        user_id = uuid.UUID(payload["sub"])
        organization_id = uuid.UUID(payload["org_id"])
        membership_id = uuid.UUID(payload["membership_id"])
    except (KeyError, ValueError) as exc:
        raise UnauthorizedError("Token de acesso malformado.") from exc

    session = SessionLocal()
    try:
        session.execute(
            text("SELECT set_config('app.current_user_id', :uid, true)"), {"uid": str(user_id)}
        )
        session.execute(
            text("SELECT set_config('app.current_org_id', :oid, true)"), {"oid": str(organization_id)}
        )

        user = user_repo.get(session, user_id)
        if user is None or not user.is_active:
            raise UnauthorizedError("Usuário inválido ou inativo.")

        # Cross-tenant e membership inativa são cortados aqui, sempre a
        # partir do banco — nunca do que o token "lembra". Um usuário da
        # organização A não consegue, mesmo manipulando IDs, chegar aos
        # dados da B: o token só é aceito para a org com a qual ele foi
        # emitido, e essa membership é reconferida a cada request.
        #
        # Item de performance (Etapa 2A, "quick win 3") —
        # `get_with_user_and_role` busca `membership` JÁ com `.role`
        # resolvido no mesmo JOIN (1 SELECT em vez de 2: antes,
        # `membership_repo.get` + `rbac_repo.get_role` separados). O
        # fetch de `user` acima continua EXATAMENTE como antes — uma
        # busca independente por `user_id` (não via `membership.user`)
        # — de propósito: preserva, sem nenhuma alteração, a ordem e o
        # tipo exato de erro em qualquer cenário, inclusive um token
        # adulterado/obsoleto onde `membership.user_id` divergisse de
        # `user_id` (nunca acontece com um token emitido por este
        # sistema, mas o comportamento continua idêntico ao de antes
        # mesmo nesse caso hipotético). `compute_effective_permissions`
        # não foi tocado.
        membership = membership_repo.get_with_user_and_role(session, membership_id)
        if (
            membership is None
            or membership.user_id != user_id
            or membership.organization_id != organization_id
        ):
            raise ForbiddenError("Membership associada a este token não é mais válida.")
        if membership.status != MembershipStatus.ACTIVE:
            raise ForbiddenError("Membership inativa — acesso revogado.")

        role = membership.role
        permissions = compute_effective_permissions(session, membership)
        professional = professional_repo.get_by_user(session, organization_id, user_id)

        # Escopo granular de agenda — ver services/agenda_access.py.
        # `None` (ALL) é o caso comum e não bate no banco de novo além
        # do SELECT já feito acima para resolver `membership`. Busca os
        # dois de uma vez (`resolve_viewable_and_editable_ids`, item de
        # performance "quick win 1") em vez de duas chamadas separadas
        # que repetiam a MESMA query quando view/edit são ambos
        # SELECTED — mesma regra de escopo exata, só uma query a menos
        # por requisição autenticada.
        viewable_ids, editable_ids = agenda_access.resolve_viewable_and_editable_ids(session, membership)
        actor = ActorContext(
            organization_id=organization_id,
            user_id=user_id,
            membership_id=membership_id,
            role_id=membership.role_id,
            role_name=role.name if role is not None else "",
            permissions=permissions,
            professional_id=professional.id if professional is not None else None,
            agenda_viewable_professional_ids=viewable_ids,
            agenda_editable_professional_ids=editable_ids,
        )
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()

    return actor


def get_current_actor(
    credentials: HTTPAuthorizationCredentials | None = Security(_bearer_scheme),
) -> ActorContext:
    # `not in (staging, production)` — mesma trava dupla de
    # `core/config.py` (que já recusa a aplicação subir com dev_auth=true
    # nesses ambientes), reforçada aqui em runtime como segunda barreira.
    if settings.dev_auth_enabled and settings.environment not in ("staging", "production"):
        return get_current_actor_DEV_ONLY()
    return _get_real_current_actor(credentials)


@dataclass(frozen=True)
class CustomerActor:
    """Quem está autenticado como CLIENTE final (CustomerAccount) —
    equivalente ao `ActorContext` de funcionário, mas deliberadamente um
    tipo DIFERENTE (Bloco 7/9: "sessão de cliente separada semanticamente
    do Actor interno"). Nenhuma rota interna aceita este tipo, e
    `get_current_customer` nunca aceita um token de funcionário — ver
    docstring de `TokenType.CUSTOMER_ACCESS` em `core/security.py`."""

    customer_account_id: uuid.UUID


def get_current_customer(
    credentials: HTTPAuthorizationCredentials | None = Security(_bearer_scheme),
) -> CustomerActor:
    """Dependency das rotas da Conta da Cliente (Bloco 9) — só aceita
    `type == "customer_access"`. Um token de FUNCIONÁRIO (`type ==
    "access"`) é rejeitado aqui, e um token de CLIENTE é igualmente
    rejeitado por `get_current_actor`/`_get_real_current_actor` (que só
    aceita `type == "access"`) — a separação é garantida nos DOIS
    sentidos, sem depender de um segredo JWT diferente."""
    if credentials is None or not credentials.credentials:
        raise UnauthorizedError("Token de acesso ausente.")
    try:
        payload = decode_token(credentials.credentials)
    except InvalidTokenError as exc:
        raise UnauthorizedError("Token de acesso inválido ou expirado.") from exc
    if payload.get("type") != TokenType.CUSTOMER_ACCESS.value:
        raise UnauthorizedError("Tipo de token inválido para esta operação.")
    try:
        customer_account_id = uuid.UUID(payload["sub"])
    except (KeyError, ValueError) as exc:
        raise UnauthorizedError("Token de acesso malformado.") from exc

    session = SessionLocal()
    try:
        account = customer_account_repo.get(session, customer_account_id)
        if account is None or not account.is_active:
            raise UnauthorizedError("Conta inválida ou inativa.")
    finally:
        session.close()

    return CustomerActor(customer_account_id=customer_account_id)


def get_customer_db() -> Generator[Session, None, None]:
    """Sessão por request para as rotas de `customer_auth.py` que não
    dependem de uma Organization (register/login/me) — `customer_accounts`
    é global e SEM RLS (mesmo padrão de `users`), então não há
    `app.current_org_id` nenhum pra setar aqui."""
    session = SessionLocal()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def rate_limit_customer_register(request: Request) -> None:
    if not settings.rate_limit_enabled:
        return
    rate_limiter.hit(
        f"customer_register:{_client_ip(request)}",
        max_attempts=settings.rate_limit_customer_register_max_attempts,
        window_seconds=settings.rate_limit_customer_register_window_seconds,
    )


def rate_limit_customer_login(request: Request) -> None:
    if not settings.rate_limit_enabled:
        return
    rate_limiter.hit(
        f"customer_login:{_client_ip(request)}",
        max_attempts=settings.rate_limit_customer_login_max_attempts,
        window_seconds=settings.rate_limit_customer_login_window_seconds,
    )


def rate_limit_customer_refresh(request: Request) -> None:
    if not settings.rate_limit_enabled:
        return
    rate_limiter.hit(
        f"customer_refresh:{_client_ip(request)}",
        max_attempts=settings.rate_limit_customer_refresh_max_attempts,
        window_seconds=settings.rate_limit_customer_refresh_window_seconds,
    )


def require_permission(permission_key: str):
    """Dependency factory de autorização. Uso numa rota:

        @router.post("/professionals")
        def create_professional(
            ...,
            actor: ActorContext = Depends(require_permission("professionals.manage")),
        ): ...

    O backend é sempre a autoridade final — esconder um botão no
    frontend não substitui esta checagem."""

    def _dependency(actor: ActorContext = Depends(get_current_actor)) -> ActorContext:
        if permission_key not in actor.permissions:
            raise ForbiddenError(f"Permissão '{permission_key}' é necessária para esta ação.")
        return actor

    return _dependency


def require_any_permission(*permission_keys: str):
    """Como `require_permission`, mas passa se o ator tiver PELO MENOS
    UMA das permissions informadas — uso típico: uma rota de leitura que
    aceita tanto `agenda.view_own` quanto `agenda.view_all` (a diferença
    de ESCOPO dentro da rota, não se ela é acessível, fica por conta do
    service layer)."""

    def _dependency(actor: ActorContext = Depends(get_current_actor)) -> ActorContext:
        if not any(key in actor.permissions for key in permission_keys):
            keys = "' ou '".join(permission_keys)
            raise ForbiddenError(f"Permissão '{keys}' é necessária para esta ação.")
        return actor

    return _dependency


def _client_ip(request: Request) -> str:
    """IP do cliente para as chaves de rate limiting (`login:<ip>` etc.).

    Isto NÃO é uma verdade genérica sobre `X-Forwarded-For` — é uma
    decisão por PROVEDOR, por isso lida de `settings.client_ip_strategy`
    (ver docstring do campo em `core/config.py`) em vez de fixa no
    código. Revisão feita explicitamente a pedido do usuário: reavaliar
    se é seguro confiar cegamente na primeira posição do header antes
    de usá-la pra rate limiting.

    NÃO usamos o `ProxyHeadersMiddleware`/`--proxy-headers` genérico do
    uvicorn nem `--forwarded-allow-ips='*'`. Esse mecanismo assume a
    topologia mais comum, onde o proxy ANEXA o IP real ao FINAL da
    lista `X-Forwarded-For` e você configura quantos "saltos" confiar a
    partir da direita — o oposto do que a Render faz (ver abaixo), o
    que tornaria esse mecanismo genérico explorável aqui.

    O QUE FOI VERIFICADO (Etapa 3C):
    A topologia real, confirmada por documentação oficial da Render
    ("How Render handles DDoS attacks", render.com/articles, abr/2026):
    todo tráfego passa por Cloudflare e DEPOIS pelo Load Balancer da
    Render antes de chegar no processo da aplicação — não há rota
    direta até o uvicorn. O mesmo artigo (seção "Rate limiting"), ao
    ensinar como fazer rate limiting por IP na própria Render, usa
    exatamente `x-forwarded-for.split(',')[0]` como exemplo oficial —
    ou seja, a própria Render instrui os clientes a confiar na primeira
    posição do header pra esse fim. Um tópico do fórum de feedback da
    Render descreve o mecanismo por trás disso: a borda grava o IP real
    do cliente na primeira posição em toda requisição, mas NÃO limpa
    nada que o cliente já tenha mandado depois dela — um cliente
    malicioso pode mandar `X-Forwarded-For: 1.1.1.1, 2.2.2.2` e o header
    que a aplicação recebe fica `<ip-real>, 1.1.1.1, 2.2.2.2`.

    LIMITAÇÃO HONESTA: isso é documentação de produto/comunidade da
    Render, não uma especificação formal e assinada do header — a
    garantia depende da Render manter esse comportamento (posição 0
    sempre escrita pela borda, nunca pelo cliente) e não temos como
    validar isso de dentro da aplicação, só confiar no que está
    documentado. Por isso a posição 0 é a ÚNICA posição usada (nunca a
    última, nunca "N saltos a partir da direita", nunca a lista
    inteira) — e por isso a estratégia é trocável por config
    (`client_ip_strategy=socket_only`) sem alterar código, caso essa
    suposição precise ser revista (mudança de provedor, ou dúvida sobre
    a topologia atual). `socket_only` usa só o peer TCP direto
    (`request.client`) — na Render isso é o IP do próprio Load
    Balancer, igual pra todo mundo, o que faz o rate limiting por IP
    virar, na prática, um limite global do serviço; é o preço de não
    confiar em nenhum header.

    Em ambiente local/testes (sem proxy na frente), o header
    simplesmente não vem e o fallback pro peer TCP é o comportamento
    correto e esperado em qualquer uma das duas estratégias.
    """
    if settings.client_ip_strategy == "trust_first_proxy_hop":
        forwarded_for = request.headers.get("x-forwarded-for")
        if forwarded_for:
            real_ip = forwarded_for.split(",")[0].strip()
            if real_ip:
                return real_ip
    return request.client.host if request.client else "unknown"


def rate_limit_login(request: Request) -> None:
    if not settings.rate_limit_enabled:
        return
    rate_limiter.hit(
        f"login:{_client_ip(request)}",
        max_attempts=settings.rate_limit_login_max_attempts,
        window_seconds=settings.rate_limit_login_window_seconds,
    )


def rate_limit_signup(request: Request) -> None:
    if not settings.rate_limit_enabled:
        return
    rate_limiter.hit(
        f"signup:{_client_ip(request)}",
        max_attempts=settings.rate_limit_signup_max_attempts,
        window_seconds=settings.rate_limit_signup_window_seconds,
    )


def rate_limit_refresh(request: Request) -> None:
    """Rodada "logout indevido pt.2" — DUAS checagens independentes,
    sempre nesta ordem (sessão primeiro): a sessão com problema é
    interceptada ANTES de consumir o orçamento compartilhado do IP,
    então um funcionário com rede ruim nunca bloqueia os colegas no
    mesmo estabelecimento/IP. Nenhuma correção automática do frontend
    (retry/backoff) consegue contornar isto — rejeição aqui acontece
    ANTES de `services/auth.py::refresh` existir, por isso a telemetria
    é gravada aqui mesmo, nunca lá (ver `auth_event_repo.record_safe`,
    nunca `auth_event_repo.create` direto — este código não tem uma
    sessão de banco própria aberta pra reaproveitar)."""
    if not settings.rate_limit_enabled:
        return
    correlation_id = getattr(request.state, "request_id", None)
    raw_refresh_token = request.cookies.get(settings.refresh_cookie_name)
    if raw_refresh_token:
        try:
            rate_limiter.hit(
                f"refresh_session:{hash_opaque_token(raw_refresh_token)}",
                max_attempts=settings.rate_limit_refresh_session_max_attempts,
                window_seconds=settings.rate_limit_refresh_session_window_seconds,
            )
        except TooManyRequestsError:
            auth_event_repo.record_safe(
                event_type="refresh_rate_limited_session", correlation_id=correlation_id
            )
            raise
    try:
        rate_limiter.hit(
            f"refresh:{_client_ip(request)}",
            max_attempts=settings.rate_limit_refresh_max_attempts,
            window_seconds=settings.rate_limit_refresh_window_seconds,
        )
    except TooManyRequestsError:
        auth_event_repo.record_safe(event_type="refresh_rate_limited_ip", correlation_id=correlation_id)
        raise


def rate_limit_select_organization(request: Request) -> None:
    if not settings.rate_limit_enabled:
        return
    rate_limiter.hit(
        f"select_org:{_client_ip(request)}",
        max_attempts=settings.rate_limit_select_organization_max_attempts,
        window_seconds=settings.rate_limit_select_organization_window_seconds,
    )


def require_csrf_header(request: Request) -> None:
    """Mitigação CSRF para as duas rotas que dependem do cookie HttpOnly
    do refresh token (`/auth/refresh`, `/auth/logout`) — posse automática
    de cookie pelo browser é exatamente o vetor clássico de CSRF. Exige
    um header customizado simples de presença; não precisa ser um
    "segredo" porque:

      1. Um `<form>` cross-site (o vetor mais simples de CSRF) não
         consegue adicionar headers customizados a uma submissão.
      2. Um `fetch`/XHR cross-site com header customizado dispara
         preflight de CORS — e `cors_allowed_origins` (main.py) barra
         qualquer origin que não seja o frontend real.

    Login não precisa disso: não depende de nenhum cookie ambiente, o
    próprio corpo da requisição já é a prova de posse das credenciais."""
    if request.headers.get(settings.csrf_header_name) is None:
        # Mesmo raciocínio de `rate_limit_refresh` acima: rejeição
        # ANTES de `services/auth.py` existir — sem isto, este motivo de
        # falha nunca aparecia em `auth_events`, mesmo sendo um dos
        # pontos de rejeição mais cedo do fluxo de refresh/logout.
        auth_event_repo.record_safe(
            event_type="refresh_csrf_missing",
            correlation_id=getattr(request.state, "request_id", None),
            detail=request.url.path,
        )
        raise CsrfRequiredError(
            f"Header '{settings.csrf_header_name}' é obrigatório nesta rota (proteção CSRF)."
        )


def rate_limit_public_booking_create(request: Request) -> None:
    """Rate limit ESTRITO na confirmação (POST) — mais apertado que o de
    navegação (`get_public_context`, abaixo): é o endpoint que de fato
    escreve dado (cria Client/Appointment), o alvo mais valioso pra
    abuso automatizado num endpoint sem login nenhum."""
    if not settings.rate_limit_enabled:
        return
    rate_limiter.hit(
        f"public_booking_create:{_client_ip(request)}",
        max_attempts=settings.rate_limit_public_booking_create_max_attempts,
        window_seconds=settings.rate_limit_public_booking_create_window_seconds,
    )


@dataclass
class PublicBookingContext:
    """Sessão + organização já resolvida pra uma request da página
    pública de Agendamento Online (Etapa K) — devolvido por
    `get_public_context` pras rotas de `api/v1/public_booking.py`."""

    session: Session
    organization: Organization


def get_public_context(
    organization_slug: str, request: Request
) -> Generator[PublicBookingContext, None, None]:
    """Dependency-raiz das rotas PÚBLICAS de agendamento — SEM
    autenticação nenhuma (o pedido é explícito: "sem login"), então não
    existe `ActorContext`/`organization_id` de saída como em `get_db`.

    RLS (ver docstring completa na migration 0028): `organizations` tem
    `FORCE ROW LEVEL SECURITY`, então buscar por slug ANTES de conhecer
    `organization_id` normalmente devolveria zero linhas. O flag
    `app.public_booking_lookup` liga uma segunda policy, estritamente
    `FOR SELECT` e só nesta tabela, só pelo tempo desta única consulta —
    desligado de novo logo em seguida. A partir daí, `app.current_org_id`
    é setado como em QUALQUER request autenticada, e todo o resto da
    request (serviços, profissionais, disponibilidade, criação do
    agendamento) fica sob a MESMA RLS de tenant isolation de sempre —
    nunca um bypass geral.

    Uma organização com `online_booking_enabled=false` (ou slug
    inexistente) devolve 404 igual — nunca revela se o slug existe mas
    está com a página desativada (item de segurança: não vazar
    existência de organização por enumeração de slug)."""
    if settings.rate_limit_enabled:
        rate_limiter.hit(
            f"public_booking:{_client_ip(request)}",
            max_attempts=settings.rate_limit_public_booking_max_attempts,
            window_seconds=settings.rate_limit_public_booking_window_seconds,
        )

    session = SessionLocal()
    try:
        session.execute(text("SELECT set_config('app.public_booking_lookup', 'true', true)"))
        organization = organization_repo.get_by_slug(session, organization_slug)
        session.execute(text("SELECT set_config('app.public_booking_lookup', 'false', true)"))

        if organization is None or not organization.online_booking_enabled:
            raise NotFoundError("Página de agendamento não encontrada.")

        session.execute(
            text("SELECT set_config('app.current_org_id', :oid, true)"), {"oid": str(organization.id)}
        )
        yield PublicBookingContext(session=session, organization=organization)
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


@dataclass
class PublicPageContext:
    """Sessão + organização resolvida pra uma request da página pública
    NexaLink (`api/v1/public_page.py`) — mesmo papel de
    `PublicBookingContext`, dependency própria (nunca reaproveita
    `get_public_context`, que é especificamente do Agendamento Online e
    checa `online_booking_enabled`, uma flag DIFERENTE de
    `OrganizationPublicPage.is_enabled`)."""

    session: Session
    organization: Organization


def get_public_page_context(
    organization_slug: str, request: Request
) -> Generator[PublicPageContext, None, None]:
    """Dependency-raiz das rotas PÚBLICAS do NexaLink — mesmo mecanismo
    de `get_public_context` (flag de sessão `app.public_booking_lookup`
    pra resolver a organização por slug sob RLS, depois `app.
    current_org_id` normal). A condição de 404 aqui é só sobre o slug
    existir — `OrganizationPublicPage.is_enabled` é checado DEPOIS, em
    `services/public_page.py::get_public_page` (mesma mensagem de erro,
    anti-enumeração: slug inexistente e página desativada são
    estruturalmente indistinguíveis por fora).

    DELIBERADAMENTE sem rate limit embutido aqui (diferente de
    `get_public_context`) — esta MESMA dependency serve tanto o `GET`
    (navegação, limite mais apertado) quanto o `POST /events` (cliques,
    limite bem mais generoso); embutir um limite aqui faria o mais
    apertado sempre vencer no endpoint de eventos, por mais que o
    específico fosse maior. Cada rota chama explicitamente o limite
    certo (`rate_limit_public_page_nav`/`rate_limit_public_page_event`,
    abaixo) ANTES de depender disto."""
    session = SessionLocal()
    try:
        session.execute(text("SELECT set_config('app.public_booking_lookup', 'true', true)"))
        organization = organization_repo.get_by_slug(session, organization_slug)
        session.execute(text("SELECT set_config('app.public_booking_lookup', 'false', true)"))

        if organization is None:
            raise NotFoundError("Página não encontrada.")

        session.execute(
            text("SELECT set_config('app.current_org_id', :oid, true)"), {"oid": str(organization.id)}
        )
        yield PublicPageContext(session=session, organization=organization)
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def rate_limit_public_page_nav(request: Request) -> None:
    """Rate limit da NAVEGAÇÃO (`GET /public/s/{slug}`) — chamado
    explicitamente pela rota (`api/v1/public_page.py::get_public_page`),
    nunca embutido em `get_public_page_context` (ver docstring lá)."""
    if not settings.rate_limit_enabled:
        return
    rate_limiter.hit(
        f"public_page:{_client_ip(request)}",
        max_attempts=settings.rate_limit_public_page_max_attempts,
        window_seconds=settings.rate_limit_public_page_window_seconds,
    )


def rate_limit_public_page_event(request: Request) -> None:
    """Rate limit do POST de eventos (clique/visualização) — mais
    permissivo que o de criar agendamento (cliques são esperados em
    volume maior que reservas), mas suficiente pra impedir flood
    automatizado/inflação de métrica."""
    if not settings.rate_limit_enabled:
        return
    rate_limiter.hit(
        f"public_page_event:{_client_ip(request)}",
        max_attempts=settings.rate_limit_public_page_event_max_attempts,
        window_seconds=settings.rate_limit_public_page_event_window_seconds,
    )


def get_db(actor: ActorContext = Depends(get_current_actor)) -> Generator[Session, None, None]:
    """Sessão por request. Seta `app.current_org_id` (e `app.current_user_id`,
    para as poucas policies com cláusula de auto-acesso) via `SET LOCAL` —
    escopado à transação da request, nunca vaza pra outra request que
    reuse a mesma conexão do pool. RLS é a segunda barreira: toda query
    de repository também filtra `organization_id` explicitamente."""
    session = SessionLocal()
    try:
        session.execute(
            text("SELECT set_config('app.current_org_id', :oid, true)"), {"oid": str(actor.organization_id)}
        )
        session.execute(
            text("SELECT set_config('app.current_user_id', :uid, true)"), {"uid": str(actor.user_id)}
        )
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
