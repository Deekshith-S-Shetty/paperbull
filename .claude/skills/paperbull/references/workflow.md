# Workflow: how work is done here

---

## The shape of a milestone

1. **Pre-flight.** Before planning, *measure the things the plan will assume.* On this project that has repeatedly changed a milestone's shape: M3b turned out to be blocked on data no amount of code could produce, and M3c discovered that no index-constituent membership exists anywhere. Query the table, probe the archive, read the migration.
2. **Plan**, saved to `docs/superpowers/plans/YYYY-MM-DD-<name>.md`, using the `superpowers:writing-plans` skill. A plan argues *from* the spec; both travel together.
3. **Execute** with `superpowers:subagent-driven-development` — a fresh subagent per task, a review after each, a whole-branch review at the end, then one fix wave and a scoped re-review.
4. **Record**, into `docs/superpowers/notes/`: a **ruling log** and usually a **deferred note**.
5. **Merge locally** to `main`. There is no remote; every milestone lands by local merge, never a PR.

### The gate before any merge

Run the legs individually — **never `make check` or `make e2e`**, both depend on `up`. See [constraints.md](constraints.md) for the safe commands. Verify on the *merged* result, not just the branch.

---

## Rulings: the project's memory

When the spec, the plan and reality disagree, the decision is **recorded as a ruling** with its reasoning and *what it costs if wrong* — not resolved silently and not escalated. Rulings are what let a later reader tell a deliberate departure from a mistake.

They go in `docs/superpowers/notes/<date>-<milestone>-rulings.md`. **This matters structurally:** the live execution ledger lives in `.superpowers/sdd/<plan>/progress.md`, which is **git-ignored and does not survive the branch**. If a ruling is not copied into a notes file before the branch is deleted, it is gone — and the departure it explains then reads as a bug.

Writing a ruling log is therefore the **first** step of a milestone's final task, not the last.

A ruling that is later overturned gets a **superseded-by block in place**, pointing forward to the measurement that overturned it. M3a's R1 carries one. Do not quietly delete a ruling that turned out wrong — the retraction is the useful part.

### Four things stop execution and nothing else does

An irreversible or destructive operation; a security-sensitive action; a side effect outside the repo that norms say you ask about first (a merge, a push, a publish); and a plan so broken that every path forward is a guess. Everything else — conflicts, ambiguities, plan defects, a cap you would have asked to exceed — is a **ruling**, recorded and carried on.

---

## What this project has learned about running this process

These are not process decoration; each one was paid for.

**Hand a brief, not a history.** A task's dispatch carries its own requirements, the interfaces it touches, and the global constraints. It does not carry accumulated summaries of prior tasks.

**Verify interfaces against the tree, not against the plan.** Plan text drifts. On M3c a plan's implementation sketch specified a lookback one short of what the function needed, which would have emptied every selection silently — caught because the implementer checked the real signature.

**Give properties and traps, not fixtures.** Four of the controller's prescribed fixtures on M3c were *structurally blind* — they could not witness the property they were written for. What helped was naming the property and the trap (*"a `None` score must mean ineligible, never zero, because a zero sorts to the top of a lowest-volatility ranking"*) and leaving the fixture to whoever had the data in front of them.

**Tell the implementer that a sabotage may not fire, and to report the reason.** This single instruction has found more real gaps than the reviews have.

**Commit before the sabotage round.** It has twice saved a task's work from a rate limit mid-round, and it removes the `git checkout --` hazard entirely rather than relying on discipline to avoid it.

**Check a relayed number before repeating it.** Three figures were passed into the project ledger unverified on M3c, one of them immediately after correcting a different figure for the same reason. The asymmetry to watch: a *mechanism* can be verified from the code in front of you, while a *number* requires going and measuring — and it is easy to treat a reported figure as if it were the former.

**Review the review's own claims.** Reviewers have been wrong here too: one attributed noise to the wrong job, one predicted two test failures where only one was structurally possible, one flagged a units error in a table that turned out correct. Measure before acting on a finding.

**A model is chosen per task.** Transcription and single-file mechanical work take the cheapest tier; integration and judgement take a standard one; architecture, the final whole-branch review, and any task whose *output is a decision* take the most capable. Always specify it explicitly — omitting it inherits the session's model.

---

## Conventions

- **Commit messages** explain *why*, not what. Where a decision was made, the reasoning belongs in the message — these messages are read later as the record of a change's intent.
- **Docstrings carry the rulings.** Several modules here have very long module docstrings arguing for their own decisions. That is deliberate and worth preserving: the alternative is a reader "fixing" something back to a wrong reading the spec appears to support. `trading/corporate_actions.py` and `research/numeric.py` are the models.
- **Deferred notes name a blocker and an owner.** "Deferred" without which milestone owns it is how an item survives indefinitely — three entrants each correctly declined to own one gap before it was explicitly assigned.
- **Tests mirror the source tree** under `backend/tests/`.
