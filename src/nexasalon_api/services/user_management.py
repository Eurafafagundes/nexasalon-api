"""Gestão administrativa de usuários/memberships dentro de UMA
organização — quem chama já é um `ActorContext` com `users.manage`
verificado pela rota (via `require_permission`). `organization_id` aqui
SEMPRE vem do contexto autenticado, nunca de parâmetro de URL/body cru —
mesma regra usada na Etapa 2C."""
import logging
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from nexasalon_api.core.exceptions import (
    ConflictError,
    NotFoundError,
    ValidationDomainError,
)
from nexasalon_api.core.security import (
    create_invite_token,
    create_password_reset_token,
    hash_password,
)
from nexasalon_api.models.enums import AuditAction, MembershipStatus, PermissionEffect
from nexasalon_api.models.identity import (
    MembershipPermissionOverride,
    OrganizationMembership,
    User,
)
from nexasalon_api.models.rbac import Permission
from nexasalon_api.repositories import (
    audit_log_repo,
    auth_event_repo,
    membership_repo,
    professional_repo,
    rbac_repo,
    refresh_token_repo,
    user_repo,
)
from nexasalon_api.services.auth import compute_effective_permissions

logger = logging.getLogger(__name__)

# "Usuário Master" (rótulo de produto do role OWNER) nunca é identificado
# por NOME de role aqui — 100% consistente com o resto do RBAC, que é
# permission-based (ver `services/auth.py::compute_effective_permissions`
# e a docstring de `config/rbac-labels.ts` no frontend, que documenta
# `organization.manage` como a ÚNICA permission que distingue OWNER de
# ADMIN — migration 0007: "ADMIN -> todas, exceto organization.manage").
# Um role CUSTOMIZADO que receba `organization.manage` conta igualmente
# como Master pra este guard — nunca uma checagem de `role.name`.
_MASTER_PERMISSION = "organization.manage"


def _get_membership_in_org(
    session: Session, organization_id: uuid.UUID, membership_id: uuid.UUID
) -> OrganizationMembership:
    membership = membership_repo.get(session, membership_id)
    # Checagem explícita de organization_id, não só RLS: mesma defesa em
    # profundidade adotada depois da revisão de segurança da Etapa 2C
    # (não confiar só num filtro implícito/indireto).
    if membership is None or membership.organization_id != organization_id:
        raise NotFoundError("Membership não encontrada.")
    return membership


def _validate_role_for_org(session: Session, organization_id: uuid.UUID, role_id: uuid.UUID):
    role = rbac_repo.get_role(session, role_id)
    if role is None or (role.organization_id is not None and role.organization_id != organization_id):
        raise NotFoundError("Role não encontrada para esta organização.")
    return role


def list_employees(
    session: Session, organization_id: uuid.UUID, include_inactive: bool = False
) -> list[OrganizationMembership]:
    return membership_repo.list_for_organization(session, organization_id, include_inactive)


@dataclass(frozen=True)
class EmployeeInviteResult:
    membership: OrganizationMembership
    # Só preenchido no fluxo antigo (nenhuma `password` informada) — o
    # link/token que o administrador repassa manualmente. `None` nos
    # outros dois `credential_mode` (a membership já entra ACTIVE, sem
    # convite a aceitar).
    invite_token: str | None
    # "password_set" | "existing_account_linked" | "invite_link" — ver
    # docstring de `EmployeeInviteResponse` (schemas/user_management.py).
    credential_mode: str


