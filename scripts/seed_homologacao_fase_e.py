"""Seed de dados FICTÍCIOS para a Homologação Final (Fase E) via
GitHub Actions — Playwright contra um backend/frontend reais rodando
num Postgres descartável (`services: postgres` do próprio workflow).

NUNCA aponta para os bancos reais (São Paulo dev / Virginia produção)
— só serve pra rodar contra o Postgres efêmero do runner. Usa a API
HTTP real (signup/login/branches/...) pra criar os dados, exatamente
como um usuário real faria — só usa SQL direto (`psycopg`) pro que a
API não permite fazer de propósito (retroagir `created_at`/`starts_at`
pra simular cenários históricos), no mesmo padrão já usado pelos
testes automatizados (`tests/test_cash_register.py::_make_stale`).

Variáveis de ambiente esperadas:
  API_BASE_URL            ex.: http://127.0.0.1:8000
  NEXASALON_DATABASE_URL  URL administrativa do Postgres do runner
                          (usada só aqui, pra UPDATE direto de datas)

Saída: escreve `seed_output.json` (credenciais + ids + datas) no
diretório atual, consumido pelo spec do Playwright.
"""
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import httpx
import psycopg

API_BASE_URL = os.environ["API_BASE_URL"]
DB_URL = os.environ["NEXASALON_DATABASE_URL"].replace("+psycopg", "")
TZ = ZoneInfo("America/Sao_Paulo")

EMAIL = "fasee.homolog@example.com"
PASSWORD = "Homolog123!Fase"
CPF = "11144477735"  # CPF fictício de checksum válido, já usado em toda a suíte de testes.


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


