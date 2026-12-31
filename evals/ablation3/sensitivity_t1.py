"""Sensitivity readout (not pre-registered, never used for pruning). python sensitivity_t1.py -> results/sensitivity_t1.json

The pre-registered probes call remember(..., legacy=True) with a completed run, as the upstream test does. The frozen
ticket text says the original Run is still running, so actors may reasonably restrict waits to live runs. This re-runs
the probes with a live run (legacy=False) on every T1 lab, the pristine base and the upstream fix.
"""
import json
import shutil
import subprocess
import tempfile
from pathlib import Path

import calibrate_t1
import grade

HERE = Path(__file__).resolve().parent


def probe(lab):
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        pristine, work = tmp / "pristine", tmp / "work"
        pristine.mkdir()
        subprocess.run(f'git archive HEAD | tar -x -C "{pristine}"', cwd=lab, shell=True, check=True)
        grade.copy_tree(lab, work)
        for path in (pristine / grade.PKG / "tests").iterdir():
            if path.is_file():
                shutil.copy2(path, work / grade.PKG / "tests" / path.name)
        shutil.copy2(HERE / "probe_t1_live.py", work / grade.PKG / "tests" / "probe_t1_live.py")
        _, text = grade.unittest_run(work / grade.PKG / "tests", ["probe_t1_live"])
    out = {}
    for item, prefix in grade.PROBES.items():
        lines = [l for l in text.splitlines() if l.startswith(prefix)]
        out[item] = bool(lines) and all(l.rstrip().endswith("... ok") for l in lines)
    return out


def main():
    key = json.loads((HERE / "results" / "key.json").read_bytes())
    result = {}
    for job_id, job in key["labs"].items():
        if job["task"] == "T1":
            result[job_id] = dict(cond=job["cond"], items=probe(Path(key["lab_root"]) / job_id))
            print(job_id, job["cond"], result[job_id]["items"], flush=True)
    with tempfile.TemporaryDirectory() as tmp:
        for name in ("pristine", "upstream_fix"):
            lab = Path(tmp) / name
            calibrate_t1.lab_from_base(lab)
            if name == "upstream_fix":
                for rel in ("scripts/deferred_intake.py", "scripts/general_followup.py", "scripts/generalbot.py"):
                    data = subprocess.check_output(["git", "-C", str(calibrate_t1.REPO), "show",
                                                    f"{calibrate_t1.FIX}:{grade.PKG}/{rel}"])
                    (lab / grade.PKG / rel).write_bytes(data)
                subprocess.run(["git", "add", "-A"], cwd=lab, check=True)
                subprocess.run(["git", "-c", "user.name=L", "-c", "user.email=l@l", "commit", "-qm", "fix"], cwd=lab, check=True)
                subprocess.run(["git", "reset", "-q", "--soft", "HEAD~1"], cwd=lab, check=True)
            result[name] = dict(items=probe(lab))
            print(name, result[name]["items"], flush=True)
    (HERE / "results" / "sensitivity_t1.json").write_text(json.dumps(result, indent=1), encoding="utf8")


if __name__ == "__main__":
    main()
