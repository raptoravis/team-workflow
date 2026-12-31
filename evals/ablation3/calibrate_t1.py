"""Calibrate the T1 grader before any actor run: the pristine base must fail the discriminating items and the
real upstream fix (5743990, scripts + tests) must score 8/8.  python calibrate_t1.py"""
import json
import subprocess
import tempfile
from pathlib import Path

import grade

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
FIX = "5743990ed56677fdcb69bc818bc31bb2ebdbe2f0"


def lab_from_base(root):
    root.mkdir()
    subprocess.run(f'git -C "{REPO}" archive {grade.TASKS["base"]} {grade.PKG} | tar -x -C "{root}"', shell=True, check=True)
    for cmd in (["init", "-q", "-b", "work"], ["add", "-A"],
                ["-c", "user.name=Lab", "-c", "user.email=lab@localhost", "commit", "-qm", "Snapshot"]):
        subprocess.run(["git", *cmd], cwd=root, check=True)


def main():
    out = {}
    with tempfile.TemporaryDirectory() as tmp:
        pristine = Path(tmp) / "pristine"
        lab_from_base(pristine)
        out["pristine"] = grade.grade_t1("pristine", pristine)[0]["items"]
        fixed = Path(tmp) / "fixed"
        lab_from_base(fixed)
        for rel in ("scripts/deferred_intake.py", "scripts/general_followup.py", "scripts/generalbot.py",
                    "tests/test_deferred_intake.py"):
            data = subprocess.check_output(["git", "-C", str(REPO), "show", f"{FIX}:{grade.PKG}/{rel}"])
            (fixed / grade.PKG / rel).write_bytes(data)
        out["upstream_fix"] = grade.grade_t1("fixed", fixed)[0]["items"]
    print(json.dumps(out, indent=1))
    assert all(out["upstream_fix"].values()), "the reference solution must score 8/8"
    assert not out["pristine"]["P1"] and not out["pristine"]["P2"] and not out["pristine"]["P8"]


if __name__ == "__main__":
    main()
