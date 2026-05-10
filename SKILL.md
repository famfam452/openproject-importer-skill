---
name: openproject-importer
description: Import work items (tasks, milestones, summary tasks, bugs, epics, stories, subtasks) from any source format — markdown backlog files (e.g. produced by agile-backlog-manager), prose, or JSON — directly into a self-hosted OpenProject PostgreSQL database. Inserts work_packages plus the matching journals + work_package_journals snapshots so the activity tab and audit trail behave correctly. Resolves OpenProject types, statuses, priorities, sprints, and authors by name against the live DB. Tracks imported IDs in a sidecar file so re-runs UPDATE in place instead of creating duplicates. Use this skill whenever the user mentions OpenProject, importing tickets/tasks/backlog into OpenProject, seeding an OpenProject project from markdown or JSON, syncing a local backlog with OpenProject, or any phrase like "push these tasks to OpenProject", "load this backlog into our OpenProject instance", "create work packages in OpenProject from these stories", "import to OpenProject postgres", even if they don't say "import" or "openproject" explicitly but mention pushing tasks/backlog/work-packages to a Postgres-backed project tool.
---

# OpenProject Importer

Take a normalized list of work items and write them as `work_packages` (with proper journals) into a self-hosted OpenProject PostgreSQL database.

## Why this is non-trivial

OpenProject is a Rails app. The DB schema is straightforward but the runtime semantics aren't:

- Every change to a work package writes a row to `journals` *and* a snapshot to `work_package_journals`. A work_package without journals will look broken — the activity tab is empty and search indexing drifts.
- The `journals.validity_period` column is a `tstzrange` with a non-overlapping exclusion constraint per `(journable_type, journable_id)`. Each version of a work package owns a distinct slice of time. To update an existing work_package, you close the previous version's upper bound and open a new version starting "now".
- `work_package_journals.priority_id` is `NOT NULL` even though `work_packages.priority_id` is nullable. So you have to resolve a priority even if the source didn't specify one.
- IDs for types, statuses, priorities, sprints, users vary per OpenProject instance. Hard-coding `type_id=1` works on a fresh install and breaks on a customized one. Always resolve by name.

The bundled `scripts/import_backlog.py` handles all of this. **Always use the script** rather than writing raw SQL — getting journals + validity_period right by hand is a foot-gun.

## End-to-end flow

The skill runs in four phases. Walk the user through each.

### 1. Gather inputs

Ask the user for:

1. **Source** — one of:
   - A directory of markdown items (e.g. `backlog/items/` from `agile-backlog-manager`).
   - A JSON file matching the import schema (see `references/mapping_examples.md`).
   - Prose — convert it to JSON inline before proceeding.
2. **Target OpenProject project identifier** (the URL slug, e.g. `acme` for `https://op.example.com/projects/acme`). The project must already exist in OpenProject.
3. **OpenProject login to attribute the import to** (e.g. `importer-bot` or `admin`). The user must already exist.

Don't ask for DB credentials yet. The inspect script handles that prompt with `getpass` so the password never lands in your context.

### 2. Probe the target OpenProject DB

Run `scripts/inspect_openproject.py` once to enumerate what exists in the live DB:

```bash
python scripts/inspect_openproject.py --output backlog/.openproject-instance.json
```

The script will prompt interactively for host / port / database / user / password (if not in env). Output is a JSON file listing:

- All `projects` (id, identifier, name)
- All `types` (id, name, is_milestone)
- All `statuses` (id, name, is_default, is_closed)
- All priorities (id, name) — these live in `enumerations` where `type='IssuePriority'`
- All `sprints` for the target project (id, name)
- The `users.id` for the requested author login

Show the user a brief summary so they can sanity-check what was discovered (e.g. "found 4 types: Task, Milestone, Phase, Bug").

If the user's source has terms that don't match any name (e.g. backlog has `type: story`, but OpenProject only has `Task` / `Bug`), produce a `mapping.json` so the user can edit. See `references/mapping_examples.md`.

### 3. Build the import plan (dry-run)

Run the import in dry-run mode (default):

```bash
python scripts/import_backlog.py \
    --source backlog/items/ \
    --instance backlog/.openproject-instance.json \
    --mapping backlog/.openproject-mapping.json \
    --project acme \
    --author importer-bot \
    --state backlog/.openproject-import-state.json \
    --dry-run
```

The script prints:

- For each source item: the resolved OpenProject `type_id`, `status_id`, `priority_id`, `parent_id`, `sprint_id`, plus whether it'll be **INSERT** (new) or **UPDATE** (already in the state file).
- Any items it can't resolve (unmapped type/status/priority/sprint) — these block the run.
- A diff for UPDATE items showing which fields will change.

This is the user's last chance to bail. **Never apply without an explicit "go" from the user after they've reviewed the dry-run output.**

### 4. Apply

When the user confirms, drop the `--dry-run` flag:

```bash
python scripts/import_backlog.py \
    --source backlog/items/ \
    --instance backlog/.openproject-instance.json \
    --mapping backlog/.openproject-mapping.json \
    --project acme \
    --author importer-bot \
    --state backlog/.openproject-import-state.json \
    --apply
```

