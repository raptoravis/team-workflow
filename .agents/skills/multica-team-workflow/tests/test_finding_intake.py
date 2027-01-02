from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
import contextlib
import io
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import finding_intake as intake
import instructions
from native_contract import control_description


def issue(iid, **kwargs):
    return dict(dict(id=iid, project_id="p", status="todo", status_category="unstarted",
                     title="保存失败", description="step", creator_type="agent", creator_id="qa"), **kwargs)


class Server:
    """Two independent client identities, sharing only server-side rows and KV."""

    def __init__(self):
        self.lock = threading.Lock()
        self.meta = dict(mtw_native_scope="s", mtw_dispatcher_id="dispatcher")
        self.rows = []
        self.calls = []
        self.create_count = 0
        self.before_set = self.before_create = None
        self.failure = None

    def client(self, agent):
        def cli(*args, stdin=None):
            if args[:3] == ("issue", "metadata", "set") and self.before_set:
                self.before_set()
            if args[:2] == ("issue", "create") and self.before_create:
                self.before_create()
            with self.lock:
                self.calls.append(args)
                if args == ("issue", "get", "ctrl"):
                    return issue("ctrl", workspace_id="ws", status="cancelled", description=control_description("s"),
                                 metadata=self.meta.copy())
                if args[:3] == ("issue", "metadata", "set"):
                    self.meta[args[args.index("--key") + 1]] = args[-1]
                    return self.meta.copy()
                if args[:3] == ("issue", "metadata", "delete"):
                    del self.meta[args[-1]]
                    return self.meta.copy()
                if args[:2] == ("issue", "list"):
                    offset = int(args[args.index("--offset") + 1])
                    return dict(issues=self.rows[offset:offset + 2], has_more=offset + 2 < len(self.rows))
                if args[:2] == ("issue", "create"):
                    self.create_count += 1
                    row = issue(str(self.create_count), title=args[args.index("--title") + 1],
                                description=stdin, creator_id=agent)
                    if self.failure != "unknown":
                        self.rows.append(row)
                    if self.failure:
                        raise subprocess.TimeoutExpired("multica", 60)
                    return row
                raise AssertionError(args)
        return cli


class ScheduledDrainTests(unittest.TestCase):
    def setUp(self):
        self.server = Server()
        self.token = intake.scan(self.server.client("qa"), "p")["snapshot"]
        self.clock = self.enterContext(patch.object(intake.queue_drain, "datetime", wraps=datetime))
        self.cutoff = datetime(2026, 12, 20, 12, 38, 34, tzinfo=timezone.utc)
        self.clock.now.return_value = self.cutoff
        self.window = dict(mode="run_for", state="armed", timezone="UTC", pause_at="2026-12-20T20:38:34+08:00")
        self.server.meta["mtw_native_work_window"] = self.window

    def submit(self, agent="qa"):
        return intake.submit(self.server.client(agent), "p", "s", "ctrl", agent, self.token, "title", "steps")

    def test_no_inflight_exception_at_or_after_deadline_even_before_dispatch(self):
        for mode in ("run_for", "pause_at"):
            for state in ("armed", "paused"):
                self.window.update(mode=mode, state=state)
                for agent in ("qa", "test"):
                    for seconds in (0, 300):
                        self.clock.now.return_value = self.cutoff + timedelta(seconds=seconds)
                        with self.subTest(mode=mode, state=state, agent=agent, delay=seconds), self.assertRaises(
                                intake.queue_drain.IntakeClosed):
                            self.submit(agent)
        self.assertFalse(any(cmd[1] == "metadata" for cmd in self.server.calls))
        self.assertEqual(self.server.create_count, 0)

    def test_dedup_and_create_still_work_until_deadline(self):
        self.clock.now.return_value = self.cutoff - timedelta(microseconds=1)
        self.assertEqual(self.submit()["status"], "created")
        self.assertEqual(self.submit()["status"], "rescan")
        self.assertEqual(self.server.create_count, 1)

    def test_expiry_during_reservation_releases_only_own_key(self):
        self.clock.now.return_value = self.cutoff - timedelta(seconds=1)
        self.server.before_set = lambda: setattr(self.clock.now, "return_value", self.cutoff)
        with self.assertRaises(intake.queue_drain.IntakeClosed):
            self.submit()
        self.assertEqual(self.server.create_count, 0)
        self.assertFalse(any(k.startswith(intake.PREFIX) for k in self.server.meta))

    def test_hold_before_deadline_still_blocks_and_releases_reservation(self):
        self.clock.now.return_value = self.cutoff - timedelta(seconds=1)
        self.server.before_set = lambda: self.server.meta.update(mtw_native_maintenance="maintenance")
        with self.assertRaisesRegex(ValueError, "CONTROL"):
            self.submit()
        self.assertEqual(self.server.create_count, 0)
        self.assertFalse(any(k.startswith(intake.PREFIX) for k in self.server.meta))


