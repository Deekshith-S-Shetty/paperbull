# Test discipline: the catalogue of tests that proved nothing

This is the most valuable page in this folder. It exists because of a measured fact about this project:

> Across M3a and M3c, **roughly twenty mutations failed to fire**, and **not one of them was a wrong implementation.** Every single defect was a test that could not witness the thing it was written for — and **every one looked like a passing test.**

A green suite is not evidence. The only evidence is a mutation you watched fail.

---

## The protocol

After your tests pass, break the code and confirm they fail. Three mechanical rules, each earned by real damage:

**1. Restore with `cp`, never `git checkout -- <path>`.** Copy the file to a backup, sabotage, measure, copy back, `cmp` to confirm byte-identical. A `git checkout --` reverts the *whole file* to HEAD and silently destroys any uncommitted edit in flight — including edits elsewhere in the same file. This destroyed real work twice on this project. "Commit before you mutate" is **not** sufficient: it protects the committed state, not the edit in flight.

**2. Assert the match count before believing any result, and confirm the module still imports.** A pattern matching zero lines leaves the code untouched, so the suite stays green and proves nothing — this has happened twice, once because a pattern omitted a trailing comment. A sabotage that fails to *compile* proves nothing either. `grep -c` your pattern first; abort if the count is not what you expect.

**3. A sabotage that does not fire must be reported with its reason, never engineered away.** This is the rule that has actually found things. Every gap recorded below surfaced because a brief said so explicitly. Reshaping a fixture until a mutation fires produces a green table and no knowledge; saying *"this cannot fire, and here is the structural reason"* produces both.

A worked shape:

```bash
F=src/paperbull/research/factors.py
B=/tmp/factors.bak
cp "$F" "$B"
grep -cF 'the exact line' "$F"          # abort unless this is 1
# ...apply the mutation...
uv run python -c "import paperbull.research.factors"   # must import
uv run pytest tests/research -q         # record which NAMED tests fail
cp "$B" "$F" && cmp "$B" "$F"           # byte-identical restore
```

**Name the failing test, not the count.** A count drifts the moment the next test is added; a named assertion does not. Counts survive only where the count *is* the claim.

---

## The catalogue

Six families. When you write a test, ask which of these it could be.

### A. The fixture cannot produce the discriminating input

The code is right, the assertion is right, and the fixture never creates the situation the assertion is about.

- **A mean over a piecewise-uniform stretch.** Turnover held constant within each block meant *narrowing* a lookback window never moved the mean, so a mutation that under-counted the window fired nothing. Any piecewise-uniform fixture is blind to window changes in at least one direction.
- **An unreachable `max()` term.** Every fixture placed the previous close *inside* the session's high-low band, so neither gap term of `max(high-low, |high-prev|, |low-prev|)` ever won. Collapsing the whole formula to the bare span fired nothing — and this one *mattered*, because ATR sizes positions rather than ranking them.
- **A fixture that straddles no boundary.** A name with 3 sessions is below a floor of 15 *and* below 5, so the floor's existence was witnessed while its **value** was free.
- **A field left at its default by every fixture.** Every decline fixture declined a *new* name, so `held` was already `0` and zeroing the lookup was invisible.
- **An affordability refusal masking the behaviour.** A resize test at weight 0.5 cost ₹787,009 against ₹506,545 of cash, so §5.6 declined it and the test passed for the wrong reason. Assert affordability *explicitly* rather than assuming it.

### B. The assertion cannot see the difference

- **An ordering assertion cannot see a scale.** A function returning half the correct volatility passes every ordering test ever written against it. Ordering is right for an *ambiguous composition*; a magnitude needs a literal.
- **`Decimal` equality is value-based.** `Decimal("1250.65") == Decimal("1250.6500")`, so a scale mutation from 4dp to 2dp fired nothing when both fixtures were exactly representable at 2dp.
- **A counted set does not extend.** `len(set(reasons)) == 5` is not "all reasons are distinct", it is "these five are" — and nothing failed when a sixth arrived. Assert the whole mapping, not the count.
- **An assertion that imports the constant under test.** A `252 → 365` mutation fired nothing because the test's expected value moved with the constant. Restate constants as literals in the test file.

### C. Something else produces the same observable

- **The environment produces it incidentally.** On a fresh table Postgres returns rows in insertion order, and `instrument_id` is an identity column assigned in that same order — so "whatever the database returns" and "sorted by `instrument_id`" are *the same order by construction*, and a tie-break test passed by accident. No fixture built from real inserts alone can witness it; the input order has to be controlled directly.
- **A second mechanism produces the same output**, so disabling one changes nothing.
- **A shadowed predicate** — an earlier condition already excluded the case. M3e's champion rule is the worked example: before the owner reversed "never traded → not champion" (M3c Rulings 38/51/53), `nifty50_bh`'s exclusion from every slot was asserted as coming from `BENCHMARK_CODES` — but `has_traded` (`turnover > 0`) independently excluded the same zero-turnover benchmark fixture, so deleting `BENCHMARK_CODES` from the pre-reversal code changed nothing. The exclusion only became load-bearing, and the sabotage only became meaningful, once the reversal (M3e Task 3) removed the shadowing predicate. The implementer proved this structurally before trusting the sabotage: run the mutation against the *old* code first, confirm it stays green for the old reason, then against the new code.
- **The query planner routes around the sabotage.** An index's own column order can incidentally produce the result an explicit `.order_by()` claims to guarantee — removing the `.order_by()` then fires nothing, not because the ordering is unneeded but because one query shape happens to visit rows in that order anyway. Confirm with `EXPLAIN` before concluding the assertion is unwitnessed; the fix is usually a fixture whose rows disagree with the incidental order (varying a second column so the index's sort key and the claimed sort key point different ways), not a weaker claim.

