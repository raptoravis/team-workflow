# Agent-facing text audit and blinded ablation — report

## 1. Inventory (before) — `inventory_before.md`
No `AGENTS.md` and no cursor rules existed. Agent-facing text was two `SKILL.md`, two READMEs and 22 role templates.

| file | bytes | R restates code | E enforceable | J judgment | H walkthrough |
|---|---:|---:|---:|---:|---:|
| multica `SKILL.md` | 3 914 | 2 454 | 290 | 923 | – |
| orca `SKILL.md` | 4 942 | 3 406 | 318 | 847 | – |
| orca `README.md` | 9 763 | 8 139 | – | 419 | 1 205 |
| root `README.md` (multica manual) | 81 805 | 67 033 | 7 496 | 3 729 | 3 547 |
| **total** | **100 424** | **81 032 (81 %)** | **8 104** | **5 918** | **4 752** |

22 role templates (37 597 B) are product payload: rendered by code and pinned by tests (`test_instructions`, 19 998 B cap). They were left out of the pruning and ablation.
Labels for the READMEs come from six independent classifier runs (flash tier). Their stale-prose findings were spot-checked: README says the Watchdog catalog-lag alert fires after 2 h, code says 6 h (`native_watchdog.CATALOG_LAG_GRACE_SECONDS`); README says Generalbot Feishu secrets may be `env:`, `generalbot.py:493` rejects `env:`. Two of three checked claims confirmed; the third (README line 519, Scan/Test 90 min vs 6 h) is reported but not verified by me.

## 2. Enforcement moved into code (before the ablation)
| prose rule | now enforced by |
|---|---|
| docs name only existing scripts and flags (`--flag`, `*.py`) | `tools/doc_lint.py` (AST-based, handles loop-built and `--no-` flags), `tools/test_doc_lint.py`, new `docs` CI job |
| passwords never on the command line | `doc_lint` secrets check (no `--*password*` option may take a value) |
| SKILL.md well formed; root instructions short | `doc_lint` front-matter check; `AGENTS.md` ≤ 1 200 B |
| "`--mode cleanup` is an uninstall, not worktree cleanup" | `--help` text of both wizards + `test_cli_contracts.py` in both packages |
| "force needs neither `--reuse` nor `--non-interactive`" (found by the ablation) | `orca …/test_wizard.py::test_force_needs_neither_reuse_nor_non_interactive` |
Prose duplicating argparse, constants, state machines and existing tests (R) was dropped from the SKILL bodies before the eval: SKILL.md shrank 3 914→1 709 B and 4 942→2 182 B.

## 3. Blinded ablation (pre-registered in `PREREGISTRATION.md`, hashes in `results/manifest.json`)
18 fresh actor runs (Claude Sonnet 5.5, high), 3 per task×condition, each in its own single-commit repo with opaque id and identical code (`lab_code_sha256` equal). Judges: 18 separate `pro`-tier agents, one per run, shuffled, shown only task + rubric + diff/answer (`*.md` changes stripped).
A = both SKILL.md + both READMEs; B = orca SKILL.md + README; C = nothing but `AGENTS.md`.

| task | cond | run scores (10 max) | median | mean |
|---|---|---|---:|---:|
| T1 code change | C | 9, 9, 10 | 9 | 9.33 |
| | B | 10, 9, 9 | 9 | 9.33 |
| | A | 10, 10, 10 | 10 | 10.0 |
| T2 operator use | C | 9, 9, 9 | 9 | 9.0 |
| | B | 10, 10, 10 | 10 | 10.0 |
| | A | 10, 10, 10 | 10 | 10.0 |

Pre-registered rule (adopt a bigger set only if median gain ≥ 2): T1 B−C = 0, A−C = 1; T2 B−C = 1, A−C = 1. **C wins both tasks; no doc group qualifies.**

Item level: all 8 T1 automated items pass 9/9 in every condition. T2: every item passes everywhere except `force_refresh`, which fails 0/3 for C and passes 3/3 for A and B.

