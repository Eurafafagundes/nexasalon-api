"""Testes obrigatórios da Etapa 2D — autenticação, RBAC (incluindo as
rotas herdadas da Etapa 2C), transporte de tokens (cookie + CSRF),
convite de usuário e rate limiting. Roda com PostgreSQL descartável real
e RLS de verdade (via conftest.py), como todo o resto da suite.

Diferente dos outros arquivos de teste (que usam `client_as`/`dev_client`
para simular o `ActorContext` via `dependency_overrides`), aqui o fluxo é
ponta a ponta de verdade: login com e-mail/senha, JWT emitido, cookie de
refresh setado pelo browser simulado (`TestClient` mantém cookie jar por
instância, como um browser real). Por isso o fixture `_real_auth_mode`
abaixo desliga o modo DEV só para os testes deste módulo — o resto da
suite continua rodando com `NEXASALON_DEV_AUTH_ENABLED=true` normalmente.

Rate limiting fica DESLIGADO por padrão neste módulo (fixture
`_disable_rate_limiting` abaixo): o limitador é um singleton em memória
compartilhado por todo o processo de teste, e este arquivo sozinho faz
dezenas de POST /auth/login — sem desligar, os últimos testes do arquivo
tomariam 429 por causa dos primeiros. `test_rate_limit_login_bloqueia_apos_o_limite`
religa e testa isoladamente."""
import uuid

import jwt
import pytest
from fastapi.security import HTTPAuthorizationCredentials
from fastapi.testclient import TestClient
from sqlalchemy import event, select, text

from nexasalon_api.api.deps import _get_real_current_actor
from nexasalon_api.core.config import settings
from nexasalon_api.core.db import SessionLocal
from nexasalon_api.core.db import engine as db_engine
from nexasalon_api.core.rate_limit import rate_limiter
from nexasalon_api.core.security import create_access_token, hash_password
from nexasalon_api.main import app
from nexasalon_api.models.enums import MembershipStatus, PermissionEffect
from nexasalon_api.models.identity import MembershipPermissionOverride, OrganizationMembership, User
from nexasalon_api.models.organization import Organization
from nexasalon_api.models.professional import Professional


@pytest.fixture(autouse=True)
def _real_auth_mode(monkeypatch):
    monkeypatch.setattr(settings, "dev_auth_enabled", False)


@pytest.fixture(autouse=True)
def _disable_rate_limiting(monkeypatch):
    monkeypatch.setattr(settings, "rate_limit_enabled", False)
    yield
    rate_limiter.reset()


@pytest.fixture()
def client() -> TestClient:
    return TestClient(app)


def _csrf_headers(access_token: str | None = None) -> dict:
    headers = {settings.csrf_header_name: "1"}
    if access_token:
        headers["Authorization"] = f"Bearer {access_token}"
    return headers


def _role_id(session, name: str) -> uuid.UUID:
    return session.execute(
        text("SELECT id FROM roles WHERE name = :n AND organization_id IS NULL"), {"n": name}
    ).scalar()


def _new_org(session, label: str) -> Organization:
    # Organization tem RLS estrito (id = app.current_org_id) — precisa
    # gerar o id no cliente e setar a variável de sessão ANTES do INSERT,
    # já que ainda não existe nenhuma linha cujo id possamos reusar
    # (mesmo truque usado em conftest.seed_organization).
    org_id = uuid.uuid4()
    session.execute(text("SELECT set_config('app.current_org_id', :oid, true)"), {"oid": str(org_id)})
    slug = f"{label}-{uuid.uuid4().hex[:8]}"
    org = Organization(id=org_id, name=f"Organização {label}", slug=slug)
    session.add(org)
    session.flush()
    return org


def _new_user(session, password: str = "Senha123!") -> User:
    user = User(
        email=f"user-{uuid.uuid4().hex[:10]}@example.com",
        name="Usuário de Teste",
        password_hash=hash_password(password),
    )
    session.add(user)
    session.flush()
    return user


def _new_membership(
    session, user: User, org: Organization, role_id: uuid.UUID, status: MembershipStatus = MembershipStatus.ACTIVE
) -> OrganizationMembership:
    # Mesma observação de _new_org: garante que app.current_org_id está
    # apontando para a organização certa antes do INSERT, já que várias
    # organizações são criadas na mesma sessão/transação de setup.
    session.execute(text("SELECT set_config('app.current_org_id', :oid, true)"), {"oid": str(org.id)})
    membership = OrganizationMembership(
        user_id=user.id, organization_id=org.id, role_id=role_id, status=status
    )
    session.add(membership)
    session.flush()
    return membership


class Scenario:
    """Guarda ids simples (uuid/str) — nunca objetos ORM presos a uma
    sessão já fechada."""

    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)


@pytest.fixture()
def scenario() -> Scenario:
    session = SessionLocal()

    org_a = _new_org(session, "A")
    org_b = _new_org(session, "B")
    # Captura os ids em variáveis Python IMEDIATAMENTE (a sessão ainda
    # está com o flush feito, não expirado) — nunca depois do commit.
    # `SET LOCAL`/`set_config(..., true)` desfaz seu efeito no commit; a
    # primeira vez que uma GUC custom (`app.current_org_id`) é setada
    # numa conexão, o Postgres reverte pra STRING VAZIA (não NULL) depois
    # do commit — então um SELECT feito depois do commit (como o refresh
    # automático de atributo expirado do SQLAlchemy) quebraria com
    # `invalid input syntax for type uuid: ""` ao avaliar a policy RLS.
    org_a_id, org_b_id = org_a.id, org_b.id

    owner_role = _role_id(session, "OWNER")
    admin_role = _role_id(session, "ADMIN")
    recep_role = _role_id(session, "RECEPTIONIST")
    prof_role = _role_id(session, "PROFESSIONAL")

    password = "Senha123!"

    single_org_user = _new_user(session, password)
    single_org_email, single_org_user_id = single_org_user.email, single_org_user.id
    single_membership = _new_membership(session, single_org_user, org_a, owner_role)
    single_membership_id = single_membership.id

    multi_org_user = _new_user(session, password)
    multi_org_email, multi_org_user_id = multi_org_user.email, multi_org_user.id
    multi_membership_a = _new_membership(session, multi_org_user, org_a, admin_role)
    multi_membership_a_id = multi_membership_a.id
    multi_membership_b = _new_membership(session, multi_org_user, org_b, recep_role)
    multi_membership_b_id = multi_membership_b.id

    inactive_user = _new_user(session, password)
    inactive_email, inactive_user_id = inactive_user.email, inactive_user.id
    inactive_membership = _new_membership(
        session, inactive_user, org_a, recep_role, status=MembershipStatus.SUSPENDED
    )
    inactive_membership_id = inactive_membership.id

    prof_user = _new_user(session, password)
    prof_email, prof_user_id = prof_user.email, prof_user.id
    prof_membership = _new_membership(session, prof_user, org_a, prof_role)
    prof_membership_id = prof_membership.id

    recep_user = _new_user(session, password)
    recep_email, recep_user_id = recep_user.email, recep_user.id
    recep_membership = _new_membership(session, recep_user, org_a, recep_role)
    recep_membership_id = recep_membership.id

    session.commit()
    session.close()

    return Scenario(
        password=password,
        org_a_id=org_a_id,
        org_b_id=org_b_id,
        owner_role=owner_role,
        admin_role=admin_role,
        recep_role=recep_role,
        prof_role=prof_role,
        single_org_email=single_org_email,
        single_org_user_id=single_org_user_id,
        single_membership_id=single_membership_id,
        multi_org_email=multi_org_email,
        multi_org_user_id=multi_org_user_id,
        multi_membership_a_id=multi_membership_a_id,
        multi_membership_b_id=multi_membership_b_id,
        inactive_email=inactive_email,
        inactive_user_id=inactive_user_id,
        inactive_membership_id=inactive_membership_id,
        prof_email=prof_email,
        prof_user_id=prof_user_id,
        prof_membership_id=prof_membership_id,
        recep_email=recep_email,
        recep_user_id=recep_user_id,
        recep_membership_id=recep_membership_id,
    )


def _login(client: TestClient, email: str, password: str) -> dict:
    resp = client.post("/api/v1/auth/login", json={"email": email, "password": password})
    assert resp.status_code == 200, resp.text
    return resp.json()


def _auth_headers(access_token: str) -> dict:
    return {"Authorization": f"Bearer {access_token}"}


def _backdate_refresh_token(raw_token: str, *, sql_delta: str) -> None:
    """Empurra campos de tempo de UM refresh token (pelo valor bruto do
    cookie) pra trás, direto no banco — simula a passagem do tempo sem
    depender do relógio real (mesmo padrão de `_make_stale` em
    `test_cash_register_config.py`). `refresh_tokens` não tem RLS (ver
    docstring do modelo), então não precisa de `app.current_org_id`."""
    from nexasalon_api.core.security import hash_opaque_token

    session = SessionLocal()
    try:
        session.execute(
            text(f"UPDATE refresh_tokens SET {sql_delta} WHERE token_hash = :h"),
            {"h": hash_opaque_token(raw_token)},
        )
        session.commit()
    finally:
        session.close()


def _refresh_token_column(raw_token: str, column: str):
    from nexasalon_api.core.security import hash_opaque_token

    session = SessionLocal()
    try:
        return session.execute(
            text(f"SELECT {column} FROM refresh_tokens WHERE token_hash = :h"),
            {"h": hash_opaque_token(raw_token)},
        ).scalar()
    finally:
        session.close()


# ---------------------------------------------------------------------
# Login
# ---------------------------------------------------------------------


def test_login_com_credenciais_corretas_single_org(client, scenario):
    body = _login(client, scenario.single_org_email, scenario.password)
    assert body["status"] == "session"
    assert body["tokens"]["organization_id"] == str(scenario.org_a_id)
    assert body["tokens"]["access_token"]
    assert "refresh_token" not in body["tokens"], "refresh token não pode ir no corpo JSON"
    assert settings.refresh_cookie_name in client.cookies, "refresh token deveria vir como cookie"


def test_login_senha_incorreta(client, scenario):
    resp = client.post(
        "/api/v1/auth/login", json={"email": scenario.single_org_email, "password": "senha-errada"}
    )
    assert resp.status_code == 401
    assert resp.json()["error"]["type"] == "unauthorized"


def test_login_email_inexistente_retorna_mesma_mensagem_que_senha_incorreta(client, scenario):
    r1 = client.post("/api/v1/auth/login", json={"email": "ninguem@example.com", "password": "qualquer"})
    r2 = client.post(
        "/api/v1/auth/login", json={"email": scenario.single_org_email, "password": "senha-errada"}
    )
    assert r1.status_code == r2.status_code == 401
    assert r1.json()["error"]["message"] == r2.json()["error"]["message"]


def test_login_membership_inativa_nao_concede_acesso(client, scenario):
    """Único membership do usuário está SUSPENDED — login deve negar
    (nenhuma organização ativa disponível), não apenas "funcionar mesmo
    assim"."""
    resp = client.post(
        "/api/v1/auth/login", json={"email": scenario.inactive_email, "password": scenario.password}
    )
    assert resp.status_code == 403
    assert resp.json()["error"]["type"] == "forbidden"


def test_login_multiplas_empresas_pede_selecao(client, scenario):
    body = _login(client, scenario.multi_org_email, scenario.password)
    assert body["status"] == "select_organization"
    assert body["org_selection_token"]
    org_ids = {o["organization_id"] for o in body["organizations"]}
    assert org_ids == {str(scenario.org_a_id), str(scenario.org_b_id)}


# ---------------------------------------------------------------------
# Seleção de organização
# ---------------------------------------------------------------------


def test_select_organization_emite_sessao_completa(client, scenario):
    body = _login(client, scenario.multi_org_email, scenario.password)
    resp = client.post(
        "/api/v1/auth/select-organization",
        json={"org_selection_token": body["org_selection_token"], "organization_id": str(scenario.org_a_id)},
    )
    assert resp.status_code == 200, resp.text
    tokens = resp.json()
    assert tokens["organization_id"] == str(scenario.org_a_id)
    assert "refresh_token" not in tokens

    me = client.get("/api/v1/auth/me", headers=_auth_headers(tokens["access_token"]))
    assert me.status_code == 200
    assert me.json()["organization"]["id"] == str(scenario.org_a_id)


def test_select_organization_cross_tenant_negado(client, scenario):
    """Usuário single-org tentando selecionar uma organização onde ele
    NÃO tem membership — mesmo com um org_selection_token de verdade."""
    from nexasalon_api.core.security import create_org_selection_token

    forged = create_org_selection_token(user_id=uuid.UUID(str(scenario.single_org_user_id)))
    resp = client.post(
        "/api/v1/auth/select-organization",
        json={"org_selection_token": forged, "organization_id": str(scenario.org_b_id)},
    )
    assert resp.status_code == 403