class FindingTests(unittest.TestCase):
    def setUp(self):
        self.server = Server()
        self.token = intake.scan(self.server.client("qa"), "p")["snapshot"]

    def publish(self, agent):
        title = "保存时白屏" if agent == "qa" else "保存后页面空白"
        return intake.submit(self.server.client(agent), "p", "s", "ctrl", agent, self.token, title, "steps")

    def test_drain_disables_qa_and_test_intake_even_during_a_scan(self):
        window = json.dumps(dict(mode="drain", state="armed", issue_ids=["old"], timezone="UTC"))
        self.server.meta["mtw_native_work_window"] = window
        for agent in ("qa", "test"):
            with self.assertRaises(intake.queue_drain.IntakeClosed):
                self.publish(agent)
        self.assertFalse(any(c[1] == "metadata" for c in self.server.calls))
        del self.server.meta["mtw_native_work_window"]
        self.server.meta[intake.queue_drain.CLOSING_KEY] = "closing"
        for agent in ("qa", "test"):
            with self.assertRaises(intake.queue_drain.IntakeClosed):
                self.publish(agent)
        del self.server.meta[intake.queue_drain.CLOSING_KEY]
        cli = self.server.client("qa")
        def switch(*args, **kwargs):
            if args[:2] == ("issue", "list"):
                self.server.meta["mtw_native_work_window"] = window
            return cli(*args, **kwargs)
        def invoke(command, **kwargs):
            args = command[command.index("issue"):-2]
            data = switch(*args, stdin=kwargs.get("input"))
            return subprocess.CompletedProcess(command, 0, json.dumps(data), "")

        with intake.multica_api.api_session(), patch.object(subprocess, "run", side_effect=invoke), \
                self.assertRaises(intake.queue_drain.IntakeClosed):
            intake.submit(intake.multica_api.cli, "p", "s", "ctrl", "qa", self.token, "title", "steps")
        self.assertEqual(self.server.create_count, 0)
        self.assertFalse(any(k.startswith(intake.PREFIX) for k in self.server.meta))

    def test_finding_title_is_prefixed_once(self):
        for agent, kind, title in (("qa", "opt", "保存失败"), ("test", "bug", " mtw:保存失败 "),
                                   ("qa", "opt", "mtw:[refactor] 保存失败"), ("qa", "refactor", "mtw:[refactor] 保存失败"),
                                   ("qa", "bug", "mtw-保存失败")):
            with self.subTest(agent=agent, title=title):
                server = Server()
                intake.submit(server.client(agent), "p", "s", "ctrl", agent, self.token, title, "steps", kind)
                expected = "opt" if kind == "refactor" else kind  # refactor is a deprecated alias of opt
                self.assertEqual(server.rows[0]["title"], f"mtw:[{expected}] 保存失败")
        with self.assertRaises(ValueError):
            intake.submit(Server().client("qa"), "p", "s", "ctrl", "qa", self.token, "简化模块", "steps", "feature")

    def test_legacy_speed_hint_is_qualified_before_marking_new_optimization_issues(self):
        import issue_intake

        hint = "make this 100x faster"
        for kind, body, qualify in (
            ("opt", "每条任务边只遍历一次\r\n\r\n" + hint + "\r\n", True),
            ("opt", "每条回源记录只编码一次\n\n" + hint, True),
            ("opt", "提速方向 “make this 100x faster” 仅供参考", False),
            ("opt", "校验结果一致，P95 低于 80 ms", False),
            ("opt", "正文引用 make this 100x faster 的含义", False),
            ("opt", "delete half the codebase without breaking anything", False),
            ("bug", "原始输入\n" + hint, False),
        ):
            with self.subTest(kind=kind, body=body):
                server = Server()
                intake.submit(server.client("qa"), "p", "s", "ctrl", "qa", self.token, "查询", body, kind)
                with patch.object(issue_intake, "reserve_intake") as reserve:
                    reserve.return_value.__enter__.return_value = "nonce"
                    issue_intake.create(server.client("issue"), "p", "s", f"mtw:[{kind}] 查询", body)
                self.assertEqual(len(server.rows), 2)
                for row in server.rows:
                    text, marker, _ = row["description"].rsplit("\n", 2)
                    self.assertEqual(row["description"], intake.queue_drain.marked_body(text, marker, "s", row["title"]))
                    if qualify:
                        self.assertIn(body.splitlines()[0], text)
                        self.assertEqual(text.count(hint), 1)
                        self.assertIn("仅为优化方向，不作为硬性验收指标", text)
                        self.assertNotIn(hint, text.splitlines())
                    else:
                        self.assertEqual(text.strip(), body)

    def test_deprecated_refactor_kind_is_accepted_by_issue_intake(self):
        import issue_intake
        created = []

        def cli(*args, **kwargs):
            if args[:2] == ("issue", "create"):
                created.append(args[args.index("--title") + 1])
                return dict(id="i-1")
            raise AssertionError(args)

        with patch.object(issue_intake, "reserve_intake") as reserve:
            reserve.return_value.__enter__.return_value = "nonce"
            reserve.return_value.__exit__.return_value = False
            issue_intake.create(cli, "p", "s", "mtw:[refactor] 简化模块", "body")
        self.assertEqual(created, ["mtw:[opt] 简化模块"])
        with self.assertRaises(ValueError):
            issue_intake.create(cli, "p", "s", "mtw:[unknown] x", "body")


    def test_inflight_create_then_stale_snapshot_with_different_title(self):
        entered, release = threading.Event(), threading.Event()

        def pause():
            entered.set()
            self.assertTrue(release.wait(5))

        self.server.before_create = pause
        with ThreadPoolExecutor() as pool:
            first = pool.submit(self.publish, "test")
            try:
                self.assertTrue(entered.wait(5))
                self.assertEqual(self.publish("qa")["status"], "busy")
            finally:
                release.set()
            self.assertEqual(first.result()["status"], "created")
        self.assertEqual(self.publish("qa")["status"], "rescan")
        self.assertEqual(self.server.create_count, 1)
        self.assertEqual(intake.reservations(self.server.client("qa"), "p", "s", "ctrl"), {})
        create, = [cmd for cmd in self.server.calls if cmd[1] == "create"]
        self.assertNotIn("--allow-duplicate", create)
        self.assertEqual(create[create.index("--pr-auto-complete") + 1], "off")
        self.assertEqual(create[create.index("--status") + 1], "todo")

    def test_both_clients_pass_precheck_before_either_sets_an_intent(self):
        self.server.before_set = threading.Barrier(2, timeout=5).wait
        with ThreadPoolExecutor() as pool:
            results = list(pool.map(self.publish, ("qa", "test")))
        self.assertLessEqual(self.server.create_count, 1)
        self.assertIn(results[0]["status"], ("created", "busy", "rescan"))
        self.assertIn(results[1]["status"], ("created", "busy", "rescan"))
        self.assertEqual(intake.reservations(self.server.client("qa"), "p", "s", "ctrl"), {})
        self.server.before_set = None
        if not self.server.create_count:
            self.assertEqual(self.publish("qa")["status"], "created")
        self.assertEqual(self.publish("test")["status"], "rescan")
        self.assertEqual(self.server.create_count, 1)

    def test_lost_response_recovers_exact_create_or_holds(self):
        self.server.failure = "lost_response"
        self.assertEqual(self.publish("qa")["id"], "1")
        self.assertEqual(self.publish("test")["status"], "rescan")
        self.assertEqual(self.server.create_count, 1)
        self.server.failure = "unknown"
        self.token = intake.scan(self.server.client("test"), "p")["snapshot"]
        with contextlib.redirect_stderr(io.StringIO()) as err, self.assertRaisesRegex(RuntimeError, "Unconfirmed"):
            self.publish("test")
        result = self.publish("qa")
        self.assertEqual(result["status"], "busy")
        self.assertIn(result["keys"][0], err.getvalue())
        self.assertEqual(self.server.create_count, 2)

    def test_competing_intent_after_precheck_only_releases_own_key(self):
        key = intake.PREFIX + "concurrent"
        self.server.before_set = lambda: self.server.meta.update({key: "test"})
        self.assertEqual(self.publish("qa"), {"status": "busy", "keys": [key]})
        self.assertEqual(intake.reservations(self.server.client("test"), "p", "s", "ctrl"), {key: "test"})
        self.assertEqual(self.server.create_count, 0)

    def test_unexpected_creator_keeps_reservation(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaisesRegex(RuntimeError, "Unconfirmed"):
            intake.submit(self.server.client("other"), "p", "s", "ctrl", "qa", self.token, "title", "steps")
        self.assertEqual(self.publish("test")["status"], "busy")

    def test_cli_scan_and_publish_without_replaying_stale_request(self):
        common = ["--workspace", "ws", "--project", "p", "--profile", "profile"]
        output = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp, contextlib.redirect_stdout(output), \
                patch.object(intake.multica_api, "cli", self.server.client("qa")):
            evidence = Path(tmp) / "evidence.txt"
            evidence.write_text("复现", encoding="utf-8-sig")
            self.assertEqual(copy_context().run(intake.main, common + ["scan"]), 0)
            snapshot = json.loads(output.getvalue())["snapshot"]
            command = common + ["create", "--scope", "s", "--control", "ctrl", "--agent", "qa",
                                "--snapshot", snapshot, "--kind", "bug", "--title", "保存失败", "--description-file", str(evidence)]
            self.assertEqual(copy_context().run(intake.main, command), 0)
            self.assertEqual(copy_context().run(intake.main, command), 2)
        self.assertEqual(self.server.create_count, 1)
        self.assertTrue(self.server.rows[0]["description"].startswith("复现\n\nMTW_FINDING "))
        self.assertEqual(self.server.rows[0]["title"], "mtw:[bug] 保存失败")
        self.assertEqual(json.loads(output.getvalue().splitlines()[-1])["status"], "rescan")

    def test_project_pagination_and_custom_statuses(self):
        self.server.rows = [issue("d", status_category="done"), issue("c", status_category="closed"),
                            issue("b", status="blocked"), issue("x", status="custom"), issue("r", status="in_review")]
        data = intake.scan(self.server.client("test"), "p")
        self.assertEqual([r["id"] for r in data["issues"]], ["b", "x", "r"])
        queries = self.server.calls[-3:]
        self.assertEqual([q[q.index("--offset") + 1] for q in queries], ["0", "2", "4"])
        for query in queries:
            self.assertFalse(set(query) & {"--status", "--assignee", "--metadata", "--label"})
            self.assertEqual(query[query.index("--project") + 1], "p")
        self.token = data["snapshot"]
        self.server.rows[-1]["description"] = "新复现步骤"
        self.assertEqual(self.publish("test")["status"], "rescan")

    def test_moving_offset_cannot_hide_edited_issue(self):
        for totals in (False, True):
            with self.subTest(totals=totals):
                server = Server()
                server.rows = [issue(f"old-{n}") for n in range(102)]
                cli = server.client("qa")
                token = intake.scan(cli, "p")["snapshot"]
                server.rows.pop(0)
                server.rows[-1]["description"] = "unreviewed edit"
                offsets = []

                def moving(*args, **kwargs):
                    if args[:2] != ("issue", "list"):
                        return cli(*args, **kwargs)
                    offset = int(args[args.index("--offset") + 1])
                    offsets.append(offset)
                    if offsets == [0, 100]:
                        server.rows.pop(0)  # The edited row slides back to offset 99.
                    page = dict(issues=server.rows[offset:offset+100], has_more=offset+100 < len(server.rows))
                    if totals:
                        page.update(total=len(server.rows), offset=offset)
                    return page

                result = intake.submit(moving, "p", "s", "ctrl", "qa", token, "title", "steps")
                self.assertEqual(result["status"], "rescan")
                self.assertEqual(offsets, [0, 100] if totals else [0, 100, 0])
                self.assertEqual(server.create_count, 0)
                self.assertEqual(intake.reservations(cli, "p", "s", "ctrl"), {})

    def test_unstable_creation_readback_retries_inventory_only(self):
        self.server.rows = [issue("first"), issue("second")]
        cli = self.server.client("qa")
        token = intake.scan(cli, "p")["snapshot"]
        shifted = False

        def moving(*args, **kwargs):
            nonlocal shifted
            page = cli(*args, **kwargs)
            if args[:2] == ("issue", "list") and self.server.create_count:
                page["total"] = len(self.server.rows)
                if not shifted:
                    self.server.rows.pop(0)
                    shifted = True
            return page

        result = intake.submit(moving, "p", "s", "ctrl", "qa", token, "title", "steps")
        self.assertEqual(result["status"], "created")
        self.assertTrue(shifted)
        self.assertEqual(self.server.create_count, 1)
        self.assertEqual(intake.reservations(cli, "p", "s", "ctrl"), {})

    def test_concurrent_completions_do_not_invalidate_review(self):
        self.server.rows = [issue("45"), issue("46"), issue("61")]
        self.token = intake.scan(self.server.client("qa"), "p")["snapshot"]
        self.server.rows[0].update(status="done")
        self.server.rows[1].update(status="custom", status_category="closed")
        self.server.rows[2].update(status="in_review", status_category="started")
        self.assertEqual(self.publish("qa")["status"], "created")
        self.assertEqual(self.server.create_count, 1)

    def test_removal_cannot_mask_unreviewed_material(self):
        for change in ("new", "reopen", "title", "description"):
            with self.subTest(change=change):
                self.server.rows = [issue("45"), issue("46"), issue("47", status="done")]
                self.token = intake.scan(self.server.client("qa"), "p")["snapshot"]
                self.server.rows[0].update(status="cancelled")
                if change == "new":
                    self.server.rows.append(issue("48"))
                elif change == "reopen":
                    self.server.rows[2].update(status="todo")
                else:
                    self.server.rows[1][change] = "变更"
                self.assertEqual(self.publish("qa")["status"], "rescan")
                self.assertEqual(self.server.create_count, 0)

    def test_empty_set_requires_matching_project_and_snapshot_version(self):
        for self.token in ("0" * 64, "v2.", intake.scan(self.server.client("qa"), "other")["snapshot"]):
            self.assertEqual(self.publish("qa")["status"], "rescan")
        self.server.rows = [issue("45")]
        self.token = intake.scan(self.server.client("qa"), "p")["snapshot"]
        self.server.rows[0].update(status="done")
        self.assertEqual(self.publish("qa")["status"], "created")

    def test_large_snapshot_is_bounded_and_fails_closed_on_edit(self):
        self.server.rows = [issue(f"existing-{i}") for i in range(500)]
        self.token = intake.scan(self.server.client("qa"), "p")["snapshot"]
        self.assertLess(len(self.token), 16000)
        self.server.rows[-1]["title"] = "changed"
        self.assertEqual(self.publish("qa")["status"], "rescan")
        self.token = intake.scan(self.server.client("qa"), "p")["snapshot"]
        self.assertEqual(self.publish("qa")["status"], "created")

    def test_bad_pages_and_control_fail_closed(self):
        for page in (dict(issues=[]), dict(issues=[], has_more=True),
                     dict(issues=[issue("a"), issue("a")], has_more=False),
                     dict(issues=[issue("a", project_id="other")], has_more=False)):
            with self.assertRaises(ValueError):
                intake.scan(lambda *args: page, "p")
        self.server.rows = [issue("bad", project_id="other")]
        with self.assertRaises(ValueError):
            self.publish("qa")
        self.assertEqual(intake.reservations(self.server.client("qa"), "p", "s", "ctrl"), {})
        self.server.meta["mtw_admin_transfer"] = "pending"
        with self.assertRaisesRegex(ValueError, "CONTROL"):
            self.publish("test")
        self.assertEqual(self.server.create_count, 0)

    def test_exact_page_boundary_has_more_probe_and_fail_closed(self):
        rows = [issue(f"i-{n}") for n in range(100)]
        calls = []

        def exact_full_page(*args, **kwargs):
            if args[:2] != ("issue", "list"):
                raise AssertionError(args)
            offset = int(args[args.index("--offset") + 1])
            limit = int(args[args.index("--limit") + 1])
            calls.append(offset)
            batch = rows[offset:offset + limit]
            # Reproduce Multica's offset=0, len(issues)==limit==total quirk.
            has_more = (offset + len(batch) < len(rows)) or (offset == 0 and len(batch) == limit)
            return dict(issues=batch, has_more=has_more, offset=offset, limit=limit, total=len(rows))

        data = intake.scan(exact_full_page, "p")
        self.assertEqual(len(data["issues"]), 100)
        # Paginated scan confirms twice: [0, 100] then [0, 100].
        self.assertEqual(calls, [0, 100, 0, 100])

        # Creating the 100th issue must also pass post-create inventory readback.
        server = Server()
        server.rows = [issue(f"i-{n}") for n in range(99)]
        base_cli = server.client("qa")

        def create_hits_100(*args, **kwargs):
            if args[:2] != ("issue", "list"):
                return base_cli(*args, **kwargs)
            offset = int(args[args.index("--offset") + 1])
            limit = int(args[args.index("--limit") + 1])
            batch = server.rows[offset:offset + limit]
            has_more = (offset + len(batch) < len(server.rows)) or (offset == 0 and len(batch) == limit)
            return dict(issues=batch, has_more=has_more, offset=offset, limit=limit, total=len(server.rows))

        token = intake.scan(create_hits_100, "p")["snapshot"]
        created = intake.submit(create_hits_100, "p", "s", "ctrl", "qa", token, "title", "steps")
        self.assertEqual(created["status"], "created")
        self.assertEqual(len(server.rows), 100)
        self.assertEqual(intake.reservations(create_hits_100, "p", "s", "ctrl"), {})

        # Truncated inventory (has_more=False before total) still raises SnapshotChanged.
        with self.assertRaises(intake.SnapshotChanged):
            intake.scan(lambda *args: dict(issues=rows[:99], has_more=False, offset=0, total=100), "p")

        # Extra row after reaching total still raises SnapshotChanged.
        def extra_after_total(*args):
            offset = int(args[args.index("--offset") + 1])
            if offset == 0:
                return dict(issues=rows, has_more=True, offset=0, total=100)
            return dict(issues=[issue("extra")], has_more=False, offset=100, total=100)

        with self.assertRaises(intake.SnapshotChanged):
            intake.scan(extra_after_total, "p")

        # Repeated empty has_more=True after reaching total fails closed without looping.
        def stuck_empty_probe(*args):
            offset = int(args[args.index("--offset") + 1])
            if offset == 0:
                return dict(issues=rows, has_more=True, offset=0, total=100)
            return dict(issues=[], has_more=True, offset=100, total=100)

        with self.assertRaisesRegex(ValueError, "Incomplete issue list"):
            intake.scan(stuck_empty_probe, "p")

    def test_both_templates_use_the_same_gate(self):
        qa_body = instructions.template("multica-qabot-runner")
        qa_values = {k: k.lower() for k in instructions.TOKEN.findall(qa_body)}
        qa_values["NODE"] = "agent"
        qa_rendered = instructions.render(qa_body, qa_values)
        self.assertIn('intake_handoff.py" --workspace-id workspace --project project --scope native_scope stage', qa_rendered)
        self.assertIn("intake_handoff.py handoff", qa_rendered)
        self.assertIn("禁止直接创建业务工单", qa_rendered)

        issue_body = instructions.template("multica-issuebot-intake")
        issue_values = {k: k.lower() for k in instructions.TOKEN.findall(issue_body)}
        issue_values["NODE"] = "agent"
        issue_rendered = instructions.render(issue_body, issue_values)
        self.assertIn("intake_handoff.py", issue_rendered)
        self.assertIn("inspect --issue ISSUE_UUID --agent", issue_rendered)
        self.assertIn("顶层 ticket", issue_rendered)
        self.assertIn("MTW_INTAKE", issue_rendered)
        from intake_handoff import KIND_TO_LABEL
        kinds, = [line for line in issue_rendered.splitlines() if line.startswith("kind ∈ ")]
        self.assertEqual(set(kinds.split()[-1].split("|")), set(KIND_TO_LABEL))
        self.assertNotIn("multica issue create", qa_rendered)

    def test_scan_and_submit_hydrate_descriptions_when_issue_list_omits_description(self):
        self.assertNotIn("description", intake.LIST_FIELDS.split(","))
        server = Server()
        server.rows = [issue("open-1", title="mtw:[bug] existing", description="existing body")]
        base = server.client("qa")

        def strict_cli(*args, stdin=None):
            if args[:2] == ("issue", "list"):
                if "--fields" in args and "description" in args[args.index("--fields") + 1].split(","):
                    raise RuntimeError('invalid fields parameter: field "description" is not returned by this endpoint')
                res = base(*args, stdin=stdin)
                return dict(
                    res,
                    issues=[{k: v for k, v in row.items() if k != "description"} for row in res["issues"]],
                )
            if args[:2] == ("issue", "get") and args[2] != "ctrl":
                return next(row.copy() for row in server.rows if row["id"] == args[2])
            return base(*args, stdin=stdin)

        scanned = intake.scan(strict_cli, "p")
        self.assertEqual(scanned["issues"][0]["description"], "existing body")
        created = intake.submit(strict_cli, "p", "s", "ctrl", "qa", scanned["snapshot"], "new bug", "steps")
        self.assertEqual(created["status"], "created")

    def test_issue_intake_recovers_after_lost_create_without_list_description(self):
        import issue_intake

        created_rows = []

        def cli(*args, stdin=None):
            if args[:2] == ("issue", "create"):
                created_rows.append(dict(
                    id="i-lost",
                    project_id="p",
                    identifier="T-9",
                    title=args[args.index("--title") + 1],
                    status="backlog",
                    description=stdin,
                ))
                raise subprocess.TimeoutExpired("multica", 60)
            if args[:2] == ("issue", "list"):
                if "--fields" in args and "description" in args[args.index("--fields") + 1].split(","):
                    raise RuntimeError('invalid fields parameter: field "description" is not returned by this endpoint')
                return dict(
                    issues=[{k: v for k, v in row.items() if k != "description"} for row in created_rows],
                    has_more=False,
                    offset=0,
                    total=len(created_rows),
                )
            if args[:2] == ("issue", "get"):
                return next(row.copy() for row in created_rows if row["id"] == args[2])
            raise AssertionError(args)

        with patch.object(issue_intake, "reserve_intake") as reserve:
            reserve.return_value.__enter__.return_value = "a" * 32
            reserve.return_value.__exit__.return_value = False
            row = issue_intake.create(cli, "p", "s", "mtw:[bug] 补齐描述", "详细复现步骤")
        self.assertEqual(row["id"], "i-lost")
