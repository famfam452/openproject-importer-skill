#!/usr/bin/env python3
"""Import a normalized backlog into an OpenProject Postgres database, writing
work_packages with proper journal + work_package_journals snapshots so the
activity tab and audit trail behave correctly.

Workflow:
    1. Run inspect_openproject.py first to produce the instance JSON.
    2. Optionally write a mapping.json to translate source names (story/in-progress/etc.)
       to OpenProject names (Task / "In progress").
    3. Run this with --dry-run to see what would happen.
    4. Re-run with --apply to commit (single transaction).

Source formats:
    --source backlog/items/        # directory of agile-backlog-manager markdown files
    --source plan.json             # JSON file with {"items": [...]}

Idempotency:
    --state path.json    Sidecar file mapping {external_id: work_package_id}.
                         Re-runs UPDATE existing work_packages instead of inserting
                         duplicates. Each update writes a new journal version and
                         closes the previous version's validity_period.

The password is read from $OPENPROJECT_DB_PASSWORD or prompted via getpass —
never written to disk.

Required deps: psycopg2-binary, pyyaml
    pip install --user psycopg2-binary pyyaml
"""

from __future__ import annotations

import argparse
import getpass
import hashlib
import json
import os
import re
import sys
from dataclasses import dataclass, field, asdict
from pathlib import Path

try:
    import psycopg2
    import psycopg2.extras
except ImportError:
    sys.stderr.write("missing dep: pip install --user psycopg2-binary\n")
    sys.exit(2)

try:
    import yaml
except ImportError:
    sys.stderr.write("missing dep: pip install --user pyyaml\n")
    sys.exit(2)


# ---------------------------------------------------------------- defaults

DEFAULT_TYPE_MAP = {
    "epic": "Phase",
    "story": "Task",
    "task": "Task",
    "subtask": "Task",
    "bug": "Bug",
    "milestone": "Milestone",
}

DEFAULT_STATUS_MAP = {
    "backlog": "New",
    "ready": "New",
    "in-progress": "In progress",
    "in_progress": "In progress",
    "blocked": "On hold",
    "done": "Closed",
    "archived": "Closed",
}

DEFAULT_PRIORITY_MAP = {
    "critical": "Immediate",
    "high": "High",
    "medium": "Normal",
    "normal": "Normal",
    "low": "Low",
}


# ---------------------------------------------------------------- data model

@dataclass
class Item:
    external_id: str
    type: str
    subject: str
    description: str = ""
    status: str = "backlog"
    priority: str = "medium"
    story_points: int | None = None
    estimated_hours: float | None = None
    start_date: str | None = None
    due_date: str | None = None
    sprint: str | None = None
    parent_external_id: str | None = None
    assignee_login: str | None = None


# ---------------------------------------------------------------- source parsing

FRONTMATTER_RE = re.compile(r"^---\n(.*?)\n---\n(.*)$", re.DOTALL)
SECTION_RE = re.compile(r"^##\s+(.+?)$", re.MULTILINE)


def parse_markdown_item(path: Path) -> Item | None:
    text = path.read_text(encoding="utf-8")
    m = FRONTMATTER_RE.match(text)
    if not m:
        sys.stderr.write(f"skip (no frontmatter): {path}\n")
        return None
    fm = yaml.safe_load(m.group(1)) or {}
    body = m.group(2)
    sections = {}
    matches = list(SECTION_RE.finditer(body))
    for i, mm in enumerate(matches):
        name = mm.group(1).strip().lower()
        start = mm.end()
        end = matches[i + 1].start() if i + 1 < len(matches) else len(body)
        sections[name] = body[start:end].strip()

    description_parts = []
    if "summary" in sections:
        description_parts.append(sections["summary"])
    if "acceptance criteria" in sections:
        description_parts.append("## Acceptance Criteria\n" + sections["acceptance criteria"])
    if "notes" in sections:
        description_parts.append("## Notes\n" + sections["notes"])

    return Item(
        external_id=str(fm.get("id", path.stem)),
        type=str(fm.get("type", "task")).lower(),
        subject=str(fm.get("title", path.stem))[:255],
        description="\n\n".join(description_parts).strip(),
        status=str(fm.get("status", "backlog")).lower(),
        priority=str(fm.get("priority", "medium")).lower(),
        story_points=fm.get("estimate"),
        estimated_hours=fm.get("estimated_hours"),
        start_date=fm.get("start_date"),
        due_date=fm.get("due_date"),
        sprint=fm.get("sprint"),
        parent_external_id=fm.get("parent"),
        assignee_login=fm.get("assignee"),
    )