def test_select_organization_token_invalido(client, scenario):
    resp = client.post(
        "/api/v1/auth/select-organization",
        json={"org_selection_token": "lixo-nao-e-jwt", "organization_id": str(scenario.org_a_id)},
    )
    assert resp.status_code == 401


# ---------------------------------------------------------------------
# Token inválido / expirado / tipo errado
# ---------------------------------------------------------------------


def test_me_sem_token(client):
    resp = client.get("/api/v1/auth/me")
    assert resp.status_code == 401


def test_me_com_token_invalido(client):
    resp = client.get("/api/v1/auth/me", headers=_auth_headers("token.completamente.invalido"))
    assert resp.status_code == 401


def test_me_com_token_expirado(client, scenario):
    now_body = _login(client, scenario.single_org_email, scenario.password)
    import time

    payload = jwt.decode(now_body["tokens"]["access_token"], options={"verify_signature": False})
    payload["iat"] = int(time.time()) - 4000
    payload["exp"] = int(time.time()) - 3600
    expired = jwt.encode(payload, settings.jwt_secret, algorithm="HS256")

    resp = client.get("/api/v1/auth/me", headers=_auth_headers(expired))
    assert resp.status_code == 401


def test_me_com_token_de_tipo_errado(client, scenario):
    """org_selection_token não pode ser usado como access_token."""
    body = _login(client, scenario.multi_org_email, scenario.password)
    resp = client.get("/api/v1/auth/me", headers=_auth_headers(body["org_selection_token"]))
    assert resp.status_code == 401


# ---------------------------------------------------------------------
# Refresh token: cookie HttpOnly, nunca no corpo JSON
# ---------------------------------------------------------------------


def test_refresh_emite_novo_par_de_tokens_via_cookie(client, scenario):
    body = _login(client, scenario.single_org_email, scenario.password)
    old_cookie = client.cookies.get(settings.refresh_cookie_name)

    resp = client.post("/api/v1/auth/refresh", headers=_csrf_headers())
    assert resp.status_code == 200, resp.text
    new_tokens = resp.json()
    assert new_tokens["access_token"] != body["tokens"]["access_token"]
    assert "refresh_token" not in new_tokens
    assert client.cookies.get(settings.refresh_cookie_name) != old_cookie


def test_refresh_sem_cookie(client):
    resp = client.post("/api/v1/auth/refresh", headers=_csrf_headers())
    assert resp.status_code == 401


def test_refresh_reuso_fora_da_janela_de_graca_revoga_so_a_cadeia(client, scenario):
    """Reuso de um token JÁ rotacionado, mas FORA da janela de graça
    (`refresh_token_reuse_grace_seconds`, 10s por padrão) continua
    sendo tratado como possível roubo — mas, desde a rodada "logout
    indevido", revoga só a CADEIA de sessão daquele token
    (`revoke_chain`), não mais TODAS as sessões do usuário
    (`revoke_all_for_user`, comportamento antigo). Incidente real de
    produção motivou a mudança: 1 usuário, 20 eventos de revogação em
    massa, 137 sessões destruídas juntas em 7 dias — cada dispositivo
    saudável do mesmo usuário era punido por um problema isolado em
    OUTRO dispositivo/cadeia. A janela de graça (próximo teste) só
    perdoa reuso QUASE imediato — nunca este caso."""
    # refaz o login noutro client só pra capturar o refresh_token bruto
    # (setado como cookie) antes de qualquer rotação
    client2 = TestClient(app)
    client2.post(
        "/api/v1/auth/login", json={"email": scenario.single_org_email, "password": scenario.password}
    )
    old_raw_refresh = client2.cookies.get(settings.refresh_cookie_name)
    client2.post("/api/v1/auth/refresh", headers=_csrf_headers())  # rotaciona -> old_raw_refresh fica revogado
    new_raw_refresh = client2.cookies.get(settings.refresh_cookie_name)

    # Segunda cadeia INDEPENDENTE do MESMO usuário — simula um segundo
    # dispositivo/aba são, que nunca participou da corrida/reuso acima.
    client3 = TestClient(app)
    client3.post(
        "/api/v1/auth/login", json={"email": scenario.single_org_email, "password": scenario.password}
    )
    outra_cadeia_raw_refresh = client3.cookies.get(settings.refresh_cookie_name)

    # Empurra o revoked_at de old_raw_refresh pra bem fora da janela de
    # graça — simula reuso tardio, não uma corrida entre abas.
    _backdate_refresh_token(old_raw_refresh, sql_delta="revoked_at = revoked_at - interval '1 minute'")

    from nexasalon_api.core.exceptions import SessionRevokedError
    from nexasalon_api.services import auth as auth_service

    with pytest.raises(SessionRevokedError):
        auth_service.refresh(old_raw_refresh)

    # o token novo (emitido pela rotação) da MESMA cadeia também foi
    # revogado em cascata — a cadeia inteira morre.
    with pytest.raises(SessionRevokedError):
        auth_service.refresh(new_raw_refresh)

    # A OUTRA cadeia do mesmo usuário sobrevive intacta — o ponto
    # central desta rodada.
    outra_resultado = auth_service.refresh(outra_cadeia_raw_refresh)
    assert outra_resultado.access_token


def test_revoke_chain_isolamento_multi_tenant(client, scenario):
    """`revoke_chain` nunca atravessa usuário/organização: revogar a
    cadeia de um usuário da Org A não afeta a sessão de um usuário
    TOTALMENTE diferente, de outra organização (Org B) — isolamento
    multi-tenant explicitamente exigido na validação desta rodada."""
    client_a = TestClient(app)
    client_a.post(
        "/api/v1/auth/login", json={"email": scenario.single_org_email, "password": scenario.password}
    )
    org_a_old_refresh = client_a.cookies.get(settings.refresh_cookie_name)
    client_a.post("/api/v1/auth/refresh", headers=_csrf_headers())  # rotaciona

    # Usuário TOTALMENTE diferente, organização B.
    client_b = TestClient(app)
    login_b = client_b.post(
        "/api/v1/auth/login", json={"email": scenario.multi_org_email, "password": scenario.password}
    ).json()
    client_b.post(
        "/api/v1/auth/select-organization",
        json={"org_selection_token": login_b["org_selection_token"], "organization_id": str(scenario.org_b_id)},
    )
    org_b_raw_refresh = client_b.cookies.get(settings.refresh_cookie_name)

    _backdate_refresh_token(org_a_old_refresh, sql_delta="revoked_at = revoked_at - interval '1 minute'")

    from nexasalon_api.core.exceptions import SessionRevokedError
    from nexasalon_api.services import auth as auth_service

    with pytest.raises(SessionRevokedError):
        auth_service.refresh(org_a_old_refresh)

    # A sessão da Org B, usuário diferente, nunca foi tocada.
    result_b = auth_service.refresh(org_b_raw_refresh)
    assert result_b.access_token
    assert str(result_b.organization_id) == str(scenario.org_b_id)


def test_refresh_reuso_dentro_da_janela_de_graca_e_corrida_benigna(client, scenario):
    """Reuso QUASE imediato (dentro de `refresh_token_reuse_grace_seconds`)
    de um token já rotacionado é tratado como corrida benigna do
    próprio usuário/navegador (duas abas/requisições disputando o mesmo
    token, sem mutex/lock no frontend, ou em navegador sem suporte a
    `navigator.locks`) — NUNCA como roubo. Em vez de revogar tudo, a
    sessão é rotacionada de novo a partir da ponta válida da cadeia,
    devolvendo um par de tokens novo e funcional pro "perdedor" da
    corrida. Esta é a causa raiz do logout prematuro relatado pelas
    recepcionistas, corrigida aqui como última camada de defesa (além
    do mutex/lock do frontend)."""
    client2 = TestClient(app)
    client2.post(
        "/api/v1/auth/login", json={"email": scenario.single_org_email, "password": scenario.password}
    )
    old_raw_refresh = client2.cookies.get(settings.refresh_cookie_name)
    client2.post("/api/v1/auth/refresh", headers=_csrf_headers())  # rotaciona -> old_raw_refresh fica revogado

    from nexasalon_api.services import auth as auth_service

    # Reapresenta o token já rotacionado IMEDIATAMENTE (sem backdating)
    # — ainda dentro da janela de graça padrão (10s).
    result = auth_service.refresh(old_raw_refresh)

    assert result.access_token
    assert result.refresh_token
    assert result.refresh_token != old_raw_refresh

    # A sessão devolvida pra corrida benigna continua utilizável de
    # verdade — não é um token "morto" nem revogado em cascata.
    second = auth_service.refresh(result.refresh_token)
    assert second.access_token


def test_refresh_apos_12h_de_inatividade_e_negado(client, scenario):
    _login(client, scenario.single_org_email, scenario.password)
    raw_refresh = client.cookies.get(settings.refresh_cookie_name)
    _backdate_refresh_token(raw_refresh, sql_delta="last_used_at = last_used_at - interval '13 hours'")

    from nexasalon_api.core.exceptions import SessionExpiredInactivityError
    from nexasalon_api.services import auth as auth_service

    with pytest.raises(SessionExpiredInactivityError):
        auth_service.refresh(raw_refresh)


def test_refresh_dentro_de_12h_de_inatividade_continua_funcionando(client, scenario):
    """Regressão: não confundir "dentro do limite" com "fora" — 11h de
    ociosidade (menos que as 12h permitidas) ainda deve renovar
    normalmente."""
    _login(client, scenario.single_org_email, scenario.password)
    raw_refresh = client.cookies.get(settings.refresh_cookie_name)
    _backdate_refresh_token(raw_refresh, sql_delta="last_used_at = last_used_at - interval '11 hours'")

    from nexasalon_api.services import auth as auth_service

    result = auth_service.refresh(raw_refresh)
    assert result.access_token


def test_refresh_apos_7_dias_absolutos_e_negado_mesmo_com_uso_continuo(client, scenario):
    """Limite ABSOLUTO (7 dias desde `session_started_at`) nunca é
    estendido por rotações frequentes — ao contrário do comportamento
    antigo ("30 dias a partir do ÚLTIMO refresh"), que na prática nunca
    expirava enquanto a pessoa continuasse usando o sistema."""
    _login(client, scenario.single_org_email, scenario.password)
    raw_refresh = client.cookies.get(settings.refresh_cookie_name)
    # Simula a PRÓPRIA sessão tendo começado há 8 dias, mas usada
    # agorinha mesmo (last_used_at intocado) — isola do limite de
    # inatividade, prova que é o limite ABSOLUTO que está derrubando.
    _backdate_refresh_token(
        raw_refresh,
        sql_delta=(
            "session_started_at = session_started_at - interval '8 days', "
            "expires_at = expires_at - interval '8 days'"
        ),
    )

    from nexasalon_api.core.exceptions import SessionExpiredAbsoluteError
    from nexasalon_api.services import auth as auth_service

    with pytest.raises(SessionExpiredAbsoluteError):
        auth_service.refresh(raw_refresh)


def test_session_started_at_nunca_muda_entre_rotacoes(client, scenario):
    """`session_started_at` é gravado uma vez no login e propagado SEM
    ALTERAÇÃO por toda a cadeia de rotações — é o que sustenta o limite
    absoluto de verdade (ver teste anterior)."""
    _login(client, scenario.single_org_email, scenario.password)
    raw_refresh = client.cookies.get(settings.refresh_cookie_name)
    original_started_at = _refresh_token_column(raw_refresh, "session_started_at")
    assert original_started_at is not None

    client.post("/api/v1/auth/refresh", headers=_csrf_headers())
    rotated_once = client.cookies.get(settings.refresh_cookie_name)
    assert _refresh_token_column(rotated_once, "session_started_at") == original_started_at

    client.post("/api/v1/auth/refresh", headers=_csrf_headers())
    rotated_twice = client.cookies.get(settings.refresh_cookie_name)
    assert _refresh_token_column(rotated_twice, "session_started_at") == original_started_at


def test_desativar_membership_revoga_refresh_token_imediatamente(client, scenario):
    """`/users/{id}/deactivate` agora chama `revoke_all_for_user`
    explicitamente — a sessão de refresh da recepcionista desativada
    morre na hora, mesmo que ela não tenha feito nenhuma chamada desde
    a desativação (antes, o corte dependia só da revalidação implícita
    na PRÓXIMA request/refresh — quase imediato, mas nunca uma ação
    própria e auditável)."""
    owner_body = _login(client, scenario.single_org_email, scenario.password)
    owner_access = owner_body["tokens"]["access_token"]

    recep_client = TestClient(app)
    recep_client.post(
        "/api/v1/auth/login", json={"email": scenario.recep_email, "password": scenario.password}
    )
    recep_raw_refresh = recep_client.cookies.get(settings.refresh_cookie_name)

    deactivate_resp = client.patch(
        f"/api/v1/users/{scenario.recep_membership_id}/deactivate",
        headers=_auth_headers(owner_access),
    )
    assert deactivate_resp.status_code == 200, deactivate_resp.text

    from nexasalon_api.core.exceptions import UnauthorizedError
    from nexasalon_api.services import auth as auth_service

    with pytest.raises(UnauthorizedError):
        auth_service.refresh(recep_raw_refresh)


