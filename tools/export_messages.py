"""Export the Daiello messages from the legacy MisterPostman Azure SQL database to JSON.

Usage: uv run --with pyodbc python tools/export_messages.py [credentials_file] [output.json]

The credentials file (default ~/.misterpostman_sql) has four lines:
server=..., database=..., user=..., password=...
Read-only: runs a single SELECT.
"""
import json
import os
import sys

import pyodbc

QUERY = """
select mensagemId, nome, conteudo, DtCriacao
from mensagens m
join aspnet_Membership a on m.UserID = a.UserId
where a.Email like '%ml%daiello%'
order by DtCriacao
"""


def read_credentials(path):
    cfg = {}
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line and "=" in line:
                key, value = line.split("=", 1)
                cfg[key.strip().lower()] = value.strip()
    missing = [k for k in ("server", "database", "user", "password") if not cfg.get(k)]
    if missing:
        sys.exit(f"credentials file is missing: {', '.join(missing)}")
    return cfg


def main():
    cred_path = sys.argv[1] if len(sys.argv) > 1 else os.path.expanduser("~/.misterpostman_sql")
    out_path = sys.argv[2] if len(sys.argv) > 2 else "export/mensagens.json"
    cfg = read_credentials(cred_path)
    server = cfg["server"]
    if not server.startswith("tcp:"):
        server = "tcp:" + server
    conn = pyodbc.connect(
        "DRIVER={ODBC Driver 18 for SQL Server};"
        f"SERVER={server};DATABASE={cfg['database']};"
        f"UID={cfg['user']};PWD={{{cfg['password'].replace('}', '}}')}}};"
        "Encrypt=yes;TrustServerCertificate=no;ApplicationIntent=ReadOnly;",
        timeout=30,
        readonly=True,
    )
    cur = conn.cursor()
    cur.execute(QUERY)
    rows = []
    for mensagem_id, nome, conteudo, dt in cur:
        rows.append(
            {
                "mensagemId": mensagem_id,
                "nome": nome,
                "conteudo": conteudo,
                "DtCriacao": dt.isoformat(sep=" ") if dt is not None else None,
            }
        )
    conn.close()
    os.makedirs(os.path.dirname(out_path) or ".", exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as fh:
        json.dump(rows, fh, ensure_ascii=False, indent=1)
    lengths = sorted(len(r["conteudo"] or "") for r in rows)
    print(f"rows: {len(rows)}")
    if rows:
        print(f"dates: {rows[0]['DtCriacao']} .. {rows[-1]['DtCriacao']}")
        print(f"content length min/median/max: {lengths[0]} / {lengths[len(lengths)//2]} / {lengths[-1]}")
    print(f"written: {out_path} ({os.path.getsize(out_path)/1e6:.1f} MB)")


if __name__ == "__main__":
    main()
