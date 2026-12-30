"""Index pre-prune claims by original line and clause. Run with --show to retrieve source text."""
import ast
import csv
import io
import json
import re
import subprocess
import sys
import tarfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
BASE = json.loads((HERE / "plan.json").read_bytes())["base"]
DOC = re.compile(r"(?i)(\.mdx?$|\.mdc$|\.tmpl$|\.cursorrules$|(^|/)\.cursor/rules/|\.rst$)")
INLINE = {
    "instructions": ("instructions", "template worker_template general_instructions qa_catalog_identity "
                     "cli_qa_instructions doki_qa_instructions RECOVERY_POLICY CREDENTIAL_POLICY"),
    "baseline_regression": ("baseline_regression", "POLICY"),
    "differential": ("baseline_regression", "POLICY FORMAT"),
    "native_contract": ("instructions", "PERFORMANCE_PROMPT PERFORMANCE_INTAKE PERFORMANCE_HINT"),
    "native_dispatch": ("native_dispatch", "REFACTOR_LENSES"),
    "project_rsi_worker": ("project_rsi_cases", "instructions"),
    "project_rsi_setup": ("project_rsi", ""),
    "general_patrol_setup": ("generalbot", ""),
    "qa_paths": ("qa_paths", "worker_policy catalog_policy QA_RESUME"),
    "setup_workflow": ("native", "verify_git_instructions"),
    "verify_skill": ("verify_skill", "_create_guide_text _maintain_guide_text"),
    "playwright_agents": ("testbot", "playwright_loop_guide"),
    "watchdog_setup": ("watchdog_setup", "watchdog_instructions watchdog_prompt"),
    "native_autopilots": ("native", "dev_prompt qa_prompt qa_handoff_prompt"),
}


def prompt_lines(name, raw):
    bindings = INLINE[Path(name).stem][1].split()
    selected = set()
    for node in ast.walk(ast.parse(raw.decode())):
        if ((isinstance(node, ast.FunctionDef) and node.name in bindings)
                or (isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id in bindings + ["instructions"]
                                                         for t in node.targets))
                or (isinstance(node, ast.keyword) and node.arg in ("instructions", "prompt"))):
            selected.update(range(node.lineno, node.end_lineno + 1))
    for i, line in enumerate(raw.decode().splitlines(), 1):
        if i in selected and re.search(r"[一-鿿]|MTW_|[a-zA-Z]{3,} [a-zA-Z]{3,} [a-zA-Z]{3,}", line):
            yield i, line.strip().strip('"')
# Section boundaries in BASE. Values refer to contract suites, not proof of each individual assertion.
MANUAL = {
    1: "native", 81: "native_dispatch", 140: "issue_views", 144: "bot_avatars",
    164: "creator_routing", 172: "issue_workspace", 184: "external_intake", 190: "baseline_regression",
    200: "optimization", 206: "priority", 225: "dispatch_balance", 237: "native",
    266: "native_verify", 272: "generalbot", 285: "project_rsi_cases", 313: "project_rsi",
    342: "project_rsi_testcase", 352: "local_tools", 372: "isolated_qa", 406: "project_rsi_retest",
    435: "project_rsi_learning", 449: "native", 471: "native_dispatch", 487: "ci_policy",
    491: "native_verify", 495: "doki_story", 508: "cleanup", 512: "cleanup_worktrees",
    526: "doki_story", 542: "work_window", 605: "human_blocked", 611: "pr_merge",
    613: "human_blocked", 617: "native_dispatch", 622: "project_rsi_cases", 624: "feishu_notify",
    628: "general_control", 643: "feishu_notify", 734: "password_gate", 752: "wizard",
    789: "workflow_access", 799: "contract_runner",
}


def section(n, boundaries):
    return boundaries[max(k for k in boundaries if k <= n)]