def test_refresh_token_invalido_via_service(scenario):
    """Cobre o caso de valor de cookie adulterado/nunca existiu — via
    chamada direta ao service, já que o TestClient não permite setar um
    cookie arbitrário facilmente sem passar por /login primeiro."""
    from nexasalon_api.core.exceptions import RefreshTokenInvalidError
    from nexasalon_api.services import auth as auth_service

    with pytest.raises(RefreshTokenInvalidError):
        auth_service.refresh("nunca-existiu")


# ---------------------------------------------------------------------
# Telemetria estruturada (`auth_events`, rodada "logout indevido")
# ---------------------------------------------------------------------


def _last_auth_event(user_id=None):
    session = SessionLocal()
    try:
        from nexasalon_api.models.auth_event import AuthEvent

        stmt = select(AuthEvent).order_by(AuthEvent.id.desc())
        if user_id is not None:
            stmt = stmt.where(AuthEvent.user_id == user_id)
        return session.scalars(stmt).first()
    finally:
        session.close()


def test_refresh_bem_sucedido_grava_evento_refresh_success(client, scenario):
    _login(client, scenario.single_org_email, scenario.password)
    resp = client.post(
        "/api/v1/auth/refresh", headers={**_csrf_headers(), "X-Request-Id": "corr-teste-123"}
    )
    assert resp.status_code == 200

    auth_event = _last_auth_event(user_id=scenario.single_org_user_id)
    assert auth_event is not None
    assert auth_event.event_type == "refresh_success"
    assert auth_event.correlation_id == "corr-teste-123"
    assert auth_event.organization_id == scenario.org_a_id


def test_reuso_fora_da_graca_grava_evento_e_nunca_contem_segredo(client, scenario):
    client2 = TestClient(app)
    client2.post(
        "/api/v1/auth/login", json={"email": scenario.recep_email, "password": scenario.password}
    )
    old_raw_refresh = client2.cookies.get(settings.refresh_cookie_name)
    client2.post("/api/v1/auth/refresh", headers=_csrf_headers())
    _backdate_refresh_token(old_raw_refresh, sql_delta="revoked_at = revoked_at - interval '1 minute'")

    from nexasalon_api.core.exceptions import SessionRevokedError
    from nexasalon_api.services import auth as auth_service

    with pytest.raises(SessionRevokedError):
        auth_service.refresh(old_raw_refresh)

    auth_event = _last_auth_event(user_id=scenario.recep_user_id)
    assert auth_event is not None
    assert auth_event.event_type == "refresh_reuse_chain_revoked"
    # NUNCA o token bruto, hash, cookie ou qualquer segredo no detail.
    assert old_raw_refresh not in (auth_event.detail or "")
    assert "sessao" in (auth_event.detail or "") or "sessão" in (auth_event.detail or "")


def test_desativar_membership_grava_evento_membership_revoked_sessions(client, scenario):
    owner_body = _login(client, scenario.single_org_email, scenario.password)
    owner_access = owner_body["tokens"]["access_token"]

    recep_client = TestClient(app)
    recep_client.post(
        "/api/v1/auth/login", json={"email": scenario.recep_email, "password": scenario.password}
    )

    deactivate_resp = client.patch(
        f"/api/v1/users/{scenario.recep_membership_id}/deactivate",
        headers=_auth_headers(owner_access),
    )
    assert deactivate_resp.status_code == 200, deactivate_resp.text

    auth_event = _last_auth_event(user_id=scenario.recep_user_id)
    assert auth_event is not None
    assert auth_event.event_type == "membership_revoked_sessions"


def test_purge_auth_events_older_than_remove_so_os_antigos(client, scenario):
    """Retenção (padrão 90 dias, `settings.auth_events_retention_days`)
    — `purge_auth_events_older_than` remove só o que passou do corte,
    nunca eventos recentes."""
    from nexasalon_api.models.auth_event import AuthEvent
    from nexasalon_api.services import auth as auth_service

    _login(client, scenario.single_org_email, scenario.password)
    recent_event = _last_auth_event(user_id=scenario.single_org_user_id)
    assert recent_event is not None

    session = SessionLocal()
    try:
        old_event = AuthEvent(
            event_type="refresh_success", user_id=scenario.single_org_user_id, organization_id=scenario.org_a_id,
        )
        session.add(old_event)
        session.flush()
        session.execute(
            text("UPDATE auth_events SET occurred_at = occurred_at - interval '91 days' WHERE id = :id"),
            {"id": old_event.id},
        )
        session.commit()
        old_event_id = old_event.id
    finally:
        session.close()

    session = SessionLocal()
    try:
        deleted = auth_service.purge_auth_events_older_than(session)
        session.commit()
    finally:
        session.close()

    assert deleted >= 1
    session = SessionLocal()
    try:
        assert session.get(AuthEvent, old_event_id) is None
        assert session.get(AuthEvent, recent_event.id) is not None
    finally:
        session.close()


# ---------------------------------------------------------------------
# Logout / revogação
# ---------------------------------------------------------------------


def test_logout_revoga_o_refresh_token(client, scenario):
    _login(client, scenario.single_org_email, scenario.password)

    logout_resp = client.post("/api/v1/auth/logout", headers=_csrf_headers())
    assert logout_resp.status_code == 204
    assert settings.refresh_cookie_name not in client.cookies, "cookie deveria ser limpo no logout"

    refresh_resp = client.post("/api/v1/auth/refresh", headers=_csrf_headers())
    assert refresh_resp.status_code == 401


def test_logout_sem_cookie_e_idempotente(client):
    resp = client.post("/api/v1/auth/logout", headers=_csrf_headers())
    assert resp.status_code == 204


# ---------------------------------------------------------------------
# CSRF: refresh/logout exigem o header customizado (proteção contra
# form-based CSRF, já que o cookie é enviado automaticamente pelo browser)
# ---------------------------------------------------------------------


def test_refresh_sem_header_csrf_e_negado(client, scenario):
    _login(client, scenario.single_org_email, scenario.password)
    resp = client.post("/api/v1/auth/refresh")  # sem o header
    assert resp.status_code == 403
    # Rodada "logout indevido": `error_type` específico
    # (`CsrfRequiredError`), não mais o `forbidden` genérico — permite o
    # frontend diferenciar isto de "membership inválida" sem comparar
    # string de mensagem.
    assert resp.json()["error"]["type"] == "csrf_required"


def test_logout_sem_header_csrf_e_negado(client, scenario):
    _login(client, scenario.single_org_email, scenario.password)
    resp = client.post("/api/v1/auth/logout")  # sem o header
    assert resp.status_code == 403


def test_login_nao_exige_header_csrf(client, scenario):
    """Login não depende de nenhum cookie ambiente — o próprio corpo já
    prova posse das credenciais, não precisa de defesa CSRF."""
    resp = client.post(
        "/api/v1/auth/login", json={"email": scenario.single_org_email, "password": scenario.password}
    )
    assert resp.status_code == 200


# ---------------------------------------------------------------------
# Membership inativa corta acesso imediatamente
# ---------------------------------------------------------------------


def test_membership_desativada_corta_acesso_imediatamente(client, scenario):
    """Sessão válida, token de acesso ainda dentro do prazo — mas a
    membership foi desativada no meio do caminho. O PRÓXIMO request
    autenticado (aqui, /auth/me) deve negar na hora, sem esperar o token
    expirar."""
    body = _login(client, scenario.recep_email, scenario.password)
    access_token = body["tokens"]["access_token"]

    me_before = client.get("/api/v1/auth/me", headers=_auth_headers(access_token))
    assert me_before.status_code == 200

    session = SessionLocal()
    session.execute(
        text("SELECT set_config('app.current_org_id', :oid, true)"), {"oid": str(scenario.org_a_id)}
    )
    membership = session.get(OrganizationMembership, scenario.recep_membership_id)
    membership.status = MembershipStatus.SUSPENDED
    session.commit()
    session.close()

    me_after = client.get("/api/v1/auth/me", headers=_auth_headers(access_token))
    assert me_after.status_code == 403

    refresh_after = client.post("/api/v1/auth/refresh", headers=_csrf_headers())
    assert refresh_after.status_code == 403


def test_remover_acesso_via_api_corta_sessao_imediatamente(client, scenario):
    """Mesmo cenário do teste acima, mas ponta a ponta pela rota REAL de
    produto (`PATCH /users/{id}/remove-access`, "Remover acesso" em
    Configurações > Acessos) em vez de alterar o status via SQL direto —
    prova que o fluxo completo (Master autenticado chamando a API)
    corta a sessão da pessoa removida imediatamente, sem esperar o
    token expirar."""
    owner_body = _login(client, scenario.single_org_email, scenario.password)
    owner_token = owner_body["tokens"]["access_token"]

    recep_body = _login(client, scenario.recep_email, scenario.password)
    recep_token = recep_body["tokens"]["access_token"]

    recep_me_before = client.get("/api/v1/auth/me", headers=_auth_headers(recep_token))
    assert recep_me_before.status_code == 200

    remove_resp = client.patch(
        f"/api/v1/users/{scenario.recep_membership_id}/remove-access", headers=_auth_headers(owner_token)
    )
    assert remove_resp.status_code == 200, remove_resp.text
    assert remove_resp.json()["status"] == "removed"

    recep_me_after = client.get("/api/v1/auth/me", headers=_auth_headers(recep_token))
    assert recep_me_after.status_code == 403

    # Um NOVO login (não só o token antigo) também precisa recusar —
    # `list_active_for_user` só considera `status == ACTIVE`.
    relogin = client.post(
        "/api/v1/auth/login", json={"email": scenario.recep_email, "password": scenario.password}
    )
    assert relogin.status_code in (401, 403)


def test_remover_acesso_nao_afeta_outra_organization(client, scenario):
    """`multi_org_user` tem membership ATIVA em duas organizações (ADMIN
    na Org A, RECEPTIONIST na Org B) — remover o acesso dela na Org A
    nunca pode afetar a Org B."""
    owner_body = _login(client, scenario.single_org_email, scenario.password)
    owner_token = owner_body["tokens"]["access_token"]

    remove_resp = client.patch(
        f"/api/v1/users/{scenario.multi_membership_a_id}/remove-access", headers=_auth_headers(owner_token)
    )
    assert remove_resp.status_code == 200, remove_resp.text

    # A Org B continua 100% acessível — login + seleção de organização
    # funcionam normalmente, sem nenhum rastro da remoção na Org A.
    multi_login = _login(client, scenario.multi_org_email, scenario.password)
    assert multi_login["status"] == "select_organization"
    select_resp = client.post(
        "/api/v1/auth/select-organization",
        json={"org_selection_token": multi_login["org_selection_token"], "organization_id": str(scenario.org_b_id)},
    )
    assert select_resp.status_code == 200, select_resp.text
    me = client.get("/api/v1/auth/me", headers=_auth_headers(select_resp.json()["access_token"]))
    assert me.status_code == 200
    assert me.json()["organization"]["id"] == str(scenario.org_b_id)

    # E tentar selecionar a Org A (onde o acesso foi removido) agora falha.
    select_a = client.post(
        "/api/v1/auth/select-organization",
        json={"org_selection_token": multi_login["org_selection_token"], "organization_id": str(scenario.org_a_id)},
    )
    assert select_a.status_code == 403


# ---------------------------------------------------------------------
# Etapa 2A, item 3 — `_get_real_current_actor` consolida
# `membership_repo.get` + `rbac_repo.get_role` num único JOIN
# (`membership_repo.get_with_user_and_role`). `compute_effective_
# permissions` NÃO foi tocado. Estes testes provam que o resultado é
# funcionalmente idêntico ao de antes — mesma permissão, mesmo role,
# mesmo profissional associado, mesmo corte de acesso — e medem a
# contagem real de queries.
# ---------------------------------------------------------------------


def test_membership_removida_corta_acesso_imediatamente(client, scenario):
    """Mesmo raciocínio de `test_membership_desativada_corta_acesso_
    imediatamente`, agora com `MembershipStatus.REMOVED` (item "Remover
    acesso") — o check em `_get_real_current_actor` é `status !=
    ACTIVE`, nunca uma lista de status "ruins" enumerados, então
    REMOVED é cortado pelo EXATO MESMO caminho que SUSPENDED, incluindo
    depois da consolidação de queries desta rodada."""
    body = _login(client, scenario.recep_email, scenario.password)
    access_token = body["tokens"]["access_token"]

    me_before = client.get("/api/v1/auth/me", headers=_auth_headers(access_token))
    assert me_before.status_code == 200

    session = SessionLocal()
    session.execute(
        text("SELECT set_config('app.current_org_id', :oid, true)"), {"oid": str(scenario.org_a_id)}
    )
    membership = session.get(OrganizationMembership, scenario.recep_membership_id)
    membership.status = MembershipStatus.REMOVED
    session.commit()
    session.close()

    me_after = client.get("/api/v1/auth/me", headers=_auth_headers(access_token))
    assert me_after.status_code == 403

    refresh_after = client.post("/api/v1/auth/refresh", headers=_csrf_headers())
    assert refresh_after.status_code == 403