def load_items(source: Path) -> list[Item]:
    if source.is_dir():
        items = []
        for p in sorted(source.glob("*.md")):
            it = parse_markdown_item(p)
            if it:
                items.append(it)
        return items

    if source.suffix == ".json":
        data = json.loads(source.read_text())
        return [Item(**i) for i in data.get("items", [])]

    sys.stderr.write(f"unrecognized source: {source}\n")
    sys.exit(2)


# ---------------------------------------------------------------- resolution

class Resolver:
    """Maps source names → OpenProject IDs using the instance JSON + mapping."""

    def __init__(self, instance: dict, mapping: dict):
        self.types = {t["name"].lower(): t for t in instance.get("types", [])}
        self.statuses = {s["name"].lower(): s for s in instance.get("statuses", [])}
        self.priorities = {p["name"].lower(): p for p in instance.get("priorities", [])}
        self.sprints = {s["name"].lower(): s for s in instance.get("sprints", [])}

        self.type_map = {**DEFAULT_TYPE_MAP, **(mapping.get("types") or {})}
        self.status_map = {**DEFAULT_STATUS_MAP, **(mapping.get("statuses") or {})}
        self.priority_map = {**DEFAULT_PRIORITY_MAP, **(mapping.get("priorities") or {})}

        self.target_project = instance.get("target_project") or {}
        self.target_author = instance.get("target_author") or {}

        # Default fallbacks: prefer is_default rows, else first row.
        def default_of(rows: list, key: str = "is_default"):
            for r in rows:
                if r.get(key):
                    return r
            return rows[0] if rows else None

        self.default_type = default_of(instance.get("types", []), "is_standard") or default_of(instance.get("types", []))
        self.default_status = default_of(instance.get("statuses", []))
        self.default_priority = default_of(instance.get("priorities", []))

    def resolve_type(self, source: str) -> dict | None:
        op_name = self.type_map.get(source.lower(), source).lower()
        return self.types.get(op_name) or self.default_type

    def resolve_status(self, source: str) -> dict | None:
        op_name = self.status_map.get(source.lower(), source).lower()
        return self.statuses.get(op_name) or self.default_status

    def resolve_priority(self, source: str) -> dict | None:
        op_name = self.priority_map.get(source.lower(), source).lower()
        return self.priorities.get(op_name) or self.default_priority

    def resolve_sprint(self, source: str | None) -> dict | None:
        if not source:
            return None
        # Try literal name match first, then a friendlier sprint-1 → "Sprint 1" fallback.
        if source.lower() in self.sprints:
            return self.sprints[source.lower()]
        normalized = source.replace("-", " ").title().lower()
        return self.sprints.get(normalized)


# ---------------------------------------------------------------- assignee lookup

def lookup_user_id(conn, login: str) -> int | None:
    with conn.cursor() as cur:
        cur.execute("SELECT id FROM users WHERE login = %s LIMIT 1", (login,))
        row = cur.fetchone()
        return row[0] if row else None


# ---------------------------------------------------------------- DB ops

def gather_connection() -> dict:
    host = os.environ.get("OPENPROJECT_DB_HOST") or input("DB host [localhost]: ") or "localhost"
    port = os.environ.get("OPENPROJECT_DB_PORT") or input("DB port [5432]: ") or "5432"
    db = os.environ.get("OPENPROJECT_DB_NAME") or input("DB name [openproject]: ") or "openproject"
    user = os.environ.get("OPENPROJECT_DB_USER") or input("DB user [openproject]: ") or "openproject"
    pw = os.environ.get("OPENPROJECT_DB_PASSWORD") or getpass.getpass(
        f"Password for {user}@{host}:{port}/{db}: "
    )
    return {"host": host, "port": int(port), "dbname": db, "user": user, "password": pw}