The script wraps everything in one transaction — either every work_package + its journal lands, or nothing does. On success it updates `backlog/.openproject-import-state.json` with `{external_id: work_package_id}`.

After applying, give the user:
- The count of items inserted and updated.
- A clickable URL: `https://<openproject-host>/projects/<identifier>/work_packages` so they can see the result.
- A note that **search re-indexing, notifications, and webhooks did not fire** — this is direct DB. If their OpenProject uses the search backend, they may need to run `bundle exec rake search_engine:reindex` from the OpenProject pod.

## Reverse sync: pulling OpenProject changes back into markdown

`scripts/sync_from_openproject.py` walks the inverse path. Use it when the team has been updating work_packages in the OpenProject UI (status changes, assignments, sprint planning) and you want those changes reflected in the markdown frontmatter.

The model is **hybrid**: OpenProject owns frontmatter live-execution fields; markdown owns the body. Concretely:

| Layer | Source of truth | Direction |
|---|---|---|
| Markdown body (everything after the closing `---`) | Markdown | docs → OP (via `import_backlog.py`) |
| Frontmatter live-execution fields: `title`, `status`, `priority`, `assignee`, `sprint`, `start_date`, `due_date` | OpenProject | OP → docs (via `sync_from_openproject.py`) |
| Frontmatter engineering metadata: `id`, `type`, `parent`, `estimate`, `discipline`, `labels`, `depends_on`, `touches`, etc. | Markdown | preserved untouched on both sides |

This split lets the OP UI own day-to-day execution state without overwriting the engineering judgement encoded in markdown.

### Running it

```bash
python scripts/sync_from_openproject.py \
    --project pat-de-web \
    --project-root /path/to/repo \
    --dry-run
```

`--project-root` defaults to the current directory. The script expects `docs/.openproject/state.json` (created by `import_backlog.py`) under that root — it uses the `external_id ↔ work_package_id` map to know which markdown file each OP item updates.

Always dry-run first. The output enumerates every field-level change per item, plus two side reports:

- **NEW IN OP** — work_packages with no matching `external_id` in state.json (created via the UI). The script auto-creates a stub markdown file under `docs/tasks/` with frontmatter from OP and an empty body for the human to fill in.
- **DOCS MISSING IN OP** — `external_id`s in state.json whose work_package no longer exists in OP (deleted via the UI). The script reports them; cleanup is manual.

When the user is satisfied, re-run with `--apply`.

### Configuring which fields OP owns

By default the script syncs `title, status, priority, assignee, sprint, start_date, due_date, estimate`. Override per-project via `mapping.json`:

```json
{
  "op_owned_fields": ["status", "priority", "assignee", "sprint"]
}
```

Notably absent from defaults: `story_points`. OpenProject defaults this on insert, so syncing it floods the change report with noise. Add it to `op_owned_fields` once sprint planning starts assigning real points in OP.

### What this does NOT do

- **No description body sync (OP → docs).** Bodies stay docs-owned. If someone edits a description in the OP UI, those edits are not pulled back, and the next forward sync will overwrite them. Tell teammates: don't edit descriptions in the UI; edit the markdown file and run `import_backlog.py`.
- **No automatic schedule.** All syncs are manual. If you want recurring sync, wrap the script in a CI workflow or cron — but only after a few manual runs prove the output is what the team wants.
- **No conflict detection.** If a field changes in both OP and markdown between syncs, the apply step always wins for OP. The diff is logged so the human can see what got overwritten.

### Workflow rules to communicate

After the first reverse sync lands, the team needs to follow:

1. **Edit the body in markdown.** Body changes flow forward via `import_backlog.py`.
2. **Edit live state in the OpenProject UI.** Status/assignee/sprint/dates flow back via `sync_from_openproject.py`.
3. **Don't edit live-state frontmatter directly in markdown** — the next reverse sync overwrites it.
4. **Engineering metadata stays in markdown** (`depends_on`, `touches`, `discipline`, `labels`).
5. **Run reverse sync before forward sync** when you have changes pending in both directions, so the unified state is what gets pushed.

Document these rules somewhere visible in the user's repo (e.g. `docs/.openproject/README.md`) — without them, the team will silently lose work.

## What the source items look like

The skill normalizes everything into this internal schema before passing to the import script:

```json
{
  "items": [
    {
      "external_id": "EPIC-001",
      "type": "Phase",
      "subject": "Multi-tenant organizations",
      "description": "Allow customers to operate as multiple tenants under one platform.",
      "status": "New",
      "priority": "High",
      "story_points": null,
      "estimated_hours": null,
      "start_date": null,
      "due_date": null,
      "sprint": null,
      "parent_external_id": null,
      "assignee_login": null
    },
    {
      "external_id": "STORY-001",
      "type": "Task",
      "subject": "Create an organization",
      "description": "Registered users can create a new organization …",
      "status": "In progress",
      "priority": "High",
      "story_points": 5,
      "sprint": "Sprint 1",
      "parent_external_id": "EPIC-001",
      "assignee_login": "alice"
    }
  ]
}
```

