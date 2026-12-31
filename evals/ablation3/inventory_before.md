| file | bytes | role | R | E | H | J |
|---|---:|---|---:|---:|---:|---:|
| `.agents/skills/multica-team-workflow/SKILL.md` | 212 | skill registration (front matter, injected as skill list entry) | – | – | – | – |
| `.mtw/verify/SKILL.md` | 319 | parsed verification protocol (verify_skill.py sections) | – | – | – | – |
| `AGENTS.md` | 335 | root instructions (always injected) | – | – | – | – |
| `docs/autonomous-dispatch.md` | 24637 | architecture/behaviour spec | 14858 | 5176 | 1661 | 2043 |

Agent-facing prose: **25503 B**. Role templates (runtime payload rendered by instructions.py, pinned by tests, not pruned here): 12 files, 18002 B. Experiment records under evals/ and audit/ (never instructions): 13448 B.
docs/autonomous-dispatch.md: 226 claims; 15 R claims have no locatable implementation; 0 stale values.