# Columns shared by work_packages and work_package_journals (the snapshot mirrors
# the live row's relevant fields).
WP_FIELDS = [
    "type_id", "project_id", "subject", "description", "due_date",
    "status_id", "assigned_to_id", "priority_id", "version_id",
    "author_id", "done_ratio", "estimated_hours", "start_date",
    "responsible_id", "schedule_manually", "parent_id", "duration",
    "ignore_non_working_days", "story_points", "remaining_hours",
    "sprint_id",
]


def build_wp_row(item: Item, resolver: Resolver, parent_id: int | None,
                 assignee_id: int | None) -> dict:
    """Build the column→value dict for a work_packages INSERT/UPDATE."""
    t = resolver.resolve_type(item.type)
    s = resolver.resolve_status(item.status)
    p = resolver.resolve_priority(item.priority)
    sp = resolver.resolve_sprint(item.sprint)

    if not t:
        raise ValueError(f"{item.external_id}: cannot resolve type {item.type!r}")
    if not s:
        raise ValueError(f"{item.external_id}: cannot resolve status {item.status!r}")
    if not p:
        raise ValueError(f"{item.external_id}: cannot resolve priority {item.priority!r}")

    project_id = resolver.target_project["id"]
    author_id = resolver.target_author["id"]

    return {
        "type_id": t["id"],
        "project_id": project_id,
        "subject": item.subject[:255],
        "description": item.description or None,
        "due_date": item.due_date,
        "status_id": s["id"],
        "assigned_to_id": assignee_id,
        "priority_id": p["id"],
        "version_id": None,
        "author_id": author_id,
        "done_ratio": None,
        "estimated_hours": item.estimated_hours,
        "start_date": item.start_date,
        "responsible_id": None,
        "schedule_manually": True,
        "parent_id": parent_id,
        "duration": None,
        "ignore_non_working_days": False,
        "story_points": item.story_points,
        "remaining_hours": None,
        "sprint_id": sp["id"] if sp else None,
    }


def insert_work_package(conn, row: dict) -> int:
    cols = ", ".join(WP_FIELDS) + ", lock_version, created_at, updated_at"
    placeholders = ", ".join(["%s"] * len(WP_FIELDS)) + ", 0, NOW(), NOW()"
    sql = f"INSERT INTO work_packages ({cols}) VALUES ({placeholders}) RETURNING id"
    with conn.cursor() as cur:
        cur.execute(sql, [row[f] for f in WP_FIELDS])
        return cur.fetchone()[0]


def update_work_package(conn, wp_id: int, row: dict) -> None:
    sets = ", ".join([f"{f} = %s" for f in WP_FIELDS]) + ", updated_at = NOW(), lock_version = lock_version + 1"
    sql = f"UPDATE work_packages SET {sets} WHERE id = %s"
    with conn.cursor() as cur:
        cur.execute(sql, [row[f] for f in WP_FIELDS] + [wp_id])


def insert_work_package_journal(conn, row: dict) -> int:
    cols = ", ".join(WP_FIELDS)
    placeholders = ", ".join(["%s"] * len(WP_FIELDS))
    sql = f"INSERT INTO work_package_journals ({cols}) VALUES ({placeholders}) RETURNING id"
    with conn.cursor() as cur:
        cur.execute(sql, [row[f] for f in WP_FIELDS])
        return cur.fetchone()[0]


def insert_journal(conn, wp_id: int, wpj_id: int, author_id: int, version: int,
                   notes: str = "") -> int:
    """Insert a fresh journal row with validity_period = [now(), null)."""
    sql = """
        INSERT INTO journals (
            journable_type, journable_id, user_id, notes,
            created_at, version, updated_at,
            data_type, data_id,
            validity_period, restricted
        ) VALUES (
            'WorkPackage', %s, %s, %s,
            NOW(), %s, NOW(),
            'Journal::WorkPackageJournal', %s,
            tstzrange(NOW(), NULL, '[)'),
            FALSE
        ) RETURNING id
    """
    with conn.cursor() as cur:
        cur.execute(sql, (wp_id, author_id, notes, version, wpj_id))
        return cur.fetchone()[0]


