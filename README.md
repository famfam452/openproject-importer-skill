# openproject-importer

A [Claude Code skill](https://docs.claude.com/en/docs/claude-code/skills) that imports work items (tasks, stories, epics, milestones, summary tasks, bugs, subtasks) into a self-hosted [OpenProject](https://www.openproject.org/) PostgreSQL database. Inserts `work_packages` plus the matching `journals` + `work_package_journals` snapshots so the activity tab and audit trail behave correctly — this is *not* just `INSERT INTO work_packages`.

Designed to pair with [agile-backlog-manager](https://github.com/famfam452/agile-backlog-manager-skill): plan your backlog as markdown locally, then push it into OpenProject when you're ready to share with a team.

## Why direct DB?

OpenProject has a REST API ([`/api/v3/work_packages`](https://www.openproject.org/docs/api/)) that's the safer path for most use cases. Use the API when you need:
- Rails validations to run (workflow rules, required custom fields)
- Notifications, webhooks, search reindex to fire automatically
- A secure remote interface (you don't want to expose Postgres on the network)

This skill exists for the case where you specifically need direct DB access — bulk seeding, working around an API limit, or maintaining strict control over the timing of journal versions. It does the journal-handling boilerplate correctly so you don't have to.

## What it does

- Reads work items from any of:
  - `agile-backlog-manager` markdown (`backlog/items/*.md` with YAML frontmatter)
  - JSON in the import schema (see `SKILL.md`)
  - Plain prose (Claude converts to JSON inline)
- Asks for DB connection details interactively (host, port, db, user, password) — password never lands on disk.
- Probes the live OpenProject DB to enumerate `types`, `statuses`, `priorities`, `sprints`, `users`, then resolves source names to OpenProject IDs.
- Inserts `work_packages` plus the journal + work_package_journals snapshot per item.
- Updates the journal `validity_period` correctly so the exclusion constraint stays satisfied.
- Tracks imported IDs in a sidecar file so re-runs UPDATE in place (writing a new journal version) instead of duplicating.
- Always shows a dry-run plan before committing. Apply step is wrapped in a single transaction.

## What it does NOT do (limits of direct DB)

- **No notifications, webhooks, or search reindex** — these run in the Rails app, not in the DB. After a bulk import, run `bundle exec rake search_engine:reindex` from inside an OpenProject pod if you use the search feature.
- **No Rails validations** — workflow rules ("Status X can only transition to Y") are enforced in app code. The skill resolves names against your live instance, but won't catch e.g. an illegal status transition.
- **No `work_package_hierarchies` updates** — the closure-table-style ancestor cache is maintained by Rails callbacks. After a bulk import, run `bundle exec rails runner "WorkPackage.find_each(&:save!)"` to rebuild it.
- **No custom field values, attachments, or watchers** in v1. Add them via the UI or extend the script.

## Install

```bash
mkdir -p ~/.claude/skills
cd ~/.claude/skills
git clone https://github.com/famfam452/openproject-importer-skill.git openproject-importer

# DB driver + YAML parser
pip install --user psycopg2-binary pyyaml
```

## Try it

In Claude Code, with a backlog directory ready:

> "Push the backlog under `backlog/items/` into our OpenProject project `acme`. Use the `importer-bot` user as the author. Show me a dry-run first."

The skill will walk you through:
1. Probing the OpenProject DB (asks for host/port/db/user/password interactively).
2. Resolving names against the live instance.
3. A dry-run plan listing every INSERT and UPDATE.
4. A confirmation step before committing.
5. The post-import notice about reindex / hierarchies.

## Manual usage (without Claude)

You can also use the bundled scripts directly:

```bash
# 1. Probe the DB
python scripts/inspect_openproject.py \
    --output backlog/.openproject-instance.json \
    --project acme \
    --author importer-bot

# 2. Dry-run the import
python scripts/import_backlog.py \
    --source backlog/items/ \
    --instance backlog/.openproject-instance.json \
    --project acme \
    --author importer-bot \
    --state backlog/.openproject-import-state.json \
    --dry-run

# 3. Apply
python scripts/import_backlog.py \
    --source backlog/items/ \
    --instance backlog/.openproject-instance.json \
    --project acme \
    --author importer-bot \
    --state backlog/.openproject-import-state.json \
    --apply
```

## Layout

- **[`SKILL.md`](./SKILL.md)** — main entrypoint. Describes the four-phase flow (gather → probe → dry-run → apply), the source schema, name-mapping behavior, and pitfalls.
- **[`scripts/inspect_openproject.py`](./scripts/inspect_openproject.py)** — read-only DB probe. Emits a JSON file the import script consumes. Asks for credentials via env vars or `getpass`.
- **[`scripts/import_backlog.py`](./scripts/import_backlog.py)** — main import. Single-transaction insert/update with proper journal handling. Dry-run by default; `--apply` to commit.
- **[`references/schema_notes.md`](./references/schema_notes.md)** — what each table does, how `validity_period` works, NOT NULL surprises, why `lock_version` matters, what direct DB skips. Read before debugging.
- **[`references/mapping_examples.md`](./references/mapping_examples.md)** — worked examples of `mapping.json` for common naming differences (custom types, Kanban statuses, P0/P1 priorities, etc.).

## Operational tips

- **OpenProject in Kubernetes locally**: port-forward Postgres before running:
  ```bash
  kubectl port-forward svc/openproject-postgresql 5432:5432
  ```
  Then `--host localhost --port 5432`.
- **Helm-installed OpenProject**: the default DB user is `openproject`; password is in the Helm-generated secret:
  ```bash
  kubectl get secret openproject-postgresql -o jsonpath='{.data.postgres-password}' | base64 -d
  ```
- **Always run against a non-prod OpenProject the first time.** The dry-run plus single-transaction commit make recovery feasible, but a successful import is hard to undo cleanly without restoring from backup.

## License

MIT — see SKILL.md for the canonical instructions.
