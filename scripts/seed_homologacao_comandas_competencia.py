"""Seed de dados FICTÍCIOS para a Homologação Final de "Comandas Abertas
e competência financeira no fechamento" via GitHub Actions — Playwright
contra um backend/frontend reais rodando num Postgres descartável
(`services: postgres` do próprio workflow). Mesmo padrão já usado em
`seed_homologacao_fase_e.py`.

NUNCA aponta para os bancos reais (São Paulo dev / Virginia produção)
— só serve pra rodar contra o Postgres efêmero do runner. Usa a API
HTTP real (signup/login/branches/...) pra criar os dados, exatamente
como um usuário real faria — só usa SQL direto (`psycopg`) pro que a
API não permite fazer de propósito (retroagir `created_at`/`starts_at`
pra simular cenários históricos).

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

EMAIL = "comandas.homolog@example.com"
PASSWORD = "Homolog123!Comandas"
CPF = "11144477735"  # CPF fictício de checksum válido, já usado em toda a suíte de testes.
RECEPTIONIST_EMAIL = "recepcao.homolog@example.com"
RECEPTIONIST_PASSWORD = "Homolog123!Recepcao"


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


def main() -> None:
    now = datetime.now(TZ)
    # Horário-base fixo (10:00 de amanhã) pros agendamentos — nunca
    # `now + N horas` direto (perto do fim do expediente isso cairia
    # fora do horário de trabalho da profissional e o seed falharia
    # dependendo de que hora o job roda; bug real já encontrado e
    # corrigido na Fase E anterior).
    anchor = (now + timedelta(days=1)).replace(hour=10, minute=0, second=0, microsecond=0)
    client = httpx.Client(base_url=API_BASE_URL, timeout=30)

    # --- Signup (owner + organização trial) -----------------------------
    signup_resp = client.post(
        "/api/v1/signup",
        json={
            "full_name": "Homologação Comandas Competência",
            "email": EMAIL,
            "cpf": CPF,
            "phone": "11999991111",
            "password": PASSWORD,
            "business_name": "Salão Homologação Comandas",
            "business_type": "salao",
            "business_phone": "1133331111",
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

    def get(path: str, **kw):
        r = client.get(path, **kw)
        if r.status_code >= 400:
            raise RuntimeError(f"GET {path} -> {r.status_code}: {r.text}")
        return r.json()

    # Horário amplo (00:00-23:59) — elimina de propósito qualquer risco
    # de um agendamento cair fora do expediente, nunca precisa depender
    # de qual hora real o seed roda.
    hours = [{"weekday": w, "start_time": "00:00:00", "end_time": "23:59:00"} for w in range(7)]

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

    client_resp = post("/api/v1/clients", json={"name": "Cliente Fictício Comandas"})
    client_id = client_resp["id"]

    # === Branch A — Comandas Abertas (idade/âmbar/aviso retroativo) + Caixa (Revisar comandas) ===
    branch_a = make_branch("Matriz Homologação Comandas", f"matriz-comandas-{now.strftime('%H%M%S')}")
    prof_a, svc_a = make_professional_service("Profissional Matriz", "Serviço Matriz")

    def make_order(hour_offset: int) -> dict:
        appt = post(
            "/api/v1/appointments",
            json={
                "branch_id": branch_a["id"], "client_id": client_id,
                "items": [{"professional_id": prof_a["id"], "service_id": svc_a["id"], "start_at": iso(anchor + timedelta(hours=hour_offset))}],
            },
        )
        order = post("/api/v1/orders", json={"appointment_id": appt["id"]})
        return {"appointment": appt, "order": order}

    register_a = post("/api/v1/cash-registers", json={"branch_id": branch_a["id"], "initial_amount": "0"})

    # order_amber: comanda E atendimento retroagidos juntos 3 dias —
    # card âmbar (criada em dia anterior), SEM aviso retroativo (o
    # atendimento é do MESMO dia da criação, só que os dois são de
    # 3 dias atrás).
    amber = make_order(1)
    # order_retroactive: comanda criada HOJE (nunca retroagida), só o
    # ATENDIMENTO retroage 5 dias — aviso de "atendimento retroativo"
    # aparece, card NÃO fica âmbar (criada hoje).
    retroactive = make_order(2)
    # order_fresh: nem comanda nem atendimento retroagidos — baseline
    # (usada pra "Finalizar comanda" direto do Financeiro).
    fresh = make_order(3)

    # === Branch B — fechamento consolidado (competência por comanda, sale_dates) ===
    branch_b = make_branch("Filial Homologação Consolidado", f"filial-consolidado-{now.strftime('%H%M%S')}")
    prof_b, svc_b = make_professional_service("Profissional Filial", "Serviço Filial")
    register_b = post("/api/v1/cash-registers", json={"branch_id": branch_b["id"], "initial_amount": "0"})

    def make_order_b(hour_offset: int) -> dict:
        appt = post(
            "/api/v1/appointments",
            json={
                "branch_id": branch_b["id"], "client_id": client_id,
                "items": [{"professional_id": prof_b["id"], "service_id": svc_b["id"], "start_at": iso(anchor + timedelta(hours=hour_offset))}],
            },
        )
        return post("/api/v1/orders", json={"appointment_id": appt["id"]})

    # Par 1 — fechamento consolidado SEM sale_dates: cada comanda deve
    # preservar sua própria competência (created_at), nunca uma data
    # única pro lote.
    pair1_a = make_order_b(1)
    pair1_b = make_order_b(2)

    # Par 2 — fechamento consolidado COM sale_dates parcial: só UMA das
    # duas comandas deve receber o override.
    pair2_a = make_order_b(3)
    pair2_b = make_order_b(4)

    # --- Convite de um perfil RECEPTIONIST (pra confirmar visualmente o
    # toggle novo "Alterar a data da venda" em ManageAccessDrawer — por
    # padrão desligado pra este perfil, migration 0068) -------------------
    roles = get("/api/v1/roles")
    receptionist_role = next(r for r in roles if r["name"] == "RECEPTIONIST")
    employee = post(
        "/api/v1/users",
        json={
            "email": RECEPTIONIST_EMAIL, "name": "Recepcionista Fictícia Comandas",
            "role_id": receptionist_role["id"], "branch_id": branch_a["id"], "password": RECEPTIONIST_PASSWORD,
        },
    )

    client.close()

    # --- Retroagir datas direto no banco (só o que a API não permite) ---
    with psycopg.connect(DB_URL, autocommit=True) as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE orders SET created_at = created_at - interval '3 days' WHERE id = %s",
            (amber["order"]["id"],),
        )
        cur.execute(
            "UPDATE appointments SET starts_at = starts_at - interval '3 days', ends_at = ends_at - interval '3 days' WHERE id = %s",
            (amber["appointment"]["id"],),
        )
        cur.execute(
            "UPDATE appointments SET starts_at = starts_at - interval '5 days', ends_at = ends_at - interval '5 days' WHERE id = %s",
            (retroactive["appointment"]["id"],),
        )

    out = {
        "login": {"email": EMAIL, "password": PASSWORD},
        "receptionist_login": {"email": RECEPTIONIST_EMAIL, "password": RECEPTIONIST_PASSWORD},
        "branch_a": branch_a,
        "register_a_id": register_a["id"],
        "order_amber_id": amber["order"]["id"],
        "order_amber_number": amber["order"]["order_number"],
        "order_retroactive_id": retroactive["order"]["id"],
        "order_retroactive_number": retroactive["order"]["order_number"],
        "order_fresh_id": fresh["order"]["id"],
        "order_fresh_number": fresh["order"]["order_number"],
        "order_fresh_amount": fresh["order"]["total"],
        "branch_b": branch_b,
        "register_b_id": register_b["id"],
        "pair1_order_a_id": pair1_a["id"],
        "pair1_order_b_id": pair1_b["id"],
        "pair1_total": str(float(pair1_a["total"]) + float(pair1_b["total"])),
        "pair2_order_a_id": pair2_a["id"],
        "pair2_order_b_id": pair2_b["id"],
        "pair2_total": str(float(pair2_a["total"]) + float(pair2_b["total"])),
        "employee_membership_id": employee["membership"]["id"],
    }
    with open("seed_output.json", "w", encoding="utf-8") as f:
        json.dump(out, f, indent=2, ensure_ascii=False)
    print("SEED OK", json.dumps(out, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"SEED FALHOU: {exc}", file=sys.stderr)
        raise
