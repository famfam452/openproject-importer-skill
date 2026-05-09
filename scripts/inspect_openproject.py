#!/usr/bin/env python3
"""Probe an OpenProject Postgres database and emit a JSON file describing
the IDs of types, statuses, priorities, sprints, projects, and the requested
author user. The import script consumes the JSON to resolve names → ids.

Reads connection info from env vars or interactive prompts. The password is
never echoed and never written to disk.

Env vars (optional; missing ones are prompted via getpass):
    OPENPROJECT_DB_HOST       (default: localhost)
    OPENPROJECT_DB_PORT       (default: 5432)
    OPENPROJECT_DB_NAME       (default: openproject)
    OPENPROJECT_DB_USER       (default: openproject)
    OPENPROJECT_DB_PASSWORD   (no default — prompted)

Required deps: psycopg2-binary  (pip install --user psycopg2-binary)
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import sys
from pathlib import Path

try:
    import psycopg2
    import psycopg2.extras
except ImportError:
    sys.stderr.write("missing dep: pip install --user psycopg2-binary\n")
    sys.exit(2)


def gather_connection() -> dict:
    """Build a connection dict from env vars + interactive prompts."""
    host = os.environ.get("OPENPROJECT_DB_HOST") or input("DB host [localhost]: ") or "localhost"
    port = os.environ.get("OPENPROJECT_DB_PORT") or input("DB port [5432]: ") or "5432"
    db = os.environ.get("OPENPROJECT_DB_NAME") or input("DB name [openproject]: ") or "openproject"
    user = os.environ.get("OPENPROJECT_DB_USER") or input("DB user [openproject]: ") or "openproject"
    pw = os.environ.get("OPENPROJECT_DB_PASSWORD") or getpass.getpass(f"Password for {user}@{host}:{port}/{db}: ")
    return {"host": host, "port": int(port), "dbname": db, "user": user, "password": pw}


def fetch_all(conn, sql: str, params: tuple = ()) -> list[dict]:
    with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute(sql, params)
        return [dict(r) for r in cur.fetchall()]


def probe(conn, project_identifier: str | None, author_login: str | None) -> dict:
    out: dict = {}

    out["projects"] = fetch_all(conn, """
        SELECT id, identifier, name, active
        FROM projects
        ORDER BY identifier
    """)

    out["types"] = fetch_all(conn, """
        SELECT id, name, is_milestone, is_default, is_standard
        FROM types
        ORDER BY position, id
    """)

    out["statuses"] = fetch_all(conn, """
        SELECT id, name, is_default, is_closed, is_readonly
        FROM statuses
        ORDER BY position, id
    """)

    out["priorities"] = fetch_all(conn, """
        SELECT id, name, is_default, active
        FROM enumerations
        WHERE type = 'IssuePriority'
        ORDER BY position, id
    """)

    if project_identifier:
        proj = next((p for p in out["projects"] if p["identifier"] == project_identifier), None)
        out["target_project"] = proj
        if proj:
            out["sprints"] = fetch_all(conn, """
                SELECT id, name, status, start_date, finish_date
                FROM sprints
                WHERE project_id = %s
                ORDER BY start_date NULLS LAST, id
            """, (proj["id"],))
        else:
            out["sprints"] = []
            sys.stderr.write(
                f"warning: no project with identifier '{project_identifier}' — "
                f"create it in OpenProject first.\n"
            )

    if author_login:
        users = fetch_all(conn, """
            SELECT id, login, firstname, lastname, mail, status, type
            FROM users
            WHERE login = %s
            LIMIT 1
        """, (author_login,))
        out["target_author"] = users[0] if users else None
        if not users:
            sys.stderr.write(
                f"warning: no user with login '{author_login}' — "
                f"create the user in OpenProject first.\n"
            )

    return out


def make_json_safe(obj):
    """Recursively convert objects (dates, decimals) to JSON-serializable forms."""
    import datetime
    if isinstance(obj, dict):
        return {k: make_json_safe(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [make_json_safe(v) for v in obj]
    if isinstance(obj, (datetime.date, datetime.datetime)):
        return obj.isoformat()
    return obj


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--output", required=True, help="Write the probe JSON here")
    p.add_argument("--project", help="Project identifier (slug) to scope sprints + author lookup")
    p.add_argument("--author", help="OpenProject login of the user that will be set as author_id")
    args = p.parse_args()

    conn_info = gather_connection()
    try:
        conn = psycopg2.connect(**conn_info)
    except psycopg2.OperationalError as e:
        sys.stderr.write(f"connection failed: {e}\n")
        sys.exit(2)

    try:
        conn.set_session(readonly=True, autocommit=True)
        data = probe(conn, args.project, args.author)
    finally:
        conn.close()

    out_path = Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(make_json_safe(data), indent=2, ensure_ascii=False))
    print(f"wrote {out_path}")
    print()
    print("Summary:")
    print(f"  projects:   {len(data.get('projects', []))} found")
    print(f"  types:      {', '.join(t['name'] for t in data.get('types', []))}")
    print(f"  statuses:   {', '.join(s['name'] for s in data.get('statuses', []))}")
    print(f"  priorities: {', '.join(pr['name'] for pr in data.get('priorities', []))}")
    if data.get("target_project"):
        proj = data["target_project"]
        print(f"  target project: id={proj['id']} identifier={proj['identifier']} name={proj['name']!r}")
        print(f"  sprints in project: {', '.join(s['name'] for s in data.get('sprints', [])) or '(none)'}")
    if data.get("target_author"):
        u = data["target_author"]
        print(f"  target author: id={u['id']} login={u['login']} ({u['firstname']} {u['lastname']})")


if __name__ == "__main__":
    main()