def add_or_invite_employee(
    session: Session,
    organization_id: uuid.UUID,
    *,
    email: str,
    name: str,
    role_id: uuid.UUID,
    actor_user_id: uuid.UUID,
    branch_id: uuid.UUID | None = None,
    password: str | None = None,
) -> EmployeeInviteResult:
    """Conceder acesso a um funcionário — três caminhos possíveis (Etapa
    G tornou `password` o caminho PRINCIPAL; o convite por link/token
    permanece só por compatibilidade, não é mais usado pela UX):

        1. `password` informada + usuário NOVO (sem senha própria ainda)
           -> hash aplicado direto (`core/security.hash_password`),
           membership entra ACTIVE imediatamente. Nenhum
           token/link é gerado — o admin definiu a credencial, não tem
           nada a "aceitar" depois.
        2. Usuário já EXISTE com senha própria (de outra organização) ->
           a membership entra ACTIVE reaproveitando essa credencial. Uma
           eventual `password` informada aqui é IGNORADA de propósito —
           nunca sobrescreve silenciosamente a senha de login de outra
           organização (dois admins de orgs diferentes não podem pisar
           na senha um do outro). O chamador recebe `credential_mode`
           pra avisar o admin disso.
        3. Nenhuma `password` informada e usuário novo -> fluxo antigo:
           membership INVITED + `invite_token` (JWT) pra o funcionário
           definir a própria senha em `POST /auth/accept-invite`.

    A decisão nunca é "a linha do User já existia" — é sobre
    `user.password_hash` estar preenchido ou não (mesmo raciocínio já
    documentado antes desta revisão).
    """
    _validate_role_for_org(session, organization_id, role_id)

    user = user_repo.get_by_email(session, email)
    if user is None:
        user = user_repo.create(session, email=email, name=name, password_hash=None)

    existing = membership_repo.get_by_user_and_org(session, user.id, organization_id)
    if existing is not None:
        raise ConflictError("Este usuário já possui uma membership nesta organização.")

    if user.password_hash is not None:
        status = MembershipStatus.ACTIVE
        credential_mode = "existing_account_linked"
    elif password is not None:
        user.password_hash = hash_password(password)
        user_repo.save(session, user)
        status = MembershipStatus.ACTIVE
        credential_mode = "password_set"
    else:
        status = MembershipStatus.INVITED
        credential_mode = "invite_link"

    membership = membership_repo.create(
        session,
        user_id=user.id,
        organization_id=organization_id,
        role_id=role_id,
        branch_id=branch_id,
        status=status,
    )

    invite_token = None
    if status == MembershipStatus.INVITED:
        invite_token = create_invite_token(user_id=user.id, membership_id=membership.id)

    session.flush()
    audit_log_repo.create(
        session, organization_id=organization_id, user_id=actor_user_id,
        entity_type="membership", entity_id=membership.id, action=AuditAction.CREATE,
        old_values=None,
        new_values={
            "user_email": user.email, "role_id": str(role_id), "status": status.value,
            "credential_mode": credential_mode,
        },
    )

    return EmployeeInviteResult(membership=membership, invite_token=invite_token, credential_mode=credential_mode)


def resend_invite(
    session: Session, organization_id: uuid.UUID, membership_id: uuid.UUID
) -> str:
    """Gera um novo `invite_token` para uma membership ainda INVITED —
    o anterior simplesmente expira sozinho (JWT sem estado no banco,
    nada pra revogar explicitamente)."""
    membership = _get_membership_in_org(session, organization_id, membership_id)
    if membership.status != MembershipStatus.INVITED:
        raise ConflictError("Esta membership não está mais aguardando convite.")
    return create_invite_token(user_id=membership.user_id, membership_id=membership.id)


def _assert_not_last_active_master(
    session: Session, organization_id: uuid.UUID, membership: OrganizationMembership
) -> None:
    """Bloqueia tirar de ACTIVE a última membership com a permission
    `organization.manage` ("Usuário Master") — sem isso a organização
    fica sem NINGUÉM capaz de gerenciá-la (nem sequer reverter o próprio
    erro). Só entra em jogo quando a membership sendo alterada de fato É
    uma Master ativa; qualquer outro caso (Recepcionista, Profissional,
    ou uma Master que não é a última) segue sem restrição nenhuma."""
    if _MASTER_PERMISSION not in compute_effective_permissions(session, membership):
        return
    others = membership_repo.list_for_organization(session, organization_id, include_inactive=False)
    remaining_masters = [
        m for m in others
        if m.id != membership.id and _MASTER_PERMISSION in compute_effective_permissions(session, m)
    ]
    if not remaining_masters:
        raise ValidationDomainError(
            "Não é possível remover o acesso do único Usuário Master desta organização. "
            "Promova outra pessoa a Usuário Master antes de continuar."
        )


