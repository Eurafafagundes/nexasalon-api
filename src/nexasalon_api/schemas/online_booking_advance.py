"""Antecedência mínima para NOVOS agendamentos online (Configurações >
Agendamento Online > Antecedência de agendamento) — regra INDEPENDENTE
de `online_change_min_hours` (exclusiva de cancelamento/reagendamento,
ver `models/organization.py`) e de `online_booking_min_lead_minutes`/
`online_booking_same_day_enabled` (que continuam existindo e
funcionando exatamente como antes).

Módulo dedicado (schema + `services/online_booking_advance.py` + rotas
próprias em `api/v1/organizations.py`), de propósito: `schemas/professional.py`
e `services/professionals.py` estão fora de alcance nesta rodada
(Comissão Condicional, área ainda não publicada) — a leitura/escrita do
override por profissional nunca passa pelo endpoint genérico de
Professional, mesmo que `models/professional.py` ganhe a coluna nova.
"""
import uuid

from pydantic import BaseModel, Field, field_validator

MAX_ADVANCE_HOURS = 720


class ProfessionalAdvanceRead(BaseModel):
    id: uuid.UUID
    name: str
    photo_url: str | None = None
    min_advance_hours_override: int | None = None
    # Valor REALMENTE aplicado (override se houver, senão o padrão da
    # organização) — a UI mostra isto quando a regra histórica (mesmo
    # dia/antecedência em minutos) acabar sendo mais restritiva do que
    # esta configuração, sem a cliente precisar calcular nada.
    effective_min_advance_hours: int

    model_config = {"from_attributes": True}


class OnlineBookingAdvanceRead(BaseModel):
    min_advance_hours: int
    professionals: list[ProfessionalAdvanceRead]


class ProfessionalAdvanceOverrideInput(BaseModel):
    professional_id: uuid.UUID
    # `None` = "Padrão do estabelecimento" (herda, restaura o padrão).
    min_advance_hours_override: int | None = Field(default=None, ge=0, le=MAX_ADVANCE_HOURS)


class OnlineBookingAdvanceUpdate(BaseModel):
    """Payload de UMA ÚNICA gravação atômica (botão "Salvar" único da
    tela) — padrão da organização + todos os overrides individuais
    sendo editados nesta sessão. Ver `services/online_booking_advance.py::
    update_settings`: qualquer profissional/valor inválido cancela a
    gravação inteira, nada fica parcialmente salvo."""

    min_advance_hours: int = Field(ge=0, le=MAX_ADVANCE_HOURS)
    professional_overrides: list[ProfessionalAdvanceOverrideInput] = Field(default_factory=list)

    @field_validator("professional_overrides")
    @classmethod
    def _no_duplicate_professionals(
        cls, value: list[ProfessionalAdvanceOverrideInput]
    ) -> list[ProfessionalAdvanceOverrideInput]:
        ids = [item.professional_id for item in value]
        if len(ids) != len(set(ids)):
            raise ValueError("Profissional duplicado na lista de antecedências individuais.")
        return value
