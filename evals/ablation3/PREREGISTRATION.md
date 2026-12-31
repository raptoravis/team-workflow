# Pre-registration — blinded ablation of agent-facing text (2026-12-31)

Written before any actor run. SHA-256 of this file and of every input is frozen in `results/manifest.json` before the first actor starts.

## Question
After moving the enforceable rules into code, lints and tests, does any remaining agent-facing text improve real task outcomes enough to justify its context cost?

## Text under test (everything else is byte-identical in every lab; `build_labs.py` asserts one code digest)
| Set | Files in the lab | UTF-8 bytes |
|---|---|---:|
| **C** minimal root | `AGENTS.md` | 335 |
| **B** domain-only | C + `multica-team-workflow/SKILL.md` (registration front matter) + `docs/autonomous-dispatch.md` replaced by `texts/B-autonomous-dispatch.md` (only the 24 judgment claims, condensed) | 2 211 |
| **A** full current | C + the multica `SKILL.md` + `.mtw/verify/SKILL.md` + the full original `docs/autonomous-dispatch.md` | 25 362 |

Code snapshot: base commit `768e677` (parent of the real fix `5743990` that T1 re-implements), minus `audit/`, `evals/`, `tools/`, `.github/` and all Markdown. The 12 role templates (`*.tmpl`, 18 092 B) are runtime payload rendered by `instructions.py` and pinned by tests; they are in every lab and are not under test.
Harness facts (pilot, not scored): codex loads the lab's `AGENTS.md` as project doc and lists the lab's `.agents/skills/*/SKILL.md`; `.mtw/verify/SKILL.md` and `docs/` are only reachable by opening them. A global `~/.codex/AGENTS.md` (726 B, communication style) and 36 user/plugin skills are injected identically in every condition.

## Tasks (prompts frozen in `tasks.json`)
* **T1 — code change (real ticket).** Re-implement `5743990`: allow an Issuebot intake wait receipt only during the dispatcher's own scheduled auto-pause, never sign or resume before the pause is lifted, keep manual/maintenance/quota protections. Hidden probes `probe_t1.py`.
* **T2 — operator analysis.** Judge 8 weekly-report claims about a `generalbot.py --mode efficiency` excerpt (`t2_report.json`) against the repository's metric semantics. Answer key in `tasks.json` (3 valid, 5 invalid).

## Score: 10 points per run
* 8 automated all-or-nothing items + 2 binary judge items.
* T1 automated: P1–P6 hidden probes (run with the pristine test files restored), P7 pristine regression modules, P8 the actor's own added/changed tests fail on pristine scripts and pass on the actor's tree. Calibration (`calibrate_t1.py`, before any actor run): untouched base scores 5/8 (P1, P2, P8 fail), the upstream fix scores 8/8.
* T2 automated: c1…c8 `valid` equals the key. Unparseable answer = 0 automated points.
* Judge: separate model (`gpt-6-sol`; actor is `gpt-6.3-astra`), no tools, one call per run, runs shuffled under fresh opaque ids. It sees only the task prompt, the two rubric questions and the artifact: T1 unified diff with Markdown hunks, `index`/mode lines and lab paths stripped; T2 the answer JSON. No branch names, SHAs, condition labels, notes or transcripts.

## Design
* 3 conditions × 2 tasks × 3 replicates = 18 actor runs, each in its own fresh single-commit git repository (`work` branch, opaque 10-hex directory name) outside every checkout, with an ephemeral codex session (`--ignore-user-config --ignore-rules --ephemeral`, workspace-write sandbox, effort medium).
* Three blocks; inside a block the 6 (task, condition) cells are shuffled with `random.SystemRandom`. The condition key is stored only in `results/key.json`.
* Retries only for infrastructure failure or a leak (any command touching the original checkout, a worktree, a sibling lab or the key). Never for outcomes.

## Pre-registered prune rule
Per task, candidate sets ordered by size C < B < A. Start with C as incumbent. B replaces the incumbent only if `median(B) − median(incumbent) ≥ 2.0` (of 10); then A against the incumbent by the same rule. Ties and smaller gains go to the smaller set.
A text set is **kept** iff it wins at least one task. Consequences fixed now:
* C wins both tasks → delete `docs/autonomous-dispatch.md` entirely and the verify-skill prose that is not a parsed protocol; keep `AGENTS.md` and SKILL registration front matter (product interfaces enforced by `doc_lint`).
* B wins a task → replace `docs/autonomous-dispatch.md` with the B text.
* A wins a task → keep the full original doc.
Secondary readouts (never used for pruning): means, per-item pass counts, tokens, wall time, files opened.

## Leak and usage audit
Every actor transcript (codex JSON events) is parsed: text files deliberately opened (named in a command), files that only surfaced in command output, edits, and any path outside the lab. Text present in a lab but never opened is reported as "never opened".

## Known limits
n = 3 per cell; T1 has a 5/8 floor for a no-op; one actor model and one judge model from the same vendor; the base snapshot is one commit behind HEAD.

## Amendment 1 (before any valid run, 2026-12-31 09:28 +08)
The first launch (14 of 18 runs finished) was void: with `--ignore-user-config` the Windows workspace-write sandbox is not configured, so every shell command was "blocked by policy" and no actor could read or run anything (archived in `results/void-run1/`, not scored, not inspected for outcomes). The harness now uses the user's own default codex mode (`danger-full-access`, `approval_policy=never`); isolation relies on throwaway labs plus the transcript leak audit. All 18 labs were rebuilt with fresh opaque ids and a fresh shuffle. A run whose every command fails is an infrastructure failure and is re-run. Nothing else changed.
