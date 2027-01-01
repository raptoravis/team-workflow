"""Index original declarations by Git blob, line and clause. --show prints the clauses on demand."""
import ast
import csv
import hashlib
import io
import json
from pathlib import Path
import re
import subprocess
import sys
import tarfile

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
BASE = json.loads((HERE / "plan.json").read_bytes())["base"]
PKG = ".agents/skills/multica-team-workflow/"
TEXT = re.compile(r"(?i)\.(mdx?|mdc|tmpl|rst|adoc|html?|cursorrules)$|(^|/)\.cursor/rules/")
# One group per nonempty template line, one letter per clause, in source order.
# R restatement, E enforceable, J judgment. Targets are suites for investigation,
# not assertions that tests can enforce every contextual decision.
TEMPLATES = {
    "git-identity": ("native_verify", "JEJ"),
    "issue-workspace": ("issue_workspace", "EE RE EE"),
    "native-worker": ("admission", "EJE R E EJJR EERJ"),
    "multica-devbot-fixer": ("dev_trial", "EJ EJJ EEEEEE JJJJJJ EJ REEEJJ JE E JJE"),
    "multica-dispatchbot-coordinator": ("native_dispatch", "E R"),
    "multica-explorebot-coordinator": ("unified_intake", "E RJ"),
    "multica-issuebot-intake": ("manual_intake",
        "EJ EJE JJ JRJ JRJJ E ERJJ E RREEJR EREE J"),
    "multica-qabot-runner": ("qa_bug_source",
        "EJ EE JEE EEJJ JJEJ JE EEJ REJE JJ E REEJJ J EJJJJJJ JE EJ E E J E ER E"),
    "multica-reviewbot-reviewer": ("review", "EJ EE EEEE J JJJ JJE"),
    "multica-scanbot-catalog": ("feature_catalog", "E EE E E JEEE E E E E E"),
    "multica-testbot-suite": ("testbot", "E EEEE E E RRJ E E E E"),
    "multica-verifybot-gatekeeper": ("native_verify", "EJ E EJJ E E E E EE EEJE EEE JJ E"),
}
# Reader manuals. Named commands and links are checked separately by doc_lint.
GUIDES = {
    "README.md": ("doc_lint", {3:"RRRR", 15:"EJRR", 18:"E", 21:"RJERE", 25:"RRRJR", 27:"RRRE", 31:"RJEE", 33:"RRR"}),
    "docs/README.md": ("doc_lint", {3:"RE", 11:"RR", 13:"RREJ"}),
    "docs/operations.md": ("work_window", {3:"REJ", 7:"RRREE", 14:"JRRRREEEJ",
        18:"RJRE", 24:"JJEER", 28:"RJ", 35:"REEER"}),
    "docs/rsi-guide.md": ("project_rsi", {3:"RRRE", 7:"REREJE", 14:"JJ",
        16:"RERREERJJR", 20:"REE", 29:"EERRJ"}),
    "docs/setup.md": ("wizard", {3:"RREE", 7:"EJRE", 9:"RRJ", 15:"JREJE", 17:"ER", 19:"REJ",
        23:"ERERER", 29:"REER", 33:"RREJR",
        37:"JRE",39:"E",50:"EEEEE",67:"EJJ",69:"EEERJ"}),
    "docs/workflow.md": ("work_handoff", {3:"RRE",7:"RJRR",9:"RREE",13:"EEJE",15:"REEE",17:"EREEEJR",
        19:"EJEJJ",23:"JJJJ",25:"JEEE",29:"RRREJ"}),
    "docs/yunxing-onboarding.md": ("operator", {3:"JRJRRR",7:"JJJJ",9:"JJJR",18:"JERJ",20:"JJJ",22:"JR",32:"JEJ",
        36:"JJJ",40:"JRERE",42:"R",51:"RJERRJ",53:"JJRE",57:"JRE",65:"RJJJ",69:"JRR",72:"E",
        75:"JEEE",77:"JJJ",81:"EREERJ"}),
}
# Prompt factories, including prompts in Python, beyond the file extensions.
INLINE = {
    "instructions": ("instructions", "template worker_template general_instructions qa_catalog_identity "
        "cli_qa_instructions doki_qa_instructions doki_qa_guide _publisher_commands RECOVERY_POLICY "
        "CREDENTIAL_POLICY HANDOFF_HINT RESOLUTION_HINT _WEB_DEPLOY _RUNTIME _CHECK _CONTEXT"),
    "baseline_regression": ("baseline_regression", "POLICY"),
    "differential": ("optimization", "POLICY FORMAT"),
    "native_contract": ("instructions", "PERFORMANCE_PROMPT PERFORMANCE_INTAKE PERFORMANCE_HINT"),
    "native_dispatch": ("native_dispatch", "REFACTOR_LENSES CLI_WORKFLOW_REFACTOR_LENSES SWEEP_CHECKLIST "
        "_build_sweep_session_description _build_refactor_session_description _build_qa_session_description "
        "_create_explore_intake_carrier _collect_probe_drafts"),
    "native_verify": ("native_verify", "FAILURE_PROTOCOL"),
    "work_handoff": ("work_handoff", "guidance"),
    "project_rsi_worker": ("project_rsi_cases", "instructions project_guidance"),
    "project_rsi_setup": ("project_rsi", ""),
    "general_patrol_setup": ("generalbot", ""),
    "qa_paths": ("qa_paths", "worker_policy catalog_policy QA_RESUME"),
    "setup_workflow": ("native", "verify_git_instructions"),
    "verify_skill": ("verify_skill", "_create_guide_text _maintain_guide_text"),
    "playwright_agents": ("testbot", "playwright_loop_guide"),
    "watchdog_setup": ("watchdog_setup", "watchdog_instructions watchdog_prompt"),
    "native_autopilots": ("native", "dev_prompt qa_prompt qa_handoff_prompt"),
}