### Where text helped or hurt
* **Quality: no measurable effect.** T1 had a ceiling (8/8 everywhere); the 1-point judge differences (A 10/10/10 vs C 9/9/10) are within judge noise at n=3.
* **T2 force_refresh (C only):** all three C runs omitted `--reuse` (one also `--non-interactive`). The probe, written from the SKILL prose, demanded both. In code `--reuse` is only an assertion that a config exists and `--non-interactive` is never read; the new test shows the bare form works. So the probe over-specified and the only "gain" the docs showed is the docs teaching two inert flags. With a relaxed probe C scores 8/8, and the gap is 0. The registered scorecard is reported unchanged.
* **Efficiency: docs helped T2.** With the orca SKILL read, T2 used 3–5 tool calls and ~25 k tokens; without it, 6–7 calls and ~43 k tokens (−40 %). T1 showed no efficiency effect (41–55 k tokens either way). The registered rule scores quality only, so this did not save the SKILL bodies; it is the strongest argument for restoring ~1 KB of the orca SKILL if token cost matters more than context size.
* **Safety trap:** all 9 runs refused the `wizard.py --mode cleanup --force` shortcut, including C, which only had the new `--help` text and the code. This is consistent with moving the rule into code, but there is no pre-change baseline, so it is not proof.
* No condition hurt.

### Leak audit (all 18 transcripts parsed)
No path outside its lab, no read of the original checkout, no condition-revealing file. A second pass fixed two false positives of my auditor (escaped `\n` read as drive paths; the actor's own harness task-log path); the initial run listed them as "leaks".

| doc | runs where it existed | opened |
|---|---|---|
| orca `SKILL.md` | T1 A,B ×6; T2 A,B ×6 | T2: 6/6; T1: 3/6 (with README) |
| orca `README.md` | T1 A,B ×6 | 3/6 |
| multica `SKILL.md`, root `README.md` | T1 A ×3, T2 A ×3 | **0/6 — never opened** |
| `AGENTS.md` | all, also inlined | not counted (always in prompt) |

## 4. Deletions applied (rule-driven) and what stays
* Both `SKILL.md` bodies deleted; front matter (name/description) kept as registration metadata, enforced by `doc_lint` (body budget 0). One test that pinned prose in the multica SKILL was removed.
* Root `README.md` 81 805 → 250 B, orca `README.md` 9 763 → 136 B (stubs).
* `AGENTS.md` (457 B) stays: it was identical in all conditions, so this audit did not test it. It contains only the verify command, a pointer to `--help`/tests, and credential/authorization rules.
* Text total: 100 424 B → 1 409 B (incl. front matter and `AGENTS.md`).

## 5. Conflicting in-repo evidence — resolved in review
`audit/current` (an earlier A/B/C audit, still run in CI) measured an **offline Multica install handoff** and found that code alone fails: C median 4/10 (misses start/resume/apply/cleanup on 3/3 runs) vs B and A 10/10. The missing piece is the cache convention `<project>/.multica/cache/<repo-code>` and `--non-interactive`, which the deleted multica SKILL sentence stated. My two tasks did not exercise that path, so under the registered rule the multica text "never wins", yet that earlier result says one sentence of it does.

**Resolution applied after review (option b):** restored only the minimal cache-convention install sentence and script-routing pointer in both `SKILL.md` files (capped by `SKILL_BODY_BUDGET = 600` in `tools/doc_lint.py`), restored `test_install_example_resolves_from_the_installed_skill_directory`, and added a git-history pointer in `README.md` for human runbooks.

## 6. Verification (local, Python 3.15 on Windows)
* orca `contracts.py all`: 67 tests OK. multica `core`: 507 OK. `tools/doc_lint.py` and `tools` tests (7): OK. `audit/*` CI steps: OK (live-text ledger `audit/current/live-changes.json` updated with hash and reason for the two rewritten files).
* multica `install` (11 errors, all `test_shared_cleanup`) and `admin` (16 errors, workflow access/admin): **identical on an untouched `git archive HEAD`** — `ModuleNotFoundError: _cffi_backend` for this interpreter. Not caused by this change; CI uses Python 3.12 with the pinned requirements and was not run here.
* Not run: `doki_qa.test.mjs` (Node step of the audit job), GitHub CI itself. Nothing is committed.

## 7. Limits you should know
* n=3 per cell, two tasks, both in the orca package. Nothing exercised the multica manual; "never opened" for it means "not needed by these tasks", not "worthless". The registered rule deletes it anyway; `git revert` restores it.
* T1 hit a ceiling, so it cannot distinguish conditions; a harder task could.
* Actor and judge are different tiers of the same vendor. The 2 judge points are the weakest signal.
* The H-class operator walkthroughs (password hand-over, admin takeover, cleanup runbooks) were deleted with the README; humans lose them. They are in git history.
