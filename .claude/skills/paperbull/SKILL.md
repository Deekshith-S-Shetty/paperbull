---
name: paperbull
description: Use when working on the PaperBull paper-trading platform in this repository — understanding the project, picking up or planning a milestone (M3b, M3c, M3d, M4, M5, M6), implementing any phase of docs/superpowers/specs/2026-09-14-paperbull-design.md, or reviewing work on it. Routes to the right reference file instead of requiring the whole project in context.
---

# PaperBull

A paper-trading platform for Indian equity markets (NSE). Built milestone by milestone from a single binding spec, with a plan per milestone and a ruling log recording why the code departs from its plan.

**The spec is the authority:** `docs/superpowers/specs/2026-09-14-paperbull-design.md`. A plan argues *from* the spec; when they disagree the spec wins. Its §10 defines the milestones.

**You do not need to read this whole project.** Read this page, then the one or two reference files your task actually needs.

---

## Read this before you run anything

**The owner's development stack is live and in use.** Breaking it is the one mistake here with consequences outside the repo:

- **Never run `make check` or `make e2e`.** Both depend on `up`, which starts the owner's containers.
- **Reading and writing the `paperbull` database is allowed** (owner's ruling, 2026-11-28). Ask first before dropping, truncating or migrating it.
- Never flush or write to Redis logical database **0 or 1**. Never touch ports **8000** or **5173**.
- Testcontainers are safe, and are how the tests run.

The full list, with the gate commands that *are* safe, is in [references/constraints.md](references/constraints.md).

---

## Where to start, by what you are doing

| Your task | Read |
|---|---|
| "What is built, what is next, what is blocked" | [references/phases.md](references/phases.md) |
| Planning or implementing a milestone | [references/phases.md](references/phases.md) + [references/workflow.md](references/workflow.md) |
| Writing or reviewing code | [references/constraints.md](references/constraints.md) + [references/architecture.md](references/architecture.md) |
| Writing or reviewing **tests** | [references/test-discipline.md](references/test-discipline.md) — the most valuable file here |
| Finding where something lives | [references/architecture.md](references/architecture.md) |
| Understanding a past decision | `docs/superpowers/notes/<date>-<milestone>-rulings.md` |

---

## State at a glance

Verified 2026-12-13. **Re-derive rather than trust this table** — `git log --oneline -15` and `ls docs/superpowers/notes/` are the current truth.

| milestone | state |
|---|---|
| M0 Foundations | merged |
| M1 Market data (M1a, M1b) | merged |
| M2 Paper trading (M2a–M2e) | merged |
| **M3a** Strategy interface, point-in-time data, costed backtester | **merged** |
| **M3c** Arena entrants + champion rule | **merged** 2026-11-25 (fast-forward to `53e8d5d`). Its multi-year real-data figures were contaminated by the ISIN-successions defect below; see phases.md |
| **M3b** Market Mood Score | **merged** 2026-12-03 (fast-forward to `ba3e50c`). Migration `0021` applied, nightly job live, scored from 2022-01-03. Every fold since 2022 weights VIX alone. See phases.md |
| **ISIN successions** (price continuity across a listing's ISIN change) | **merged** 2026-12-09 (fast-forward to `5448dfa`). Both live flags on since 2026-12-08 06:53 IST. See phases.md |
| **M3e** model portfolios + Arena leaderboard | **complete on branch `m3e-model-portfolios-leaderboard`, 2026-12-13; not yet merged.** Migration `0023` applied, the backtest cycle and the first champion evaluation have run for real (7 strategies, 13 backtests, 6 champion rows in `paperbull`). **Launch (O5) has not run** — 0 `kind='model'` portfolios exist, and the dev-stack containers lack `vectorbt`. See phases.md and the README's Arena section for the exact launch runbook |
| M3d Recommendations | not started; **next and unblocked** — M3b and M3c are both merged, and M3e's champion rule (which it must read, including a cash-sitting champion) is done even though M3e itself has not merged |
| M4 ML models · M5 Sentiment · M6 AI explanations | not started |

Two things an incoming session gets wrong if nobody says them:

1. **M3 was split into M3a–M3d** because §10 lists its scope in an unbuildable order — §6.2's mood weights are "fitted in the walk-forward backtest", so the backtester has to exist first.
2. **The ten-year backfill has run (finished 2026-11-25), so real figures are now obtainable.** The tests still run on deterministic fixtures, deliberately. A figure from real data is a *measurement*, reported with the query that produced it, never a test's evidence. The depth of each series is in `references/phases.md`.

---

## How work is done here

Milestone → plan in `docs/superpowers/plans/` → executed task-by-task with a fresh subagent per task and a review after each → ruling log and deferred note in `docs/superpowers/notes/` → merged **locally** to `main` (there is no remote).

Two conventions worth knowing immediately:

- **Rulings.** When the spec, the plan and reality disagree, the decision is recorded as a ruling with its reasoning and what it costs if wrong — not fixed silently. The ruling logs are the project's memory; the live execution ledger is git-ignored and deleted.
- **Sabotage discipline.** A test is not trusted until the code it covers has been broken and the test has been watched to fail. This has found more real defects on this project than the reviews have. [references/test-discipline.md](references/test-discipline.md) has the catalogue of ways it goes wrong.

Detail in [references/workflow.md](references/workflow.md).

---

## Starting a session on this project

**Keep the prompt short.** `CLAUDE.md` loads automatically and this skill routes from there, so a prompt that re-explains the project wastes the context the work needs. Name the goal and the stopping condition; nothing else.

**To continue an in-progress milestone:**

```
Continue <milestone> on branch <branch>. Use the paperbull skill.
Run the next task with subagent-driven-development, review after each,
and stop before merging — the merge decision is mine.
```

**To plan and build a new milestone:**

```
Plan and build <milestone> for PaperBull. Use the paperbull skill.
Read references/phases.md first — some milestones are blocked on data
rather than code, and the pre-flight comes before the plan.
Stop before merging.
```

**To review or audit without changing anything:**

```
Review <what> in PaperBull. Use the paperbull skill, and read
references/test-discipline.md before judging any test.
Read-only: do not modify files.
```

### Always include the stopping condition

**"Stop before merging"** — or whatever the real boundary is. Merging to `main` is the owner's decision, and a session told only "build M3d" will reasonably carry on through it. The four things that stop execution on this project are listed in [references/workflow.md](references/workflow.md); everything else is a ruling, recorded and carried on, which is what makes these sessions able to run unattended for long stretches.

### What not to put in the prompt

- **Project background.** It is in these files, verified, and the prompt version will be a paraphrase that drifts.
- **Test counts, coverage figures, row counts.** They go stale between the prompt being written and the session running. The gate commands produce the current ones.
- **Task state.** For an in-progress milestone the ledger is authoritative; for a finished one, `git log` and the notes are. A prompt asserting "Tasks 1–6 are done" is a claim that can be wrong, and `references/phases.md` tells the session how to check.

---

## Keeping these files honest

These are reference pages, not a changelog. Update them when a fact changes, and prefer a command over a figure:

- **A milestone merges or changes state** → update `phases.md`'s table and its "what's next".
- **A new binding constraint is ruled** → add it to `constraints.md`.
- **A new package or module appears** → add it to `architecture.md`.
- **A new way a test failed to witness its property** → add it to `test-discipline.md`'s catalogue. That file earns its keep by growing.

**Do not put test counts, coverage percentages or row counts in prose here.** This project has repeatedly shipped stale figures in documentation while the tests that assert the same facts stayed correct. Where a number matters, give the command that produces it.
