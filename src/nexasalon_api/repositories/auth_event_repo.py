import uuid

from sqlalchemy.orm import Session

from nexasalon_api.models.auth_event import AuthEvent


def create(
    session: Session,
    *,
    event_type: str,
    user_id: uuid.UUID | None = None,
    organization_id: uuid.UUID | None = None,
    refresh_token_id: uuid.UUID | None = None,
    correlation_id: str | None = None,
    detail: str | None = None,
) -> AuthEvent:
    """Append-only — ver docstring de `models/auth_event.py::AuthEvent`.
    NUNCA chamar com `detail` contendo senha/token/cookie/connection
    string (mesma regra de `core/logging.py`)."""
    event = AuthEvent(
        event_type=event_type,
        user_id=user_id,
        organization_id=organization_id,
        refresh_token_id=refresh_token_id,
        correlation_id=correlation_id,
        detail=detail,
    )
    session.add(event)
    session.flush()
    return event
