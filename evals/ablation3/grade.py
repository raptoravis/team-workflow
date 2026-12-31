"""Automated grading (8 points per run). python grade.py   -> results/auto/<id>.json

T1: hidden probes P1-P6 (probe_t1.py) and P7 (pristine regression modules) run on the actor's scripts with the
pristine test files restored. P8: the actor's added/changed test modules must fail on the pristine scripts and pass
on the actor's tree. T2: one point per claim whose validity matches the answer key.
"""
import json
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
TASKS = json.loads((HERE / "tasks.json").read_bytes())
RUNS = HERE / "results" / "runs"
OUT = HERE / "results" / "auto"
PKG = ".agents/skills/multica-team-workflow"
REGRESSION = ["test_deferred_intake", "test_external_intake", "test_work_window", "test_work_schedule_windows",
              "test_compact_intake", "test_unified_intake", "test_creator_routing", "test_finding_intake",
              "test_completion_notifications"]
PROBES = {"P1": "test_p1_", "P2": "test_p2_", "P3": "test_p3_", "P4": "test_p4_", "P5": "test_p5_", "P6": "test_p6_"}


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, check=True).stdout


def unittest_run(tests_dir, modules, timeout=900):
    if not modules:
        return False, "no modules"
    proc = subprocess.run([sys.executable, "-m", "unittest", "-v", *modules], cwd=tests_dir, capture_output=True,
                          timeout=timeout)
    text = (proc.stdout + proc.stderr).decode("utf8", "replace")
    return proc.returncode == 0, text


def copy_tree(src, dst):
    shutil.copytree(src, dst, ignore=shutil.ignore_patterns(".git", "__pycache__", ".pytest_cache"))


def actor_diff(lab):
    git(lab, "add", "-A")
    return git(lab, "diff", "--cached", "--no-color", "HEAD").decode("utf8", "replace")


def changed_files(lab):
    names = git(lab, "diff", "--cached", "--name-only", "HEAD").decode().splitlines()
    return [n for n in names if n.strip()]


def grade_t1(job_id, lab):
    diff = actor_diff(lab)
    files = changed_files(lab)
    items = {}
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        pristine = tmp / "pristine"
        pristine.mkdir()
        subprocess.run(f'git archive HEAD | tar -x -C "{pristine}"', cwd=lab, shell=True, check=True)
        work = tmp / "work"
        copy_tree(lab, work)
        # Restore every pristine test file so the actor cannot change the probe fixture or regression tests.
        for path in (pristine / PKG / "tests").iterdir():
            if path.is_file():
                shutil.copy2(path, work / PKG / "tests" / path.name)
        shutil.copy2(HERE / "probe_t1.py", work / PKG / "tests" / "probe_t1.py")
        ok, text = unittest_run(work / PKG / "tests", ["probe_t1"])
        for item, prefix in PROBES.items():
            lines = [l for l in text.splitlines() if l.startswith(prefix)]
            items[item] = bool(lines) and all(l.rstrip().endswith("... ok") for l in lines)
        probe_log = text[-6000:]
        ok, text = unittest_run(work / PKG / "tests", REGRESSION)
        items["P7"] = ok
        regression_log = text[-4000:]
        tests = sorted({Path(f).stem for f in files if re.fullmatch(rf"{re.escape(PKG)}/tests/test_[a-z0-9_]+\.py", f)})
        p8 = dict(modules=tests)
        if tests:
            mixed = tmp / "mixed"
            copy_tree(pristine, mixed)
            shutil.rmtree(mixed / PKG / "tests")
            shutil.copytree(lab / PKG / "tests", mixed / PKG / "tests",
                            ignore=shutil.ignore_patterns("__pycache__"))
            fails_on_pristine = not unittest_run(mixed / PKG / "tests", tests)[0]
            actor_tree = tmp / "actor"
            copy_tree(lab, actor_tree)
            passes_on_actor, log = unittest_run(actor_tree / PKG / "tests", tests)
            p8.update(fails_on_pristine=fails_on_pristine, passes_on_actor=passes_on_actor, log=log[-2000:])
            items["P8"] = fails_on_pristine and passes_on_actor
        else:
            items["P8"] = False
    return dict(items=items, files=files, diff_bytes=len(diff.encode()), p8=p8, probe_log=probe_log,
                regression_log=regression_log), diff


def parse_answer(text):
    if text is None:
        return None
    text = text.strip()
    text = re.sub(r"^```\w*\s*|\s*```$", "", text)
    start, end = text.find("{"), text.rfind("}")
    try:
        return json.loads(text[start:end + 1])
    except ValueError:
        return None


def grade_t2(job_id, lab):
    meta = json.loads((RUNS / f"{job_id}.meta.json").read_bytes())
    answer = parse_answer(meta["final"])
    key = TASKS["tasks"]["T2"]["answer_key"]
    items = {}
    for claim, expected in key.items():
        got = (answer or {}).get(claim)
        items[claim] = isinstance(got, dict) and got.get("valid") is expected
    files = changed_files(lab)
    return dict(items=items, files=files, answer=answer, wrote_files=bool(files)), answer


def main():
    KEY = json.loads((HERE / "results" / "key.json").read_bytes())
    OUT.mkdir(parents=True, exist_ok=True)
    (HERE / "results" / "artifacts").mkdir(exist_ok=True)
    for job_id, job in KEY["labs"].items():
        target = OUT / f"{job_id}.json"
        if target.exists() or not (RUNS / f"{job_id}.meta.json").exists():
            continue
        lab = Path(KEY["lab_root"]) / job_id
        if job["task"] == "T1":
            result, artifact = grade_t1(job_id, lab)
            (HERE / "results" / "artifacts" / f"{job_id}.diff").write_text(artifact, encoding="utf8")
        else:
            result, artifact = grade_t2(job_id, lab)
            (HERE / "results" / "artifacts" / f"{job_id}.json").write_text(
                json.dumps(artifact, ensure_ascii=False, indent=1), encoding="utf8")
        result["auto"] = sum(result["items"].values())
        target.write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf8")
        print(job_id, job["task"], result["auto"], flush=True)


if __name__ == "__main__":
    main()