def classify(path, n, text):
    """R implementation/record, E checkable constraint, J operational judgment."""
    if path.startswith("evals/"):
        return ("J" if re.search("limit|judg|noise|argu|plausible|recommend|could|resolution|should", text, re.I)
                else "R"), "evals/ablation"
    if path == "AGENTS.md":
        if n == 1:
            return ("J" if "中文" in text else "R"), "root"
        if n == 4 and "命令行" in text:
            return "E", "doc_lint"
        if n == 2:
            return "R", "contract_runner"
        if n == 3 and "改测试" in text:
            return "J", "review"
        return "J", "root"
    if path.endswith("SKILL.md"):
        if n <= 4:
            return "E", "verify_skill" if path.startswith(".mtw") else "doc_lint"
        if path.startswith(".mtw"):
            if n == 47 and "短路径" in text:
                return "J", "sandbox_harness"
            return ("E" if n in (8, 12, 15, 18, 27, 30, 34, 37, 47, 50, 57, 63, 66)
                    else "R"), "sandbox_harness" if n not in (50, 53) else "contract_runner"
        if "问复用" in text or "授权" in text or "本人" in text or "提示安装" in text:
            return "J", "operator"
        return ("E" if n in (6, 10) else "R"), "instructions" if n != 12 else "password_gate"
    if path.endswith((".tmpl", ".py")):
        if text.startswith("MTW_") or "__CONFIG__" in text or "__IDENTITY__" in text:
            return "E", "instructions"
        target = next((v for k, v in {
            "devbot": "dev_trial", "reviewbot": "review", "qabot": "qa_bug_source",
            "issuebot": "unified_intake", "testbot": "testbot", "scanbot": "feature_catalog",
            "verifybot": "native_verify", "coordinator": "native_dispatch",
            "issue-workspace": "issue_workspace", "native-worker": "admission",
        }.items() if k in path), "instructions")
        if path.endswith(".py"):
            target = INLINE[Path(path).stem][0]
            if re.search("diagnosed\\||prevention|自动修复|MTW_NATIVE_|JSON 为|包含 ticket", text):
                return "R", target
        if re.search("疑点|优先|审查|收益|复现|判断|歧义|业务|禁止|证据不足|拆单|验收条件|缺陷|确认|核实需求|复核|查重|兼容|实测|身份不明|泄露|冲突|精简|性能|必要|授权|不得|只读|脱敏", text):
            return "J", target
        if re.search(r"__\w+__|--\w|TICKET|mtw[:_]|git |SHA|Run|UUID|[0-9]+ 个", text):
            return "E", target
        return "J", target
    if "/avatars/" in path:
        return ("J" if n == 1 or "风格" in text else "R"), "avatar_palettes"
    if path == "README.md":
        target = section(n, {1: "contract_runner", 7: "project_rsi", 13: "stage2_acceptance",
                             23: "rsi", 29: "sandbox_harness"})
    elif path.endswith("rsi-guide.md"):
        target = section(n, {1: "rsi", 55: "native_health", 61: "generalbot", 77: "work_window",
                             84: "rsi", 123: "work_window", 143: "general_control", 151: "cleanup_worktrees",
                             160: "feishu_notify", 168: "rsi_autopilot", 204: "rsi", 245: "feature_catalog",
                             249: "contract_runner", 260: "wizard", 314: "native_health", 322: "rsi"})
        if 84 <= n <= 118 or 143 <= n <= 150 or 232 <= n <= 244 or 248 <= n <= 252:
            return "J", target
    elif path.endswith("onboarding.md"):
        if n < 99 or 119 <= n <= 140:
            return "J", "external desktop and operator"
        target = "wizard" if n < 142 else "feishu_notify"
    else:
        target = section(n, MANUAL)
        if 172 <= n <= 183 or n in (3, 5, 11, 13, 14, 15, 16, 20, 21, 202, 204, 607, 630, 632, 750, 794):
            return "J", target
    if re.search("建议|推荐|请勿|请先|最好|自行|谨慎|拿不准|按需选择|请由|仅供|请对照|记得|确认无误|不当作指令|视情况|业务决定|优先考虑|不要把|避免误|务必", text):
        return "J", target
    if re.search("严禁|不得|不允许|不能|必须|禁止|仅允许|不接受|拒绝|须|校验失败|不超过|缺失即|只允许|不写入|不覆盖|不自动|不重试|不删除|无权|仅在|才可|才会|才允许|不会|先预览", text):
        return "E", target
    return "R", target


def clauses(line):
    # Keep punctuation inside code spans and shell snippets intact.
    if line.strip().startswith(("python ", "git ", "multica ", "MTW_")):
        yield line
        return
    for match in re.finditer(r"(?:" + chr(96) + "[^" + chr(96) + "]*" + chr(96)
                             + r"|[^。！？；;\x60]|\x60)+[。！？；;]?", line):
        if match[0].strip():
            yield match[0].strip()


def sources():
    raw = subprocess.check_output(["git", "archive", BASE], cwd=ROOT)
    with tarfile.open(fileobj=io.BytesIO(raw)) as archive:
        for entry in archive:
            if entry.isfile() and (DOC.search(entry.name) or ("/scripts/" in entry.name
                    and entry.name.endswith(".py") and Path(entry.name).stem in INLINE)):
                yield entry.name, archive.extractfile(entry).read().replace(b"\r\n", b"\n")


def main():
    show = "--show" in sys.argv
    inventory = [["file", "bytes_before", "bytes_after", "R", "E", "J", "scope"]]
    claims = [["file", "line", "part", "class", "related_suite_or_context"]]
    skill_files = [["file", "bytes_before"]]
    for row in subprocess.check_output(["git", "ls-tree", "-rl", BASE, "--", ".agents/skills", ".mtw/verify"],
                                       cwd=ROOT).decode().splitlines():
        meta, path = row.split("\t", 1)
        skill_files.append([path, int(meta.split()[-1])])
    for name, raw in sources():
        file = ROOT / name
        size = len(file.read_bytes().replace(b"\r\n", b"\n")) if file.exists() else 0
        scope = "archive" if name.startswith("evals/") else "runtime" if name.endswith(".tmpl") else "context"
        labels = []
        if name.endswith(".py"):
            scope = "prompt_source"
        lines = prompt_lines(name, raw) if scope == "prompt_source" else enumerate(raw.decode().splitlines(), 1)
        for n, line in lines:
            if not line.strip(" \t|-:") or line.lstrip().startswith(chr(96)*3):
                continue
            if line.startswith("#"):
                if name.endswith("SKILL.md") and line.startswith("## "):
                    tag = "E" if line.split()[1] in ("Launch", "Doctor", "Drive", "Evidence", "Cleanup") else "R"
                    claims.append([name, n, 1, tag, "verify_skill"])
                    labels.append(tag)
                    if show:
                        print(f"{name}:{n}.1 {tag} verify_skill {line}")
                continue
            for i, clause in enumerate(clauses(line), 1):
                tag, target = classify(name, n, clause)
                claims.append([name, n, i, tag, target])
                labels.append(tag)
                if show:
                    print(f"{name}:{n}.{i} {tag} {target} {clause}")
        inventory.append([name, len(raw), size, *(labels.count(c) for c in "REJ"), scope])
    if not show:
        for name, rows in (("inventory", inventory), ("claims", claims), ("skill-files", skill_files)):
            with (HERE / (name + ".csv")).open("w", encoding="utf8", newline="") as out:
                csv.writer(out, lineterminator="\n").writerows(rows)


if __name__ == "__main__":
    main()