def set_membership_status(
    session: Session,
    organization_id: uuid.UUID,
    membership_id: uuid.UUID,
    status: MembershipStatus,
    actor_user_id: uuid.UUID,
) -> OrganizationMembership:
    """Ativar/desativar/remover o acesso (`MembershipStatus.REMOVED` —
    "Remover acesso" na UI de Configurações > Acessos, nunca um hard
    delete: a linha continua existindo, preservando `created_by`/
    histórico de Agenda/Comanda/Pagamento/AuditLog que referenciam este
    `user_id`). Ao mudar para não-ACTIVE, o corte de acesso é imediato:
    `get_current_actor` (`api/deps.py`) sempre reconfere o status da
    membership no banco a cada requisição, nunca a partir de um valor
    cacheado no token — e `membership_repo.list_active_for_user`
    (seletor de organização no login) só considera `status == ACTIVE`,
    então a pessoa some da lista de organizações acessíveis sem afetar
    nenhuma OUTRA membership dela em outra Organization."""
    membership = _get_membership_in_org(session, organization_id, membership_id)
    old_status = membership.status

    if old_status == MembershipStatus.ACTIVE and status != MembershipStatus.ACTIVE:
        _assert_not_last_active_master(session, organization_id, membership)

    membership.status = status
    membership_repo.save(session, membership)

    # Revogação EXPLÍCITA e auditável: toda sessão de refresh token
    # desta pessoa morre imediatamente, mesmo uma que ainda não tenha
    # feito nenhuma chamada (antes, o corte dependia só da revalidação
    # implícita na próxima request/refresh — ainda próxima do imediato,
    # mas nunca uma ação própria e auditável como esta).
    if old_status == MembershipStatus.ACTIVE and status != MembershipStatus.ACTIVE:
        revoked_count = refresh_token_repo.revoke_all_for_user(
            session, membership.user_id, datetime.now(timezone.utc)
        )
        # Esta função não é dona do commit (quem chama é a rota) —
        # `auth_event_repo.record_safe` (sessão própria) não serve
        # aqui, porque gravaria telemetria ANTES de saber se a
        # desativação em si vai mesmo commitar. SAVEPOINT (transação
        # aninhada) é a ferramenta certa neste caso: uma falha ao
        # gravar aborta só o savepoint (nunca a transação externa, que
        # segue podendo commitar a desativação normalmente), e se a
        # transação externa for revertida depois por outro motivo, o
        # savepoint junto com ela — nunca fica telemetria "fantasma"
        # de uma desativação que não aconteceu de verdade.
        try:
            with session.begin_nested():
                auth_event_repo.create(
                    session,
                    event_type="membership_revoked_sessions",
                    user_id=membership.user_id,
                    organization_id=membership.organization_id,
                    detail=f"{revoked_count} sessao(oes) revogada(s) - membership {status.value}",
                )
        except Exception:
            logger.exception(
                "Falha ao gravar auth_event membership_revoked_sessions (nao afeta a desativacao)"
            )

    session.flush()
    audit_log_repo.create(
        session, organization_id=organization_id, user_id=actor_user_id,
        entity_type="membership", entity_id=membership.id, action=AuditAction.UPDATE,
        old_values={"status": old_status.value},
        new_values={"status": status.value},
    )
    return membership


def assign_role(
    session: Session, organization_id: uuid.UUID, membership_id: uuid.UUID, role_id: uuid.UUID
) -> OrganizationMembership:
    membership = _get_membership_in_org(session, organization_id, membership_id)
    _validate_role_for_org(session, organization_id, role_id)
    membership.role_id = role_id
    return membership_repo.save(session, membership)


def link_professional(
    session: Session,
    organization_id: uuid.UUID,
    membership_id: uuid.UUID,
    professional_id: uuid.UUID,
) -> OrganizationMembership:
    """Vincula o User da membership a um Professional já existente na
    MESMA organização — a FK canônica continua sendo
    `Professional.user_id` (ajuste aprovado na Etapa 2A/2B); esta
    membership não ganha coluna própria de professional_id."""
    membership = _get_membership_in_org(session, organization_id, membership_id)

    professional = professional_repo.get(session, organization_id, professional_id)
    if professional is None:
        raise NotFoundError("Profissional não encontrado nesta organização.")

    if professional.user_id is not None and professional.user_id != membership.user_id:
        raise ConflictError("Este profissional já está vinculado a outro usuário.")

    professional.user_id = membership.user_id
    professional_repo.save(session, professional)
    return membership


def get_user(session: Session, user_id: uuid.UUID) -> User:
    user = user_repo.get(session, user_id)
    if user is None:
        raise NotFoundError("Usuário não encontrado.")
    return user


def admin_reset_password(session: Session, organization_id: uuid.UUID, membership_id: uuid.UUID) -> str:
    """Gera um link de redefinição de senha pra uma membership já ACTIVE
    (`resend_invite` só serve pra INVITED — ver docstring lá). Mesma
    regra de segurança do convite original: o administrador NUNCA vê
    nem define a senha do funcionário, só recebe este token/link pra
    repassar — ver `core/security.py::create_password_reset_token` e
    `services/auth.py::reset_password` (quem consome o token)."""
    membership = _get_membership_in_org(session, organization_id, membership_id)
    if membership.status not in (MembershipStatus.ACTIVE, MembershipStatus.SUSPENDED):
        raise ConflictError("Só é possível redefinir senha de uma membership ativa ou suspensa.")
    return create_password_reset_token(user_id=membership.user_id, membership_id=membership.id)


