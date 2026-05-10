#!/usr/bin/env python3
"""Reverse-sync: pull frontmatter fields from OpenProject into markdown files.

Hybrid model:
- OpenProject is the source of truth for FRONTMATTER fields:
    status, priority, assignee, sprint, start_date, due_date, story_points
- Docs are the source of truth for BODY content (everything after the closing ---).
- The 'title' frontmatter field is also updated from OP.subject, since titles
  are short and OP is now the place where they're maintained.

What this script writes:
- Updates the frontmatter of existing markdown files in place. Body is untouched.
- Creates stub files under docs/tasks/ for OP work_packages that have no
  matching external_id in state.json (i.e. created via the UI).

What this script reports (does not auto-fix):
- Items in docs that have no matching wp in OP (deleted via UI, or the
  state file is stale).
- Frontmatter fields that diverge between docs and OP (the apply step
  always wins for OP, but the diff is logged).

Connection: env vars OPENPROJECT_DB_{HOST,PORT,NAME,USER,PASSWORD},
defaults like inspect_openproject.py.

Usage:
    python3 docs/.openproject/sync_from_openproject.py --dry-run   # default
    python3 docs/.openproject/sync_from_openproject.py --apply
"""
from __future__ import annotations
import argparse
import getpass
import json
import os
import re
import sys
from pathlib import Path

import psycopg2
import psycopg2.extras

# Default project root is the current working directory. Override via
# --project-root if running from elsewhere.
def project_paths(root: Path) -> dict[str, Path]:
    return {
        "ROOT": root,
        "STATE_PATH": root / "docs" / ".openproject" / "state.json",
        "EPICS_DIR": root / "docs" / "epics",
        "STORIES_DIR": root / "docs" / "stories",
        "TASKS_DIR": root / "docs" / "tasks",
    }


# Globals set in main(); functions read these. (Avoids threading 4 paths
# through every helper signature; the trade-off is module-level mutation.)
ROOT: Path = Path.cwd()
STATE_PATH: Path = Path()
EPICS_DIR: Path = Path()
STORIES_DIR: Path = Path()
TASKS_DIR: Path = Path()

# Default frontmatter fields owned by OP after this sync. Anything else in
# frontmatter is preserved untouched (e.g. depends_on, touches, labels,
# discipline — engineering metadata that lives in docs).
#
# Override per-project via mapping.json: { "op_owned_fields": ["status", ...] }.
#
# Deliberately excluded by default: story_points. OP defaults this on insert
# and the noise drowns out real changes. Re-add when sprint planning starts in OP.
DEFAULT_OP_OWNED_FIELDS = {
    "title", "status", "priority", "assignee", "sprint",
    "start_date", "due_date", "estimate",
}

FRONTMATTER_RE = re.compile(r"^---\n(.*?)\n---\n(.*)$", re.DOTALL)


# ── frontmatter parsing/writing (preserves order, comments, list values) ──

def parse_frontmatter(text: str) -> tuple[list, str]:
    """Returns (entries, body). entries preserves original ordering as a list of
    (key, value, raw_lines) tuples so we can rewrite without losing structure."""
    m = FRONTMATTER_RE.match(text)
    if not m:
        return [], text
    raw, body = m.group(1), m.group(2)
    entries: list[tuple[str, object, list[str]]] = []
    current_key: str | None = None
    current_value: object = None
    current_raw: list[str] = []

    def flush():
        nonlocal current_key, current_value, current_raw
        if current_key is not None:
            entries.append((current_key, current_value, current_raw))
        current_key, current_value, current_raw = None, None, []

    for line in raw.splitlines():
        if not line.strip():
            if current_key is not None:
                current_raw.append(line)
            continue
        if line.startswith("  - ") and current_key:
            if not isinstance(current_value, list):
                current_value = []
            current_value.append(line[4:].strip())
            current_raw.append(line)
            continue
        if ":" in line and not line.startswith(" "):
            flush()
            k, _, v = line.partition(":")
            k = k.strip()
            v = v.strip()
            if v == "" or v == "null":
                current_value = None
            elif v.startswith("[") and v.endswith("]"):
                inner = v[1:-1].strip()
                current_value = [x.strip() for x in inner.split(",")] if inner else []
            else:
                current_value = v
            current_key = k
            current_raw = [line]
            continue
        # continuation line we don't recognize — keep verbatim
        if current_key is not None:
            current_raw.append(line)
    flush()
    return entries, body