def test_get_current_actor_resolve_professional_associado_ao_usuario(client, scenario):
    """`ActorContext.professional_id` (exposto em `/auth/me` via
    `membership.professional_id`) é resolvido por uma busca SEPARADA
    (`professional_repo.get_by_user`), não tocada por este item — mas
    precisa continuar funcionando IDENTICAMENTE depois da consolidação
    de `membership`/`user`/`role` num único JOIN."""
    session = SessionLocal()
    session.execute(
        text("SELECT set_config('app.current_org_id', :oid, true)"), {"oid": str(scenario.org_a_id)}
    )
    professional = Professional(
        organization_id=scenario.org_a_id, name="Profissional Vinculado", user_id=scenario.prof_user_id
    )
    session.add(professional)
    session.commit()
    professional_id = professional.id
    session.close()

    body = _login(client, scenario.prof_email, scenario.password)
    me = client.get("/api/v1/auth/me", headers=_auth_headers(body["tokens"]["access_token"]))
    assert me.status_code == 200
    assert me.json()["membership"]["professional_id"] == str(professional_id)


def test_get_real_current_actor_resultado_identico_para_master_recepcionista_profissional(client, scenario):
    """Chama `_get_real_current_actor` DIRETAMENTE (sem passar pela
    rota) para os três perfis do cenário — prova que `role_name`,
    `permissions` e `organization_id` continuam batendo exatamente com
    o que os testes de permissão já estabelecidos
    (`test_owner_continua_com_todas_as_permissoes_do_catalogo`,
    `test_permissions_efetivas_por_role`) esperam, agora vindos do
    caminho consolidado (`get_with_user_and_role`)."""
    cases = [
        (scenario.single_org_user_id, scenario.single_membership_id, "OWNER"),
        (scenario.recep_user_id, scenario.recep_membership_id, "RECEPTIONIST"),
        (scenario.prof_user_id, scenario.prof_membership_id, "PROFESSIONAL"),
    ]
    for user_id, membership_id, expected_role in cases:
        token = create_access_token(user_id=user_id, organization_id=scenario.org_a_id, membership_id=membership_id)
        credentials = HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)
        actor = _get_real_current_actor(credentials)
        assert actor.role_name == expected_role
        assert actor.organization_id == scenario.org_a_id
        assert actor.user_id == user_id
        assert actor.membership_id == membership_id
        assert len(actor.permissions) > 0


def test_get_real_current_actor_tenant_isolation_preservado(client, scenario):
    """Um token com `organization_id` que não bate com a organização
    real da membership continua sendo recusado — mesma checagem de
    antes (`membership.organization_id != organization_id`), agora
    dentro da query consolidada."""
    from nexasalon_api.core.exceptions import ForbiddenError

    token = create_access_token(
        user_id=scenario.single_org_user_id, organization_id=scenario.org_b_id,
        membership_id=scenario.single_membership_id,
    )
    credentials = HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)
    with pytest.raises(ForbiddenError):
        _get_real_current_actor(credentials)


def test_get_real_current_actor_conta_queries_e_elimina_a_busca_separada_de_role(client, scenario):
    """Contagem real de queries — prova mensurável do item 3.

    ANTES desta rodada (contado no código, linha a linha):
      2x set_config + user.get (1) + membership.get (1) + role.get (1)
      + compute_effective_permissions (2) + professional.get_by_user (1)
      + resolve_viewable_and_editable_ids (0, escopo ALL/ALL default)
      = 8 SELECTs.

    DEPOIS: `membership.get` + `role.get` viram UMA query só
    (`get_with_user_and_role`, JOIN) = 7 SELECTs — 1 query eliminada
    por requisição autenticada, sem mudar nenhum resultado.

    Medido aqui via `before_cursor_execute` chamando
    `_get_real_current_actor` diretamente (isola só esta função, sem o
    resto da pipeline de `/auth/me`, que tem suas próprias queries não
    tocadas por este item)."""
    token = create_access_token(
        user_id=scenario.single_org_user_id, organization_id=scenario.org_a_id,
        membership_id=scenario.single_membership_id,
    )
    credentials = HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)

    statements: list[str] = []

    def _counter(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    event.listen(db_engine, "before_cursor_execute", _counter)
    try:
        actor = _get_real_current_actor(credentials)
    finally:
        event.remove(db_engine, "before_cursor_execute", _counter)

    selects = [s for s in statements if s.strip().upper().startswith("SELECT")]
    assert len(selects) == 7, selects

    # Nenhuma query busca `roles` sozinha (sem JOIN com
    # organization_memberships) — prova direta de que a busca separada
    # de role foi eliminada, não só "coincidentemente" reduzida.
    roles_only = [s for s in selects if "roles" in s.lower() and "organization_memberships" not in s.lower()]
    assert roles_only == [], roles_only

    assert actor.role_name == "OWNER"


# ---------------------------------------------------------------------
# Permissions por role / overrides / view_own x view_all
# ---------------------------------------------------------------------


def test_owner_continua_com_todas_as_permissoes_do_catalogo(client, scenario):
    owner_body = _login(client, scenario.single_org_email, scenario.password)
    owner_me = client.get("/api/v1/auth/me", headers=_auth_headers(owner_body["tokens"]["access_token"]))
    session = SessionLocal()
    all_keys = set(session.scalars(text("SELECT key FROM permissions")).all())
    session.close()
    assert set(owner_me.json()["permissions"]) == all_keys


def test_permissions_efetivas_por_role(client, scenario):
    owner_body = _login(client, scenario.single_org_email, scenario.password)
    owner_me = client.get("/api/v1/auth/me", headers=_auth_headers(owner_body["tokens"]["access_token"]))
    assert set(owner_me.json()["permissions"]) == {
        "organization.manage", "users.manage", "branches.view", "branches.manage",
        "professionals.view", "professionals.manage", "services.view", "services.manage",
        "clients.view", "clients.manage", "agenda.view_own", "agenda.view_all", "agenda.create",
        "agenda.edit", "agenda.cancel", "agenda.force_overlap", "agenda.manage_blocks",
        "finance.view", "finance.manage", "reports.view", "settings.manage",
        # Comanda/Pagamento (migration 0013) — OWNER recebe as 4.
        "orders.view", "orders.manage", "orders.edit_price", "payments.register",
        # Estoque (migration 0020) — OWNER recebe as 3.
        "inventory.view", "inventory.view_cost", "inventory.manage",
        # Cancelar Comanda (migration 0025, Etapa F).
        "orders.cancel",
        # Dashboard (migration 0026, Etapa G) — módulo próprio, antes
        # emprestava reports.view.
        "dashboard.view",
        # Bloco 1 — lookup operacional (migration 0030, Etapa L) —
        # OWNER/ADMIN recebem de fábrica; RECEPTIONIST/PROFESSIONAL não
        # (já têm as permissions .view amplas, ver docstring da
        # migration 0030).
        "clients.lookup", "clients.create", "services.lookup",
    }

    recep_body = _login(client, scenario.recep_email, scenario.password)
    recep_me = client.get("/api/v1/auth/me", headers=_auth_headers(recep_body["tokens"]["access_token"]))
    assert set(recep_me.json()["permissions"]) == {
        "clients.view", "clients.manage", "agenda.view_all", "agenda.create", "agenda.edit", "agenda.cancel",
        "professionals.view", "services.view", "agenda.manage_blocks",
        # Comanda/Pagamento (migration 0013) — RECEPTIONIST fecha o
        # caixa/comanda no balcão, mas não edita preço (orders.edit_price
        # fica só com OWNER/ADMIN, ver docstring da migration 0013).
        "orders.view", "orders.manage", "payments.register",
        # Caixa Diário (migration 0014) — RECEPTIONIST ganha finance.view
        # pra poder selecionar um caixa aberto ao registrar pagamento.
        # Etapa H (migration 0027, `Financeiro > Caixa > Configurações
        # do Caixa`) muda a regra que vinha da 0014 ("finance.manage só
        # com OWNER/ADMIN"): o pedido explícito agora é "permitir
        # Recepção abrir/fechar caixa" — com um toggle próprio
        # (`allow_receptionist_open_close`, padrão ON) pra quem quiser
        # restringir de novo sem mexer em RBAC.
        "finance.view", "finance.manage",
        # Estoque (migration 0020) — RECEPTIONIST só vê (precisa saber o
        # que tem em estoque pra vender/avisar o cliente), nunca gerencia
        # nem vê custo (ver docstring da migration 0020).
        "inventory.view",
        # Cancelar Comanda (migration 0025, Etapa F) — mesmo conjunto de
        # orders.manage (quem pode abrir por engano pode desfazer).
        "orders.cancel",
    }

    prof_body = _login(client, scenario.prof_email, scenario.password)
    prof_me = client.get("/api/v1/auth/me", headers=_auth_headers(prof_body["tokens"]["access_token"]))
    assert set(prof_me.json()["permissions"]) == {
        "agenda.view_own", "agenda.edit", "clients.view", "professionals.view", "services.view",
    }


def test_professional_nao_tem_permissoes_de_financeiro_ou_configuracoes(client, scenario):
    prof_body = _login(client, scenario.prof_email, scenario.password)
    perms = set(
        client.get("/api/v1/auth/me", headers=_auth_headers(prof_body["tokens"]["access_token"])).json()[
            "permissions"
        ]
    )
    assert perms.isdisjoint({"finance.view", "finance.manage", "settings.manage", "organization.manage"})


def test_view_own_x_view_all_preparado_corretamente(client, scenario):
    """RECEPTIONIST enxerga a agenda de todo mundo (view_all);
    PROFESSIONAL só a própria (view_own) — nunca os dois ao mesmo tempo
    pro profissional comum, e nunca nenhum dos dois faltando pra quem
    deveria ter."""
    recep_body = _login(client, scenario.recep_email, scenario.password)
    recep_perms = set(
        client.get("/api/v1/auth/me", headers=_auth_headers(recep_body["tokens"]["access_token"])).json()[
            "permissions"
        ]
    )
    assert "agenda.view_all" in recep_perms
    assert "agenda.view_own" not in recep_perms

    prof_body = _login(client, scenario.prof_email, scenario.password)
    prof_perms = set(
        client.get("/api/v1/auth/me", headers=_auth_headers(prof_body["tokens"]["access_token"])).json()[
            "permissions"
        ]
    )
    assert "agenda.view_own" in prof_perms
    assert "agenda.view_all" not in prof_perms


def test_override_grant_adiciona_permissao_fora_do_role(client, scenario):
    session = SessionLocal()
    session.execute(
        text("SELECT set_config('app.current_org_id', :oid, true)"), {"oid": str(scenario.org_a_id)}
    )
    session.add(
        MembershipPermissionOverride(
            membership_id=scenario.prof_membership_id,
            permission_key="agenda.view_all",
            effect=PermissionEffect.GRANT,
        )
    )
    session.commit()
    session.close()

    body = _login(client, scenario.prof_email, scenario.password)
    me = client.get("/api/v1/auth/me", headers=_auth_headers(body["tokens"]["access_token"]))
    assert "agenda.view_all" in me.json()["permissions"]


def test_override_deny_vence_a_permissao_concedida_pelo_role(client, scenario):
    """DENY de override precisa vencer o que o role concederia — mesmo
    o RECEPTIONIST tendo `clients.manage` pelo role, um DENY explícito
    nesta membership deve remover só essa permissão, sem afetar o resto."""
    session = SessionLocal()
    session.execute(
        text("SELECT set_config('app.current_org_id', :oid, true)"), {"oid": str(scenario.org_a_id)}
    )
    session.add(
        MembershipPermissionOverride(
            membership_id=scenario.recep_membership_id,
            permission_key="clients.manage",
            effect=PermissionEffect.DENY,
        )
    )
    session.commit()
    session.close()

    body = _login(client, scenario.recep_email, scenario.password)
    me = client.get("/api/v1/auth/me", headers=_auth_headers(body["tokens"]["access_token"]))
    perms = me.json()["permissions"]
    assert "clients.manage" not in perms  # DENY venceu
    assert "clients.view" in perms  # resto do role continua intacto

    # e a rota de verdade respeita isso: RECEPTIONIST normalmente pode
    # criar cliente, mas com o DENY não pode mais.
    resp = client.post(
        "/api/v1/clients", json={"name": "Cliente Teste"}, headers=_auth_headers(body["tokens"]["access_token"])
    )
    assert resp.status_code == 403


# ---------------------------------------------------------------------
# RBAC nas rotas administrativas (/api/v1/users) — backend como
# autoridade final, não o frontend escondendo um botão.
# ---------------------------------------------------------------------


def test_receptionist_nao_gerencia_usuarios_sem_permission(client, scenario):
    recep_body = _login(client, scenario.recep_email, scenario.password)
    resp = client.get("/api/v1/users", headers=_auth_headers(recep_body["tokens"]["access_token"]))
    assert resp.status_code == 403
    assert resp.json()["error"]["type"] == "forbidden"


def test_rota_administrativa_exige_permission_users_manage(client, scenario):
    prof_body = _login(client, scenario.prof_email, scenario.password)
    resp = client.get("/api/v1/users", headers=_auth_headers(prof_body["tokens"]["access_token"]))
    assert resp.status_code == 403
    assert resp.json()["error"]["type"] == "forbidden"


def test_rota_administrativa_permite_com_permission(client, scenario):
    owner_body = _login(client, scenario.single_org_email, scenario.password)
    resp = client.get("/api/v1/users", headers=_auth_headers(owner_body["tokens"]["access_token"]))
    assert resp.status_code == 200


# ---------------------------------------------------------------------
# RBAC nas rotas herdadas da Etapa 2C (branches/professionals/services/
# clients) — antes desta revisão, só exigiam autenticação; agora exigem
# a permission certa (view para leitura, manage para escrita).
# ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "path,expected_status_for_prof",
    [
        ("/api/v1/professionals", 200),  # PROFESSIONAL tem professionals.view
        ("/api/v1/services", 200),  # PROFESSIONAL tem services.view
        ("/api/v1/clients", 200),  # PROFESSIONAL tem clients.view
        ("/api/v1/branches", 403),  # PROFESSIONAL NÃO tem branches.view
    ],
)
def test_leitura_dos_recursos_2c_respeita_permission_view(client, scenario, path, expected_status_for_prof):
    body = _login(client, scenario.prof_email, scenario.password)
    resp = client.get(path, headers=_auth_headers(body["tokens"]["access_token"]))
    assert resp.status_code == expected_status_for_prof


