# Mapping Examples

The default mapping (in `scripts/import_backlog.py`) translates `agile-backlog-manager` markdown frontmatter to typical OpenProject default names. When your OpenProject instance has been customized — different status names, custom types, non-default priorities — drop a `mapping.json` next to the backlog and pass `--mapping path/to/mapping.json` to override.

## File shape

```json
{
  "types":      { "<source>": "<openproject-name>", ... },
  "statuses":   { "<source>": "<openproject-name>", ... },
  "priorities": { "<source>": "<openproject-name>", ... }
}
```

Source keys are matched **case-insensitively** against the source frontmatter `type:`, `status:`, `priority:`. Target values are the exact OpenProject name (case-sensitive in OpenProject, but the resolver is case-insensitive on lookup).

## Default mapping (built in)

```json
{
  "types": {
    "epic": "Phase",
    "story": "Task",
    "task": "Task",
    "subtask": "Task",
    "bug": "Bug",
    "milestone": "Milestone"
  },
  "statuses": {
    "backlog": "New",
    "ready": "New",
    "in-progress": "In progress",
    "in_progress": "In progress",
    "blocked": "On hold",
    "done": "Closed",
    "archived": "Closed"
  },
  "priorities": {
    "critical": "Immediate",
    "high": "High",
    "medium": "Normal",
    "normal": "Normal",
    "low": "Low"
  }
}
```

You can override a subset — anything you don't list keeps the default.

## Example 1: OpenProject with a "User story" type

If your instance has a dedicated `User story` type (instead of mapping `story → Task`):

```json
{
  "types": {
    "story": "User story"
  }
}
```

## Example 2: Kanban-style statuses

A team using `Backlog / In Progress / Review / Done`:

```json
{
  "statuses": {
    "backlog": "Backlog",
    "ready": "Backlog",
    "in-progress": "In Progress",
    "blocked": "Backlog",
    "done": "Done"
  }
}
```

(`ready` → `Backlog` because there's no separate "Ready" column.)

## Example 3: Different priority scheme

OpenProject's defaults use `Low / Normal / High / Immediate`. Some instances use `P0 / P1 / P2 / P3`:

```json
{
  "priorities": {
    "critical": "P0",
    "high": "P1",
    "medium": "P2",
    "low": "P3"
  }
}
```

## Example 4: When OpenProject has no "Phase" type

A newly-installed OpenProject without the Phase plugin has only `Task / Milestone / Bug`. Map epics to Tasks (with no parent) and let the hierarchy do the rest:

```json
{
  "types": {
    "epic": "Task"
  }
}
```

The epic becomes a top-level Task; its child stories become Tasks with `parent_id` pointing at it. Visually similar to what Phase would have given you.

## Example 5: Sprints with custom names

The resolver auto-translates `sprint-1` → `Sprint 1`. If your sprints are named differently — e.g. `Iteration-15-Q1` — set the source frontmatter to the exact name:

```yaml
sprint: "Iteration-15-Q1"
```

…and ensure that exact sprint name exists in OpenProject (visible via `inspect_openproject.py` output). The resolver matches case-insensitively.

## Generating a mapping interactively

If you don't know what your OpenProject has, run:

```bash
python scripts/inspect_openproject.py --output instance.json --project acme --author importer-bot
```

The summary it prints lists every type / status / priority / sprint name that exists. Copy the relevant ones into a `mapping.json` and re-run the import.

## When the resolver can't find a match

The resolver falls back in this order:

1. Exact match on `mapping.json` value.
2. Exact match on the source value (treated as the OpenProject name directly).
3. The instance's default — `is_default=true` for status/priority, `is_standard=true` for types.

If even the fallback fails (e.g., your OpenProject has zero priorities, which would be unusual), the import script raises a `ValueError` with the failing item's external_id and bails — nothing gets inserted. Fix the mapping or the OpenProject instance and re-run.
