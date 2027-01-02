import contextlib
import io
import itertools
import runpy
import subprocess
import tempfile
from unittest.mock import patch
import json
import sys
import unittest
from pathlib import Path

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
from guide_samples import with_handbook
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import instructions
import native_contract as contract
from setup_workflow import ROLES

ROOT = Path(__file__).resolve().parents[1]


class InstructionContracts(unittest.TestCase):
    def test_workers_investigate_before_requesting_help(self):
        workers = [instructions.worker_template("multica-" + ROLES[role], role)
                   for role in ("dev", "review", "qa", "verify")]
        workers.extend(instructions.template(name) for name in ("multica-scanbot-catalog", "multica-testbot-suite"))
        for body in workers:
            self.assertEqual(body.count(instructions.RECOVERY_POLICY), 1)
            for rule in ("先查原单", "角色权限内", "可安全重复", "仍未恢复报 retry", "禁止盲目重放", "建议方案"):
                self.assertIn(rule, body)
            for obsolete in ("权限或证据不足报 human", "环境问题报 human", "阻塞 `human`", "不确定用 human"):
                self.assertNotIn(obsolete, body)
        self.assertIn("reported=false", workers[3])
        self.assertIn("无必测失败", workers[3])
        self.assertIn("再 finalize 一次", workers[3])
        issue = instructions.template("multica-issuebot-intake")
        self.assertIn("不得推测授权", issue)
        self.assertNotIn("歧义先问", issue)
        self.assertIn("inventory --group-titles", issue)
        self.assertIn("--with-inventory --group-titles", issue)
        self.assertIn("--source-ticket TICKET --draft-id ID", issue)
        for body in (workers[0], workers[1], workers[4], workers[5]):
            self.assertIn("--known-handoff", body)
            self.assertIn("--checklist-file", body)
        self.assertIn("--after review 同样须附 --checklist-file", workers[5])

    def test_optimization_differential_handoff(self):
        roles = {role: instructions.worker_template("multica-" + ROLES[role], role)
                 for role in ("dev", "review", "verify", "qa")}
        for role in ("dev", "review", "verify"):
            text = roles[role]
            self.assertIn("MTW_DIFFERENTIAL 1", text)
            self.assertIn("逐项差分验收", text)
            self.assertIn("明确要求全绿", text)
        self.assertNotIn("MTW_DIFFERENTIAL", roles["qa"])
        self.assertIn("--baseline-report", roles["dev"])
        import work_handoff
        self.assertNotIn("差分用 --baseline-report", roles["dev"])
        self.assertNotIn("differential_format", work_handoff.guidance("dev", dict(id="bug", labels=[dict(name="mtw:type:bug")])))
        opt = work_handoff.guidance("dev", dict(id="opt", labels=[dict(name="mtw:type:optimization")]))
        self.assertIn("差分用 --baseline-report", opt["differential_format"])
        for role in ("dev", "review"):
            guidance = work_handoff.guidance(role, dict(id="opt", labels=[dict(name="mtw:type:optimization")]))
            self.assertIn("同命令、依赖、数据、环境各跑两轮", guidance["differential_instructions"])
            self.assertNotIn("同命令、依赖、数据、环境各跑两轮", roles[role])
            self.assertNotIn("differential_instructions", work_handoff.guidance(
                role, dict(id="bug", labels=[dict(name="mtw:type:bug")])))
        self.assertIn("mtw_differential", roles["review"])
        self.assertIn("differential_required", roles["verify"])
        self.assertNotIn("仅限额外扩展回归", roles["verify"])

    def test_featurebot_only_writes_one_catalog_and_removes_obsolete_shards(self):
        text = instructions.template("multica-scanbot-catalog")
        for policy in ("唯一写入入口 `.mtw/features/index.json`", "旧 scope 索引只读迁移",
                       "索引与其引用的分片", "同步删除旧分片", "不放备份、报告或临时文件"):
            self.assertIn(policy, text)

    def test_runtime_templates_are_not_discoverable_skills(self):
        self.assertEqual(list(ROOT.rglob("SKILL.md")), [ROOT / "SKILL.md"])
        discovery = (ROOT / "SKILL.md").read_text(encoding="utf8").splitlines()
        self.assertEqual(discovery[:2], ["---", "name: " + ROOT.name])
        self.assertTrue(discovery[2].startswith("description: "))
        self.assertEqual(discovery[3], "---")

    def test_generated_role_markers_agree_with_dispatch_and_are_unique(self):
        import native_dispatch as dispatch
        import native_health as health

        for name in instructions._ROLE_MARKERS:
            raw = (instructions.TEMPLATES / (name + ".tmpl")).read_text(encoding="utf8")
            self.assertFalse(any(line.startswith("MTW_NATIVE_") for line in raw.splitlines()))
            lines = instructions.template(name).splitlines()
            self.assertEqual(lines.count(contract.UNIFIED_INTAKE_MARKER), 1, name)
            for marker in (dispatch.QA_BUDGET_LINE, dispatch.QA_FINDINGS_LINE, dispatch.QA_REFACTOR_LINE,
                           dispatch.QA_SWEEP_LINE, dispatch.ISSUE_WORKTREE_LINE, health.PY_DISPATCH_MARKER):
                self.assertEqual(lines.count(marker), int(marker in instructions._ROLE_MARKERS[name]), name)
            if name.endswith("-coordinator"):
                self.assertIn(dispatch.QA_FINDINGS_LINE, lines)
                self.assertIn(dispatch.QA_BUDGET_LINE, lines)
                self.assertEqual(health.dispatch_instruction_support("\n".join(lines), "absent", "legacy"),
                                 "py_dispatch")

    def test_list_sets_is_read_only_and_projects_only_repository_fields(self):
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp).resolve()
            cmd = [sys.executable, str(ROOT), "--list-sets", "--project-dir", tmp]
            self.assertEqual(json.loads(subprocess.check_output(cmd)), [])
            self.assertEqual(list(project.iterdir()), [])
            home = project / ".multica/cache/demo"
            home.mkdir(parents=True)
            path = home / "set.json"
            raw = json.dumps(dict(repo_dir="My Repo", private="not for display"))
            path.write_text(raw)
            self.assertEqual(json.loads(subprocess.check_output(cmd)),
                             [dict(repo_code="demo", repo_dir="My Repo")])
            for extra in (["--apply"], ["--repo-code", "demo"], ["--state-dir", tmp]):
                result = subprocess.run(cmd + extra, capture_output=True)
                self.assertEqual(result.returncode, 2)
                self.assertNotIn(b"not for display", result.stdout + result.stderr)
            self.assertEqual(path.read_text(), raw)
            path.write_text("not for display")
            result = subprocess.run(cmd, capture_output=True)
            self.assertEqual(result.returncode, 2)
            self.assertNotIn(b"not for display", result.stdout + result.stderr)

    def test_offline_commands_resolve_installed_paths_and_roundtrip_both_parsers(self):
        import cleanup_worktrees
        import wizard

        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp).resolve() / "proj X"
            repo = project / "repo Y"
            home = str(project / ".multica/cache/a.b")
            entry = [sys.executable, str(ROOT), "--project-dir", str(project), "--repo-dir", str(repo),
                     "--repo-code", "a.b", "--print-argv"]
            issues = ["--issue", "DEV-9", "--issue", "DEV-19"]
            for mode in ("admin-preview", "force-preview", "local-preview", "local-apply"):
                local = mode.startswith("local-")
                argv = json.loads(subprocess.check_output([*entry, mode, *(issues if local else [])], cwd=tmp))
                target = cleanup_worktrees if local else wizard
                self.assertEqual(argv[:2], [sys.executable, str(Path(target.__file__).resolve())])
                with contextlib.redirect_stdout(io.StringIO()), patch.object(wizard, "configure") as config, \
                        patch.object(cleanup_worktrees, "installation_lock", return_value=contextlib.nullcontext()), \
                        patch.object(cleanup_worktrees, "cleanup", return_value={"failed": []}) as clean:
                    target.main(argv[2:])
                    if local:
                        clean.assert_called_once_with(home, issues=issues[1::2], apply=mode == "local-apply",
                                                      local_only=True, include_caches=False)
                    else:
                        opts, = config.call_args.args
                        self.assertEqual((opts.state_dir, opts.repo_dir), (home, str(repo)))
                        self.assertEqual((opts.non_interactive, opts.apply), (True, False))
                        self.assertEqual(opts.mode, "admin" if mode == "admin-preview" else None)
                        self.assertEqual((opts.force, opts.reuse), (mode == "force-preview",) * 2)
            for args in (["local-apply"], ["admin-preview", *issues], ["force-preview", "--apply"],
                         ["local-preview", *issues, "--include-caches"]):
                self.assertEqual(subprocess.run(entry + args, capture_output=True).returncode, 2)
            self.assertFalse(project.exists())

    def test_package_entry_point_resumes_with_the_same_external_cache(self):
        import wizard

        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp).resolve()
            repo = project / "My App"
            repo.mkdir()
            # Exercise package resolution from an unrelated working directory.
            help_text = subprocess.check_output([sys.executable, str(ROOT), "--help"], cwd=tmp)
            self.assertIn(b"--repo-code", help_text)
            arguments = runpy.run_path(str(ROOT / "__main__.py"))["arguments"]
            common = ["--repo-dir", str(repo), "--project-dir", str(project), "--repo-code", "demo"]
            member = ["--mode", "member", "--branch", "release"]
            for flags in ([], member, member + ["--apply"], ["--mode", "cleanup"],
                          ["--mode", "admin"], ["--reuse", "--force"]):
                with patch.object(wizard, "configure") as configure:
                    wizard.main(arguments(common + flags))
                    opts, = configure.call_args.args
                    self.assertTrue(opts.non_interactive)
                    self.assertEqual(opts.repo_dir, str(repo))
                    self.assertEqual(opts.state_dir, str(project / ".multica/cache/demo"))
                    self.assertEqual(opts.apply, "--apply" in flags)
                    self.assertEqual(opts.branch, "release" if "--branch" in flags else None)
                    if "--mode" in flags:
                        self.assertEqual(opts.mode, flags[1])
                    self.assertEqual(opts.force, "--force" in flags)
            with patch.object(wizard, "configure", side_effect=wizard.ChoiceRequired):
                with self.assertRaises(SystemExit) as pending:
                    wizard.main(arguments(common))
                self.assertEqual(pending.exception.code, 2)
            for extra in (["--repo-code", "../other"], ["--state-dir", str(repo)]):
                with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                    arguments(common + extra)

    def test_dispatch_routes_bind_the_installed_scope(self):
        from native_autopilots import legacy_specs, rule_specs

        cfg = dict(workspace="w", project="p", repository="a/b", branch="main")
        rules = dict(legacy_specs(cfg), **rule_specs(cfg))
        scope = contract.scope_digest(cfg)
        for mode, trigger in contract.DISPATCH_TRIGGERS.items():
            if mode != "audit":
                self.assertEqual(rules[mode]["prompt"].split()[:2], [trigger, scope])
            self.assertEqual(contract.dispatch_mode(trigger, scope, scope), mode)
            for key, value in ((trigger, ""), (trigger, "other"), (trigger.lower(), scope),
                               ("MTW_NATIVE_SCAN", scope), (trigger + " extra", scope)):
                with self.assertRaises(ValueError):
                    contract.dispatch_mode(key, value, scope)

    def test_cli_checks_scope_before_dispatch_or_notification(self):
        import native_dispatch as nd

        with patch.object(nd, "load_dispatch_config", return_value={"native_scope": "team"}), \
                patch.object(nd, "DispatcherIO") as boundary:
            with patch("sys.stderr") as stderr:
                self.assertEqual(nd.main(["--trigger", "MTW_NATIVE_DISPATCH", "other"]), 1)
                self.assertIn("invalid_trigger_or_scope", str(stderr.write.call_args_list))
            boundary.assert_not_called()
            with patch.object(nd, "NativeDispatcher") as dispatch, patch.object(
                    nd.FeishuNotifier, "from_cache_dir"), patch("builtins.print"):
                dispatch.return_value.run.return_value = {}
                for mode, trigger in contract.DISPATCH_TRIGGERS.items():
                    nd.main(["--trigger", trigger, "team", "--task-id", "t"])
                    self.assertEqual(dispatch.call_args.kwargs["mode"], mode)
                    self.assertEqual(dispatch.call_args.kwargs["task_id"], "t")
                    self.assertEqual(dispatch.call_args.kwargs["dry_run"], mode == "audit")
                    self.assertEqual(nd.FeishuNotifier.from_cache_dir.call_args.kwargs["dry_run"], mode == "audit")
                nd.main(["--mode", "audit"])
                self.assertTrue(dispatch.call_args.kwargs["dry_run"])
                self.assertTrue(nd.FeishuNotifier.from_cache_dir.call_args.kwargs["dry_run"])

    def test_publishers_bind_one_trigger_and_one_publication_checker(self):
        scan = instructions.template("multica-scanbot-catalog")
        self.assertIn("MTW_NATIVE_FEATUREBOT 1", scan)
        self.assertIn("mtw:type:catalog", scan)
        self.assertIn("--role scan --outcome verify", scan)
        self.assertNotIn("push origin", scan)
        testbot = instructions.template("multica-testbot-suite")
        self.assertIn("MTW_NATIVE_TESTCASEBOT 1", testbot)
        self.assertIn("mtw:type:testcase", testbot)
        self.assertIn("--role testcase --outcome review", testbot)
        self.assertNotIn("push origin", testbot)
        for name in ("multica-scanbot-catalog", "multica-testbot-suite"):
            with self.subTest(name=name):
                body = instructions.template(name)
                values = {k: k.lower() for k in instructions.TOKEN.findall(body)}
                values.update(NODE="agent", WORKSPACE="ws", PROJECT="project")
                rendered = instructions.render(body, values)
                self.assertIn("dev_checks.py", rendered)
                self.assertIn("MTW_NATIVE_ISSUE_WORKTREE 1", rendered)

    def test_rendered_verify_grants_do_not_expand_partial_permissions(self):
        from setup_workflow import verify_git_instructions

        for commit, push, merge in itertools.product(("allow", "deny"), repeat=3):
            decision = dict(scope=dict(owner="owner", set_id="set"), commit=commit, push=push, merge=merge)
            lines = verify_git_instructions(decision).splitlines()
            self.assertEqual("MTW_VERIFY_DELIVERY allow" in lines, commit == push == "allow")
            self.assertEqual(contract.verify_merge_grant(lines), merge == "allow")
            self.assertEqual(contract.branch_ci_grant(lines), "deny")
            self.assertEqual(set(contract.optimization_grant(lines).values()), {"deny"})

    def test_missing_fields_and_duplicate_markers_stop_installation(self):
        values = dict(NODE="test", PROJECT="p", WORKSPACE="ws")
        for text in ("__UNKNOWN__", "__IDENTITY__", "MTW_SCOPE []",
                     "MTW_VERIFY_MERGE allow\nMTW_VERIFY_MERGE deny"):
            with self.subTest(text=text), self.assertRaises(ValueError):
                instructions.render("__IDENTITY__\n" + text, values)

    def test_all_roles_have_registration_identity_and_credential_policy(self):
        cfg = {"workspace": "ws", "project": "p", "repository": "github.com/a/b",
               "branch": "dev", "general_enabled": True}
        bodies = {path.stem: instructions.template(path.stem)
                  for path in instructions.TEMPLATES.glob("multica-*.tmpl")}
        bodies["multica-generalbot-reporter"] = instructions.general_instructions(cfg, ROOT, ROOT / "scripts")
        self.assertEqual(len(bodies), 10)
        for name, content in bodies.items():
            with self.subTest(name=name):
                fields = {k: k.lower() for k in instructions.TOKEN.findall(content)}
                fields.update(NODE="agent", PROJECT="p", WORKSPACE="ws")
                result = instructions.render(content, fields)
                self.assertEqual(result.count("节点 `agent`，Workspace `ws`，Project `p`"), 1)
                self.assertIsNone(instructions.TOKEN.search(result))
                self.assertEqual(result.count(instructions.CREDENTIAL_POLICY), 1)
                for rule in ("禁止枚举或打印环境变量", "禁止直接或间接读取、搜索、复制 MULTICA_TASK_ENV_FILE",
                             "只可检查 MULTICA_TASK_ID 是否存在", "禁止先打印再脱敏", "不复述、不重放凭据"):
                    self.assertEqual(result.count(rule), 1)

    def test_source_matrix_drives_admission_and_worker_output(self):
        for role in ("dev", "review"):
            content = instructions.worker_template("multica-" + ROLES[role], role)
            matrix, = [json.loads(line) for line in content.splitlines() if line.startswith('{"mtw:source:')]
            self.assertEqual(matrix, {k: sorted(v) for k, v in contract.SOURCE_TYPES.items()})
        types = {kind for kinds in contract.SOURCE_TYPES.values() for kind in kinds}
        for source, kind, extra in itertools.product(
            contract.SOURCE_TYPES, types, ("", "mtw:type:other", "mtw:source:other")
        ):
            with self.subTest(source=source, kind=kind, extra=extra):
                issue = dict(project_id="p", creator_type="agent", creator_id=source,
                             metadata={"mtw_native_scope": "s"},
                             labels=[{"name": name} for name in (source, kind, extra) if name])
                self.assertEqual(contract.work_item_source_valid(
                    issue, {contract.QA_BUG_SOURCE_LABEL}, {contract.ISSUE_BUG_SOURCE_LABEL},
                    "s", "p", {contract.TEST_BUG_SOURCE_LABEL}, {contract.VERIFY_BUG_SOURCE_LABEL}
                ), not extra and kind in contract.SOURCE_TYPES[source])

    @with_handbook
    def test_qa_dev_login_and_blocker_report(self):
        scope = dict(repository="github.com/raptoravis/dokiworlds", branch="dev")
        result = instructions.doki_qa_instructions(scope, "D:/repo", "D:/runtime")
        self.assertIn("优先使用 ego-browser", result)
        self.assertIn("ego-browser 无法满足隔离或验收要求时", result)
        self.assertIn("不得降低断言或将不同版本的证据混用", result)
        self.assertIn("doki_qa.mjs", result)
        self.assertIn('openQA("D:/repo", runId, sha', result)
        self.assertIn('{reconnect:{slot, packId}}', result)
        self.assertIn('await qa.generationStatus()', result)
        self.assertIn('原槽位忙按 wait_account', result)
        self.assertIn('openGuestQA("D:/repo", runId, sha)', result)
        self.assertIn('header-create-login（gameplay）', result)
        self.assertIn('verifyHeaderCreateLogin("D:/repo", runId, sha)', result)
        self.assertIn('本地隔离 Google Identity SDK', result)
        self.assertIn('未实测 Google 登录', result)
        self.assertIn('route.fallback()', result)
        self.assertIn("不提交邮箱", result)
        self.assertIn("confirmFree()", result)
        for text in ("qa.reviewDraft('en')", "qa.reviewDraft('zh')", "tool-copy-review", "pressOnToolId",
                     "不报 wait_fixture", "仅路径确需新生成", "本轮免费临时稿"):
            self.assertIn(text, result)
        self.assertIn("await qa.ensureSaveSpace()", result)
        self.assertIn("免费档全满", result)
        self.assertNotIn("禁止付费、改全局配置和删除已有存档", result)
        self.assertIn("固定 QA 专用账号", result)
        self.assertIn("Escape from Manhattan", result)
        for text in ("v3-post-action-npc-reaction-english-opening / encounter", "精简 HUD",
                     "--case encounter --expected-sha DEPLOYED_SHA", "v3-objective-route-recap / route-recap",
                     "qa.routeRecap('en')", "qa.routeRecap('zh')", "勿用公共档或 ensureSaveSpace",
                     "QA · The Rescue Window", "nextRoom", "conversation-identity", "v3-dossier-story",
                     "branchChoices[node]", "仅查询入口不算通过"):
            self.assertIn(text, result)
        self.assertIn("freeCall", result)
        for change in (dict(branch="main"), dict(repository="github.com/other/dokiworlds")):
            self.assertEqual(instructions.doki_qa_instructions(scope | change, ".", "."), "")
        qa = instructions.worker_template("multica-qabot-runner", "qa")
        for text in ("【QA 阻塞】", "未测项", "可复验条件", "issue comment pin", "pinned_comments"):
            self.assertIn(text, qa)

    @with_handbook
    def test_qa_distinguishes_public_analytics_ids_from_credential_exposure(self):
        for surface in ("web", "cli"):
            with self.subTest(surface=surface):
                body = instructions.worker_template("multica-qabot-runner", "qa", qa_surface=surface)
                body = instructions.cli_qa_instructions(body, {"qa_surface": surface})
                fields = {k: k.lower() for k in instructions.TOKEN.findall(body)}
                body = instructions.render(body, dict(fields, NODE="qa"))
                self.assertIn(instructions.CREDENTIAL_POLICY, body)
                for rule in ("预定义接口类别", "禁贴或截取 URL", "公开项目标识", "PostHog",
                             "不得仅凭前缀", "不因此报 human 或 wait_guard", "继续原用例",
                             "拦截阻断必测项", "权限不明", "禁止试探权限",
                             "疑似私密凭据泄露", "凭据保护规则脱敏报 human"):
                    self.assertIn(rule, body)
        doki = instructions.doki_qa_instructions(dict(repository="github.com/raptoravis/dokiworlds", branch="dev"), ".", ".")
        self.assertIn("[...qa.blockedCounts] 中的方法、接口类别和次数", doki)
        self.assertNotIn("脱敏方法、路径和次数", doki)

    def test_performance_hint_is_advisory_from_intake_through_verification(self):
        for role in ("qa", "issue", "dev", "review", "verify"):
            with self.subTest(role=role):
                body = (instructions.template("multica-issuebot-intake") if role == "issue"
                        else instructions.worker_template("multica-" + ROLES[role], role))
                self.assertEqual(body.count("make this 100x faster"), 1)
                self.assertIn("仅为优化方向，不作为硬性验收指标", body)
                if role in ("qa", "issue"):
                    self.assertIn("可验证的收益", body)
                else:
                    self.assertIn("旧工单", body)
                    self.assertIn("不得仅因未达 100 倍", body)
                    self.assertIn("退回、判回归或转人工", body)
                    self.assertIn("明确的验收条件", body)
                    self.assertIn("可复现", body)

    def test_qa_drain_still_requires_current_ticket_result(self):
        for surface in ("web", "cli"):
            qa = instructions.worker_template("multica-qabot-runner", "qa", qa_surface=surface)
            self.assertNotIn("排班时段外立即停止探索，即使", qa)
            self.assertIn("control.intake_closed=true", qa)
            self.assertIn("仍须执行原单指定的路径或审计范围", qa)
            self.assertIn("无需重复评论也须提交本轮 wait_* 结果", qa)

    def test_each_budget_reserves_time_and_calls_for_handoff(self):
        for mode, budget in contract.QA_BUDGETS.items():
            self.assertTrue(0 < budget.stop_minutes < budget.minutes, mode)
            self.assertTrue(0 < budget.stop_calls < budget.calls, mode)
            self.assertTrue(0 < budget.screenshots <= budget.stop_calls, mode)

    def test_worker_protocol_is_role_scoped_and_uses_dispatcher_result_codes(self):
        from native_dispatch import terminal_result

        for role, suffix in ROLES.items():
            content = instructions.worker_template("multica-" + suffix, role)
            codes, = [json.loads(line.split(" ", 1)[1]) for line in content.splitlines()
                      if line.startswith("MTW_PROVIDER_RESULTS ")]
            self.assertEqual(codes, contract.PROVIDER_RESULTS)
            for code in codes:
                self.assertEqual(terminal_result("t", "t:" + code, {}), "quota")
            self.assertEqual("state:prepared" in content, role == "dev")
            self.assertEqual("needs_english_slug" in content, role == "dev")
            self.assertEqual("issue_workspace.py" in content, role == "dev")
            self.assertNotIn("issue status ISSUE done", content)
            self.assertEqual(content.count("--outcome done"), int(role == "qa"))
            if role == "qa":
                self.assertIn("本票无草案（全通过或仅 draining 记录）", content)
                self.assertIn("本票有已登记草案（含 draining 前登记）", content)
                self.assertIn("停止登记新草案", content)
                self.assertIn("仅实际需要打开网页时", content)
                self.assertNotIn("耗尽记 qa_budget_exhausted 报 mtw_result=TICKET:human", content)
                self.assertIn("intake_handoff.py handoff", content)
                self.assertIn("--action submit --role qa --agent 本人UUID --outcome RESULT --comment-file", content)
                self.assertIn("closed=true", content)
                self.assertNotIn("单键写 mtw_result", content)

    def test_verify_gets_only_role_text_and_installation_markers(self):
        skill = "multica-" + ROLES["verify"]
        body = instructions.worker_template(skill, "verify")
        role = instructions.template(skill)
        self.assertIn("--action report-failure --ticket TICKET --outcome RESULT", role)
        for result in ("reject", "regression", "human"):
            self.assertIn(result, role)
        self.assertTrue(body.startswith(role))
        extra = body[len(role):].strip().splitlines()
        self.assertTrue(all(line.startswith("MTW_") for line in extra))
        for text in ("--comment-file", "{{MTW_BASELINE_ISSUE}}", "git archive"):
            self.assertIn(text, role)
        self.assertIn("单次不超 60 秒", instructions.template("multica-reviewbot-reviewer"))
        self.assertNotIn("首次 CI 修复报 human", instructions.template("multica-reviewbot-reviewer"))
        self.assertIn("H 须为目标分支祖先", instructions.template("issue-workspace"))
        self.assertIn("dev_checks.py", instructions.template("multica-devbot-fixer"))
        self.assertIn(".mtw/roles/engineering.md", instructions.template("multica-devbot-fixer"))
        self.assertIn("独立主题拆单", instructions.template("multica-qabot-runner"))
        self.assertIn("stage-1 preflight/stage2-plan 含 threads", role)
        self.assertIn("--action deliver --auto-comment", role)
        self.assertIn("--allow-upstream-baseline", role)
        self.assertIn(".mtw/verify/SKILL.md", role)
        self.assertIn("【Verify Skill 漂移】", role)
        self.assertIn(".mtw/verify/SKILL.md", instructions.template("multica-devbot-fixer"))
        self.assertIn(".mtw/verify/", instructions.template("multica-reviewbot-reviewer"))
        self.assertIn("MTW_VERIFY_SKILL_MAINTAIN", instructions.template("multica-testbot-suite"))
        self.assertIn("verify_skill.py", instructions.template("multica-testbot-suite"))
        self.assertIn("MTW_VERIFY_SKILL_MAINTAIN", instructions.template("multica-issuebot-intake"))
        self.assertIn("目标文件不超过 8 个", instructions.template("multica-qabot-runner"))
        for role_name in ("dev", "review", "qa"):
            wt = instructions.worker_template("multica-" + ROLES[role_name], role_name)
            self.assertEqual(wt.count("dispatch_runtime.py"), 1)
            self.assertIn("--action preflight", wt)
            self.assertIn("--action submit", wt)
        for marker in ("MTW_NATIVE_WORKER 1", "MTW_NATIVE_LABEL_PREFIX mtw:",
                       "MTW_NATIVE_QA_FINDINGS 1", contract.DELIVERY_MARKER,
                       contract.BRANCH_CI_MARKER, contract.VERIFY_PY_MARKER,
                       contract.CI_MARKER, contract.MERGE_SLOT_MARKER):
            self.assertEqual(extra.count(marker), 1)
        self.assertEqual(extra.count("MTW_ISSUE_WORKSPACE __ISSUE_WORKSPACE_POLICY__"), 1)