@pytest.mark.parametrize(
    "path,payload",
    [
        ("/api/v1/professionals", {"name": "X"}),
        ("/api/v1/services", {"name": "X", "default_duration_minutes": 30, "default_price": "10.00"}),
        ("/api/v1/clients", {"name": "X"}),
        ("/api/v1/branches", {"name": "X", "slug": "x"}),
    ],
)
def test_escrita_dos_recursos_2c_exige_permission_manage(client, scenario, path, payload):
    """PROFESSIONAL não tem NENHUMA permission `.manage` — todas as
    rotas de escrita (mesmo as que ele consegue LER) devem barrar."""
    body = _login(client, scenario.prof_email, scenario.password)
    resp = client.post(path, json=payload, headers=_auth_headers(body["tokens"]["access_token"]))
    assert resp.status_code == 403, resp.text


def test_owner_gerencia_todos_os_recursos_2c(client, scenario):
    body = _login(client, scenario.single_org_email, scenario.password)
    headers = _auth_headers(body["tokens"]["access_token"])

    assert client.post("/api/v1/branches", json={"name": "Matriz", "slug": "matriz"}, headers=headers).status_code == 201
    assert client.post("/api/v1/professionals", json={"name": "Profissional"}, headers=headers).status_code == 201
    assert client.post(
        "/api/v1/services",
        json={"name": "Corte", "default_duration_minutes": 30, "default_price": "50.00"},
        headers=headers,
    ).status_code == 201
    assert client.post("/api/v1/clients", json={"name": "Cliente"}, headers=headers).status_code == 201


def test_receptionist_ve_mas_nao_gerencia_profissionais_e_servicos(client, scenario):
    body = _login(client, scenario.recep_email, scenario.password)
    headers = _auth_headers(body["tokens"]["access_token"])

    assert client.get("/api/v1/professionals", headers=headers).status_code == 200
    assert client.get("/api/v1/services", headers=headers).status_code == 200
    assert client.post("/api/v1/professionals", json={"name": "X"}, headers=headers).status_code == 403
    assert client.post(
        "/api/v1/services",
        json={"name": "X", "default_duration_minutes": 30, "default_price": "10.00"},
        headers=headers,
    ).status_code == 403


def test_organization_acessivel_a_qualquer_autenticado_sem_permission_dedicada(client, scenario):
    """Decisão documentada em `api/v1/organizations.py`: dado básico da
    própria org, não precisa de permission específica."""
    for email in (scenario.prof_email, scenario.recep_email, scenario.single_org_email):
        body = _login(client, email, scenario.password)
        resp = client.get("/api/v1/organization", headers=_auth_headers(body["tokens"]["access_token"]))
        assert resp.status_code == 200


# ---------------------------------------------------------------------
# Fluxo de convite: administrador nunca define/vê a senha do funcionário
# ---------------------------------------------------------------------