def render_frontmatter(entries: list, body: str, owned_fields: set[str]) -> str:
    """Inverse of parse. For OP-owned keys we re-render to a canonical shape;
    for other keys we keep the original raw lines verbatim."""
    out = ["---"]
    for key, value, raw_lines in entries:
        if key in owned_fields:
            out.append(render_field(key, value))
        else:
            out.extend(raw_lines)
    out.append("---")
    out.append(body if body.startswith("\n") else "\n" + body)
    return "\n".join(out)


def render_field(key: str, value) -> str:
    if value is None:
        return f"{key}: null"
    if isinstance(value, list):
        if not value:
            return f"{key}: []"
        return f"{key}:\n" + "\n".join(f"  - {v}" for v in value)
    return f"{key}: {value}"


def upsert_field(entries: list, key: str, value) -> bool:
    """Set entries[key] = value. Returns True if the value changed."""
    for idx, (k, v, _) in enumerate(entries):
        if k == key:
            if v != value:
                entries[idx] = (k, value, [])  # raw_lines reset; re-rendered
                return True
            return False
    entries.append((key, value, []))
    return True


# ── OpenProject reads ──

def get_password() -> str:
    """Read DB password from env or prompt via getpass (never echoes)."""
    pw = os.environ.get("OPENPROJECT_DB_PASSWORD")
    if pw:
        return pw
    return getpass.getpass("OpenProject DB password: ")


def fetch_op_state(project_identifier: str) -> dict:
    conn = psycopg2.connect(
        host=os.environ.get("OPENPROJECT_DB_HOST", "localhost"),
        port=os.environ.get("OPENPROJECT_DB_PORT", "5432"),
        dbname=os.environ.get("OPENPROJECT_DB_NAME", "openproject"),
        user=os.environ.get("OPENPROJECT_DB_USER", "openproject"),
        password=get_password(),
    )
    cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)

    cur.execute("SELECT id FROM projects WHERE identifier=%s", [project_identifier])
    project = cur.fetchone()
    if not project:
        sys.exit(f"project {project_identifier!r} not found in OpenProject")
    project_id = project["id"]

    cur.execute("SELECT id, name FROM statuses")
    statuses = {r["id"]: r["name"] for r in cur.fetchall()}
    cur.execute("SELECT id, name FROM enumerations WHERE type='IssuePriority'")
    priorities = {r["id"]: r["name"] for r in cur.fetchall()}
    cur.execute("SELECT id, login FROM users")
    users = {r["id"]: r["login"] for r in cur.fetchall()}
    cur.execute("SELECT id, name FROM types")
    types = {r["id"]: r["name"] for r in cur.fetchall()}
    cur.execute("SELECT id, name FROM versions WHERE project_id=%s", [project_id])
    sprints = {r["id"]: r["name"] for r in cur.fetchall()}

    cur.execute("""
        SELECT id, subject, description, type_id, status_id, assigned_to_id,
               priority_id, sprint_id, start_date, due_date, story_points,
               parent_id, updated_at
          FROM work_packages
         WHERE project_id=%s
        ORDER BY id
    """, [project_id])
    wps = cur.fetchall()
    conn.close()

    return {
        "project_id": project_id,
        "statuses": statuses, "priorities": priorities, "users": users,
        "types": types, "sprints": sprints, "work_packages": wps,
    }


# ── Sync logic ──

def find_md_for(external_id: str) -> Path | None:
    # Primary lookup: frontmatter `id:` field (used by epics + tasks).
    for d in (TASKS_DIR, STORIES_DIR, EPICS_DIR):
        for p in d.glob("*.md"):
            text = p.read_text()
            entries, _ = parse_frontmatter(text)
            for k, v, _ in entries:
                if k == "id" and v == external_id:
                    return p
    # Fallback for stories: STORY-NN → docs/stories/NN-*.md (no frontmatter).
    if external_id.startswith("STORY-"):
        n = external_id.split("-", 1)[1]
        for p in STORIES_DIR.glob(f"{n}-*.md"):
            return p
    return None