When the source is `backlog/items/` from `agile-backlog-manager`, the import script handles the markdown→JSON conversion automatically. For prose, do the conversion in your reply and write the JSON to a temp file before invoking the script.

## Reading agile-backlog-manager markdown

If you see frontmatter like:

```yaml
id: STORY-001
type: story
parent: EPIC-001
title: Create an organization
status: in-progress
priority: high
estimate: 5
sprint: sprint-1
assignee: alice
```

…the default mapping is:

| Source | OpenProject |
|--------|-------------|
| `id` | `external_id` |
| `type: epic` | `type: Phase` (or `Epic` if your instance has it) |
| `type: story` | `type: Task` (or `User story` if available) |
| `type: task` | `type: Task` |
| `type: subtask` | `type: Task` (parent_id set; OpenProject treats hierarchy via parent) |
| `type: bug` | `type: Bug` |
| `title` | `subject` |
| `status: in-progress` | `status: In progress` |
| `priority: critical` | `priority: Immediate` (or `Highest` — instance-dependent) |
| `priority: high` / `medium` / `low` | priority `High` / `Normal` / `Low` |
| `estimate: 5` | `story_points: 5` |
| `sprint: sprint-1` | `sprint: Sprint 1` (must already exist in OpenProject) |
| `assignee: alice` | `assignee_login: alice` |

OpenProject doesn't have a "subtask" type — depth is expressed via `parent_id` only. So a markdown `task` with `parent: STORY-001` becomes a `Task` work_package whose `parent_id` is the work_package_id of STORY-001.

## When OpenProject doesn't have a matching name

If the user's source uses names that don't exist in OpenProject (e.g. their statuses are `Backlog / Ready / In Progress / Done` but OpenProject has `New / In specification / In progress / Closed`), do **not** silently invent a mapping. Generate a `mapping.json` like this:

```json
{
  "types": {
    "epic": "Phase",
    "story": "Task",
    "bug": "Bug"
  },
  "statuses": {
    "backlog": "New",
    "ready": "New",
    "in-progress": "In progress",
    "done": "Closed"
  },
  "priorities": {
    "critical": "Immediate",
    "high": "High",
    "medium": "Normal",
    "low": "Low"
  }
}
```

Show the user the file, let them edit, then re-run.

## Common pitfalls to avoid

- **Don't write SQL inserts by hand.** Use the bundled script — it handles the journal validity_period exclusion constraint, the parent_id resolution after IDs are known, and the transactional rollback on partial failure.
- **Don't run apply mode before showing the dry-run.** This is direct DB access. The user gets to see and confirm before anything changes.
- **Don't store the password.** The inspect script uses `getpass` and the import script reads it from env (`OPENPROJECT_DB_PASSWORD`) or prompts. Never write it to a file or to your reply.
- **Don't claim the import is "complete" without flagging the limits.** No notifications fire, no webhooks, no search reindex, no Rails validations were checked. State this clearly so the user knows what to do next (typically: run a search reindex if they use the search feature).
- **Don't try to handle custom fields or attachments in the first pass.** They're in scope for a v2. The skill currently maps only the core columns of `work_packages`.
- **Don't run reverse sync (`sync_from_openproject.py`) without first agreeing the field-ownership split with the user.** The default `OP_OWNED_FIELDS` is opinionated. If the user expects markdown to remain authoritative for, say, `priority`, the default sync silently overwrites their docs. Confirm the split, write `op_owned_fields` into `mapping.json`, then run.
- **Don't sync description bodies from OP back to docs.** It's deliberately not implemented — the body sync direction is one-way (docs → OP). If the user asks for it, push back: OP's WYSIWYG editor flattens markdown structure (frontmatter, code blocks, lists) and a round-trip degrades the source over time.

## Operational tips

- If OpenProject is running in Kubernetes locally, port-forward Postgres before running the script:
  ```bash
  kubectl port-forward svc/openproject-postgresql 5432:5432
  ```
  Then point the script at `--host localhost --port 5432`.
- The default Helm chart database name and user are both `openproject`. Password lives in the Helm-generated secret — `kubectl get secret openproject-postgresql -o jsonpath='{.data.postgres-password}' | base64 -d`.
- Always run the script against a **non-production** OpenProject the first time. It's the kind of integration where you really want to see the result before pointing it at the real one.

## Reference files

- `scripts/import_backlog.py` — Forward sync: docs → OpenProject. Inserts/updates work_packages with proper journal snapshots.
- `scripts/inspect_openproject.py` — DB probe; emits the instance JSON consumed by both scripts.
- `scripts/sync_from_openproject.py` — Reverse sync: OpenProject → docs frontmatter. See "Reverse sync" section above.
- `references/schema_notes.md` — How journals + work_package_journals + validity_period work together. Read before debugging an import failure or considering schema-touching changes.
- `references/mapping_examples.md` — Worked examples of `mapping.json` for common naming differences (Jira-style → OpenProject defaults, Scrum-style → Kanban-style, custom statuses).