def admin_set_password(
    session: Session,
    organization_id: uuid.UUID,
    membership_id: uuid.UUID,
    actor_user_id: uuid.UUID,
    password: str,
) -> OrganizationMembership:
    """Etapa G — o proprietário/admin define a nova senha DIRETAMENTE
    (substitui, como caminho principal, o link de redefinição gerado por
    `admin_reset_password` abaixo, que continua existindo só por
    compatibilidade). O hash SUBSTITUI o anterior — a senha antiga para
    de funcionar imediatamente, não há coexistência possível (mesma
    primitiva `hash_password` usada em `accept_invite`/`reset_password`,
    ver `core/security.py`).

    Aceita também uma membership ainda `INVITED`: definir a senha aqui
    já ATIVA a conta (`status -> ACTIVE`), tornando o convite por
    token/link desnecessário nesse caso — é o mesmo resultado que
    `accept_invite` produziria, só que iniciado pelo admin em vez do
    funcionário."""
    membership = _get_membership_in_org(session, organization_id, membership_id)
    if membership.status not in (MembershipStatus.INVITED, MembershipStatus.ACTIVE, MembershipStatus.SUSPENDED):
        raise ConflictError("Não é possível definir senha para esta membership.")

    user = user_repo.get(session, membership.user_id)
    if user is None:
        raise NotFoundError("Usuário não encontrado.")

    was_invited = membership.status == MembershipStatus.INVITED
    user.password_hash = hash_password(password)
    user_repo.save(session, user)

    if was_invited:
        membership.status = MembershipStatus.ACTIVE
        membership_repo.save(session, membership)

    audit_log_repo.create(
        session, organization_id=organization_id, user_id=actor_user_id,
        entity_type="membership", entity_id=membership.id, action=AuditAction.UPDATE,
        # NUNCA logar senha/hash — só o fato de que trocou e o efeito
        # colateral no status, quando aplicável.
        old_values={"password_reset": False, "was_invited": was_invited},
        new_values={"password_reset": True, "status": membership.status.value},
    )
    return membership


def list_roles(session: Session, organization_id: uuid.UUID) -> list:
    """Roles de sistema + roles customizadas desta organização — ver
    `rbac_repo.list_roles_available`. Usado pelo seletor de "Perfil de
    acesso" em Configurações > Acessos; o frontend traduz `name`
    (OWNER/ADMIN/RECEPTIONIST/PROFESSIONAL) para rótulo humano
    (Proprietário/Administrador/Recepção/Profissional) — nunca mostra a
    string técnica."""
    return rbac_repo.list_roles_available(session, organization_id)


def list_permissions(session: Session):
    """Catálogo global de permissions — ver `rbac_repo.list_all_permissions`.
    Usado pelo editor "Personalizado" (overrides por membership); o
    frontend é responsável por traduzir cada `key` pra linguagem humana
    (item explícito do pedido: nunca mostrar `agenda.edit` cru pro
    usuário final)."""
    return rbac_repo.list_all_permissions(session)


def get_permission_overrides(session: Session, organization_id: uuid.UUID, membership_id: uuid.UUID):
    membership = _get_membership_in_org(session, organization_id, membership_id)
    return rbac_repo.list_overrides(session, membership.id)


def set_permission_overrides(
    session: Session,
    organization_id: uuid.UUID,
    membership_id: uuid.UUID,
    actor_user_id: uuid.UUID,
    overrides: list[tuple[str, PermissionEffect]],
):
    """Substitui TODOS os overrides desta membership pelo conjunto
    informado (semântica PUT, não incremental — evita deixar overrides
    "órfãos" de uma configuração anterior). Isto é o que torna o perfil
    "Personalizado" possível sem tocar no Role em si: o Role continua
    sendo a base (OWNER/ADMIN/RECEPTIONIST/PROFESSIONAL), e os overrides
    aqui GRANT/DENY permissions individuais por cima dela — ver
    `services/auth.py::compute_effective_permissions`."""
    membership = _get_membership_in_org(session, organization_id, membership_id)

    keys = [key for key, _effect in overrides]
    if keys:
        existing_keys = set(session.scalars(select(Permission.key).where(Permission.key.in_(keys))).all())
        unknown = set(keys) - existing_keys
        if unknown:
            raise ValidationDomainError(f"Permissões desconhecidas: {', '.join(sorted(unknown))}.")

    old_overrides = [
        {"permission_key": o.permission_key, "effect": o.effect.value}
        for o in rbac_repo.list_overrides(session, membership.id)
    ]

    session.execute(
        delete(MembershipPermissionOverride).where(MembershipPermissionOverride.membership_id == membership.id)
    )
    for key, effect in overrides:
        session.add(
            MembershipPermissionOverride(membership_id=membership.id, permission_key=key, effect=effect)
        )
    session.flush()

    audit_log_repo.create(
        session,
        organization_id=organization_id,
        user_id=actor_user_id,
        entity_type="membership_permission_overrides",
        entity_id=membership.id,
        action=AuditAction.UPDATE,
        old_values={"overrides": old_overrides},
        new_values={"overrides": [{"permission_key": k, "effect": e.value} for k, e in overrides]},
    )

    return rbac_repo.list_overrides(session, membership.id)