def clauses(line):
    line = line.strip()
    if not line or not line.strip(" |-:{}[]") or line.startswith(chr(96)*3):
        return []
    if line.startswith(("python ", "git ", "multica ", "MTW_")):
        return [line]
    return [m.strip() for m in re.findall(r"(?:\x60[^\x60]*\x60|[^。！？；;\x60]|\x60)+[。！？；;]?", line)
            if m.strip()]


def prompt_lines(text, bindings):
    lines = set()
    tokens = bindings.split()
    for n in ast.walk(ast.parse(text)):
        if (isinstance(n, ast.FunctionDef) and n.name in tokens
            or isinstance(n, ast.Assign) and any(isinstance(x, ast.Name) and x.id in tokens+["instructions"] for x in n.targets)
            or isinstance(n, ast.keyword) and n.arg in ("instructions", "prompt")):
            for child in ast.walk(n):
                if isinstance(child, ast.Constant) and isinstance(child.value, str):
                    lines.update(range(child.lineno, child.end_lineno+1))
    return lines


def tag(text, kind):
    if kind == "archive":
        if re.search("限制|难以|不能证明|无法|噪声|判断|局限|可能|uncertain|caveat|judg|recommend|plausible", text, re.I):
            return "J"
        return "E" if re.search("必须|门槛|阈值|禁止|shall|must|threshold|margin", text, re.I) else "R"
    if kind == "catalog":
        return "R" if '"change":' in text else "J" if re.search("判断|分析|人工|合理|建议", text) else "E"
    if re.search(r"审查|优先|复现|原因|判断|收益|疑点|证据不足|真实|必要|确认|核实|风险|独立验收|脱敏|不明|安全|授权|酌情|业务决|最小|人工|根因|建议|附近|质量", text):
        return "J"
    if re.search(r"MTW_|__\w+__|--[a-z]|ticket|claim\.|mtw[:_]|不允许|禁止|必须|仅允许|拒绝|限定|校验|不得|不超过|须|至少|JSON|TICKET|SHA|\.py\b|\.json|git ", text):
        return "E"
    return "R" if re.search("返回|字段|默认|缺省|自动|提供|格式|代表|支持|由.*负责|等于|包含|^format|^name:", text) else "J"


