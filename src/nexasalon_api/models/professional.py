import uuid
from datetime import datetime, time

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    ForeignKey,
    Index,
    Integer,
    SmallInteger,
    String,
    Time,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import TIMESTAMP, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .base import Base, TimestampMixin, UUIDPKMixin
from .enums import ScheduleBlockScope, ScheduleBlockType, pg_enum


class Professional(Base, UUIDPKMixin, TimestampMixin):
    """Quem presta serviço. Pode existir sem login (`user_id IS NULL`).

    `user_id` é a única FK canônica do vínculo com login — ver ajuste 1 e
    o comentário em `OrganizationMembership.professional` (identity.py).

    Revisão de domínio (Etapa 3B-prep): um Professional pode existir SEM
    agenda própria (ex.: um gerente que não atende clientes) — por isso
    `has_schedule` é uma flag separada de `is_active`. As quatro flags
    abaixo controlam exclusivamente COMO ele aparece na Agenda, nunca O
    QUE ele é — não têm significado especial pra nenhum nome/cargo
    específico, servem igual pra qualquer tipo de negócio (salão,
    barbearia, clínica de estética, nail designer etc.). A Agenda
    principal monta suas colunas dinamicamente a partir destas flags
    (ver `services/agenda.py::list_schedule_columns`), nunca de uma
    lista fixa no código.
    """

    __tablename__ = "professionals"
    __table_args__ = (
        Index(
            "uq_professionals_org_user",
            "organization_id",
            "user_id",
            unique=True,
            postgresql_where="user_id IS NOT NULL",
        ),
        CheckConstraint(
            "online_booking_min_advance_hours_override IS NULL OR "
            "online_booking_min_advance_hours_override BETWEEN 0 AND 720",
            name="online_booking_min_advance_hours_override_range",
        ),
    )

    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("organizations.id", ondelete="RESTRICT"), nullable=False
    )
    branch_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("branches.id", ondelete="SET NULL")
    )
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    photo_url: Mapped[str | None] = mapped_column(String(500))
    phone: Mapped[str | None] = mapped_column(String(32))
    professional_email: Mapped[str | None] = mapped_column(String(255))
    title: Mapped[str | None] = mapped_column(String(120))
    agenda_color: Mapped[str] = mapped_column(String(7), nullable=False, server_default="#8B5CF6")
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="true")

    # Configuração de Agenda (revisão de domínio) — `agenda_color` acima
    # JÁ cobre "cor configurável"; não duplicamos como `schedule_color`.
    has_schedule: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default="true"
    )  # false = profissional sem agenda própria (ex.: gerente/back-office)
    show_on_main_schedule: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default="true"
    )  # false = tem agenda, mas não aparece como coluna na Agenda principal
    allow_online_booking: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default="true"
    )  # false = só agendável internamente, não aparece no agendamento público
    display_order: Mapped[int] = mapped_column(SmallInteger, nullable=False, server_default="0")

    # Etapa "Antecedência de agendamento" — override INDIVIDUAL de
    # `Organization.online_booking_min_advance_hours`. `NULL` (default,
    # retrocompatível com todo profissional já cadastrado) = herda o
    # padrão da organização; qualquer outro valor substitui o padrão
    # SÓ pra este profissional, sem nunca contornar as demais regras do
    # estabelecimento (máximo de dias futuros, bloqueios, jornada etc.).
    # Mesmo padrão de herança já usado por
    # `ProfessionalService.duration_override_minutes`/`price_override`
    # (ver `services/availability.py::effective_duration_and_price`).
    online_booking_min_advance_hours_override: Mapped[int | None] = mapped_column(Integer)

    working_hours: Mapped[list["WorkingHours"]] = relationship(back_populates="professional")


class WorkingHours(Base, UUIDPKMixin, TimestampMixin):
    """Jornada padrão semanal. Múltiplas linhas por (professional, weekday)
    são permitidas de propósito — turno partido = duas linhas. Pausas
    (almoço etc.) não vivem aqui, são ScheduleBlock."""

    __tablename__ = "working_hours"
    __table_args__ = (CheckConstraint("(start_time < end_time OR (end_time = TIME '00:00' AND start_time > TIME '00:00'))", name="start_before_end"),)

    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("organizations.id", ondelete="RESTRICT"), nullable=False
    )
    professional_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("professionals.id", ondelete="CASCADE"), nullable=False
    )
    weekday: Mapped[int] = mapped_column(SmallInteger, nullable=False)  # 0=domingo … 6=sábado
    start_time: Mapped[time] = mapped_column(Time, nullable=False)
    end_time: Mapped[time] = mapped_column(Time, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="true")

    professional: Mapped["Professional"] = relationship(back_populates="working_hours")


class ScheduleBlock(Base, UUIDPKMixin, TimestampMixin):
    """Bloqueios/exceções (almoço, reunião, folga, férias, manutenção).
    Escopo mutuamente exclusivo por linha: professional | branch | organization.
    """

    __tablename__ = "schedule_blocks"
    __table_args__ = (
        CheckConstraint("end_at > start_at", name="end_after_start"),
        CheckConstraint(
            "(scope = 'professional' AND professional_id IS NOT NULL) OR "
            "(scope = 'branch' AND branch_id IS NOT NULL AND professional_id IS NULL) OR "
            "(scope = 'organization' AND branch_id IS NULL AND professional_id IS NULL)",
            name="scope_consistency",
        ),
        Index("ix_schedule_blocks_org_range", "organization_id", "start_at", "end_at"),
        Index("ix_schedule_blocks_professional_range", "professional_id", "start_at", "end_at"),
        Index("ix_schedule_blocks_branch_range", "branch_id", "start_at", "end_at"),
    )

    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("organizations.id", ondelete="RESTRICT"), nullable=False
    )
    scope: Mapped[ScheduleBlockScope] = mapped_column(
        pg_enum(ScheduleBlockScope, "schedule_block_scope"), nullable=False
    )
    professional_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("professionals.id", ondelete="CASCADE")
    )
    branch_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("branches.id", ondelete="CASCADE")
    )
    block_type: Mapped[ScheduleBlockType] = mapped_column(
        pg_enum(ScheduleBlockType, "schedule_block_type"), nullable=False
    )
    title: Mapped[str | None] = mapped_column(String(255))
    start_at: Mapped[datetime] = mapped_column(TIMESTAMP(timezone=True), nullable=False)
    end_at: Mapped[datetime] = mapped_column(TIMESTAMP(timezone=True), nullable=False)
    recurrence_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("recurrences.id", ondelete="SET NULL")
    )
