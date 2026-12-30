---
name: verify-team-workflow
description: 离线验证 Multica 工作流。
---

## Launch
python .mtw/verify/scripts/sandbox_harness.py check --sandbox-dir "$SANDBOX_DIR" --evidence-dir "$EVIDENCE_DIR"
## Doctor
cmd_doctor
## Drive
cmd_drive(all)
## Evidence
$EVIDENCE_DIR/verify-summary.json
## Cleanup
cmd_cleanup