def close_open_journal(conn, wp_id: int) -> int:
    """Close the journal whose validity_period upper bound is NULL by setting
    its upper bound to NOW(). Returns its current version so the next insert
    can use version+1.
    """
    sql = """
        UPDATE journals
           SET validity_period = tstzrange(lower(validity_period), NOW(), '[)'),
               updated_at = NOW()
         WHERE journable_type = 'WorkPackage'
           AND journable_id = %s
           AND upper(validity_period) IS NULL
         RETURNING version
    """
    with conn.cursor() as cur:
        cur.execute(sql, (wp_id,))
        rows = cur.fetchall()
        if not rows:
            sys.stderr.write(
                f"warning: no open journal for work_package {wp_id} — "
                f"this row may have inconsistent journal history.\n"
            )
            cur.execute("""
                SELECT COALESCE(MAX(version), 0) FROM journals
                 WHERE journable_type='WorkPackage' AND journable_id=%s
            """, (wp_id,))
            return cur.fetchone()[0]
        return rows[0][0]


# ---------------------------------------------------------------- ordering

def topo_sort(items: list[Item]) -> list[Item]:
    """Order items so each parent appears before its children."""
    by_id = {i.external_id: i for i in items}
    visited: set[str] = set()
    out: list[Item] = []

    def visit(it: Item, seen: set[str]) -> None:
        if it.external_id in visited:
            return
        if it.external_id in seen:
            sys.stderr.write(f"warning: cycle involving {it.external_id} — breaking\n")
            return
        if it.parent_external_id and it.parent_external_id in by_id:
            visit(by_id[it.parent_external_id], seen | {it.external_id})
        visited.add(it.external_id)
        out.append(it)

    for it in items:
        visit(it, set())
    return out


# ---------------------------------------------------------------- main

