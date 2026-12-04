"""CLI administrativo — retenção de telemetria de autenticação.

Remove linhas de `auth_events` mais antigas que
`settings.auth_events_retention_days` (90 por padrão). Sem scheduler
automático nesta rodada (nenhuma infra de cron existe no projeto ainda)
— chamável manualmente, ou agendado depois por uma tarefa cron/Render
externa, sem precisar mudar este script. Mesmo padrão de
`cli/purge_public_page_events.py`.

Uso:

    NEXASALON_DATABASE_URL=<url-do-ambiente-alvo> \\
        python -m nexasalon_api.cli.purge_auth_events [--days N]

`--days` sobrescreve `settings.auth_events_retention_days` só nesta
execução — nunca grava um novo default em lugar nenhum."""
import argparse
import sys

from nexasalon_api.core.db import SessionLocal
from nexasalon_api.services import auth as auth_service


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Purga eventos antigos de auth_events.")
    parser.add_argument(
        "--days", type=int, default=None, help="Sobrescreve a retenção padrão (settings.auth_events_retention_days)."
    )
    args = parser.parse_args(argv)

    with SessionLocal() as session:
        deleted = auth_service.purge_auth_events_older_than(session, retention_days=args.days)
        session.commit()

    print(f"auth_events: {deleted} linha(s) removida(s).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