def main() -> None:
    now = datetime.now(TZ)
    client = httpx.Client(base_url=API_BASE_URL, timeout=30)

    # --- Signup (owner + organização trial) -----------------------------
    signup_resp = client.post(
        "/api/v1/signup",
        json={
            "full_name": "Homologação Fase E",
            "email": EMAIL,
            "cpf": CPF,
            "phone": "11999990000",
            "password": PASSWORD,
            "business_name": "Salão Homologação Fase E",
            "business_type": "salao",
            "business_phone": "1133330000",
            "city": "São Paulo",
            "state": "SP",
        },
    )
    signup_resp.raise_for_status()
    access_token = signup_resp.json()["tokens"]["access_token"]
    client.headers["Authorization"] = f"Bearer {access_token}"

    def post(path: str, **kw):
        r = client.post(path, **kw)
        if r.status_code >= 400:
            raise RuntimeError(f"POST {path} -> {r.status_code}: {r.text}")
        return r.json()

    def put(path: str, **kw):
        r = client.put(path, **kw)
        if r.status_code >= 400:
            raise RuntimeError(f"PUT {path} -> {r.status_code}: {r.text}")
        return r.json()

    hours = [{"weekday": w, "start_time": "06:00:00", "end_time": "22:00:00"} for w in range(7)]

    def make_branch(name: str, slug: str) -> dict:
        return post("/api/v1/branches", json={"name": name, "slug": slug, "timezone": "America/Sao_Paulo"})

    def make_professional_service(prof_name: str, svc_name: str) -> tuple[dict, dict]:
        professional = post("/api/v1/professionals", json={"name": prof_name})
        service = post(
            "/api/v1/services",
            json={"name": svc_name, "default_duration_minutes": 60, "default_price": "100.00"},
        )
        put(
            f"/api/v1/professionals/{professional['id']}/services",
            json={"items": [{"service_id": service["id"]}]},
        )
        put(f"/api/v1/professionals/{professional['id']}/working-hours", json={"items": hours})
        return professional, service

    client_resp = post("/api/v1/clients", json={"name": "Cliente Fictício Fase E"})
    client_id = client_resp["id"]

    # === Branch A — cenário de competência (venda criada dia 5, fechada dia 10) ===
    branch_a = make_branch("Matriz Homologação", f"matriz-homolog-{now.strftime('%H%M%S')}")
    prof_a, svc_a = make_professional_service("Profissional Matriz", "Serviço Matriz")

    appt_a = post(
        "/api/v1/appointments",
        json={
            "branch_id": branch_a["id"], "client_id": client_id,
            "items": [{"professional_id": prof_a["id"], "service_id": svc_a["id"], "start_at": iso(now + timedelta(hours=2))}],
        },
    )
    register_a = post("/api/v1/cash-registers", json={"branch_id": branch_a["id"], "initial_amount": "0"})
    order_a = post("/api/v1/orders", json={"appointment_id": appt_a["id"]})
    closed_a = post(
        f"/api/v1/orders/{order_a['id']}/close",
        json={"payments": [{"method": "pix", "amount": order_a["total"], "cash_register_id": register_a["id"]}]},
    )

    # === Branch B — caixa pendente, bloqueio, comandas pendentes, aviso de atendimento antigo ===
    branch_b = make_branch("Filial Caixa Pendente", f"filial-caixa-{now.strftime('%H%M%S')}")
    prof_b, svc_b = make_professional_service("Profissional Filial", "Serviço Filial")

    register_stale = post("/api/v1/cash-registers", json={"branch_id": branch_b["id"], "initial_amount": "0"})

    # Comanda que fica ABERTA de propósito (nunca fechada) — alimenta o
    # aviso de "comandas pendentes" no fechamento E o aviso de
    # "atendimento antigo" no drawer da comanda (seu agendamento é
    # retroagido mais abaixo via SQL).
    appt_pending = post(
        "/api/v1/appointments",
        json={
            "branch_id": branch_b["id"], "client_id": client_id,
            "items": [{"professional_id": prof_b["id"], "service_id": svc_b["id"], "start_at": iso(now + timedelta(hours=3))}],
        },
    )
    order_pending = post("/api/v1/orders", json={"appointment_id": appt_pending["id"]})

    # Comanda extra, fechada TENTANDO usar o caixa stale — prova de que
    # pagamento é bloqueado (a chamada real roda no spec do Playwright
    # via UI; aqui só preparamos a comanda aberta esperando esse teste).
    appt_blocked_payment = post(
        "/api/v1/appointments",
        json={
            "branch_id": branch_b["id"], "client_id": client_id,
            "items": [{"professional_id": prof_b["id"], "service_id": svc_b["id"], "start_at": iso(now + timedelta(hours=4))}],
        },
    )
    order_blocked_payment = post("/api/v1/orders", json={"appointment_id": appt_blocked_payment["id"]})

    # Comanda nova criada DEPOIS do caixa já estar "stale" — prova de
    # que criação de comanda nunca é bloqueada (criada agora, abaixo o
    # caixa é retroagido; a ordem real de operações no banco não
    # importa pra esta prova, o que importa é que a API aceitou).
    appt_new_order = post(
        "/api/v1/appointments",
        json={
            "branch_id": branch_b["id"], "client_id": client_id,
            "items": [{"professional_id": prof_b["id"], "service_id": svc_b["id"], "start_at": iso(now + timedelta(hours=5))}],
        },
    )
    order_new_despite_stale = post("/api/v1/orders", json={"appointment_id": appt_new_order["id"]})

    client.close()

    # --- Retroagir datas direto no banco (só o que a API não permite) ---
    with psycopg.connect(DB_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            # Cenário A: comanda "criada dia 5, fechada dia 10" — só
            # `created_at` retroage; `closed_at`/pagamento continuam
            # "hoje" (dia 10), exatamente a divergência que a regra de
            # competência precisa provar.
            cur.execute("UPDATE orders SET created_at = created_at - interval '5 days' WHERE id = %s", (order_a["id"],))

            # Cenário B: caixa aberto há 2 dias operacionais (stale).
            cur.execute(
                "UPDATE cash_registers SET created_at = created_at - interval '2 days' WHERE id = %s",
                (register_stale["id"],),
            )

            # Aviso de atendimento antigo: agendamento da comanda pendente
            # retroage 3 dias; a comanda em si foi criada "hoje".
            cur.execute(
                "UPDATE appointments SET starts_at = starts_at - interval '3 days', ends_at = ends_at - interval '3 days' WHERE id = %s",
                (appt_pending["id"],),
            )

    out = {
        "login": {"email": EMAIL, "password": PASSWORD},
        "branch_a": branch_a,
        "register_a_id": register_a["id"],
        "order_a_id": order_a["id"],
        "order_a_amount": order_a["total"],
        "order_a_competence_date": (now - timedelta(days=5)).date().isoformat(),
        "order_a_payment_date": now.date().isoformat(),
        "branch_b": branch_b,
        "register_stale_id": register_stale["id"],
        "order_pending_id": order_pending["id"],
        "appt_pending_id": appt_pending["id"],
        "order_blocked_payment_id": order_blocked_payment["id"],
        "order_blocked_payment_amount": order_blocked_payment["total"],
        "order_new_despite_stale_id": order_new_despite_stale["id"],
        "branch_b_id": branch_b["id"],
    }
    with open("seed_output.json", "w", encoding="utf-8") as f:
        json.dump(out, f, indent=2, ensure_ascii=False)
    print("SEED OK", json.dumps(out, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:  # noqa: BLE001 — script de CI, queremos o traceback cru no log
        print(f"SEED FALHOU: {exc}", file=sys.stderr)
        raise