def main() -> None:
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--source", required=True,
                   help="Directory of markdown items, or a JSON file with {items:[...]}")
    p.add_argument("--instance", required=True,
                   help="Instance JSON produced by inspect_openproject.py")
    p.add_argument("--mapping", help="Optional mapping JSON for type/status/priority overrides")
    p.add_argument("--state", required=True,
                   help="Sidecar JSON storing {external_id: work_package_id} for idempotency")
    p.add_argument("--project", required=True, help="OpenProject project identifier")
    p.add_argument("--author", required=True, help="OpenProject login to attribute the import to")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--dry-run", action="store_true", default=True,
                   help="Show what would change but don't commit (default)")
    g.add_argument("--apply", action="store_true",
                   help="Commit the changes (single transaction)")
    args = p.parse_args()

    apply = bool(args.apply)
    dry_run = not apply

    instance = json.loads(Path(args.instance).read_text())
    mapping = json.loads(Path(args.mapping).read_text()) if args.mapping and Path(args.mapping).exists() else {}

    if not instance.get("target_project") or instance["target_project"]["identifier"] != args.project:
        sys.stderr.write(
            f"error: instance JSON does not match project {args.project!r}. "
            f"Re-run inspect_openproject.py with --project {args.project}.\n"
        )
        sys.exit(2)
    if not instance.get("target_author") or instance["target_author"]["login"] != args.author:
        sys.stderr.write(
            f"error: instance JSON does not match author {args.author!r}. "
            f"Re-run inspect_openproject.py with --author {args.author}.\n"
        )
        sys.exit(2)

    items = load_items(Path(args.source))
    if not items:
        sys.stderr.write(f"no items found in {args.source}\n")
        sys.exit(2)
    items = topo_sort(items)
    print(f"loaded {len(items)} items")

    state_path = Path(args.state)
    state: dict = json.loads(state_path.read_text()) if state_path.exists() else {"items": {}}

    resolver = Resolver(instance, mapping)
    if not resolver.target_project or not resolver.target_author:
        sys.stderr.write("error: instance JSON missing target_project or target_author\n")
        sys.exit(2)

    conn = psycopg2.connect(**gather_connection())
    try:
        # Build all rows up-front so we can fail fast on resolution errors
        # and produce a complete dry-run before touching the DB.
        plan = []
        external_to_wp_id: dict[str, int] = {ext: wp for ext, wp in state.get("items", {}).items()}

        # Cache assignee logins → user_ids
        assignee_cache: dict[str, int | None] = {}

        for it in items:
            parent_wp_id = external_to_wp_id.get(it.parent_external_id) if it.parent_external_id else None
            if it.parent_external_id and parent_wp_id is None:
                # Parent is being inserted in this run too — we'll fix it up after.
                parent_wp_id = None

            assignee_id = None
            if it.assignee_login:
                if it.assignee_login not in assignee_cache:
                    assignee_cache[it.assignee_login] = lookup_user_id(conn, it.assignee_login)
                assignee_id = assignee_cache[it.assignee_login]

            try:
                row = build_wp_row(it, resolver, parent_wp_id, assignee_id)
            except ValueError as e:
                sys.stderr.write(f"resolution error: {e}\n")
                sys.exit(2)

            existing = state.get("items", {}).get(it.external_id)
            plan.append((it, row, existing))

        # Print the plan
        print()
        print(f"{'EXT_ID':<14} {'OP_ID':<8} {'ACTION':<8} {'TYPE':<10} {'STATUS':<14} {'PARENT':<14} {'SUBJECT'}")
        print("-" * 110)
        for it, row, existing in plan:
            action = "UPDATE" if existing else "INSERT"
            type_name = next((t["name"] for t in instance["types"] if t["id"] == row["type_id"]), "?")
            status_name = next((s["name"] for s in instance["statuses"] if s["id"] == row["status_id"]), "?")
            print(f"{it.external_id:<14} {str(existing or '-'):<8} {action:<8} {type_name[:10]:<10} {status_name[:14]:<14} {(it.parent_external_id or '-')[:14]:<14} {it.subject[:60]}")

        if dry_run:
            print()
            print("[dry-run] no changes committed. Re-run with --apply to commit.")
            return

        # APPLY phase — single transaction
        conn.autocommit = False
        try:
            for it, row, existing in plan:
                # Re-resolve parent_id now that earlier inserts in this run are known.
                if it.parent_external_id:
                    row["parent_id"] = external_to_wp_id.get(it.parent_external_id)

                if existing:
                    wp_id = existing
                    update_work_package(conn, wp_id, row)
                    prev_version = close_open_journal(conn, wp_id)
                    wpj_id = insert_work_package_journal(conn, row)
                    insert_journal(conn, wp_id, wpj_id, row["author_id"],
                                   version=prev_version + 1,
                                   notes="Updated by openproject-importer")
                    external_to_wp_id[it.external_id] = wp_id
                else:
                    wp_id = insert_work_package(conn, row)
                    wpj_id = insert_work_package_journal(conn, row)
                    insert_journal(conn, wp_id, wpj_id, row["author_id"],
                                   version=1,
                                   notes="Imported by openproject-importer")
                    external_to_wp_id[it.external_id] = wp_id

            conn.commit()
        except Exception:
            conn.rollback()
            raise

        # Persist state
        state.setdefault("items", {})
        state["items"] = {k: v for k, v in external_to_wp_id.items()}
        state["last_apply"] = {
            "project_identifier": args.project,
            "author_login": args.author,
        }
        state_path.parent.mkdir(parents=True, exist_ok=True)
        state_path.write_text(json.dumps(state, indent=2))

        inserted = sum(1 for _, _, ex in plan if not ex)
        updated = sum(1 for _, _, ex in plan if ex)
        print()
        print(f"committed: {inserted} inserted, {updated} updated.")
        print(f"state saved: {state_path}")
        print()
        print("Note: direct DB writes do not trigger Rails validations, notifications,")
        print("webhooks, or search index updates. If your OpenProject uses pg_search /")
        print("Elasticsearch, run a reindex from the OpenProject pod:")
        print("  bundle exec rake search_engine:reindex")

    finally:
        conn.close()


if __name__ == "__main__":
    main()
