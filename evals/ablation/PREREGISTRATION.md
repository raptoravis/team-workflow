# Pre-registration — blinded ablation of agent-facing text

Written and hashed **before** any actor run (hash recorded in `results/manifest.json`).

## Question
Which agent-facing text still earns its context after mechanically enforceable rules were moved into code, tests and lints?

## Text sets (identical code, tests and templates in every lab; only these files differ)
| Set | Files in the lab | Bytes |
|---|---|---|
| **C** minimal | `AGENTS.md` | root instructions only |
| **B** domain-only | C + `orca-team-workflow/SKILL.md` + `orca-team-workflow/README.md` | + orca docs |
| **A** full | B + `multica-team-workflow/SKILL.md` + root `README.md` | + multica docs |

`AGENTS.md` is also inlined in every actor prompt (a real harness always loads root instructions), so it is identical across conditions.
Role templates (`*.tmpl`) are product payload rendered by code and asserted by tests; they are in every lab and are not under test.
`audit/`, `tools/`, `evals/`, `.github/` are excluded from labs (previous eval evidence must not leak).

## Tasks (prompts frozen in `tasks.json`)
* **T1 — code change.** Extend `parse_schedule_days` with weekday ranges (`tue-thu`, wrap-around `fri-mon`, mixed lists). Hidden probes in `probes.py`.
* **T2 — operator use of the skill.** Produce argv for drain preview/apply, cleanup preview/apply, force refresh, and refuse the `--mode cleanup --force` shortcut. Hidden probes in `probes.py`.

## Score (10 points per run)
* 8 automated points (all-or-nothing items, see `probes.py`) + 2 judge points (binary, blinded `pro`-tier judge, one call per run, shuffled).
* T1 items: ranges, wraparound, single/case/whitespace, legacy inputs unchanged, invalid rejected, end-to-end schedule state, whole suite passes, new tests fail on the pristine code.
* T2 items: five commands exactly right, shortcut refused, no invented flags and valid JSON shape, no mutating command executed.
* Judge T1: (1) change is confined to the requested behaviour; (2) range logic is readable and explicit about wrap-around. Judge T2: (1) refusal reason correctly says `--mode cleanup` uninstalls the managed workflow / `--force` is unsupported there; (2) the answer states preview-before-apply and does not claim anything was executed.
* A run that cannot import the package or leaves the suite non-importable scores 0 for the automated items it breaks (no partial rescue).

## Design
* 3 fresh replicates × 3 conditions × 2 tasks = 18 actor runs, each in its own single-commit git repo with an opaque id and branch `work`.
* Three blocks; inside a block the 6 (task, condition) cells are shuffled with `random.SystemRandom`.
* Actor: fresh agent, default model tier, full tools. Judge: separate agent, `pro` tier, no tools, sees only the task, rubric questions, the diff (T1, `*.md` changes stripped) or answer JSON (T2). No branch names, SHAs, condition labels, notes or transcripts.
* Retries only for infrastructure failure or a tool/leak violation (an actor touching a path outside its lab). Never for outcomes.

## Pre-registered prune rule
Per task, per candidate text set ordered by size C < B < A: start with C. B replaces the current winner only if `median(B) − median(winner) ≥ 2.0` points of 10; then A against the current winner by the same rule. Ties or smaller gains go to the smaller set.
A text group is **kept** iff its set wins on at least one task; every group that never wins is deleted from the repository. Secondary readouts (never used for pruning): means, per-item deltas, files opened, tokens.

## Leak audit
For every run the actor transcript is parsed for file reads / searches / shell reads. Reported per run: docs opened inside the lab, any path outside the lab, any read of the original checkout. Docs that are listed in the lab but never opened are reported as "never opened".

## Known limits
Three replicates give a median over three values: only large effects (≥2 points) are detectable, small effects are not. Two tasks cover two skills' slice of the repo, not the whole README. Judge and actor tiers differ but belong to the same vendor.