### D. The test never reaches the code

- **A lookback one short of what the function needs.** `risk_adjusted_momentum` needs 253 closes; seed 252 and every score is `None`, every selection is empty, and a *boundary* assertion passes **because an empty list contains neither the 30th name nor the 31st.** This boundary has bitten four times on one plan.

  **Do not generalise it to "N sessions needs N+1 closes" — that rule is false for half the factors, and asserting it was itself one of the four.** It holds where the factor is computed over *returns*, because a return needs two closes: `total_return(c, 252)` and `realised_volatility(c, 252)` each need **253**, and `risk_adjusted_momentum` inherits the larger. It does **not** hold where the factor is fitted over *closes*: `regression_slope_r2(c, sessions=90)` returns a value at **90** and `None` at 89, because a line is fitted through 90 points. **Check the function, not the arithmetic you expect** — measured with a three-point probe at 89/90/91, which costs seconds.
- **A default no call exercises.** Every test passed `sessions=` explicitly, so the *parameter* was witnessed and the **default value** was free. A default is a constant; the same rule applies to it.
- **A fallback witness whose injected failure never reached the code the fallback guards.** M3e Task 11's 08:45 job catches a failed hold-back read, rolls the session back, then reads `portfolios` itself. Its witness patched the read with a function that raised a Python `RuntimeError` *before sending any SQL*, so the job's transaction was never aborted and the fallback's `session.rollback()` had nothing to undo. Deleting the rollback left all 187 target tests green. The realistic failure, a database error inside the read, aborts the asyncpg transaction, and then the fallback's own query fails without the rollback. That is the outage the fallback existed to prevent. **Inject the failure the guard is for, through the same channel:** the fix runs `SELECT 1/0` through the job's own session (M3e Task 12, T12-R1). Ask of every injected fault: *what state does the real fault leave behind, and does mine leave the same?*
- **A structurally unreachable guard.** `if position.entry_date >= day` can never be true, because `_triggers` runs before any position is created that day. No fixture can make the mutation fire — which is a finding, not a failure. (It was kept as a documented backstop with a direct unit test, rather than deleted: removing a guard because the engine cannot *currently* reach it invites the next refactor to reach it.)

### E. The sabotage itself was invalid

- **The pattern matched nothing** — so the code was never changed and "N passed" is no evidence at all.
- **The sabotage did not compile** — a trailing comment swallowed an argument list's comma; the run was a collection error, not a result.
- **The mutation had no target in real data.** Widening an option filter to admit futures fires nothing, because every futures row has a blank option type and so never reaches the accumulator. Report it as no-target and find a mutation that *does* discriminate.
- **The mutation was wider than intended.** Zeroing a lookup that feeds both a record *and* a calculation disables the calculation, so the record's coverage is never tested. Isolate.

### F. A claim that is not an enforcement

The most dangerous family, because the artifact *states* a guarantee.

- **A structural matcher narrower than the idiom it polices.** An AST fence required `ast.Name`, so an unfenced `select(CandleDaily.close)` was invisible — **and that spelling is the house idiom in four other modules.** Sabotage a structural test with the idiom the codebase actually uses, not the one the matcher expects.
- **A tripwire described as live that nothing runs.** A test-file assignment called "a live tripwire for the next person who runs `mypy --strict` over this package's tests" — and nothing ran mypy over tests. (The guarantee turned out to be enforced in `src` anyway; the word "live" was the only overclaim. Measure before believing either the claim *or* its refutation.)
- **A guard that cannot reach the case it was installed for.** M3a left a known understatement in place *because* `_refuse_reweight` was said to make any divergence loud. It compared *weights*; the equal-weight entrants peg weight to a constant; **it could never fire for them.** The guard existed, the ruling was documented, a test asserted it — and the mechanism could not reach the case. This one guarded a published figure.
- **A docstring describing behaviour that has moved.** After a precedence rule was reversed, the method that *creates* the colliding order still described the old rule 200 lines from the new one.

---

## Two heuristics worth more than the list

**"This is currently unreachable" is a reliable marker for "nobody will re-check this."** It was the closing sentence of the stale precedence docstring, and it is why the staleness survived. Every such sentence should be followed by *what will reach it*.

**A figure asserted in a test cannot drift silently; a figure in prose can.** A measurement note had six drifted figures, two of them wrong in the third significant figure *inside a paragraph arguing that something was a proof* — and both supported conclusions that were true anyway, which is exactly why nothing caught them. Meanwhile three figures survived three rounds untouched because a test asserted all three. **Where a number matters, assert it.**
