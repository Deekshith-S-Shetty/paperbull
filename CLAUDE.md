# PaperBull

A paper-trading platform for Indian equity markets (NSE), built milestone by milestone from `docs/superpowers/specs/2026-09-14-paperbull-design.md`. **The spec is the binding authority** — a plan argues from it, and when they disagree the spec wins.

## Read this first — the owner's dev stack is live and in use

- **Never run `make check` or `make e2e`.** Both depend on the `up` target, which starts the owner's containers.
- **Reading and writing the `paperbull` database is allowed** (owner's ruling, 2026-11-28). Ask first before anything irreversible: dropping or truncating, or a schema migration (`alembic upgrade`/`downgrade`). Do not run `make backfill` unasked; it depends on `up` and takes hours.
- Never flush or write to Redis logical database **0** or **1**. Never touch ports **8000** or **5173**.
- Testcontainers are safe, and are how the tests run.

Safe gate legs, run individually:

```bash
cd backend && uv run ruff check . && uv run ruff format --check . && uv run mypy && uv run pytest
make coverage-domain && make api-types-check && make frontend-check
cd frontend && npx playwright test
```

## Everything else

**Use the `paperbull` skill** (`.claude/skills/paperbull/`). It is built for progressive disclosure — a short entry page that routes to one of five reference files, so you do not need the whole project in context:

| for | read |
|---|---|
| what is built, next, or blocked | `references/phases.md` |
| the rules that bite | `references/constraints.md` |
| where things live | `references/architecture.md` |
| how work is done here | `references/workflow.md` |
| **writing or reviewing tests** | `references/test-discipline.md` |

That last file is the most valuable: across two milestones roughly twenty mutations failed to fire, and **not one was a wrong implementation** — every defect was a test that could not witness what it was written for, and every one looked like a passing test.

## Two conventions

- **Rulings, not silent fixes.** When the spec, the plan and reality disagree, record the decision and what it costs if wrong, in `docs/superpowers/notes/<date>-<milestone>-rulings.md`. The live execution ledger under `.superpowers/sdd/` is git-ignored and does not survive the branch — a ruling not copied out is lost, and the departure it explained then reads as a bug.
- **Milestones merge locally** to `main`. There is no remote.
