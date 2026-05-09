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

## Operational tips

- If OpenProject is running in Kubernetes locally, port-forward Postgres before running the script:
  ```bash
  kubectl port-forward svc/openproject-postgresql 5432:5432
  ```
  Then point the script at `--host localhost --port 5432`.
- The default Helm chart database name and user are both `openproject`. Password lives in the Helm-generated secret — `kubectl get secret openproject-postgresql -o jsonpath='{.data.postgres-password}' | base64 -d`.
- Always run the script against a **non-production** OpenProject the first time. It's the kind of integration where you really want to see the result before pointing it at the real one.

## Reference files

- `references/schema_notes.md` — How journals + work_package_journals + validity_period work together. Read before debugging an import failure or considering schema-touching changes.
- `references/mapping_examples.md` — Worked examples of `mapping.json` for common naming differences (Jira-style → OpenProject defaults, Scrum-style → Kanban-style, custom statuses).