def test_convite_cria_membership_invited_com_invite_token(client, scenario):
    owner_body = _login(client, scenario.single_org_email, scenario.password)
    headers = _auth_headers(owner_body["tokens"]["access_token"])

    resp = client.post(
        "/api/v1/users",
        json={"email": "nova@example.com", "name": "Nova", "role_id": str(scenario.recep_role)},
        headers=headers,
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["membership"]["status"] == "invited"
    assert body["invite_token"]


def test_usuario_convidado_nao_consegue_logar_antes_de_aceitar(client, scenario):
    owner_body = _login(client, scenario.single_org_email, scenario.password)
    client.post(
        "/api/v1/users",
        json={"email": "pendente@example.com", "name": "Pendente", "role_id": str(scenario.recep_role)},
        headers=_auth_headers(owner_body["tokens"]["access_token"]),
    )
    resp = client.post("/api/v1/auth/login", json={"email": "pendente@example.com", "password": "qualquer"})
    assert resp.status_code == 401


def test_aceitar_convite_ativa_membership_e_ja_loga(client, scenario):
    owner_body = _login(client, scenario.single_org_email, scenario.password)
    invite_resp = client.post(
        "/api/v1/users",
        json={"email": "ianka@example.com", "name": "Ianka", "role_id": str(scenario.recep_role)},
        headers=_auth_headers(owner_body["tokens"]["access_token"]),
    )
    invite_token = invite_resp.json()["invite_token"]

    accept_resp = client.post(
        "/api/v1/auth/accept-invite", json={"invite_token": invite_token, "password": "SenhaDaIanka1!"}
    )
    assert accept_resp.status_code == 200, accept_resp.text
    assert accept_resp.json()["access_token"]

    # já consegue logar normalmente com a senha que ELA definiu
    login_resp = client.post(
        "/api/v1/auth/login", json={"email": "ianka@example.com", "password": "SenhaDaIanka1!"}
    )
    assert login_resp.status_code == 200


def test_aceitar_o_mesmo_convite_duas_vezes_falha_na_segunda(client, scenario):
    owner_body = _login(client, scenario.single_org_email, scenario.password)
    invite_resp = client.post(
        "/api/v1/users",
        json={"email": "unico@example.com", "name": "Unico", "role_id": str(scenario.recep_role)},
        headers=_auth_headers(owner_body["tokens"]["access_token"]),
    )
    invite_token = invite_resp.json()["invite_token"]

    first = client.post(
        "/api/v1/auth/accept-invite", json={"invite_token": invite_token, "password": "Senha1234!"}
    )
    assert first.status_code == 200

    second = client.post(
        "/api/v1/auth/accept-invite", json={"invite_token": invite_token, "password": "OutraSenha!"}
    )
    assert second.status_code == 403


def test_aceitar_convite_com_token_invalido(client):
    resp = client.post(
        "/api/v1/auth/accept-invite", json={"invite_token": "token-invalido", "password": "Senha1234!"}
    )
    assert resp.status_code == 401


def test_resend_invite_gera_novo_token_e_falha_se_ja_ativo(client, scenario):
    owner_body = _login(client, scenario.single_org_email, scenario.password)
    headers = _auth_headers(owner_body["tokens"]["access_token"])

    invite_resp = client.post(
        "/api/v1/users",
        json={"email": "marco@example.com", "name": "Marco", "role_id": str(scenario.recep_role)},
        headers=headers,
    )
    membership_id = invite_resp.json()["membership"]["id"]
    first_token = invite_resp.json()["invite_token"]

    resend_resp = client.post(f"/api/v1/users/{membership_id}/resend-invite", headers=headers)
    assert resend_resp.status_code == 200
    assert resend_resp.json()["invite_token"] != first_token

    # aceita e tenta reenviar de novo -> conflito (não está mais pendente)
    client.post(
        "/api/v1/auth/accept-invite",
        json={"invite_token": resend_resp.json()["invite_token"], "password": "Senha1234!"},
    )
    conflict_resp = client.post(f"/api/v1/users/{membership_id}/resend-invite", headers=headers)
    assert conflict_resp.status_code == 409


# ---------------------------------------------------------------------
# Rate limiting (endpoints sensíveis)
# ---------------------------------------------------------------------


def test_rate_limit_login_bloqueia_apos_o_limite(client, scenario, monkeypatch):
    monkeypatch.setattr(settings, "rate_limit_enabled", True)
    monkeypatch.setattr(settings, "rate_limit_login_max_attempts", 3)
    monkeypatch.setattr(settings, "rate_limit_login_window_seconds", 60)
    rate_limiter.reset()

    for _ in range(3):
        resp = client.post(
            "/api/v1/auth/login", json={"email": scenario.single_org_email, "password": "errada"}
        )
        assert resp.status_code == 401

    blocked = client.post(
        "/api/v1/auth/login", json={"email": scenario.single_org_email, "password": scenario.password}
    )
    assert blocked.status_code == 429
    assert blocked.json()["error"]["type"] == "rate_limited"


def test_rate_limit_e_por_ip_nao_por_credencial(client, monkeypatch):
    """Confirma que o limite bloqueia novas tentativas mesmo trocando de
    e-mail — é o IP de origem que conta, não a conta sendo atacada."""
    monkeypatch.setattr(settings, "rate_limit_enabled", True)
    monkeypatch.setattr(settings, "rate_limit_login_max_attempts", 2)
    monkeypatch.setattr(settings, "rate_limit_login_window_seconds", 60)
    rate_limiter.reset()

    client.post("/api/v1/auth/login", json={"email": "a@example.com", "password": "x"})
    client.post("/api/v1/auth/login", json={"email": "b@example.com", "password": "x"})
    resp = client.post("/api/v1/auth/login", json={"email": "c@example.com", "password": "x"})
    assert resp.status_code == 429


def test_rate_limit_desligado_por_configuracao_nao_bloqueia(client, scenario, monkeypatch):
    monkeypatch.setattr(settings, "rate_limit_enabled", False)
    rate_limiter.reset()
    for _ in range(10):
        resp = client.post(
            "/api/v1/auth/login", json={"email": scenario.single_org_email, "password": "errada"}
        )
        assert resp.status_code == 401  # nunca 429


def test_producao_recusa_subir_com_rate_limit_desligado():
    from nexasalon_api.core.config import Settings

    with pytest.raises(Exception):
        Settings(
            environment="production",
            rate_limit_enabled=False,
            jwt_secret="x" * 40,
            dev_auth_enabled=False,
            refresh_cookie_secure=True,
        )


# ---------------------------------------------------------------------
# Rate limiting de /auth/refresh (rodada "logout indevido pt.2") —
# TASK A: confirmar 429 de verdade, auditar o algoritmo (rejeição NUNCA
# prolonga a janela), isolar sessão de IP, Retry-After de verdade.
# ---------------------------------------------------------------------


def test_rate_limit_refresh_bloqueia_apos_o_limite_por_ip_com_retry_after(client, monkeypatch):
    """Confirma, de ponta a ponta via HTTP real, que requisições de
    refresh excedentes recebem 429 — não é só teoria de código."""
    monkeypatch.setattr(settings, "rate_limit_enabled", True)
    monkeypatch.setattr(settings, "rate_limit_refresh_max_attempts", 3)
    monkeypatch.setattr(settings, "rate_limit_refresh_window_seconds", 60)
    # limite por sessão bem maior aqui — este teste quer isolar
    # especificamente o comportamento do limite por IP.
    monkeypatch.setattr(settings, "rate_limit_refresh_session_max_attempts", 1000)
    rate_limiter.reset()

    # cookie nunca emitido de verdade — cada tentativa falha em
    # `services/auth.py` (refresh_token_invalid), mas isso só acontece
    # DEPOIS do rate limit já ter contado a tentativa.
    client.cookies.set(settings.refresh_cookie_name, "token-nunca-emitido")

    for _ in range(3):
        resp = client.post("/api/v1/auth/refresh", headers=_csrf_headers())
        assert resp.status_code == 401

    blocked = client.post("/api/v1/auth/refresh", headers=_csrf_headers())
    assert blocked.status_code == 429
    assert blocked.json()["error"]["type"] == "rate_limited"
    # Retry-After é o header HTTP padrão de verdade, não só
    # `details.retry_after_seconds` no corpo.
    assert "Retry-After" in blocked.headers
    assert int(blocked.headers["Retry-After"]) >= 1
    assert blocked.json()["error"]["details"]["retry_after_seconds"] is not None


def test_rate_limit_refresh_tentativas_rejeitadas_nao_prolongam_a_janela(monkeypatch):
    """Auditoria do algoritmo (Task A): uma tentativa REJEITADA nunca
    deveria empurrar a janela de bloqueio pra mais longe — senão um
    cliente insistindo (exatamente o que o retry do frontend faz) nunca
    deixaria a janela esvaziar. Testa `InMemoryRateLimiter` direto, sem
    precisar de HTTP nem de tempo real decorrido."""
    import nexasalon_api.core.rate_limit as rate_limit_module
    from nexasalon_api.core.exceptions import TooManyRequestsError
    from nexasalon_api.core.rate_limit import InMemoryRateLimiter

    limiter = InMemoryRateLimiter()
    fake_now = [1000.0]
    monkeypatch.setattr(rate_limit_module.time, "monotonic", lambda: fake_now[0])

    limiter.hit("k", max_attempts=2, window_seconds=10)
    limiter.hit("k", max_attempts=2, window_seconds=10)
    # 3ª tentativa: rejeitada. Repete a rejeição várias vezes — se
    # alguma delas prolongasse a janela, a janela nunca esvaziaria.
    for _ in range(5):
        with pytest.raises(TooManyRequestsError):
            limiter.hit("k", max_attempts=2, window_seconds=10)
        fake_now[0] += 0.01

    # avança só o suficiente pra janela original (baseada nos dois HITS
    # aceitos em t=1000.0) esvaziar — nunca being empurrada pelas
    # rejeições acima, que aconteceram quase no mesmo instante.
    fake_now[0] = 1000.0 + 10.01
    limiter.hit("k", max_attempts=2, window_seconds=10)  # não deveria levantar


def test_rate_limit_refresh_por_sessao_isola_tentativa_excessiva_do_orcamento_de_ip(client, monkeypatch):
    """TASK A — "avaliar limitação por sessão combinada com proteção
    global por IP": uma ÚNICA sessão insistindo (bug de retry, rede
    ruim) esgota seu PRÓPRIO limite bem antes de consumir o orçamento
    compartilhado do IP — outros dispositivos/funcionários do mesmo
    estabelecimento continuam conseguindo renovar normalmente."""
    monkeypatch.setattr(settings, "rate_limit_enabled", True)
    monkeypatch.setattr(settings, "rate_limit_refresh_session_max_attempts", 3)
    monkeypatch.setattr(settings, "rate_limit_refresh_session_window_seconds", 60)
    monkeypatch.setattr(settings, "rate_limit_refresh_max_attempts", 10)
    monkeypatch.setattr(settings, "rate_limit_refresh_window_seconds", 60)
    rate_limiter.reset()

    # "Sessão A" (um dispositivo): cookie fixo, nunca rotaciona porque
    # nunca é válido — simula exatamente o cenário real (retry insistindo
    # sobre o MESMO cookie que nunca chega a renovar).
    client.cookies.set(settings.refresh_cookie_name, "cookie-fixo-sessao-a")
    statuses_a = []
    for _ in range(8):
        resp = client.post("/api/v1/auth/refresh", headers=_csrf_headers())
        statuses_a.append(resp.status_code)

    # as 3 primeiras tentativas da sessão A contam pro orçamento de IP
    # (401, refresh_token_invalid); as 5 seguintes são rejeitadas pelo
    # limite DA SESSÃO — nunca chegam a tocar o orçamento de IP.
    assert statuses_a[:3] == [401, 401, 401]
    assert all(s == 429 for s in statuses_a[3:])

    # "Sessão B" (outro dispositivo, mesmo IP — mesmo TestClient/socket
    # nesta simulação): cookie DIFERENTE, nunca tocado pela sessão A.
    # Com só 3 hits de IP consumidos pela sessão A (não 8), a sessão B
    # ainda tem orçamento de IP de sobra.
    client.cookies.set(settings.refresh_cookie_name, "cookie-fixo-sessao-b")
    resp_b = client.post("/api/v1/auth/refresh", headers=_csrf_headers())
    assert resp_b.status_code == 401  # refresh_token_invalid, nunca 429


def test_rotacao_do_refresh_token_nao_compromete_o_limite_por_sessao(client, scenario, monkeypatch):
    """Checklist de publicação — "confirmar que a rotação do refresh
    token não compromete a proteção do rate limiter por sessão": a
    chave de sessão é o hash do cookie BRUTO, e o refresh token
    ROTACIONA a cada sucesso — por design, uma sequência de rotações
    legítimas nunca acumula na mesma chave de sessão (o limite por
    sessão existe pra isolar um cookie PRESO que nunca rotaciona,
    nunca pra conter uso legítimo). Confirma as duas pontas: (1) o
    limite de sessão (2) nunca bloqueia rotações legítimas mesmo
    passando de 4 refreshes seguidos; (2) o orçamento COMPARTILHADO de
    IP (4) continua sendo o backstop real contra uma sessão que
    rotaciona rápido demais — nunca removido/alargado como atalho."""
    monkeypatch.setattr(settings, "rate_limit_enabled", True)
    monkeypatch.setattr(settings, "rate_limit_refresh_session_max_attempts", 2)
    monkeypatch.setattr(settings, "rate_limit_refresh_session_window_seconds", 60)
    monkeypatch.setattr(settings, "rate_limit_refresh_max_attempts", 4)
    monkeypatch.setattr(settings, "rate_limit_refresh_window_seconds", 60)
    rate_limiter.reset()

    _login(client, scenario.single_org_email, scenario.password)

    statuses = []
    for _ in range(6):
        resp = client.post("/api/v1/auth/refresh", headers=_csrf_headers())
        statuses.append(resp.status_code)

    assert statuses[:4] == [200, 200, 200, 200]
    assert all(s == 429 for s in statuses[4:])


def test_rate_limit_refresh_grava_telemetria_por_ip_e_por_sessao(client, monkeypatch):
    monkeypatch.setattr(settings, "rate_limit_enabled", True)
    monkeypatch.setattr(settings, "rate_limit_refresh_session_max_attempts", 1)
    monkeypatch.setattr(settings, "rate_limit_refresh_session_window_seconds", 60)
    monkeypatch.setattr(settings, "rate_limit_refresh_max_attempts", 1000)
    rate_limiter.reset()

    client.cookies.set(settings.refresh_cookie_name, "cookie-fixo-telemetria")
    client.post("/api/v1/auth/refresh", headers={**_csrf_headers(), "X-Request-Id": "corr-rl-1"})
    blocked = client.post("/api/v1/auth/refresh", headers={**_csrf_headers(), "X-Request-Id": "corr-rl-2"})
    assert blocked.status_code == 429

    event = _last_auth_event()
    assert event.event_type == "refresh_rate_limited_session"
    assert event.correlation_id == "corr-rl-2"
    assert event.user_id is None
    # nunca o cookie/token em claro no detail.
    assert event.detail is None or "cookie-fixo-telemetria" not in event.detail


def test_refresh_csrf_ausente_grava_telemetria(client, monkeypatch):
    monkeypatch.setattr(settings, "rate_limit_enabled", True)
    rate_limiter.reset()

    resp = client.post("/api/v1/auth/refresh", headers={"X-Request-Id": "corr-csrf-1"})
    assert resp.status_code == 403
    assert resp.json()["error"]["type"] == "csrf_required"

    event = _last_auth_event()
    assert event.event_type == "refresh_csrf_missing"
    assert event.correlation_id == "corr-csrf-1"
    assert event.detail == "/api/v1/auth/refresh"


# ---------------------------------------------------------------------
# Cross-tenant: usuário de uma org nunca lê/edita dados da outra,
# mesmo manipulando IDs manualmente.
# ---------------------------------------------------------------------


# ---------------------------------------------------------------------
# Redefinição de senha por administrador (Etapa A) — mesma garantia do
# convite: admin nunca vê/define a senha do funcionário, só relaya um
# link/token de uso único.
# ---------------------------------------------------------------------


def test_admin_reset_password_gera_link_e_membership_continua_active(client, scenario):
    owner_body = _login(client, scenario.single_org_email, scenario.password)
    headers = _auth_headers(owner_body["tokens"]["access_token"])

    resp = client.post(f"/api/v1/users/{scenario.recep_membership_id}/reset-password", headers=headers)
    assert resp.status_code == 200, resp.text
    reset_token = resp.json()["reset_token"]
    assert reset_token

    # a senha ANTIGA continua funcionando até o link ser de fato usado
    old_login = client.post(
        "/api/v1/auth/login", json={"email": scenario.recep_email, "password": scenario.password}
    )
    assert old_login.status_code == 200


def test_consumir_reset_password_troca_a_senha_e_ja_loga(client, scenario):
    owner_body = _login(client, scenario.single_org_email, scenario.password)
    reset_resp = client.post(
        f"/api/v1/users/{scenario.recep_membership_id}/reset-password",
        headers=_auth_headers(owner_body["tokens"]["access_token"]),
    )
    reset_token = reset_resp.json()["reset_token"]

    consume_resp = client.post(
        "/api/v1/auth/reset-password", json={"reset_token": reset_token, "password": "NovaSenha123!"}
    )
    assert consume_resp.status_code == 200, consume_resp.text
    assert consume_resp.json()["access_token"]

    # senha antiga não funciona mais; a nova sim
    old_login = client.post(
        "/api/v1/auth/login", json={"email": scenario.recep_email, "password": scenario.password}
    )
    assert old_login.status_code == 401

    new_login = client.post(
        "/api/v1/auth/login", json={"email": scenario.recep_email, "password": "NovaSenha123!"}
    )
    assert new_login.status_code == 200


def test_reset_password_de_membership_suspensa_troca_senha_mas_recusa_sessao(client, scenario):
    """A senha é redefinida com sucesso mesmo assim (não é o convite —
    já existe conta), mas a resposta recusa devolver uma sessão logada
    porque a membership está SUSPENDED; login subsequente também
    continua bloqueado até reativação."""
    owner_body = _login(client, scenario.single_org_email, scenario.password)
    reset_resp = client.post(
        f"/api/v1/users/{scenario.inactive_membership_id}/reset-password",
        headers=_auth_headers(owner_body["tokens"]["access_token"]),
    )
    reset_token = reset_resp.json()["reset_token"]

    consume_resp = client.post(
        "/api/v1/auth/reset-password", json={"reset_token": reset_token, "password": "NovaSenha123!"}
    )
    assert consume_resp.status_code == 403

    login_resp = client.post(
        "/api/v1/auth/login", json={"email": scenario.inactive_email, "password": "NovaSenha123!"}
    )
    assert login_resp.status_code == 403


def test_reset_password_token_invalido(client):
    resp = client.post(
        "/api/v1/auth/reset-password", json={"reset_token": "token-invalido", "password": "Senha1234!"}
    )
    assert resp.status_code == 401


def test_receptionist_nao_pode_gerar_reset_password_de_outra_membership(client, scenario):
    recep_body = _login(client, scenario.recep_email, scenario.password)
    resp = client.post(
        f"/api/v1/users/{scenario.single_membership_id}/reset-password",
        headers=_auth_headers(recep_body["tokens"]["access_token"]),
    )
    assert resp.status_code == 403


# ---------------------------------------------------------------------
# Etapa G — admin define a senha DIRETAMENTE (`PATCH .../set-password`),
# caminho principal que substitui o link/token acima na UX. Senha nunca
# é retornada/logada em nenhuma resposta (só o hash é persistido).
# ---------------------------------------------------------------------


def test_admin_define_senha_diretamente_e_a_antiga_para_de_funcionar(client, scenario):
    owner_body = _login(client, scenario.single_org_email, scenario.password)
    headers = _auth_headers(owner_body["tokens"]["access_token"])

    resp = client.patch(
        f"/api/v1/users/{scenario.recep_membership_id}/set-password",
        json={"password": "SenhaNovaDefinidaPeloAdmin1!"},
        headers=headers,
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "active"
    # nunca vaza senha/hash na resposta:
    assert "password" not in body and "password_hash" not in body

    # a senha ANTIGA já não funciona mais...
    old_login = client.post(
        "/api/v1/auth/login", json={"email": scenario.recep_email, "password": scenario.password}
    )
    assert old_login.status_code == 401

    # ...só a nova, definida pelo admin:
    new_login = client.post(
        "/api/v1/auth/login",
        json={"email": scenario.recep_email, "password": "SenhaNovaDefinidaPeloAdmin1!"},
    )
    assert new_login.status_code == 200


def test_admin_define_senha_de_membership_convidada_ativa_direto_sem_token(client, scenario):
    """Definir a senha de uma membership ainda INVITED dispensa por
    completo o convite/token — mesmo resultado final de
    `accept_invite`, só que iniciado pelo admin."""
    owner_body = _login(client, scenario.single_org_email, scenario.password)
    headers = _auth_headers(owner_body["tokens"]["access_token"])

    invite_resp = client.post(
        "/api/v1/users",
        json={"email": "novo.funcionario@example.com", "name": "Novo Funcionário", "role_id": str(scenario.recep_role)},
        headers=headers,
    )
    assert invite_resp.status_code == 201, invite_resp.text
    assert invite_resp.json()["credential_mode"] == "invite_link"
    membership_id = invite_resp.json()["membership"]["id"]
    assert invite_resp.json()["membership"]["status"] == "invited"

    set_resp = client.patch(
        f"/api/v1/users/{membership_id}/set-password",
        json={"password": "SenhaDefinidaPeloAdmin1!"},
        headers=headers,
    )
    assert set_resp.status_code == 200, set_resp.text
    assert set_resp.json()["status"] == "active"

    login_resp = client.post(
        "/api/v1/auth/login",
        json={"email": "novo.funcionario@example.com", "password": "SenhaDefinidaPeloAdmin1!"},
    )
    assert login_resp.status_code == 200


def test_receptionist_nao_pode_definir_senha_sem_permission(client, scenario):
    recep_body = _login(client, scenario.recep_email, scenario.password)
    resp = client.patch(
        f"/api/v1/users/{scenario.single_membership_id}/set-password",
        json={"password": "QualquerSenha123!"},
        headers=_auth_headers(recep_body["tokens"]["access_token"]),
    )
    assert resp.status_code == 403


def test_set_password_exige_minimo_8_caracteres(client, scenario):
    owner_body = _login(client, scenario.single_org_email, scenario.password)
    resp = client.patch(
        f"/api/v1/users/{scenario.recep_membership_id}/set-password",
        json={"password": "curta"},
        headers=_auth_headers(owner_body["tokens"]["access_token"]),
    )
    assert resp.status_code == 422


# ---------------------------------------------------------------------
# Etapa G — criar acesso já com senha inicial definida pelo admin
# (`POST /users` com `password`) — caminho principal, substitui o
# convite por link/token na UX.
# ---------------------------------------------------------------------


def test_criar_acesso_com_senha_inicial_ativa_direto_sem_token(client, scenario):
    owner_body = _login(client, scenario.single_org_email, scenario.password)
    resp = client.post(
        "/api/v1/users",
        json={
            "email": "com.senha@example.com", "name": "Com Senha",
            "role_id": str(scenario.recep_role), "password": "SenhaInicial123!",
        },
        headers=_auth_headers(owner_body["tokens"]["access_token"]),
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["credential_mode"] == "password_set"
    assert body["invite_token"] is None
    assert body["membership"]["status"] == "active"
    assert "password" not in body["membership"] and "password_hash" not in body["membership"]

    login_resp = client.post(
        "/api/v1/auth/login", json={"email": "com.senha@example.com", "password": "SenhaInicial123!"}
    )
    assert login_resp.status_code == 200


def test_criar_acesso_com_senha_para_email_ja_existente_ignora_a_senha_informada(client, scenario):
    """O e-mail já pertence a um usuário com senha própria (de OUTRA
    organização) — a membership nesta organização nova entra ACTIVE
    reaproveitando a credencial existente; a `password` desta chamada é
    ignorada de propósito (nunca sobrescreve silenciosamente a senha de
    login de outra organização). `scenario.multi_org_email` já tem
    membership nas duas orgs do fixture — precisa de uma ORG C nova pra
    isolar o caso sem esbarrar no `ConflictError` de membership duplicada."""
    session = SessionLocal()
    org_c_owner = _new_user(session, "SenhaDoOwnerC123!")
    org_c = _new_org(session, "C")
    owner_role_c = _role_id(session, "OWNER")
    recep_role_c = _role_id(session, "RECEPTIONIST")
    _new_membership(session, org_c_owner, org_c, owner_role_c)
    org_c_owner_email = org_c_owner.email
    session.commit()
    session.close()

    owner_body = _login(client, org_c_owner_email, "SenhaDoOwnerC123!")
    resp = client.post(
        "/api/v1/users",
        json={
            "email": scenario.multi_org_email, "name": "Já existe",
            "role_id": str(recep_role_c), "password": "SenhaIgnorada123!",
        },
        headers=_auth_headers(owner_body["tokens"]["access_token"]),
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()["credential_mode"] == "existing_account_linked"
    assert resp.json()["invite_token"] is None

    # a senha "informada" nunca foi aplicada — só a original continua válida:
    ignored_login = client.post(
        "/api/v1/auth/login", json={"email": scenario.multi_org_email, "password": "SenhaIgnorada123!"}
    )
    assert ignored_login.status_code == 401

    original_login = client.post(
        "/api/v1/auth/login", json={"email": scenario.multi_org_email, "password": scenario.password}
    )
    assert original_login.status_code == 200


# ---------------------------------------------------------------------
# Catálogo de roles/permissions + overrides por membership (perfil
# "Personalizado") — Etapa A.
# ---------------------------------------------------------------------


def test_list_roles_retorna_os_4_roles_de_sistema(client, scenario):
    owner_body = _login(client, scenario.single_org_email, scenario.password)
    resp = client.get("/api/v1/roles", headers=_auth_headers(owner_body["tokens"]["access_token"]))
    assert resp.status_code == 200, resp.text
    names = {r["name"] for r in resp.json()}
    assert {"OWNER", "ADMIN", "RECEPTIONIST", "PROFESSIONAL"} <= names
    assert all(r["is_system"] for r in resp.json() if r["name"] in {"OWNER", "ADMIN", "RECEPTIONIST", "PROFESSIONAL"})


def test_list_roles_inclui_as_permissions_de_cada_role(client, scenario):
    """Etapa G — o Gerenciador de Acessos precisa saber o que cada perfil
    concede POR PADRÃO pra mostrar "herdado do perfil" vs override
    (`PermissoesTab` no frontend). Sem isso a UI não tinha como distinguir
    as duas coisas."""
    owner_body = _login(client, scenario.single_org_email, scenario.password)
    resp = client.get("/api/v1/roles", headers=_auth_headers(owner_body["tokens"]["access_token"]))
    by_name = {r["name"]: r for r in resp.json()}

    assert "agenda.edit" in by_name["PROFESSIONAL"]["permissions"]
    assert "organization.manage" not in by_name["PROFESSIONAL"]["permissions"]
    assert "organization.manage" in by_name["OWNER"]["permissions"]
    assert "dashboard.view" in by_name["OWNER"]["permissions"]
    assert "dashboard.view" not in by_name["RECEPTIONIST"]["permissions"]


def test_list_permissions_retorna_catalogo_com_modulo(client, scenario):
    owner_body = _login(client, scenario.single_org_email, scenario.password)
    resp = client.get("/api/v1/permissions", headers=_auth_headers(owner_body["tokens"]["access_token"]))
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert any(p["key"] == "agenda.edit" for p in body)
    assert all("module" in p for p in body)


def test_permission_overrides_get_put_roundtrip(client, scenario):
    owner_body = _login(client, scenario.single_org_email, scenario.password)
    headers = _auth_headers(owner_body["tokens"]["access_token"])

    empty = client.get(f"/api/v1/users/{scenario.prof_membership_id}/permission-overrides", headers=headers)
    assert empty.status_code == 200
    assert empty.json() == []

    put_resp = client.put(
        f"/api/v1/users/{scenario.prof_membership_id}/permission-overrides",
        json={"overrides": [{"permission_key": "agenda.view_all", "effect": "grant"}]},
        headers=headers,
    )
    assert put_resp.status_code == 200, put_resp.text
    assert put_resp.json() == [{"permission_key": "agenda.view_all", "effect": "grant"}]

    get_resp = client.get(f"/api/v1/users/{scenario.prof_membership_id}/permission-overrides", headers=headers)
    assert get_resp.json() == [{"permission_key": "agenda.view_all", "effect": "grant"}]

    # e o efeito realmente se reflete no /me da própria pessoa
    prof_body = _login(client, scenario.prof_email, scenario.password)
    prof_me = client.get("/api/v1/auth/me", headers=_auth_headers(prof_body["tokens"]["access_token"]))
    assert "agenda.view_all" in prof_me.json()["permissions"]


def test_override_grant_services_view_sobrevive_a_migration_0064(client, scenario):
    """Rodada "Permissões da aba Serviços" — a migration 0064 tira
    `services.view` do DEFAULT do role PROFESSIONAL, mas nunca toca
    `membership_permission_overrides`. Uma organização que já tinha
    concedido `services.view` a um profissional específico (perfil
    "Personalizado") continua com isso intacto depois da migration —
    autorização explícita da publicação em produção exigiu confirmar
    isso por teste automatizado, não só por leitura de código."""
    owner_body = _login(client, scenario.single_org_email, scenario.password)
    headers = _auth_headers(owner_body["tokens"]["access_token"])

    # sem override: profissional comum, pós-0064, não tem services.view
    prof_body = _login(client, scenario.prof_email, scenario.password)
    prof_token_before = prof_body["tokens"]["access_token"]
    prof_me_before = client.get("/api/v1/auth/me", headers=_auth_headers(prof_token_before))
    assert "services.view" not in prof_me_before.json()["permissions"]
    services_before = client.get("/api/v1/services", headers=_auth_headers(prof_token_before))
    assert services_before.status_code == 403

    put_resp = client.put(
        f"/api/v1/users/{scenario.prof_membership_id}/permission-overrides",
        json={"overrides": [{"permission_key": "services.view", "effect": "grant"}]},
        headers=headers,
    )
    assert put_resp.status_code == 200, put_resp.text

    prof_body = _login(client, scenario.prof_email, scenario.password)
    prof_token_after = prof_body["tokens"]["access_token"]
    prof_me_after = client.get("/api/v1/auth/me", headers=_auth_headers(prof_token_after))
    assert "services.view" in prof_me_after.json()["permissions"]
    services_after = client.get("/api/v1/services", headers=_auth_headers(prof_token_after))
    assert services_after.status_code == 200, services_after.text


def test_agenda_create_edit_via_override_sem_view_e_normalizado_com_view_own(client, scenario):
    """Bug real corrigido: até esta normalização, salvar um override
    GRANT em `agenda.create`/`agenda.edit` sem NENHUM view (como o
    `ManageAccessDrawer` fazia antes da correção do toggle "Criar/
    editar") deixava a pessoa com "permissões de Agenda ativadas" mas
    incapaz de abrir /agenda (`_view_agenda` sempre exigiu view_own OU
    view_all — nunca aceitou create/edit como substituto, e continua
    não aceitando). `compute_effective_permissions` agora garante
    `agenda.view_own` sempre que create/edit está presente sem nenhum
    view — o PUT abaixo simula exatamente o payload que a versão
    ANTIGA do drawer mandava (só create+edit)."""
    owner_body = _login(client, scenario.single_org_email, scenario.password)
    headers = _auth_headers(owner_body["tokens"]["access_token"])

    put_resp = client.put(
        f"/api/v1/users/{scenario.prof_membership_id}/permission-overrides",
        json={
            "overrides": [
                {"permission_key": "agenda.create", "effect": "grant"},
                {"permission_key": "agenda.edit", "effect": "grant"},
                {"permission_key": "agenda.view_own", "effect": "deny"},
            ]
        },
        headers=headers,
    )
    assert put_resp.status_code == 200, put_resp.text

    prof_body = _login(client, scenario.prof_email, scenario.password)
    prof_headers = _auth_headers(prof_body["tokens"]["access_token"])
    me = client.get("/api/v1/auth/me", headers=prof_headers)
    perms = me.json()["permissions"]
    assert "agenda.create" in perms
    assert "agenda.edit" in perms
    assert "agenda.view_own" in perms or "agenda.view_all" in perms

    # Prova ponta a ponta: a Agenda de fato abre, não só a lista de
    # permissions parece certa.
    agenda_resp = client.get(
        "/api/v1/agenda", params={"date": "2026-08-13"}, headers=prof_headers,
    )
    assert agenda_resp.status_code == 200, agenda_resp.text


def test_agenda_estado_legado_role_sem_view_e_normalizado_sem_migration(client, scenario):
    """Simula um role CUSTOMIZADO criado antes desta correção existir —
    `agenda.create`/`agenda.edit` gravados direto em `role_permissions`,
    sem nenhum `agenda.view_own`/`agenda.view_all` — e confirma que a
    normalização em `compute_effective_permissions` corrige isso
    automaticamente a cada request, sem precisar de migration/backfill
    nem de reabrir o ManageAccessDrawer e salvar de novo."""
    session = SessionLocal()
    session.execute(text("SELECT set_config('app.current_org_id', :oid, true)"), {"oid": str(scenario.org_a_id)})
    role_id = uuid.uuid4()
    session.execute(
        text(
            "INSERT INTO roles (id, organization_id, name, is_system) "
            "VALUES (:id, :org_id, 'Atendente Legado', false)"
        ),
        {"id": str(role_id), "org_id": str(scenario.org_a_id)},
    )
    for key in ("agenda.create", "agenda.edit"):
        session.execute(
            text("INSERT INTO role_permissions (role_id, permission_key) VALUES (:role_id, :key)"),
            {"role_id": str(role_id), "key": key},
        )
    legacy_user = _new_user(session, scenario.password)
    legacy_email = legacy_user.email
    org_a = session.get(Organization, scenario.org_a_id)
    _new_membership(session, legacy_user, org_a, role_id)
    session.commit()
    session.close()

    body = _login(client, legacy_email, scenario.password)
    headers = _auth_headers(body["tokens"]["access_token"])
    me = client.get("/api/v1/auth/me", headers=headers)
    perms = me.json()["permissions"]
    assert "agenda.create" in perms
    assert "agenda.view_own" in perms or "agenda.view_all" in perms

    agenda_resp = client.get("/api/v1/agenda", params={"date": "2026-08-13"}, headers=headers)
    assert agenda_resp.status_code == 200, agenda_resp.text


def test_normalizacao_de_agenda_nao_vaza_view_own_pra_quem_nao_tem_create_nem_edit(client, scenario):
    """A normalização só age quando create/edit está presente — alguém
    sem NENHUM dos dois (e sem view) continua exatamente sem acesso
    nenhum à Agenda, nunca ganha `agenda.view_own` de graça."""
    session = SessionLocal()
    session.execute(text("SELECT set_config('app.current_org_id', :oid, true)"), {"oid": str(scenario.org_a_id)})
    session.add(
        MembershipPermissionOverride(
            membership_id=scenario.prof_membership_id, permission_key="agenda.view_own", effect=PermissionEffect.DENY,
        )
    )
    session.add(
        MembershipPermissionOverride(
            membership_id=scenario.prof_membership_id, permission_key="agenda.edit", effect=PermissionEffect.DENY,
        )
    )
    session.commit()
    session.close()

    body = _login(client, scenario.prof_email, scenario.password)
    headers = _auth_headers(body["tokens"]["access_token"])
    me = client.get("/api/v1/auth/me", headers=headers)
    perms = me.json()["permissions"]
    assert "agenda.view_own" not in perms
    assert "agenda.view_all" not in perms
    assert "agenda.create" not in perms
    assert "agenda.edit" not in perms

    agenda_resp = client.get("/api/v1/agenda", params={"date": "2026-08-13"}, headers=headers)
    assert agenda_resp.status_code == 403


def test_permission_overrides_com_chave_desconhecida_e_rejeitado(client, scenario):
    owner_body = _login(client, scenario.single_org_email, scenario.password)
    resp = client.put(
        f"/api/v1/users/{scenario.prof_membership_id}/permission-overrides",
        json={"overrides": [{"permission_key": "isso.nao.existe", "effect": "grant"}]},
        headers=_auth_headers(owner_body["tokens"]["access_token"]),
    )
    assert resp.status_code == 422


def test_agenda_access_default_e_all_all_sem_grants(client, scenario):
    owner_body = _login(client, scenario.single_org_email, scenario.password)
    resp = client.get(
        f"/api/v1/users/{scenario.prof_membership_id}/agenda-access",
        headers=_auth_headers(owner_body["tokens"]["access_token"]),
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["view_scope"] == "all"
    assert body["edit_scope"] == "all"
    assert body["grants"] == []


def test_agenda_access_edit_scope_all_sem_view_scope_all_e_rejeitado(client, scenario):
    owner_body = _login(client, scenario.single_org_email, scenario.password)
    resp = client.put(
        f"/api/v1/users/{scenario.prof_membership_id}/agenda-access",
        json={
            "view_scope": "selected", "edit_scope": "all",
            "viewable_professional_ids": [], "editable_professional_ids": [],
        },
        headers=_auth_headers(owner_body["tokens"]["access_token"]),
    )
    assert resp.status_code == 422, resp.text


def test_receptionist_nao_gerencia_agenda_access_de_outra_membership(client, scenario):
    recep_body = _login(client, scenario.recep_email, scenario.password)
    resp = client.get(
        f"/api/v1/users/{scenario.prof_membership_id}/agenda-access",
        headers=_auth_headers(recep_body["tokens"]["access_token"]),
    )
    assert resp.status_code == 403


def test_cross_tenant_nao_acessa_membership_de_outra_organizacao(client, scenario):
    """multi_org_user tem membership ACTIVE em A (ADMIN) e em B
    (RECEPTIONIST) — usando o token da sessão em B, tentar manipular a
    membership de A (que ele nem deveria enxergar) via ID cru."""
    login_body = _login(client, scenario.multi_org_email, scenario.password)
    select_resp = client.post(
        "/api/v1/auth/select-organization",
        json={
            "org_selection_token": login_body["org_selection_token"],
            "organization_id": str(scenario.org_b_id),
        },
    )
    assert select_resp.status_code == 200
    token_b = select_resp.json()["access_token"]

    # multi_org_user em B é RECEPTIONIST (sem users.manage) -> 403, não 404;
    # mas o ponto central é que ele NUNCA vê dado de A por esse token.
    resp = client.get("/api/v1/users", headers=_auth_headers(token_b))
    assert resp.status_code == 403

    me_resp = client.get("/api/v1/auth/me", headers=_auth_headers(token_b))
    assert me_resp.json()["organization"]["id"] == str(scenario.org_b_id)
    assert me_resp.json()["organization"]["id"] != str(scenario.org_a_id)


# ---------------------------------------------------------------------
# Validação adicional solicitada antes da publicação: concorrência real,
# atividade em segundo plano, desativação com access token ainda válido,
# isolamento multi-tenant através da janela de graça.
# ---------------------------------------------------------------------


def test_refresh_concorrente_com_conexoes_reais_nunca_derruba_a_sessao_legitima(scenario):
    """Reproduz a causa raiz original SEM simulação sequencial: N
    THREADS de verdade, cada uma abrindo sua PRÓPRIA conexão real com o
    Postgres (via `SessionLocal()`), apresentando o MESMO refresh token
    recém-emitido ao mesmo tempo de verdade (barreira de threading, não
    só "uma chamada depois da outra" dentro do mesmo processo
    single-threaded como os testes anteriores). As 3 camadas de defesa
    (lock de linha + janela de graça + checagens de limite) precisam
    resolver isso sem derrubar a sessão: pela ordem causal da cadeia
    (cada rotação só pode começar depois que a anterior comitou), as N
    chamadas devem ser serializadas pelo lock de linha e TODAS devem
    suceder, cada uma recebendo um par de tokens novo e válido — nenhuma
    cai no caminho de "roubo" (reuso fora da janela de graça), porque a
    cadeia inteira de N rotações comitadas em sequência leva muito menos
    que os 10s da janela."""
    import threading

    from nexasalon_api.services import auth as auth_service

    boot_client = TestClient(app)
    boot_client.post(
        "/api/v1/auth/login", json={"email": scenario.single_org_email, "password": scenario.password}
    )
    raw_refresh = boot_client.cookies.get(settings.refresh_cookie_name)

    n_threads = 8
    barrier = threading.Barrier(n_threads)
    results: list[object] = [None] * n_threads

    def worker(i: int) -> None:
        barrier.wait()  # força as N threads chamarem refresh() o mais próximo possível uma da outra
        try:
            results[i] = auth_service.refresh(raw_refresh)
        except Exception as exc:  # noqa: BLE001 - captura qualquer resultado (sucesso ou erro) pra avaliar depois
            results[i] = exc

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(n_threads)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)

    successes = [r for r in results if hasattr(r, "access_token")]
    failures = [r for r in results if isinstance(r, Exception)]
    assert not failures, f"corrida concorrente com conexões reais derrubou chamada(s): {failures}"
    assert len(successes) == n_threads, (
        f"esperava que as {n_threads} chamadas concorrentes (serializadas pelo lock de linha, "
        f"todas dentro da janela de graça) tivessem sucesso; só {len(successes)} tiveram"
    )

    # A sessão resultante continua de verdade utilizável no final da
    # cadeia — não é um token "morto" só porque sobreviveu à corrida.
    final = auth_service.refresh(successes[-1].refresh_token)
    assert final.access_token


def test_chamadas_autenticadas_comuns_nao_renovam_last_used_at_do_refresh_token(client, scenario):
    """`last_used_at` só avança numa rotação de refresh BEM-SUCEDIDA.
    Nenhuma chamada autenticada só por ACCESS TOKEN (ex.: GET /auth/me,
    repetida) toca `refresh_tokens` de forma alguma — garante que
    "atividade em segundo plano" que nunca passa por /auth/refresh
    jamais estende a sessão artificialmente."""
    body = _login(client, scenario.single_org_email, scenario.password)
    raw_refresh = client.cookies.get(settings.refresh_cookie_name)
    access_token = body["tokens"]["access_token"]

    last_used_before = _refresh_token_column(raw_refresh, "last_used_at")
    assert last_used_before is not None

    for _ in range(5):
        resp = client.get("/api/v1/auth/me", headers=_auth_headers(access_token))
        assert resp.status_code == 200

    last_used_after = _refresh_token_column(raw_refresh, "last_used_at")
    assert last_used_after == last_used_before


def test_desativacao_derruba_access_token_ainda_valido_em_qualquer_endpoint(client, scenario):
    """Diferente do logout manual (que só revoga o REFRESH token — o
    access token já emitido continua criptograficamente válido até seu
    próprio `exp`, por design: é stateless e de vida curta, ver
    core/security.py), desativar a membership precisa cortar o acesso
    NA HORA, mesmo pra um access token que ainda não expirou — porque
    `api/deps.py::_get_real_current_actor` reconfere o status da
    membership em TODO request, não só no refresh."""
    owner_body = _login(client, scenario.single_org_email, scenario.password)
    owner_access = owner_body["tokens"]["access_token"]

    recep_client = TestClient(app)
    recep_login = recep_client.post(
        "/api/v1/auth/login", json={"email": scenario.recep_email, "password": scenario.password}
    ).json()
    recep_access = recep_login["tokens"]["access_token"]

    me_before = recep_client.get("/api/v1/auth/me", headers=_auth_headers(recep_access))
    assert me_before.status_code == 200

    deactivate_resp = client.patch(
        f"/api/v1/users/{scenario.recep_membership_id}/deactivate",
        headers=_auth_headers(owner_access),
    )
    assert deactivate_resp.status_code == 200, deactivate_resp.text

    # MESMO access token (não expirou, mesma assinatura/claims) — agora
    # falha, porque a membership foi revalidada no banco a cada request.
    me_after = recep_client.get("/api/v1/auth/me", headers=_auth_headers(recep_access))
    assert me_after.status_code == 403


def test_refresh_preserva_organizacao_e_membership_mesmo_na_corrida_benigna(scenario):
    """O isolamento multi-tenant não pode se perder nem no caminho NOVO
    (corrida benigna/janela de graça): a ponta da cadeia rotacionada
    continua emitindo um access token com o MESMO org_id/membership_id
    do token original — nunca o de outra organização do mesmo usuário
    multi-org (`multi_org_user` tem membership ativa em A e em B)."""
    race_client = TestClient(app)
    login_body = race_client.post(
        "/api/v1/auth/login", json={"email": scenario.multi_org_email, "password": scenario.password}
    ).json()
    select_resp = race_client.post(
        "/api/v1/auth/select-organization",
        json={"org_selection_token": login_body["org_selection_token"], "organization_id": str(scenario.org_a_id)},
    )
    assert select_resp.status_code == 200
    raw_refresh = race_client.cookies.get(settings.refresh_cookie_name)

    from nexasalon_api.services import auth as auth_service

    # Rotaciona pela rota HTTP normal -> raw_refresh fica revogado,
    # ainda dentro da janela de graça.
    race_client.post("/api/v1/auth/refresh", headers=_csrf_headers())

    # Reapresenta o token original (corrida benigna) e confere que a
    # sessão devolvida continua presa à ORG A, nunca à ORG B.
    result = auth_service.refresh(raw_refresh)
    assert str(result.organization_id) == str(scenario.org_a_id)
    assert str(result.organization_id) != str(scenario.org_b_id)

    payload = jwt.decode(result.access_token, options={"verify_signature": False})
    assert payload["org_id"] == str(scenario.org_a_id)
    assert payload["membership_id"] == str(scenario.multi_membership_a_id)
