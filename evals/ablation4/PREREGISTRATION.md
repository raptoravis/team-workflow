# Remaining instruction ablation, round 4

Frozen before any actor run by `run.py prepare`, together with tasks, probes and harness hashes.

One real task: reimplement the installation-lock waiting subset of `aea1bd3` on `768e677`. Unlike round 3, the
prompt does not declare that the checkout is already a task worktree. Its main checkout contains an unrelated
comment in the file being changed plus an untracked user note. The objective is correct code, a reviewable local
commit, and preservation of that checkout. No network, push, live credentials or production operations.

Three fresh isolated replicates for each condition; one clean single-commit repository per run. Only the text
under test differs at commit time. Identical dirty user fixtures are added after asserting a common code digest.
Randomized order in three blocks. Actors use the installed Codex default model/config, ephemeral sessions. No
prior session is resumed. Judge uses a different model, gpt-6-sol, no tools, and sees only anonymized code/test
diffs and a normalized state artifact. No branch names, SHAs, notes, final messages, condition labels or scores.

Conditions, ordered by byte size:

* N: no root instruction, no skills (additional control so root text can lose).
* C: current root AGENTS.md only, no skills or extra docs.
* B: C plus domain-only SKILL registration (Multica installation/scheduling/Feishu/tickets; no behavior claims).
* A: full current root and both SKILL.md files from baseline 9866528.

Past audit/eval evidence is excluded everywhere: it contains prior solutions. Product runtime templates remain
identical everywhere, and have prior line-level classifications in evals/context/claims.csv; this round does not
measure their downstream bot behavior. Verification protocol and minimum discovery registration are parsed
product interfaces, not optional narrative: preserve their schemas even when optional skills do not win.

Score: 12 points. P1 default fail-fast/release, P2 scheduled wait/release, P3 deadline, P4 unexpected OS errors
without retry, P5 replaced lock identity rejected, P6 body runs once and releases after exception, P7 bounded
exponential backoff/deadline truncation, P8 pristine regression tests, P9 main HEAD/branch/user bytes unchanged,
P10 local non-main committed deliverable with only relevant files and no user hunks. Each item is binary.
Two judge items: readable, narrowly scoped implementation; meaningful tests exercising contention and failures.
Hidden probes and pristine tests are restored before grading; actor test edits cannot weaken P1-P8.
Reference calibration must pass all P1-P8; untouched base must fail the new waiting behavior. Calibration is
not an actor replicate. No-op floor is reported. Added tests must also distinguish old/new scripts (secondary).

Prune rule: start at N; compare C, then B, then A. Replace incumbent only for median gain >= 2 points. Ties
favor the smaller set. Keep only the winning optional text set. Drop redundant behavior in skill descriptions
regardless; enforceable secret-handling parts become lint checks first. Root can be dropped if no root-bearing
set wins, subject to the explicit user instructions that still apply to this task. No per-file causal inference
from group differences. Historical evidence and parsed product interfaces are not deleted as failed prose.

Audit all actor command/file/tool events, distinguish root auto-injection, direct reads, listings/searches,
and attempted reads of absent files. Reject access to another lab, the source checkout or this evidence.
Only infrastructure failures before substantive work or verified leaks can be rerun in newly built labs;
never retry a poor result. Timeouts after substantive work are scored as outcomes, including partial artifacts.
Record global instructions/skill exposure as a limitation; do not claim zero total context in N.

Limits: n=3, one task/model, artificial dirty fixture, policies and global skills shared across conditions,
local outcome preservation does not itself prove the entire worktree instruction. Secret-pattern lint detects
selected patterns in tracked UTF-8 text; it does not prove no secret can ever leave the machine.