def slugify(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return s[:60] or "item"


def sync_existing(wp: dict, op: dict, external_id: str, md_path: Path,
                  owned_fields: set[str], apply: bool) -> dict:
    """Return a per-item summary dict; mutate the file if apply=True."""
    text = md_path.read_text()
    entries, body = parse_frontmatter(text)

    # Build the candidate values from OP. Only fields in owned_fields are
    # considered for write — others are computed but ignored.
    candidate_values: dict[str, object] = {
        "title": wp["subject"],
        "status": (op["statuses"].get(wp["status_id"]) or "").lower().replace(" ", "-") or None,
        "priority": (op["priorities"].get(wp["priority_id"]) or "").lower() or None,
        "assignee": op["users"].get(wp["assigned_to_id"]),
        "sprint": op["sprints"].get(wp["sprint_id"]),
        "start_date": str(wp["start_date"]) if wp["start_date"] else None,
        "due_date": str(wp["due_date"]) if wp["due_date"] else None,
        "story_points": wp["story_points"],
    }
    new_values = {k: v for k, v in candidate_values.items() if k in owned_fields}

    existing_keys = {k for k, _, _ in entries}
    changes: list[str] = []
    for key, val in new_values.items():
        # Don't add a new field for an empty value — only act when:
        #   (a) the field already exists in the file (always sync), or
        #   (b) the field is non-empty in OP (worth surfacing).
        if key not in existing_keys and (val is None or val == ""):
            continue
        old = next((v for k, v, _ in entries if k == key), "<missing>")
        if str(old) != str(val):
            changes.append(f"{key}: {old!r} → {val!r}")
            if apply:
                upsert_field(entries, key, val)

    if apply and changes:
        md_path.write_text(render_frontmatter(entries, body, owned_fields))

    return {"external_id": external_id, "wp_id": wp["id"],
            "path": str(md_path.relative_to(ROOT)), "changes": changes}


def create_stub(wp: dict, op: dict, used_ids: set[str], apply: bool) -> dict:
    """Auto-create a markdown stub for a new-in-OP work_package."""
    type_name = op["types"].get(wp["type_id"], "Task").lower()
    prefix = {"epic": "EPIC", "user story": "STORY", "story": "STORY"}.get(type_name, "TASK")

    n = 1
    while True:
        candidate = f"{prefix}-{n:03d}" if prefix == "EPIC" else f"{prefix}-{n:02d}"
        if candidate not in used_ids:
            break
        n += 1
    used_ids.add(candidate)

    slug = slugify(wp["subject"])
    out_dir = {"EPIC": EPICS_DIR, "STORY": STORIES_DIR}.get(prefix, TASKS_DIR)
    file_name = f"{candidate}-{slug}.md"
    out_path = out_dir / file_name

    fm_lines = [
        "---",
        f"id: {candidate}",
        f"type: {prefix.lower()}",
        f"title: {wp['subject']}",
        f"status: {(op['statuses'].get(wp['status_id']) or 'new').lower().replace(' ', '-')}",
        f"priority: {(op['priorities'].get(wp['priority_id']) or 'normal').lower()}",
        f"assignee: {op['users'].get(wp['assigned_to_id']) or 'null'}",
        f"sprint: {op['sprints'].get(wp['sprint_id']) or 'null'}",
        f"start_date: {wp['start_date'] or 'null'}",
        f"due_date: {wp['due_date'] or 'null'}",
        f"story_points: {wp['story_points'] if wp['story_points'] is not None else 'null'}",
        f"openproject_wp_id: {wp['id']}",
        "synced_from: openproject",
        "---",
        "",
        f"# {candidate} — {wp['subject']}",
        "",
        "> Auto-generated from OpenProject. Body is human-editable; frontmatter is overwritten on next sync.",
        "",
        wp["description"] or "_No description in OpenProject yet._",
        "",
    ]
    if apply:
        out_path.write_text("\n".join(fm_lines))

    return {"external_id": candidate, "wp_id": wp["id"],
            "path": str(out_path.relative_to(ROOT)), "stub": True}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--project", required=True,
                    help="OpenProject project identifier (URL slug)")
    ap.add_argument("--project-root", default=".",
                    help="Project root containing docs/ (default: cwd)")
    ap.add_argument("--state",
                    help="Sidecar state file (default: <root>/docs/.openproject/state.json)")
    ap.add_argument("--mapping",
                    help="Mapping JSON; may include 'op_owned_fields' array "
                         "(default: <root>/docs/.openproject/mapping.json)")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--dry-run", action="store_true", default=True)
    g.add_argument("--apply", action="store_true")
    args = ap.parse_args()
    apply = bool(args.apply)

    # Resolve all paths from --project-root.
    global ROOT, STATE_PATH, EPICS_DIR, STORIES_DIR, TASKS_DIR
    paths = project_paths(Path(args.project_root).resolve())
    ROOT = paths["ROOT"]
    STATE_PATH = paths["STATE_PATH"]
    EPICS_DIR = paths["EPICS_DIR"]
    STORIES_DIR = paths["STORIES_DIR"]
    TASKS_DIR = paths["TASKS_DIR"]
    if not (ROOT / "docs").exists():
        sys.exit(f"no docs/ directory under {ROOT} — pass --project-root")

    state_path = Path(args.state) if args.state else STATE_PATH
    if not state_path.exists():
        sys.exit(f"state file not found: {state_path}\n"
                 f"run import_backlog.py first to create it.")
    state = json.loads(state_path.read_text())
    items_state: dict[str, int] = state.get("items", {})
    wp_to_external = {wp_id: ext for ext, wp_id in items_state.items()}

    # Resolve owned_fields: mapping.json override or default.
    owned_fields = set(DEFAULT_OP_OWNED_FIELDS)
    mapping_path = Path(args.mapping) if args.mapping else (ROOT / "docs" / ".openproject" / "mapping.json")
    if mapping_path.exists():
        mapping = json.loads(mapping_path.read_text())
        if "op_owned_fields" in mapping:
            owned_fields = set(mapping["op_owned_fields"])
            print(f"using op_owned_fields override from {mapping_path.name}: "
                  f"{sorted(owned_fields)}")

    op = fetch_op_state(args.project)
    print(f"loaded {len(op['work_packages'])} work_packages from OP project '{args.project}'")
    print()

    summaries: list[dict] = []
    new_in_op: list[dict] = []
    used_external_ids = set(items_state.keys())

    for wp in op["work_packages"]:
        ext = wp_to_external.get(wp["id"])
        if ext:
            md_path = find_md_for(ext)
            if md_path:
                summaries.append(sync_existing(wp, op, ext, md_path, owned_fields, apply))
            else:
                summaries.append({"external_id": ext, "wp_id": wp["id"],
                                  "path": "<missing>", "changes": ["FILE NOT FOUND"]})
        else:
            stub = create_stub(wp, op, used_external_ids, apply)
            new_in_op.append(stub)

    docs_missing_in_op = [ext for ext, wp_id in items_state.items()
                          if wp_id not in {wp["id"] for wp in op["work_packages"]}]

    # Print report
    print("=" * 80)
    print("CHANGES (existing items)")
    print("=" * 80)
    n_changed = 0
    for s in summaries:
        if s.get("changes"):
            n_changed += 1
            print(f"\n{s['external_id']}  (wp #{s['wp_id']})  {s['path']}")
            for c in s["changes"]:
                print(f"  • {c}")
    if n_changed == 0:
        print("  (no changes)")

    print()
    print("=" * 80)
    print(f"NEW IN OP — would create stub files ({len(new_in_op)})")
    print("=" * 80)
    for s in new_in_op:
        print(f"  + {s['external_id']}  (wp #{s['wp_id']})  → {s['path']}")
    if not new_in_op:
        print("  (none)")

    print()
    print("=" * 80)
    print(f"DOCS MISSING IN OP — investigate manually ({len(docs_missing_in_op)})")
    print("=" * 80)
    for ext in docs_missing_in_op:
        print(f"  - {ext}  (wp #{items_state[ext]} no longer in OP)")
    if not docs_missing_in_op:
        print("  (none)")

    print()
    if apply:
        # update state with any new external_ids we created
        for s in new_in_op:
            items_state[s["external_id"]] = s["wp_id"]
        state["items"] = items_state
        STATE_PATH.write_text(json.dumps(state, indent=2) + "\n")
        print(f"applied: {n_changed} files updated, {len(new_in_op)} stubs created.")
        print(f"state file updated: {STATE_PATH.relative_to(ROOT)}")
    else:
        print("[dry-run] no files written. Re-run with --apply to commit.")


if __name__ == "__main__":
    main()