def classify(name, text, kind):
    path = Path(name)
    lines = text.splitlines()
    templates = None
    if kind == "runtime":
        target, groups = TEMPLATES[path.stem]
        templates = groups.split()
        assert len(templates) == len(lines), name
    elif kind == "inline":
        target, bindings = INLINE[path.stem]
        selected = prompt_lines(text, bindings)
    elif kind == "human":
        target, manual = GUIDES[name]
    else:
        target = {"archive": "evidence", "catalog": "feature_catalog", "fixture": "qa_paths",
                  "discovery": "doc_lint", "protocol": "sandbox_harness"}[kind]
    for n, line in enumerate(lines, 1):
        if kind == "inline" and (n not in selected or not re.search(
                r"[\u4e00-\u9fff]|MTW_|--[a-z]|[a-zA-Z]{3,} [a-zA-Z]{3,} [a-zA-Z]{3,}", line)):
            continue
        if kind == "catalog" and not re.search(r'"(focus|change|precondition|evidence|expected|steps|name|description|purpose)"\s*:', line):
            continue
        parts = clauses(line)
        if not parts:
            continue
        ref = target
        if templates:
            marks = templates[n-1]
            if "dev_checks.py" in line or "dispatch_runtime.py" in line:
                ref = "handoff_contract"
            if path.stem == "multica-issuebot-intake" and n in (6, 7, 10):
                ref = "unified_intake"
            if path.stem == "multica-qabot-runner" and n in (10, 11):
                ref = "feature_catalog"
            if "清单模式=" in line:
                ref = "node_refresh"
        elif kind == "human":
            marks = manual.get(n)
            if name == "docs/operations.md" and n >= 16:
                ref = "cleanup_worktrees" if n >= 26 else "native_dispatch"
            if name == "docs/setup.md" and n >= 37:
                ref = "project_qa"
            if name == "docs/rsi-guide.md" and n >= 18:
                ref = "rsi"
            if marks is None:
                marks = ("R" if line.startswith("#") else "J" if ref == "operator" else "E")*len(parts)
        elif kind == "discovery" and n == 3:
            marks = "ERJEE"
            assert len(parts) == 4
            prefix, command = parts.pop().split(" ", 1)
            parts.extend((prefix, command))
        elif kind in ("protocol", "discovery"):
            marks = "E"*len(parts)
        else:
            marks = "".join(tag(part, kind) for part in parts)
        assert len(marks) == len(parts), (name, n, marks, parts)
        for i, (part, mark) in enumerate(zip(parts, marks), 1):
            if kind == "discovery" and n == 3:
                ref = ["doc_lint", "work_schedule_windows", "work_schedule_windows", "native_dispatch", "instructions"][i-1]
            yield (name, n, i, mark, ref, part)


def scope(name):
    if TEXT.search(name):
        if name.startswith(("evals/", "audit/")):
            return "archive"
        if name.startswith(".mtw/verify/"):
            return "protocol"
        if name.endswith("SKILL.md"):
            return "discovery"
        return "runtime" if name.endswith(".tmpl") else "human"
    if name.startswith(PKG+"scripts/") and Path(name).stem in INLINE:
        return "inline"
    if name.startswith(".mtw/features/") and name.endswith(".json"):
        return "catalog"
    if name.endswith("/fixtures/target/.mtw/qa/handbook.json"):
        return "fixture"


def generate():
    summary = [["file","scope","before_bytes","after_bytes","R","E","J","before_sha256"]]
    claims = [["file","line","clause","class","suite_or_context"]]
    package = [["file","before_bytes","after_bytes"]]
    raw = subprocess.check_output(["git", "-c", "core.autocrlf=false", "archive", BASE], cwd=ROOT)
    with tarfile.open(fileobj=io.BytesIO(raw)) as archive:
        for entry in archive:
            if not entry.isfile():
                continue
            name = entry.name
            kind = scope(name)
            skill_file = name.startswith((PKG, ".mtw/verify/"))
            if not kind and not skill_file:
                continue
            data = archive.extractfile(entry).read()
            after = ROOT/name
            size = length(after)
            if skill_file:
                package.append([name, len(data), size])
            if not kind:
                continue
            labels = []
            for *fields, part in classify(name, data.decode(), kind):
                claims.append(fields)
                labels.append(fields[3])
                if "--show" in sys.argv:
                    print(*fields, part, sep="\t")
            summary.append([name, kind, len(data), size, *(labels.count(k) for k in "REJ"), hashlib.sha256(data).hexdigest()])
    known = {r[0] for r in package}
    names = subprocess.check_output(["git", "ls-files", "-co", "--exclude-standard", "-z",
                                     "--", PKG, ".mtw/verify/"], cwd=ROOT).decode().split("\0")
    for name in sorted(set(names) - known - {""}):
        package.append([name, 0, length(ROOT / name)])
    if "--show" not in sys.argv:
        for name, rows in (("inventory", summary), ("claims", claims), ("skill-files", package)):
            with (HERE/(name+".csv")).open("w", encoding="utf8", newline="") as stream:
                csv.writer(stream, lineterminator="\n").writerows(rows)
        print(len(summary)-1, "sources,", len(claims)-1, "clauses,", len(package)-1, "package files")


def length(path):
    if not path.is_file():
        return 0
    data = path.read_bytes()
    return len(data if b"\0" in data else data.replace(b"\r\n", b"\n"))


if __name__ == "__main__":
    generate()
