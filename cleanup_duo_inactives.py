#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Desativa (remove o assento de) GitLab Duo Pro/Enterprise de usuários inativos há N dias.

Uso:
  python cleanup_duo_inactives.py \
    --base-url https://gitlab.exemplo.com \
    --token $GITLAB_TOKEN \
    --days 35 \
    --duo-tier DUO_PRO \
    --dry-run

Parâmetros também podem vir de variáveis de ambiente:
  GITLAB_BASE_URL, GITLAB_TOKEN, INACTIVE_DAYS, DUO_TIER

Saídas:
  - Logs no stdout
  - Opcional: CSV com usuários afetados (--csv out.csv)
"""

import argparse
import csv
import datetime as dt
import os
import sys
import time
from typing import Dict, Iterable, List, Optional, Tuple

import requests

DEFAULT_DAYS = int(os.getenv("INACTIVE_DAYS", "35"))
DEFAULT_BASE_URL = os.getenv("GITLAB_BASE_URL")
DEFAULT_TOKEN = os.getenv("GITLAB_TOKEN")
DEFAULT_DUO_TIER = os.getenv("DUO_TIER", "DUO_PRO")  # DUO_PRO ou DUO_ENTERPRISE

# ---- Helpers ---------------------------------------------------------------

def log(msg: str):
    ts = dt.datetime.now().isoformat(timespec="seconds")
    print(f"[{ts}] {msg}", flush=True)

def abort(msg: str, code: int = 1):
    log(f"ERRO: {msg}")
    sys.exit(code)

def gitlab_rest(
    base_url: str,
    token: str,
    method: str,
    path: str,
    params: Optional[Dict] = None,
) -> requests.Response:
    url = f"{base_url.rstrip('/')}/api/v4{path}"
    headers = {"PRIVATE-TOKEN": token}
    resp = requests.request(method, url, headers=headers, params=params, timeout=60)
    # Tratamento simples de rate limit
    if resp.status_code == 429:
        retry = int(resp.headers.get("Retry-After", "5"))
        log(f"Rate limited. Aguardando {retry}s...")
        time.sleep(retry)
        resp = requests.request(method, url, headers=headers, params=params, timeout=60)
    return resp

def gitlab_graphql(
    base_url: str,
    token: str,
    query: str,
    variables: Optional[Dict] = None,
) -> Dict:
    url = f"{base_url.rstrip('/')}/api/graphql"
    headers = {
        "PRIVATE-TOKEN": token,
        "Content-Type": "application/json"
    }
    payload = {"query": query}
    if variables:
        payload["variables"] = variables
    resp = requests.post(url, headers=headers, json=payload, timeout=60)
    if resp.status_code == 429:
        retry = int(resp.headers.get("Retry-After", "5"))
        log(f"Rate limited (GraphQL). Aguardando {retry}s...")
        time.sleep(retry)
        resp = requests.post(url, headers=headers, json=payload, timeout=60)
    if not resp.ok:
        abort(f"GraphQL HTTP {resp.status_code}: {resp.text[:500]}")
    data = resp.json()
    if "errors" in data and data["errors"]:
        abort(f"GraphQL errors: {data['errors']}")
    return data["data"]

def paginate_users(base_url: str, token: str, per_page: int = 100) -> Iterable[Dict]:
    """Itera sobre todos os usuários (ativos ou não), retornando objetos JSON da API /users."""
    page = 1
    while True:
        resp = gitlab_rest(
            base_url, token, "GET", "/users",
            params={"per_page": per_page, "page": page, "order_by": "id", "sort": "asc"}
        )
        if not resp.ok:
            abort(f"Falha ao listar usuários: HTTP {resp.status_code} {resp.text[:300]}")
        items = resp.json()
        if not items:
            break
        for u in items:
            yield u
        # Verifica paginação via headers
        next_page = resp.headers.get("X-Next-Page")
        if not next_page:
            break
        page = int(next_page)

def parse_date(s: Optional[str]) -> Optional[dt.date]:
    if not s:
        return None
    try:
        return dt.date.fromisoformat(s)
    except Exception:
        return None

def older_than(date_: Optional[dt.date], days: int) -> bool:
    if not date_:
        # Sem last_activity_on -> tratar como inativo
        return True
    cutoff = dt.date.today() - dt.timedelta(days=days)
    return date_ <= cutoff

def to_gid_user(user_id: int) -> str:
    return f"gid://gitlab/User/{user_id}"

# ---- Duo seat: descobrir purchaseId e remover assentos ---------------------

QUERY_ADDON_PURCHASES_SELF_MANAGED = """
query Purchases {
  addOnPurchases {
    id
    name
    purchasedQuantity
    assignedQuantity
  }
}
"""

# Para GitLab.com (namespaceId global id), se necessário:
QUERY_ADDON_PURCHASES_NAMESPACE = """
query Purchases($namespaceId: ID!) {
  addOnPurchases(namespaceId: $namespaceId) {
    id
    name
    purchasedQuantity
    assignedQuantity
  }
}
"""

# Mutations conhecidas para ASSIGN; para REMOVER, há variantes.
# A doc pública cobre assign em bulk; a remoção costuma ser "BulkDestroy"/"BulkDelete".
MUTATION_BULK_DESTROY = """
mutation RemoveDuoSeats($input: UserAddOnAssignmentBulkDestroyInput!) {
  userAddOnAssignmentBulkDestroy(input: $input) {
    errors
    addOnPurchase { id name assignedQuantity purchasedQuantity }
    users { nodes { id username } }
  }
}
"""

# Fallback, caso o nome do mutation varie por versão:
MUTATION_BULK_DELETE = """
mutation RemoveDuoSeatsAlt($input: UserAddOnAssignmentBulkDeleteInput!) {
  userAddOnAssignmentBulkDelete(input: $input) {
    errors
    addOnPurchase { id name assignedQuantity purchasedQuantity }
    users { nodes { id username } }
  }
}
"""

def get_duo_purchase_id(base_url: str, token: str, duo_tier: str, namespace_gid: Optional[str]=None) -> str:
    """
    Retorna o purchaseId (global id) do add-on Duo correspondente (DUO_PRO ou DUO_ENTERPRISE).
    """
    if namespace_gid:
        data = gitlab_graphql(base_url, token, QUERY_ADDON_PURCHASES_NAMESPACE, {"namespaceId": namespace_gid})
    else:
        data = gitlab_graphql(base_url, token, QUERY_ADDON_PURCHASES_SELF_MANAGED)

    purchases = data.get("addOnPurchases") or []
    # Normaliza nomes possíveis: DUO_PRO, DUO_ENTERPRISE
    alvo = duo_tier.strip().upper()
    for p in purchases:
        if p.get("name", "").upper() == alvo:
            return p["id"]
    abort(f"Não encontrei Add-on purchase para {alvo}. Comprado/ativo?")

def remove_duo_seats(
    base_url: str,
    token: str,
    purchase_id: str,
    user_gids: List[str],
) -> Tuple[bool, str]:
    """
    Tenta remover assentos via mutation BulkDestroy; se falhar, tenta BulkDelete.
    Retorna (ok, mensagem).
    """
    variables = {"input": {"addOnPurchaseId": purchase_id, "userIds": user_gids}}

    # 1) tentar BulkDestroy
    try:
        data = gitlab_graphql(base_url, token, MUTATION_BULK_DESTROY, variables)
        payload = data.get("userAddOnAssignmentBulkDestroy")
        if payload is not None:
            errs = payload.get("errors") or []
            if errs:
                return False, f"Erros (BulkDestroy): {errs}"
            return True, "Remoção bem-sucedida via BulkDestroy"
    except SystemExit:
        raise
    except Exception as e:
        log(f"Falha BulkDestroy (prosseguindo para fallback): {e}")

    # 2) fallback BulkDelete
    try:
        data = gitlab_graphql(base_url, token, MUTATION_BULK_DELETE, variables)
        payload = data.get("userAddOnAssignmentBulkDelete")
        if payload is not None:
            errs = payload.get("errors") or []
            if errs:
                return False, f"Erros (BulkDelete): {errs}"
            return True, "Remoção bem-sucedida via BulkDelete"
    except SystemExit:
        raise
    except Exception as e:
        return False, f"Falha BulkDelete: {e}"

    return False, "Nenhuma mutation de remoção disponível nesta versão do GitLab."

# ---- Main ------------------------------------------------------------------

def build_argparser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Remove assentos do GitLab Duo de usuários inativos.")
    p.add_argument("--base-url", default=DEFAULT_BASE_URL, required=DEFAULT_BASE_URL is None,
                   help="Base URL do GitLab (ex: https://gitlab.exemplo.com)")
    p.add_argument("--token", default=DEFAULT_TOKEN, required=DEFAULT_TOKEN is None,
                   help="Personal Access Token com escopo 'api' (admin).")
    p.add_argument("--days", type=int, default=DEFAULT_DAYS,
                   help=f"Dias de inatividade para corte (default {DEFAULT_DAYS}).")
    p.add_argument("--duo-tier", default=DEFAULT_DUO_TIER, choices=["DUO_PRO", "DUO_ENTERPRISE"],
                   help="Tipo do add-on Duo (default DUO_PRO).")
    p.add_argument("--namespace-gid", default=None,
                   help="(GitLab.com) Global ID do namespace (gid://gitlab/Group/NNN) para buscar purchases.")
    p.add_argument("--exclude-admins", action="store_true", default=True,
                   help="Exclui administradores (default: True). Use --no-exclude-admins para incluir.")
    p.add_argument("--no-exclude-admins", dest="exclude_admins", action="store_false")
    p.add_argument("--include-blocked", action="store_true",
                   help="Inclui usuários bloqueados na verificação.")
    p.add_argument("--dry-run", action="store_true",
                   help="Não executa remoção; apenas exibe o que faria.")
    p.add_argument("--batch-size", type=int, default=100,
                   help="Tamanho dos lotes GraphQL para remoção (default 100).")
    p.add_argument("--csv", default=None, help="Caminho para salvar CSV com usuários afetados.")
    return p

def main():
    args = build_argparser().parse_args()

    base_url = args.base_url
    token = args.token
    days = args.days
    duo_tier = args.duo_tier
    namespace_gid = args.namespace_gid

    if not base_url or not token:
        abort("Informe --base-url e --token (ou GITLAB_BASE_URL/GITLAB_TOKEN).")

    log(f"Iniciando varredura: base={base_url}, dias_inatividade={days}, duo={duo_tier}, dry_run={args.dry_run}")

    # 1) Obter purchaseId do Duo
    purchase_id = get_duo_purchase_id(base_url, token, duo_tier, namespace_gid=namespace_gid)
    log(f"Add-on purchase ID: {purchase_id}")

    # 2) Percorrer usuários e filtrar inativos
    candidatos = []
    total = 0
    for u in paginate_users(base_url, token):
        total += 1
        # Campos úteis: id, username, email, state, is_admin, last_activity_on
        if args.exclude_admins and u.get("is_admin"):
            continue
        if not args.include_blocked and u.get("state") == "blocked":
            continue

        last_act = parse_date(u.get("last_activity_on"))  # pode ser None
        if older_than(last_act, days):
            candidatos.append({
                "id": u["id"],
                "gid": to_gid_user(u["id"]),
                "username": u.get("username"),
                "name": u.get("name"),
                "email": u.get("public_email") or "",
                "state": u.get("state"),
                "last_activity_on": u.get("last_activity_on"),
            })

    log(f"Usuários totais: {total} | Inativos (>={days} dias): {len(candidatos)}")
    if not candidatos:
        log("Nada a fazer.")
        return

    # 3) (Opcional) Exporta CSV
    if args.csv:
        with open(args.csv, "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=["id","gid","username","name","email","state","last_activity_on"])
            w.writeheader()
            w.writerows(candidatos)
        log(f"CSV salvo em: {args.csv}")

    # 4) Remoção em lotes
    if args.dry_run:
        log("DRY-RUN ativado. Mostrando até 20 usuários que seriam afetados:")
        for row in candidatos[:20]:
            log(f" - @{row['username']} (id={row['id']}, last_activity_on={row['last_activity_on']})")
        log("Encerrando sem alterações (dry-run).")
        return

    batch = []
    ok_total = 0
    fail_total = 0
    for idx, row in enumerate(candidatos, start=1):
        batch.append(row["gid"])
        if len(batch) >= args.batch_size or idx == len(candidatos):
            log(f"Removendo assentos do lote com {len(batch)} usuários...")
            ok, msg = remove_duo_seats(base_url, token, purchase_id, batch)
            if ok:
                log(f"OK: {msg}")
                ok_total += len(batch)
            else:
                log(f"FALHA: {msg} (lote de {len(batch)})")
                fail_total += len(batch)
            batch = []
            time.sleep(0.3)  # pequeno respiro para o backend

    log(f"Concluído. Removidos com sucesso: {ok_total} | Falhas: {fail_total}")

if __name__ == "__main__":
    main()

