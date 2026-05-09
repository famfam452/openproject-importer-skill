# OpenProject Schema Notes

Read this when:
- An import fails with a constraint violation and you need to understand which table is unhappy.
- You're considering changes to the import script's transaction or field set.
- You need to extend the skill (custom fields, attachments, watchers, etc.).

## The four tables that matter

A single work package "exists" across four tables in OpenProject:

| Table | Role |
|-------|------|
| `work_packages` | The live row. One row per ticket. App reads/writes here for normal CRUD. |
| `journals` | The audit-log header. One row per change. Has `validity_period` defining when this version was current. |
| `work_package_journals` | The snapshot. Mirrors `work_packages` columns, frozen at the moment of the change. |
| `customizable_journals` | Per-journal custom-field values. One row per (journal, custom_field) pair. |

A freshly-imported work_package needs at minimum: 1 row in `work_packages`, 1 row in `journals` (version=1), 1 row in `work_package_journals` (the initial snapshot). If you want custom fields to show in the activity tab, add `customizable_journals` rows linked to that journal.

## Relationships

```
work_packages.id ──────────┐
                           │
                           ▼
journals.journable_id ─── (journable_type='WorkPackage')
journals.data_id ────────► work_package_journals.id  (data_type='Journal::WorkPackageJournal')
journals.id ──────────────► customizable_journals.journal_id  (one row per custom_field)
```

The journal is the "header"; `data_id` points to the row holding the snapshot of that version. OpenProject uses single-table-inheritance-by-pointer here so journals on other journable types (messages, news, meetings, etc.) point at their own respective `*_journals` tables.

## The `validity_period` exclusion constraint

`journals` has this:

```sql
CONSTRAINT non_overlapping_journals_validity_periods
  EXCLUDE USING gist (
    journable_id WITH =,
    journable_type WITH =,
    validity_period WITH &&
  ) DEFERRABLE
```

Translation: two rows for the same `(journable_type, journable_id)` cannot have overlapping `validity_period` ranges. Each version of a work package owns a distinct slice of time on its number line.

To insert a new version when one is already open:

1. Close the currently-open journal: set its upper bound to `NOW()`.
2. Insert a new journal with `tstzrange(NOW(), NULL, '[)')` (open-ended upper bound).

The half-open `[)` form means `[t, NULL)` (active now) and `[t, t)` (closed at the same instant a new one opens) don't conflict. Postgres treats `NOW()` (a.k.a. `transaction_timestamp()`) as a single value within a transaction, so close + open within one transaction land cleanly without race.

The constraint is `DEFERRABLE` — useful if you ever need to do batch updates inside a transaction that briefly overlap before being normalized. For our use case we don't defer.

## Required fields with surprising NOT NULLs

A few `NOT NULL` columns that aren't obvious from `work_packages`:

- `work_packages.author_id` — required. Always set to the import user's id.
- `work_packages.status_id` — required. Resolve from name; fall back to default status.
- `work_package_journals.priority_id` — **required, even though `work_packages.priority_id` is nullable**. So always resolve a priority for every item.
- `work_package_journals.author_id` — required (same source as `work_packages`).
- `work_package_journals.subject` — required.
- `journals.user_id` — required (the user who made the change). For imports, same as author.

`work_package_journals.ignore_non_working_days` is `NOT NULL` (no default). Always set it explicitly.

## Why `lock_version` matters

`work_packages.lock_version` is Rails' optimistic-concurrency token. New rows start at 0; every UPDATE bumps it by 1. If you UPDATE without bumping, future Rails-app updates may overwrite each other unexpectedly. The import script bumps `lock_version + 1` on every UPDATE.

## Hierarchy via `parent_id`

OpenProject expresses Epic → Story → Task → Subtask through `work_packages.parent_id` only. There's no separate "subtask" type. Hierarchy depth is unlimited, but practical depth ≤ 3 keeps the UI usable. The tree is materialized in `work_package_hierarchies` (closure-table-style ancestor/descendant rows) which Rails maintains via callbacks. **Direct DB inserts will not populate that table.**

This is one of the limits of direct-DB imports. If you rely on `work_package_hierarchies` (e.g., for the "all descendants" filter), run a Rails console rake task after the import:

```bash
bundle exec rails runner "WorkPackage.find_each(&:save!)"
```

…which forces every work package through the Rails save lifecycle once and rebuilds derived tables. (This does also rebuild `derived_estimated_hours` and similar fields.)

## Search reindex

OpenProject uses pg_search by default (or Elasticsearch if configured). Direct INSERTs don't update either index. After a bulk import:

```bash
bundle exec rake search_engine:reindex
```

Run this from inside an OpenProject worker pod / container, not from the importer machine.

## Custom fields (out of scope for v1)

If items in your source carry attributes that map to OpenProject custom fields, you need:

1. Look up `custom_fields.id` by name (and `field_format` to know how to encode the value).
2. Insert a row in `custom_values` (live value) and **also** in `customizable_journals` (snapshot for the activity tab).
3. The `custom_values` row is keyed by `customized_type='WorkPackage'`, `customized_id=<wp_id>`, `custom_field_id=<cf_id>`.

Encoding rules differ by `field_format`:
- `string`, `text`, `int`, `float`, `bool`, `date` — value stored as a string.
- `list` — value is the integer id of a row in `custom_options`.
- `user`, `version` — value is the integer id of the referenced object.

The current import script intentionally skips custom fields. If you extend it, do so in a separate code path so the core flow stays simple.

## Members and permissions

A user must be a member of the project (with at least the "View work packages" permission) to see the work_packages they're assigned to or created. The import script does **not** add members — it assumes the project's existing membership covers the author + all assignees referenced. If you import work packages assigned to users who aren't members, those users won't see them in their dashboard until added via the OpenProject UI.
