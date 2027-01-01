import argparse
import copy
import io
import json
import re
import subprocess
import sys
import tempfile
import unittest
import uuid
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import instructions
import cleanup
import model_settings
import multica_api
import native
import provision
import setup_workflow as setup
import wizard
from resources import save
from native_contract import POLICY, MERGE_SLOT_KEY, MERGE_SLOT_MARKER, merge_slot_action, post_merge_plan, qa_deploy_action, scope_digest, transition


class NativeInstallation(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.repo = self.root / "repo"
        from repo_fixture import clone_fixture, seed_identity, use_seed_probes, use_host_capabilities, use_runtime_fixture
        use_host_capabilities(self)
        use_runtime_fixture(self)
        clone_fixture(self.repo)
        use_seed_probes(self, self.repo)
        repository, branch = seed_identity()
        self.home = self.root / "controller" / ".multica" / "cache" / "native"
        setup.initialize_home(self.home)
        self.user = {"id":"owner"}
        self.team = dict(workspace="ws",project="project",repository=repository,repo_dir=str(self.repo),
                         branch=branch,tech_lead="lead",workflow_version=setup.WORKFLOW_VERSION,
                         installation_mode="admin",excluded_labels=["ai-fix"],**{r:[r] for r in setup.ROLES})
        self.workers = [dict(id=r,name=setup.bot_name(r,"alice","home","codex"),owner_id="owner",workspace_id="ws",runtime_id="runtime",
                             max_concurrent_tasks=1,status="idle",permission_mode="private",
                             instructions="MTW_NATIVE_WORKER 1\nMTW_NATIVE_WORK_SCHEDULE 2\nMTW_NATIVE_LABEL_PREFIX mtw:\nMTW_NATIVE_ISSUE_WORKTREE 1\nMTW_NATIVE_PRECOMMIT 2\nMTW_NATIVE_CI_POLICY 1\nMTW_NATIVE_MERGE_SLOT 1\nMTW_VERIFY_MERGE allow\n"+setup.scope_marker(self.team,setup.bot_name(r,"alice","home","codex"),r))
                        for r in setup.ROLES]
        self.agents = copy.deepcopy(self.workers)
        self.rows = [dict(id="runtime",provider="codex",owner_id="owner",status="online")]
        self.profiles = []
        self.issues, self.autos, self.triggers, self.runs = {}, {}, {}, {}
        self.issue_runs = {}
        self.rule_version = 0
        self.calls=[]
        self.args=argparse.Namespace(machine="home",dispatch_engine=None,dispatch_model=None,dispatch_effort=None,
                                    scan_publish="allow", ci_mode=None, ci_checks=["Skill validation"])
        for mod in (native,provision):
            mock=patch.object(mod,"cli",side_effect=self.remote)
            mock.start()
            self.addCleanup(mock.stop)
        for target,name,value in ((provision,"issues",lambda *a:[]),
                                  (model_settings,"antigravity_catalog",lambda: (_ for _ in ()).throw(ValueError("Antigravity executable not found"))),
                                  (model_settings,"codex_catalog",lambda:[dict(slug="native-model",priority=1,visibility="list",supported_reasoning_levels=[{"effort":"high"}]),
                                      dict(slug="gpt-6.2-sol",priority=3,visibility="list",supported_reasoning_levels=[{"effort":"medium"},{"effort":"high"}])])):
            mock=patch.object(target,name,side_effect=value)
            mock.start()
            self.addCleanup(mock.stop)

    def remote(self,*a,**kw):
        self.calls.append(a)
        if a == ("workspace", "member", "list"):
            return [dict(user_id="owner", role=getattr(self, "member_role", "admin")), dict(user_id="alice", role="member")]
        if a == ("project", "list"):
            return [dict(id="project", workspace_id="ws", lead_type="member", lead_id="lead")]
        if a[:2]==("agent","list"):
            return copy.deepcopy(self.agents)
        if a[:2]==("runtime","list"):
            return self.rows
        if a == ("runtime", "profile", "list"):
            return copy.deepcopy(self.profiles)
        if a[:3] == ("runtime", "profile", "create"):
            rp = dict(
                id=f"rp-{len(self.profiles) + 1}",
                daemon_id=a[a.index("--daemon-id") + 1],
                display_name=a[a.index("--display-name") + 1],
                command_name=a[a.index("--command-name") + 1],
                protocol_family=a[a.index("--protocol-family") + 1],
                fixed_args=json.loads(a[a.index("--fixed-args") + 1]),
                enabled=True,
            )
            self.profiles.append(rp)
            self.rows.append(dict(
                id=f"rt-profile-{len(self.profiles)}",
                provider="claude",
                profile_id=rp["id"],
                daemon_id=rp["daemon_id"],
                owner_id="owner",
                status="online",
            ))
            return copy.deepcopy(rp)
        if a[:3] == ("runtime", "profile", "update"):
            rp = next(p for p in self.profiles if p["id"] == a[3])
            if "--command-name" in a:
                rp["command_name"] = a[a.index("--command-name") + 1]
            if "--fixed-args" in a:
                rp["fixed_args"] = json.loads(a[a.index("--fixed-args") + 1])
            if "--enabled" in a:
                rp["enabled"] = True
            if "--disabled" in a:
                rp["enabled"] = False
            return copy.deepcopy(rp)
        if a[:2] == ("agent", "avatar"):
            agent = next(x for x in self.agents if x["id"] == a[2])
            upload_id = "portrait-" + a[2]
            agent["avatar_url"] = "/api/avatars/signature/" + upload_id + ".png"
            return dict(agent_id=a[2], id=upload_id, avatar_url=agent["avatar_url"])
        if a[:2]==("agent","get"):
            return copy.deepcopy(next(x for x in self.agents if x["id"]==a[2]))
        if a[:2] == ("agent", "tasks"):
            return [copy.deepcopy(row) for rows in self.issue_runs.values() for row in rows if row.get("agent_id") == a[2]]
        if a[:2]==("agent","create"):
            raw_inst = a[a.index("--instructions")+1]
            lines = raw_inst.splitlines()
            role = "issuebot" if "MTW_NATIVE_ISSUEBOT 1" in lines else "dispatch"
            if "MTW_NATIVE_EXPLOREBOT 1" in lines:
                role = "explorebot"
            if "MTW_NATIVE_FEATUREBOT 1" in lines or "MTW_NATIVE_SCANBOT 1" in lines:
                role = "scanbot"
            if "MTW_NATIVE_TESTCASEBOT 1" in lines or "MTW_NATIVE_TESTBOT 1" in lines:
                role = "testbot"
            if "MTW_NATIVE_GENERALBOT 1" in lines:
                role = "generalbot"
            if raw_inst.startswith("MTW_WATCHDOG "):
                role = "watchdog"
            if raw_inst.startswith("MTW_GENERAL_PATROL "):
                role = "patrol"
            agent=dict(id=role,workspace_id="ws",name=a[a.index("--name")+1],owner_id="owner",runtime_id=a[a.index("--runtime-id")+1],status="idle",permission_mode="private",max_concurrent_tasks=int(a[a.index("--max-concurrent-tasks")+1]),
                       instructions=raw_inst,model=a[a.index("--model")+1] if "--model" in a else "",thinking_level=a[a.index("--thinking-level")+1] if "--thinking-level" in a else "")
            if "--permission-mode" in a:
                agent["permission_mode"] = a[a.index("--permission-mode")+1]
                agent["public_to_workspace"] = "--public-to-workspace" in a
                agent["public_to_member_ids"] = [a[i+1] for i,v in enumerate(a) if v=="--public-to-member"]
            agent["custom_args"]=json.loads(a[a.index("--custom-args")+1]) if "--custom-args" in a else []
            self.agents.append(agent)
            return copy.deepcopy(agent)
        if a[:2]==("agent","update"):
            agent=next(x for x in self.agents if x["id"]==a[2])
            for flag,key in (("--runtime-id","runtime_id"),("--instructions","instructions"),("--name","name"),("--model","model"),("--thinking-level","thinking_level"),("--permission-mode","permission_mode")):
                if flag in a:
                    agent[key] = a[a.index(flag) + 1]
            if "--custom-args" in a:
                agent["custom_args"] = json.loads(a[a.index("--custom-args") + 1])
            if "--max-concurrent-tasks" in a:
                agent["max_concurrent_tasks"] = int(a[a.index("--max-concurrent-tasks")+1])
            if "--permission-mode" in a:
                agent["public_to_workspace"] = "--public-to-workspace" in a
                agent["public_to_member_ids"] = [a[i+1] for i,v in enumerate(a) if v=="--public-to-member"]
            return copy.deepcopy(agent)
        if a[:2]==("agent","archive"):
            next(x for x in self.agents if x["id"]==a[2]).update(archived_at="now",status="archived")
            return {}
        if a[:2]==("label","list"):
            return [dict(id="control-label",name="mtw:type:dispatch-control",usage_count=0)]
        if a[:2]==("issue","create"):
            status = a[a.index("--status")+1] if "--status" in a else "backlog"
            issue=dict(id="control",project_id="project",creator_id="owner",creator_type="member",title=a[a.index("--title")+1],description=kw["stdin"].replace("\n","\r\n"),status=status,metadata={},labels=[],assignee_id=None)
            self.issues["control"]=issue
            return copy.deepcopy(issue)
        if a[:2]==("issue","status"):
            self.issues[a[2]]["status"]=a[3]
            return copy.deepcopy(self.issues[a[2]])
        if a[:2]==("issue","get"):
            if a[2] not in self.issues:
                raise RuntimeError("issue not found")
            return copy.deepcopy(self.issues[a[2]])
        if a[:2]==("issue","list"):
            rows = list(self.issues.values())
            if "--include-closed" not in a:
                rows = [i for i in rows if i.get("status") != "cancelled"]
            return {"issues": copy.deepcopy(rows), "has_more": False}
        if a[:3]==("issue","label","add"):
            self.issues[a[3]]["labels"]=[dict(id="control-label",name="mtw:type:dispatch-control")]
            return {}
        if a[:3]==("issue","metadata","set"):
            self.issues[a[3]]["metadata"][a[a.index("--key")+1]]=a[a.index("--value")+1]
            return {}
        if a[:3] == ("issue", "metadata", "delete"):
            self.issues[a[3]]["metadata"].pop(a[a.index("--key")+1], None)
            return {}
        if a[:2]==("issue","runs"):
            rows = self.issue_runs.get(a[2], [])
            if "--active" in a:
                rows = [row for row in rows if row.get("status") not in native.TERMINAL]
            return copy.deepcopy(rows)
        if a[:2]==("issue","delete"):
            self.issues.pop(a[2])
            return {}
        if a[:3]==("user","profile","get"):
            return self.user
        if a[:2]==("autopilot","list"):
            return {"autopilots":copy.deepcopy(list(self.autos.values()))}
        if a[:2]==("autopilot","create"):
            title=a[a.index("--title")+1]
            ap_id = {
                "mtw:Dispatchbot派发QA探索提单": "qa-ap",
                "mtw:Explorebot探索与提单": "qa-ap",
                "mtw:Dispatchbot推进QA会话": "qa-handoff-ap",
                "mtw:Explorebot推进探索会话": "qa-handoff-ap",
                "mtw:Dispatchbot派发Dev处理工单": "native-ap",
                "mtw:Dispatchbot统一派发工单": "native-ap",
                "mtw:Scanbot功能扫描": "scan-ap",
                "mtw:Watchdog 健康巡检": "watchdog-ap",
            }[title]
            ap=dict(id=ap_id,workspace_id="ws",title=title,project_id=a[a.index("--project")+1],assignee_id=a[a.index("--agent")+1],description=a[a.index("--description")+1],execution_mode="run_only",status="active",created_by_id=self.user["id"],created_by_type="member")
            self.rule_version += 1
            ap["updated_at"] = f"2026-12-31T00:00:00.{self.rule_version:06d}Z"
            self.autos[ap["id"]] = ap
            self.triggers[ap["id"]] = []
            return {"autopilot":copy.deepcopy(ap)}
        if a[:2]==("autopilot","get"):
            return {"autopilot":copy.deepcopy(self.autos[a[2]]),"triggers":copy.deepcopy(self.triggers[a[2]])}
        if a[:2]==("autopilot","runs"):
            self.assertIn(a[2], self.autos)
            rows = copy.deepcopy(self.runs.get(a[2], []))
            offset = int(a[a.index("--offset")+1]) if "--offset" in a else 0
            limit = int(a[a.index("--limit")+1]) if "--limit" in a else len(rows)
            return {"runs": rows[offset:offset+limit], "total": len(rows)}
        if a[:2]==("autopilot","trigger"):
            self.assertIn(a[2], self.autos)
            self.assertEqual(self.autos[a[2]]["status"], "active")
            self.assertFalse(self.issues["control"]["metadata"].get("mtw_native_operator_hold"))
            self.assertFalse(self.issues["control"]["metadata"].get("mtw_admin_transfer"))
            return {"run_id": "scan-run"}
        if a[:2]==("autopilot","trigger-add"):
            self.triggers[a[2]].append(
                dict(
                    id="trigger",
                    autopilot_id=a[2],
                    created_by_type="member",
                    created_by_id="owner",
                    kind="schedule",
                    next_run_at="2099-01-01T00:00:00Z",
                    enabled=True,
                    cron_expression=a[a.index("--cron") + 1],
                    timezone=a[a.index("--timezone") + 1],
                )
            )
            return {}
        if a[:2] == ("autopilot", "trigger-delete"):
            self.triggers[a[2]] = [t for t in self.triggers[a[2]] if t["id"] != a[3]]
            self.rule_version += 1
            self.autos[a[2]]["updated_at"] = f"2026-12-31T00:00:00.{self.rule_version:06d}Z"
            return {}
        if a[:2]==("autopilot","trigger-update"):
            trigger = next(t for t in self.triggers[a[2]] if t["id"] == a[3])
            for flag, key in (("--cron", "cron_expression"), ("--timezone", "timezone")):
                if flag in a:
                    trigger[key] = a[a.index(flag) + 1]
            if "--enabled" in a:
                trigger["enabled"] = True
            self.rule_version += 1
            self.autos[a[2]]["updated_at"] = f"2026-12-31T00:00:00.{self.rule_version:06d}Z"
            return {}
        if a[:2]==("autopilot","update"):
            changed = False
            for flag,key in (("--status","status"),("--title","title"),("--description","description"),("--agent","assignee_id"),("--mode","execution_mode")):
                if flag in a:
                    value = a[a.index(flag) + 1]
                    changed = changed or self.autos[a[2]].get(key) != value
                    self.autos[a[2]][key] = value
            if changed:
                self.rule_version += 1
                self.autos[a[2]]["updated_at"] = f"2026-12-31T00:00:00.{self.rule_version:06d}Z"
            return {}
        if a[:2]==("autopilot","delete"):
            self.autos.pop(a[2])
            self.triggers.pop(a[2])
            return {}
        raise AssertionError(a)

    def install(self,apply=True):
        # Match the wizard's request boundary: Git discovery is shared within
        # one update, and a later update still gets fresh reads.
        with multica_api.api_session():
            return native.provision_native(self.team,self.home,self.user,member="alice",rows=self.rows,args=self.args,apply=apply)

    def assert_autopilot_contracts_equal(self, actual, expected):
        self.assertEqual({rid: {k: v for k, v in ap.items() if k != "updated_at"} for rid, ap in actual.items()},
                         {rid: {k: v for k, v in ap.items() if k != "updated_at"} for rid, ap in expected.items()})

    def remove_scan(self, state):
        idx = next(i for i, a in enumerate(state["agents"]) if a["role"] in ("Featurebot", "Scanbot"))
        scanner = state["agents"].pop(idx)
        self.assertEqual(scanner["role"], "Featurebot")
        del state["bindings"][scanner["agent_name"]]
        state.pop("scan_autopilot_id", None)
        self.agents = [a for a in self.agents if a["id"] != "scanbot"]
        self.autos.pop("scan-ap", None)
        self.triggers.pop("scan-ap", None)
        ledger = json.loads((self.home/"resources.json").read_text(encoding="utf-8"))
        ledger["created"] = [e for e in ledger["created"] if e["id"] != "scan-ap"]
        save(self.home / "resources.json", ledger)

    def test_scanbot_upgrade_is_private_scoped_and_preserves_other_rules(self):
        self.args.issue_members = ["alice"]
        self.install()
        state = native.native_state(self.home)
        self.remove_scan(state)
        save(self.home / "native.json", state)
        before = copy.deepcopy(self.autos)
        self.args.node_postfix = ["scan.codex=-catalog"]
        preview = self.install(False)
        self.assertEqual(preview["featurebot"], "PREVIEW_FEATUREBOT")
        self.assertEqual(preview["scanbot"], "PREVIEW_SCANBOT")
        self.assertEqual(before, self.autos)
        team = self.install()
        self.assertNotIn("scan_autopilot", team)
        self.assertNotIn("scan-ap", self.autos)
        self.assertEqual(team["featurebot"], "scanbot")
        self.assertEqual(team["scanbot"], "scanbot")
        self.assertEqual(self.autos, before)
        self.assertEqual(set(native.native_state(self.home)["embedded"]["pools"]), set(setup.ROLES) | {"scan"})
        agent = self.remote("agent","get","scanbot")
        self.assertEqual(agent["name"], "mtw:Feature-alice-catalog")
        self.assertEqual(agent["permission_mode"], "private")
        self.assertTrue(setup.matches_scope(team, agent, "feature"))
        path = ".mtw/features/index.json"
        for value in (path, "git log", "OLD..BASE", ":(exclude).mtw/features/**",
                      "git add --", "dev_checks.py", "dispatch_runtime.py",
                      "regression", "MTW_NATIVE_FEATUREBOT 1", "MTW_NATIVE_UNIFIED_INTAKE 1",
                      "MTW_ISSUE_WORKSPACE", "MTW_NATIVE_PRECOMMIT 2"):
            self.assertIn(value, agent["instructions"])
        self.assertNotRegex(agent["instructions"], r"__[A-Z_]+__")
        self.assertNotIn("MTW_NATIVE_WORKER", agent["instructions"])
        self.assertIn(path, (setup.ROOT / "scripts/native_dispatch.py").read_text(encoding="utf-8"))
        self.assertIn("MTW_NATIVE_PY_DISPATCH 1", self.remote("agent", "get", "dispatch")["instructions"])

    def test_split_grant_persists_only_for_the_same_scope(self):
        self.args.scan_publish = "split"
        self.install()
        state = native.native_state(self.home)
        grant = state["scan_git_authorization"]
        folder = ".mtw/features"
        self.assertEqual(grant["scope"]["parts_dir"], folder)
        text = self.remote("agent", "get", "scanbot")["instructions"]
        for marker in ("清单模式=split", folder + "/", "MTW_NATIVE_SCAN_PARTS 1",
                       f"索引 branch={state['branch']}，索引及分片 scope={scope_digest(state)}",
                       "MTW_NATIVE_SCAN_FEATURE_DIRS 1", "mtw-features-v2", "禁通配符"):
            self.assertIn(marker, text)
        self.assertEqual(state["embedded"]["scan_publish"], "split")
        self.args.scan_publish = None
        self.assertEqual(wizard.select_scan_publish(self.args, self.team, "owner", state), "split")
        self.assertIsNone(native.scan_authorization(self.team, "other", state, None)["publish"])
        grant["scope"]["parts_dir"] = ".mtw/features/other"
        self.assertIsNone(native.scan_authorization(self.team, "owner", state, None)["publish"])
        self.assertNotIn("parts_dir", native.scan_authorization(self.team, "owner", state, "allow")["scope"])

    def test_worker_limits_embedded_and_mismatch_rejected(self):
        limits = dict(qa=3, dev=5, review=5, verify=4)
        workers = list(self.agents)
        for a in workers:
            role = a["id"]
            a["max_concurrent_tasks"] = limits[role]
            a["instructions"] = f"MTW_NATIVE_CONCURRENCY {limits[role]}\n" + a["instructions"]
        team = self.install()
        state = native.native_state(self.home)
        self.assertEqual(team["worker_limits"], limits)
        self.assertEqual(state["worker_limits"], limits)
        for role in setup.ROLES:
            self.assertEqual(state["embedded"]["pools"][role][0]["max_concurrent_tasks"], limits[role])
        dispatch = self.remote("agent","get","dispatch")
        self.assertEqual(dispatch["max_concurrent_tasks"], 1)
        self.assertIn("MTW_NATIVE_WORKER_CONCURRENCY 1", dispatch["instructions"])
        self.assertIn("MTW_NATIVE_PY_DISPATCH 1", dispatch["instructions"])
        py_dispatch = (setup.ROOT / "scripts/native_dispatch.py").read_text(encoding="utf-8")
        for text in ("dev_parallel_max_writes_per_pass", "qa_parallel_max_writes_per_pass", "open_findings >= 15",
                     "worker_concurrency_matches", "_agent_active_tasks"):
            self.assertIn(text, py_dispatch)
        for worker in workers:
            old = worker["max_concurrent_tasks"]
            worker["max_concurrent_tasks"] = 2
            with self.subTest(role=worker["id"]), self.assertRaisesRegex(ValueError, "Upgrade/authorize"):
                self.install(False)
            worker["max_concurrent_tasks"] = old

    def add_legacy_scan(self):
        from native_autopilots import legacy_scan_spec
        state = native.native_state(self.home)
        spec = legacy_scan_spec(state)
        self.autos["scan-ap"] = dict(self.autos["native-ap"], id="scan-ap", title=spec["title"],
                                     assignee_id="scanbot", description=spec["prompt"])
        self.triggers["scan-ap"] = [dict(id="old-scan-trigger", enabled=True, cron_expression=spec["cron"],
                                         timezone="Asia/Shanghai")]
        state["scan_autopilot_id"] = "scan-ap"
        save(self.home / "native.json", state)
        ledger = json.loads((self.home / "resources.json").read_text(encoding="utf8"))
        old = copy.deepcopy(next(r for r in ledger["created"] if r["id"] == "native-ap"))
        old.update(id="scan-ap", name=self.autos["scan-ap"]["title"])
        old["details"].update(assignee_id="scanbot", description=spec["prompt"])
        ledger["created"].append(old)
        save(self.home / "resources.json", ledger)

    def test_manual_scan_pause_and_identity_are_preserved(self):
        self.install()
        self.add_legacy_scan()
        self.install()
        state = native.native_state(self.home)
        self.assertNotIn("scan_autopilot_id", state)
        self.assertEqual(state["retired_scan_autopilot_id"], "scan-ap")
        self.assertEqual(self.autos["scan-ap"]["status"], "paused")
        self.assertEqual(self.autos["qa-ap"]["status"], "active")
        self.autos["scan-ap"]["assignee_id"] = "dispatch"
        with self.assertRaisesRegex(ValueError, "Scanbot Autopilot identity changed"):
            self.install()

    def test_merge_slot_policy_and_upgrade_guard(self):
        self.install()
        meta = self.issues["control"]["metadata"]
        live = json.loads(meta["mtw_native_merge_policy"])
        self.assertEqual(live["merge_slot"], MERGE_SLOT_KEY)
        self.assertEqual(live["max_concurrent_merges"], 1)
        text = self.remote("agent","get","dispatch")["instructions"]
        self.assertIn(MERGE_SLOT_MARKER, text)
        self.assertIn("MTW_NATIVE_PY_DISPATCH 1", text)
        self.assertNotIn("全项目至多一个 Verify", text)
        py_dispatch = (setup.ROOT / "scripts/native_dispatch.py").read_text(encoding="utf-8")
        for term in ("MERGE_SLOT_KEY", "merge_slot_action", "_release_merge_slot_if_held"):
            self.assertIn(term, py_dispatch)
        verify = next(a for a in self.agents if a["id"] == "verify")
        before = verify["instructions"]
        verify["instructions"] = before.replace(MERGE_SLOT_MARKER, "")
        with self.assertRaisesRegex(ValueError, "Upgrade/authorize"):
            self.install(False)
        verify["instructions"] = before
        meta[MERGE_SLOT_KEY] = "unresolved"
        with self.assertRaisesRegex(ValueError, "自动合并票据"):
            self.install(False)
        self.assertEqual(meta[MERGE_SLOT_KEY], "unresolved")

    def test_serial_merge_slot_checks_exact_ticket_and_does_not_steal_on_timeout(self):
        one = dict(scope="scope",issue="one",pr=1,commit="a"*40,base="b"*40,ticket="t1",verify="v")
        two = dict(one,issue="two",pr=2,ticket="t2")
        meta = {"mtw_native_scope":"scope"}
        self.assertEqual(merge_slot_action(meta,one), "wait")
        self.assertEqual(merge_slot_action(meta,one,ready=True), "reserve")
        meta[MERGE_SLOT_KEY] = json.dumps(one)
        self.assertEqual(merge_slot_action(meta,one,ready=True), "resume")
        for other in (two,dict(one,base="c"*40),dict(one,commit="d"*40),dict(one,verify="other"),
                      dict(one,ticket="stale"),dict(one,pr=3),dict(one,scope="other")):
            self.assertEqual(merge_slot_action(meta,other,ready=True), "hold")
            self.assertEqual(merge_slot_action(meta,other,terminal=True,settled=True), "hold")
        self.assertEqual(merge_slot_action(meta,one,terminal=True), "hold")
        self.assertEqual(merge_slot_action(meta,one,settled=True), "hold")
        self.assertEqual(merge_slot_action(meta,one,terminal=True,settled=True), "release")
        for bad in (None, "", "invalid", "{}", json.dumps(dict(one,pr=True))):
            meta[MERGE_SLOT_KEY] = bad
            self.assertEqual(merge_slot_action(meta,two,ready=True), "hold")
        del meta[MERGE_SLOT_KEY]
        self.assertEqual(merge_slot_action(meta,two,ready=True), "reserve")

    def test_pending_ci_wait_is_not_an_infrastructure_failure(self):
        self.assertEqual(transition("verify","awaiting_ci",2,stage="mtw:verify:ci",pr_state="OPEN"),
                         dict(POLICY["transitions"]["verify:awaiting_ci"],action="wait",attempts=2))
        for stage,state in (("mtw:verify:ci","MERGED"),("mtw:verify:ci","CLOSED"),("mtw:verify:stage-1","OPEN")):
            self.assertEqual(transition("verify","awaiting_ci",stage=stage,pr_state=state)["action"],"human")

    def test_qa_awaiting_deploy_waits_bounded_and_resumes_without_failure(self):
        self.assertEqual(transition("qa", "awaiting_deploy", 2),
                         dict(POLICY["transitions"]["qa:awaiting_deploy"], action="wait", attempts=2))
        self.assertEqual(transition("qa", "awaiting_deploy", stage="mtw:review:pending")["action"], "human")
        self.assertEqual(transition("dev", "awaiting_deploy")["action"], "human")
        self.assertEqual(qa_deploy_action(available=True, matched=True), "ready")
        for state in ("pending", "queued", "in_progress", "waiting", "requested", "rolling"):
            self.assertEqual(qa_deploy_action(available=True, matched=False, deploy_state=state,
                                              wait_count=POLICY["qa_deploy_wait_budget"] - 1,
                                              elapsed_seconds=POLICY["qa_deploy_wait_seconds"] - 1),
                             "awaiting_deploy")
        for bad in (
            dict(available=False, matched=True, deploy_state="in_progress"),
            dict(available=False, matched=False, deploy_state="in_progress"),
            dict(available=True, matched=False, deploy_state="failure"),
            dict(available=True, matched=False, deploy_state="cancelled"),
            dict(available=True, matched=False, deploy_state="completed"),
            dict(available=True, matched=False, deploy_state="unknown"),
            dict(available=True, matched=False, deploy_state="in_progress", wait_count=POLICY["qa_deploy_wait_budget"]),
            dict(available=True, matched=False, deploy_state="in_progress", elapsed_seconds=POLICY["qa_deploy_wait_seconds"]),
            dict(available=True, matched=False, deploy_state="in_progress", wait_count=-1),
            dict(available=True, matched=False, deploy_state="in_progress", elapsed_seconds=True),
        ):
            with self.subTest(bad=bad):
                self.assertEqual(qa_deploy_action(**bad), "human")

    def test_ci_configuration_persists_and_old_verify_is_rejected(self):
        team = self.install()
        self.assertEqual(team["ci_mode"], "configured")
        state = native.native_state(self.home)
        self.assertEqual(state["embedded"]["ci_checks"], ["Skill validation"])
        self.assertEqual(state["ci_mode"], team["ci_mode"])
        text = self.remote("agent", "get", "dispatch")["instructions"]
        self.assertIn("MTW_NATIVE_CI_POLICY 1", text)
        self.assertIn("MTW_NATIVE_PY_DISPATCH 1", text)
        self.assertNotIn("__CI_INSTRUCTIONS__", text)
        py_dispatch = (setup.ROOT / "scripts/native_dispatch.py").read_text(encoding="utf-8")
        self.assertIn('"pr", "checks"', py_dispatch)
        self.args.ci_checks = None
        self.assertEqual(self.install(False)["ci_checks"], ["Skill validation"])
        self.args.ci_mode = "strict"
        self.assertEqual(self.install(False)["ci_checks"], [])
        self.assertEqual(native.native_state(self.home), state)
        self.install()
        self.assertEqual(native.native_state(self.home)["embedded"]["ci_mode"], "strict")
        self.args.ci_mode = None
        self.assertEqual(self.install(False)["ci_mode"], "strict")
        worker = next(a for a in self.agents if a["id"] == "verify")
        worker["instructions"] = worker["instructions"].replace("MTW_NATIVE_CI_POLICY 1", "")
        with self.assertRaisesRegex(ValueError, "Upgrade/authorize"):
            self.install(False)

    def test_verify_grant_required_and_never_delegated_to_dispatch(self):
        verify = next(a for a in self.agents if a["id"] == "verify")
        original = verify["instructions"]
        for invalid in ("", "MTW_VERIFY_MERGE yes", "MTW_VERIFY_MERGE allow\nMTW_VERIFY_MERGE deny"):
            verify["instructions"] = original.replace("MTW_VERIFY_MERGE allow", invalid)
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "Verify merge policy"):
                self.install()
            self.assertFalse(self.autos)
        verify["instructions"] = original.replace("MTW_VERIFY_MERGE allow", "MTW_VERIFY_MERGE deny")
        self.assertEqual(self.install()["merge_policy"], "auto")
        text = self.remote("agent", "get", "dispatch")["instructions"]
        self.assertNotIn("gh pr merge", text)
        self.assertIn("MTW_NATIVE_PY_DISPATCH 1", text)
        py_dispatch = (setup.ROOT / "scripts/native_dispatch.py").read_text(encoding="utf-8")
        self.assertNotIn("gh pr merge", py_dispatch)
        self.assertIn("verify_merge_grant", py_dispatch)
        self.assertIn("post_merge_plan", py_dispatch)

    def test_merge_policy_readback_mismatch_blocks_activation(self):
        def stale(*args, **kwargs):
            result = self.remote(*args, **kwargs)
            if args[:3] == ("issue", "get", "control"):
                result["metadata"].pop("mtw_native_merge_policy", None)
            return result

        with patch.object(native, "cli", side_effect=stale), self.assertRaisesRegex(ValueError, "policy read-back"):
            self.install()
        self.assertFalse(self.autos)

    def test_auto_merge_default_manual_override_and_reuse(self):
        self.assertEqual(self.install(False)["merge_policy"], "auto")
        self.assertFalse((self.home / "native.json").exists())
        self.assertEqual(self.install()["merge_policy"], "auto")
        def instructions():
            return self.remote("agent", "get", "dispatch")["instructions"]
        initial = instructions()
        self.assertIn('"merge_policy":"auto"', initial)
        self.assertIn("MTW_NATIVE_PY_DISPATCH 1", initial)
        self.assertIn("native_dispatch.py", initial)
        self.assertNotIn("gh pr merge", initial)
        self.assertNotIn("--match-head-commit", initial)
        py_dispatch = (setup.ROOT / "scripts/native_dispatch.py").read_text(encoding="utf-8")
        self.assertNotIn("gh pr merge", py_dispatch)
        self.assertIn("mtw:verify:stage-2", py_dispatch)
        def live_policy():
            return json.loads(self.issues["control"]["metadata"]["mtw_native_merge_policy"])
        self.assertEqual(live_policy()["merge_policy"], "auto")
        self.assertEqual(live_policy()["merge_role"], "verify")
        self.args.merge_policy = "manual"
        self.assertEqual(self.install(False)["merge_policy"], "manual")
        self.assertEqual(instructions(), initial)
        self.install()
        self.assertEqual(live_policy()["merge_policy"], "manual")
        self.assertIn('"merge_policy":"manual"', instructions())
        self.assertNotIn("gh pr merge", instructions())
        self.assertIn("post_merge_plan", py_dispatch)
        self.assertIn("fast_forward", py_dispatch)
        self.assertIn("mtw_fast_forward", py_dispatch)
        self.assertIn("mtw:verify:stage-2", py_dispatch)
        self.args.merge_policy = None
        self.assertEqual(self.install()["merge_policy"], "manual")
        state = native.native_state(self.home)
        self.assertEqual(state["embedded"]["merge_policy"], "manual")
        del state["merge_policy"]
        save(self.home / "native.json", state)
        self.assertEqual(self.install(False)["merge_policy"], "manual")
        self.args.merge_policy = "auto"
        self.install()
        self.assertEqual(instructions(), initial)

    def test_scan_publish_is_independent_of_verify_and_scoped_to_target(self):
        self.args.scan_publish = None
        buf = io.StringIO()
        with redirect_stdout(buf), self.assertRaises(wizard.ChoiceRequired):
            wizard.select_scan_publish(self.args, self.team, "owner", {})
        prompt_out = buf.getvalue()
        self.assertIn("[split]", prompt_out)
        self.assertIn("[deny]", prompt_out)
        self.assertNotIn("[allow]", prompt_out)
        self.args.scan_publish = "allow"
        self.install()
        state = native.native_state(self.home)
        self.args.scan_publish = None
        self.assertEqual(wizard.select_scan_publish(self.args, self.team, "owner", state), "allow")
        with self.assertRaises(wizard.ChoiceRequired):
            wizard.select_scan_publish(self.args, dict(self.team, branch="other"), "owner", state)
        self.args.scan_publish = "deny"
        self.install()
        self.assertIn("清单模式=deny", self.remote("agent", "get", "scanbot")["instructions"])
        self.assertEqual(native.native_state(self.home)["embedded"]["scan_publish"], "deny")

    def test_reuse_migrates_authorized_legacy_writes_to_the_canonical_index(self):
        self.install()
        legacy = ".mtw/features/" + scope_digest(self.team)
        self.args.scan_publish = None
        self.args.merge_policy = None
        for decision in ("allow", "split"):
            state = native.native_state(self.home)
            grant = state["scan_git_authorization"]
            grant["publish"] = decision
            grant["scope"]["path"] = legacy + ".json"
            if decision == "split":
                grant["scope"]["parts_dir"] = legacy
            save(self.home / "native.json", state)
            wizard.select_admin_options(self.args, self.team, "owner", state)
            self.install()
            migrated = native.native_state(self.home)["scan_git_authorization"]
            self.assertEqual(migrated["publish"], decision)
            self.assertEqual(migrated["scope"]["path"], ".mtw/features/index.json")
            if decision == "split":
                self.assertEqual(migrated["scope"]["parts_dir"], ".mtw/features")
            text = self.remote("agent", "get", "scanbot")["instructions"]
            self.assertNotIn(legacy + ".json", text)
            self.assertNotIn(legacy + "/", text)
            self.assertIn(".mtw/features/index.json", text)
            self.assertIsNone(native.scan_authorization(self.team, "other", state, None)["publish"])
        self.args.scan_publish = "split"
        self.install()
        self.assertEqual(native.native_state(self.home)["scan_git_authorization"]["scope"]["path"],
                         ".mtw/features/index.json")

    def test_custom_worktree_root_places_bootstrap_issue_and_cleanup_paths(self):
        from issue_workspace import resolve_worktree_root, workspace_policy
        wt_root = self.repo.parent / "worktree" / "mtw"
        with self.assertRaises(ValueError):
            resolve_worktree_root(self.repo, str(self.repo / "sub"))
        with self.assertRaises(ValueError):
            resolve_worktree_root(self.repo, "relative/path")
        self.args.worktree_root = str(wt_root)
        self.team["worktree_root"] = str(wt_root)
        self.install()
        state = native.native_state(self.home)
        self.assertEqual(state["worktree_root"], str(wt_root))
        for entry in state["agents"]:
            self.assertEqual(Path(entry["working_directory"]).parent, wt_root)
        policy = workspace_policy(self.repo, state, setup.common(self.repo))
        self.assertEqual(Path(policy["root"]).parent, wt_root)
        paths, _ = cleanup.local_paths(state, state["agents"])
        self.assertTrue(all(p.parent == wt_root for p in paths))
        self.args.worktree_root = str(self.repo.parent / "alternate")
        with self.assertRaisesRegex(ValueError, "worktree_root"):
            self.install(False)

    def test_cleanup_resumes_after_scan_rule_was_deleted(self):
        self.cleanup_after_one_deleted_rule("qa-ap")

    def add_legacy_ci(self):
        from native_autopilots import legacy_ci_spec
        state = native.native_state(self.home)
        spec = legacy_ci_spec(state)
        self.autos["ci-ap"] = dict(self.autos["native-ap"], id="ci-ap", title="mtw:CI失败Dev修复",
                                   description=spec["prompt"])
        self.triggers["ci-ap"] = [dict(id="old-trigger", enabled=True, cron_expression=spec["cron"],
                                       timezone="Asia/Shanghai")]
        state["ci_autopilot_id"] = "ci-ap"
        save(self.home / "native.json", state)
        ledger = json.loads((self.home / "resources.json").read_text(encoding="utf8"))
        old = copy.deepcopy(next(r for r in ledger["created"] if r["id"] == "native-ap"))
        old.update(id="ci-ap", name=self.autos["ci-ap"]["title"])
        old["details"]["description"] = spec["prompt"]
        ledger["created"].append(old)
        save(self.home / "resources.json", ledger)

    def test_ci_upgrade_retires_only_verified_rule_and_preserves_history(self):
        self.install()
        self.add_legacy_ci()
        self.autos["native-ap"]["status"] = "paused"
        before = copy.deepcopy(self.autos)
        self.install(False)
        self.assertEqual(before, self.autos)
        team = self.install()
        self.assertNotIn("ci_autopilot", team)
        state = native.native_state(self.home)
        self.assertNotIn("ci_autopilot_id", state)
        self.assertEqual(state["retired_ci_autopilot_id"], "ci-ap")
        before["ci-ap"]["status"] = "paused"
        self.assert_autopilot_contracts_equal(before, self.autos)
        self.autos["native-ap"]["status"] = "active"
        self.install()
        self.assertEqual(self.autos["ci-ap"]["status"], "paused")
        self.autos["ci-ap"]["assignee_id"] = "other"
        with self.assertRaisesRegex(ValueError, "CI repair Autopilot identity"):
            self.install()

    def test_ci_repair_will_not_adopt_another_rule_by_prompt(self):
        self.install()
        self.add_legacy_ci()
        self.autos["collision"] = dict(self.autos["ci-ap"], id="collision", title="different")
        with self.assertRaisesRegex(ValueError, "already owns"):
            self.install(False)

    def test_preview_does_not_register_or_write_local_state(self):
        before=list(self.home.iterdir())
        planned=self.install(False)
        self.assertEqual(planned["dispatch_backend"],"multica-native")
        self.assertEqual(planned["issuebot"], "PREVIEW_ISSUEBOT")
        self.assertEqual(before,list(self.home.iterdir()))
        self.assertFalse(any(a[1] in {"create","update","trigger-add"} for a in self.calls))

    def test_issuebot_requires_admin_mode_and_management_identity(self):
        self.team["installation_mode"] = "member"
        with self.assertRaisesRegex(ValueError, "admin mode"):
            self.install()
        self.team["installation_mode"] = "admin"
        self.member_role = "member"
        with self.assertRaisesRegex(ValueError, "管理员"):
            self.install()
        self.assertEqual(self.agents, self.workers)
        self.assertFalse(self.autos or self.issues)

    def test_chat_intake_is_scoped_and_separate_from_dispatch_and_qa(self):
        self.args.node_postfix = ["issue.codex=-chat"]
        team = self.install()
        state = native.native_state(self.home)
        intake = state["agents"][1]
        self.assertEqual(intake["role"], "Issuebot")
        self.assertEqual(intake["agent_name"], "mtw:Issue-alice-chat")
        self.assertEqual(intake["agent_id"], team["issuebot"])
        agent = self.remote("agent", "get", team["issuebot"])
        self.assertTrue(setup.matches_scope(team, agent, "issue"))
        self.assertEqual(agent["permission_mode"], "private")
        expected = provision.ISSUEBOT_WINDOWS_ARGS if sys.platform == "win32" else []
        self.assertEqual(agent["custom_args"], expected)
        self.assertEqual(intake["custom_args"], expected)
        self.assertEqual(agent["model"], state["agents"][0]["model"])
        self.assertEqual(agent["max_concurrent_tasks"], 2)
        self.assertEqual(state["issue_concurrency"], 2)
        self.assertFalse(state["issue_public_to_workspace"])
        self.assertNotIn(team["issuebot"], state["embedded"]["qa_origin_agent_ids"])
        self.assertEqual(state["embedded"]["issue_origin_agent_ids"], [team["issuebot"]])
        self.assertEqual(state["embedded"]["issue_bug_source_label"], "mtw:source:issuebot")
        self.assertEqual(set(state["embedded"]["pools"]), set(setup.ROLES) | {"scan"})
        instructions = agent["instructions"]
        for guard in ("MTW_NATIVE_CHAT_ISOLATION 1", "chat_id", "thread_id", "sender_open_id",
                      "message_id", "不同人的草稿", "每次创建前立即再查重", "并发重复"):
            self.assertIn(guard, instructions)
        self.assertEqual(instructions, Path(intake["instructions"]).read_text(encoding="utf-8"))
        for text in ("MTW_NATIVE_ISSUEBOT 1", "Multica Chat", "飞书私聊", "飞书群聊", "明确 @", "查重",
                     'external_intake.py" --issue 原单编号 --kind KIND', "指派即为受理请求",
                     "仅 queued", "不建子单", "不重建", "排除原单自身",
                     'issue_intake.py" --workspace-id ws --project project --scope',
                     'intake_handoff.py" --workspace-id ws --project project --scope',
                     '--title "mtw:[kind] <稳定标题>"',
                     "--description-stdin", "issue get", "未分配", "不盲目重试", "禁止修改已有业务单",
                     "mtw_native_scope", "mtw:type:bug", "mtw:type:feature", "mtw:type:optimization",
                     "mtw:type:testcase", "mtw:type:catalog", "mtw:type:explore", "mtw:intake:pending",
                     "mtw:attempt:0", "mtw:source:issuebot"):
            self.assertIn(text, instructions)
        for text in ("__PROJECT__", "__SCOPE__", "MTW_NATIVE_WORKER", "--assignee", "--allow-duplicate"):
            self.assertNotIn(text, instructions)

    def test_workspace_issuebot_preserves_private_workers_and_explicit_limit(self):
        self.install()
        before = {a["id"]: (a["permission_mode"], provision.permission_targets(a), a["max_concurrent_tasks"])
                  for a in self.agents if a["id"] != "issuebot"}
        self.args.issue_workspace = True
        self.args.issue_concurrency = 5
        self.install(False)
        issue = next(a for a in self.agents if a["id"]=="issuebot")
        self.assertEqual(issue["permission_mode"], "private")
        team = self.install()
        self.assertEqual(team["issue_concurrency"], 5)
        self.assertTrue(team["issue_public_to_workspace"])
        self.assertEqual(issue["max_concurrent_tasks"], 5)
        self.assertTrue(provision.can_invoke(issue,"new-member"))
        self.assertEqual(provision.permission_targets(issue), {("workspace",None)})
        self.assertEqual(issue["custom_args"], provision.ISSUEBOT_WINDOWS_ARGS if sys.platform == "win32" else [])
        self.assertEqual(before, {a["id"]: (a["permission_mode"], provision.permission_targets(a),
                                         a["max_concurrent_tasks"])
                                  for a in self.agents if a["id"] != "issuebot"})
        self.args.issue_workspace = False
        self.args.issue_concurrency = None
        self.calls.clear()
        self.install()
        self.assertFalse(any(a[:2]==("agent","update") for a in self.calls))
        self.assertTrue(native.native_state(self.home)["issue_public_to_workspace"])
        self.assertEqual(native.native_state(self.home)["agents"][1]["max_concurrent_tasks"], 5)
        self.args.issue_members = ["alice"]
        self.install()
        self.assertFalse(provision.can_invoke(issue,"new-member"))
        self.assertTrue(provision.can_invoke(issue,"alice"))
        self.assertFalse(native.native_state(self.home)["issue_public_to_workspace"])

    def test_workspace_issuebot_new_and_manual_revocation(self):
        self.args.issue_workspace = True
        self.install()
        issue = next(a for a in self.agents if a["id"]=="issuebot")
        self.assertEqual(provision.permission_targets(issue), {("workspace",None)})
        self.assertEqual(issue["max_concurrent_tasks"],2)
        self.args.issue_workspace = False
        issue.update(permission_mode="private", public_to_workspace=False)
        self.args.issue_concurrency = 2
        self.install()
        self.assertEqual(issue["max_concurrent_tasks"],2)
        self.assertFalse(provision.can_invoke(issue,"alice"))
        self.assertFalse(native.native_state(self.home)["issue_public_to_workspace"])

    def test_issuebot_permissions_do_not_grant_dispatch_and_survive_reuse(self):
        self.args.issue_members = ["alice"]
        self.install()
        self.args.issue_members = None
        self.install()
        self.assertTrue(provision.can_invoke(self.remote("agent", "get", "issuebot"), "alice"))
        self.assertFalse(provision.can_invoke(self.remote("agent", "get", "dispatch"), "alice"))
        self.args.issue_members = []
        self.install()
        self.assertFalse(provision.can_invoke(self.remote("agent", "get", "issuebot"), "alice"))

    def test_legacy_dispatch_upgrade_adds_issuebot_and_scanbot_and_rejects_identity_changes(self):
        self.install()
        state = native.native_state(self.home)
        self.remove_scan(state)
        idx = next(i for i, a in enumerate(state["agents"]) if a["role"] == "Issuebot")
        intake = state["agents"].pop(idx)
        del state["bindings"][intake["agent_name"]]
        save(self.home / "native.json", state)
        self.agents = [a for a in self.agents if a["id"] != "issuebot"]
        self.calls.clear()
        self.install()
        self.assertEqual([a[:2] for a in self.calls if a[1] == "create"],
                         [("agent", "create"), ("agent", "create")])
        self.assertEqual(native.native_state(self.home)["agents"][0], state["agents"][0])
        next(a for a in self.agents if a["id"] == "issuebot")["id"] = "replacement"
        with self.assertRaisesRegex(ValueError, "Issuebot identity changed"):
            self.install()

    def test_lost_issuebot_response_does_not_adopt_by_name_or_duplicate(self):
        def lost(*a, **kw):
            result = self.remote(*a, **kw)
            if a[:2] == ("agent", "create") and result["id"] == "issuebot":
                raise RuntimeError("connection lost")
            return result
        with patch.object(provision, "cli", side_effect=lost), self.assertRaisesRegex(RuntimeError, "connection lost"):
            self.install()
        state = native.native_state(self.home)
        self.assertTrue(state["pending_registration"])
        self.assertEqual(state["agents"][0]["agent_id"], "dispatch")
        with self.assertRaisesRegex(ValueError, "same-name Agent"):
            self.install()
        self.assertFalse(self.autos)
        self.assertEqual(len(self.agents), 6)
        self.args.postfix = "-new"
        with self.assertRaisesRegex(ValueError, "Issuebot identity changed"):
            self.install()

    def test_issuebot_rename_retries_against_the_original_id_after_interruption(self):
        self.install()
        before = native.native_state(self.home)["agents"][1]
        self.args.node_postfix = ["issue.codex=-new"]
        def interrupted(*a, **kw):
            if a[:3] == ("agent", "update", "issuebot"):
                raise RuntimeError("interrupted")
            return self.remote(*a, **kw)
        with patch.object(provision, "cli", side_effect=interrupted), self.assertRaisesRegex(RuntimeError, "interrupted"):
            self.install()
        self.assertEqual(native.native_state(self.home)["agents"][1], before)
        self.install()
        after = native.native_state(self.home)["agents"][1]
        self.assertEqual(after["agent_name"], "mtw:Issue-alice-new")
        self.assertEqual(after["agent_id"], before["agent_id"])
        self.assertEqual(after["working_directory"], before["working_directory"])

    def test_new_dispatch_requires_naming_choice_via_wizard(self):
        self.args.postfix = None
        self.args.node_postfix = None
        self.args.set_id = "default"
        self.args.postfix_selector = lambda old, member, machine, nodes: wizard.select_postfix(
            self.args, old, member, machine, nodes)
        with self.assertRaises(wizard.ChoiceRequired):
            self.install(False)
        self.assertEqual(len(self.agents), 4)
        self.assertFalse(self.issues)
        self.assertFalse(self.autos)
        self.args.postfix = ""
        self.install(False)

    def test_full_native_installation_is_idempotent_and_runtime_instructions_are_native(self):
        team=self.install()
        self.assertEqual(team["dispatch"],"dispatch")
        self.assertEqual(team["explorebot"],"explorebot")
        self.assertEqual(team["featurebot"],"scanbot")
        self.assertEqual(len(self.agents),8)
        self.assertEqual(team["issuebot"], "issuebot")
        self.assertEqual(self.triggers["native-ap"][0]["cron_expression"],"*/5 * * * *")
        self.assertEqual(self.triggers["qa-ap"][0]["cron_expression"],"7,37 * * * *")
        self.assertNotIn("ci-ap", self.triggers)
        self.assertNotIn("scan-ap", self.triggers)
        self.assertNotIn("qa-handoff-ap", self.triggers)
        self.assertEqual({k:a["assignee_id"] for k,a in self.autos.items()},
                         {"native-ap":"dispatch", "qa-ap":"explorebot"})
        self.assertIn("MTW_NATIVE_QA_DISPATCH",self.autos["qa-ap"]["description"])
        state=json.loads((self.home/"native.json").read_text(encoding="utf-8"))
        self.assertEqual(state["embedded"]["dispatcher_agent"],"dispatch")
        self.assertEqual(state["embedded"]["explore_agent"],"explorebot")
        self.assertEqual(state["embedded"]["control_issue"],"control")
        self.assertEqual(self.issues["control"]["title"], "mtw:[control] MTW native dispatch project")
        self.assertEqual(state["embedded"]["qa_bug_source_label"],"mtw:source:qabot")
        self.assertEqual(state["embedded"]["qa_origin_agent_ids"],["qa"])
        explore_instr = self.remote("agent", "get", "explorebot")["instructions"]
        self.assertIn("MTW_NATIVE_EXPLOREBOT 1", explore_instr)
        self.assertIn("MTW_NATIVE_PY_DISPATCH 1", explore_instr)
        self.assertIn("MTW_NATIVE_UNIFIED_INTAKE 1", explore_instr)
        self.assertEqual(state["agents"][0]["model"],"gpt-6.2-sol")
        self.assertEqual(state["agents"][0]["thinking_level"],"medium")
        self.assertEqual(state["agents"][0]["custom_args"],provision.CODEX_ARGS)
        instructions=self.remote("agent", "get", "dispatch")["instructions"]
        self.assertIn("MTW_NATIVE_DISPATCHER 1", instructions)
        self.assertIn("MTW_NATIVE_PY_DISPATCH 1", instructions)
        self.assertIn("native_dispatch.py", instructions)
        self.assertIn("MTW_NATIVE_CI_REPAIR 1", instructions)
        self.assertNotIn("gh pr merge ", instructions)
        self.assertEqual(instructions.splitlines().count(POLICY["delivery_marker"]), 1)
        self.assertIn("MTW_NATIVE_BOT_PAUSE 1", instructions.splitlines())
        embedded_cfg = json.loads(re.findall(r"```json\n(.*?)```", instructions, re.S)[0])
        self.assertEqual(set(embedded_cfg), {"dispatcher_agent", "control_issue", "merge_policy"})
        self.assertEqual(embedded_cfg["dispatcher_agent"], "dispatch")
        self.assertEqual(embedded_cfg["control_issue"], "control")
        py_dispatch = (setup.ROOT / "scripts/native_dispatch.py").read_text(encoding="utf-8")
        for marker in ("mtw_native_ci_heartbeat", "mtw_native_ci_health", "mtw_ci_origin",
                       "mtw_native_ci_intake", "ci_origin_key", "STALE_LIMIT_SECONDS",
                       "dev_parallel_max_writes_per_pass", "precommit-v2", "mtw_next"):
            self.assertIn(marker, py_dispatch)
        self.assertNotIn("__CONFIG__",instructions)
        self.assertNotRegex(instructions, r"__[A-Z_]+__")
        from dispatch_snapshot import config_path
        self.assertIn(str(config_path(self.home, native.native_state(self.home)["embedded"])), instructions)
        self.assertNotIn("native.json", instructions)
        blocks=re.findall(r"```(?:text|json)?\n(.*?)```",instructions,re.S)
        self.assertFalse(any(re.search(r"\b(?:python|node)\s+.*\.py",b) for b in blocks))
        count=len(self.calls)
        self.install()
        self.assertFalse(any(a[1] in {"create","update","trigger-add"} for a in self.calls[count:]))
        self.assertEqual(self.issues["control"]["metadata"]["mtw_native_scope"],scope_digest(self.team))

    def test_update_preserves_server_bot_pause_flags_and_pool_members(self):
        self.install()
        self.issues["control"]["metadata"].update({"mtw_dispatch_pause.qa":"paused", "mtw_dispatch_pause.dev":"paused"})
        before = copy.deepcopy(self.issues["control"]["metadata"])
        state = json.loads((self.home/"native.json").read_text(encoding="utf-8"))
        self.install()
        after = json.loads((self.home/"native.json").read_text(encoding="utf-8"))
        self.assertEqual(self.issues["control"]["metadata"], before)
        self.assertEqual(after["embedded"]["pools"], state["embedded"]["pools"])
        self.assertEqual(after["embedded"]["qa_origin_agent_ids"], state["embedded"]["qa_origin_agent_ids"])

    def test_existing_native_rule_is_not_taken_over_by_name(self):
        self.autos["other"]={"id":"other","title":"Native dispatch project","project_id":"project"}
        with self.assertRaisesRegex(ValueError,"already owns"):
            self.install()
        self.assertEqual(len(self.agents),4)
        self.assertFalse(self.issues)

    def test_qa_legacy_interval_migrates_on_the_same_trigger(self):
        self.install()
        for legacy in ('0 */2 * * *', '*/30 * * * *'):
            self.triggers['qa-ap'][0]['cron_expression']=legacy
            before=copy.deepcopy(self.triggers)
            calls=len(self.calls)
            self.install()
            self.assertEqual(self.triggers['qa-ap'][0]['id'],before['qa-ap'][0]['id'])
            self.assertEqual(self.triggers['qa-ap'][0]['cron_expression'],'7,37 * * * *')
            self.assertEqual(self.triggers['native-ap'],before['native-ap'])
            self.assertFalse(any(a[:2] in [('autopilot','create'),('autopilot','trigger-add')] for a in self.calls[calls:]))

    def test_dev_legacy_intervals_migrate_in_place_while_rules_remain_paused(self):
        self.install()
        for ap in self.autos.values():
            ap['status'] = 'paused'
        for legacy in ('* * * * *', '*/10 * * * *'):
            self.triggers['native-ap'][0]['cron_expression'] = legacy
            before = copy.deepcopy(self.triggers)
            calls = len(self.calls)
            self.install()
            self.assertEqual(self.triggers['native-ap'][0]['id'], before['native-ap'][0]['id'])
            self.assertEqual(self.triggers['native-ap'][0]['cron_expression'], '*/5 * * * *')
            self.assertEqual(self.triggers['qa-ap'], before['qa-ap'])
            self.assertEqual({a['status'] for a in self.autos.values()}, {'paused'})
            self.assertFalse(any(a[:2] in [('autopilot', 'create'), ('autopilot', 'trigger-add')] for a in self.calls[calls:]))

    def test_operator_hold_survives_update_and_blocks_quota_resume(self):
        self.install()
        state=native.native_state(self.home)
        state['activation']={'status':'quota_blocked','paused_qa_autopilot_ids':['qa-ap']}
        save(self.home/'native.json',state)
        self.issues['control']['metadata']['mtw_native_operator_hold']='optimization'
        self.args.resume_native=True
        self.install()
        self.assertEqual(native.native_state(self.home)['operator_hold'],'optimization')
        self.assertEqual({a['status'] for a in self.autos.values()},{'paused'})
        self.assertEqual(native.activation_decision({'operator_hold':'optimization'},'active',True),('paused',False))

    def test_worker_without_namespaced_labels_blocks_activation(self):
        self.agents[0]["instructions"] = self.agents[0]["instructions"].replace("MTW_NATIVE_LABEL_PREFIX mtw:", "")
        with self.assertRaisesRegex(ValueError, "Upgrade/authorize"):
            self.install()
        self.assertFalse(self.autos)

    def test_precommit_cannot_mix_with_old_workers(self):
        for role in ("dev", "review", "verify"):
            self.agents = copy.deepcopy(self.workers)
            worker = next(agent for agent in self.agents if agent["id"] == role)
            current = worker["instructions"]
            for marker in ("", "MTW_NATIVE_PRECOMMIT 1", "MTW_NATIVE_PRECOMMIT 1\nMTW_NATIVE_PRECOMMIT 2"):
                worker["instructions"] = current.replace("MTW_NATIVE_PRECOMMIT 2", marker)
                with self.subTest(role=role, marker=marker), self.assertRaisesRegex(ValueError, "Upgrade/authorize"):
                    self.install()
                self.assertFalse(self.autos)

    def test_non_native_worker_and_wrong_runtime_are_blocked(self):
        self.agents[0]["instructions"]="old worker"
        with self.assertRaisesRegex(ValueError,"Upgrade/authorize"):
            self.install()
        self.agents=copy.deepcopy(self.workers)
        self.rows[0]["owner_id"]="other"
        with self.assertRaisesRegex(ValueError,"one local online runtime"):
            self.install()

    def test_source_creator_history_survives_qa_pool_changes(self):
        self.install()
        qa2 = copy.deepcopy(self.workers[0])
        qa2["id"] = "qa2"
        qa2["name"] = "QA-bob-home-cd"
        qa2["instructions"]="MTW_NATIVE_WORKER 1\nMTW_NATIVE_WORK_SCHEDULE 2\nMTW_NATIVE_LABEL_PREFIX mtw:\n"+setup.scope_marker(self.team,qa2["name"],"qa")
        self.agents.append(qa2)
        self.team["qa"] = ["qa2"]
        self.install()
        self.assertEqual(native.native_state(self.home)["embedded"]["qa_origin_agent_ids"],["qa","qa2"])

    def test_force_updates_active_native_nodes_and_preserves_rule_state(self):
        self.args.issue_members = ["alice"]
        self.install()
        self.args.issue_members = None
        self.args.force = True
        self.autos["qa-ap"]["status"] = "paused"
        before = copy.deepcopy(self.autos)
        issue = next(a for a in self.agents if a["id"] == "issuebot")
        issue.update(status="running", public_to_member_ids=["extra"])
        dispatch = next(a for a in self.agents if a["id"] == "dispatch")
        dispatch.update(status="running", model="outdated")
        with patch.object(provision, "ensure_released", side_effect=AssertionError("handoff")):
            self.install(False)
            self.assertEqual(issue["public_to_member_ids"], ["extra"])
            with native.execution_checkpoint(self.home, dict(self.team, owner="owner"), native.cli, enabled=True):
                native.pause_native(self.home, dict(self.team, owner="owner"), force=True)
                self.assertEqual(self.autos["native-ap"]["status"], "paused")
                self.install()
        self.assertEqual(dispatch["model"], native.native_state(self.home)["agents"][0]["model"])
        self.assertEqual(issue["public_to_member_ids"], ["alice"])
        self.assert_autopilot_contracts_equal(self.autos, before)

    def test_force_pause_requires_a_durable_transaction_before_mutating_rules(self):
        self.install()
        before = copy.deepcopy(self.autos)
        self.calls.clear()
        with self.assertRaisesRegex(ValueError, "requires execution checkpoint"):
            native.pause_native(self.home, dict(self.team, owner="owner"), force=True)
        self.assertEqual(self.autos, before)
        self.assertFalse(any(call[:2] == ("autopilot", "update") for call in self.calls))
        with native.execution_checkpoint(self.home, dict(self.team, owner="owner"), native.cli, enabled=True):
            native.pause_native(self.home, dict(self.team, owner="owner"), force=True)
            self.assertEqual({ap["status"] for ap in self.autos.values()}, {"paused"})
        self.assertEqual({ap["status"] for ap in self.autos.values()}, {"active"})

    def test_force_failure_resumes_only_update_pauses_and_never_replays_business_state(self):
        import native_autopilots
        self.install()
        self.autos["native-ap"]["title"] = "mtw:Dispatchbot派发Dev"
        self.autos["qa-ap"]["status"] = "paused"
        self.runs["native-ap"] = [dict(id="live", autopilot_id="native-ap", status="running")]
        slot = '{ "issue": "business", "nonce": "live-merge" }'
        self.issues["control"]["metadata"][MERGE_SLOT_KEY] = slot
        self.issues["business"] = dict(id="business", project_id="project", status="in_review", assignee_id="verify",
                                       metadata=dict(mtw_native_claim='{"agent":"verify","run_id":"verify-live"}',
                                                     mtw_ticket="100.n.verify.verify", mtw_result="awaiting_merge"))
        before = copy.deepcopy((self.issues["business"], self.runs))
        self.args.force = True
        original = native_autopilots.reconcile_triggers
        def fail_dispatch_rule(api, rule_id, *args, **kwargs):
            if rule_id == "native-ap":
                raise RuntimeError("trigger update interrupted")
            return original(api, rule_id, *args, **kwargs)
        with patch.object(native_autopilots, "reconcile_triggers", side_effect=fail_dispatch_rule):
            with self.assertRaisesRegex(RuntimeError, "trigger update interrupted"):
                self.install()
        self.assertEqual(self.autos["native-ap"]["status"], "active")
        self.assertEqual(self.autos["qa-ap"]["status"], "paused")
        self.assertEqual(self.autos["native-ap"]["title"], "mtw:Dispatchbot统一派发工单")
        self.assertEqual((self.issues["business"], self.runs), before)
        self.assertEqual(self.issues["control"]["metadata"][MERGE_SLOT_KEY], slot)

    def test_force_failure_after_confirmed_trigger_mutations_restores_original_scheduler_state(self):
        import native_autopilots
        self.install()
        self.autos["qa-ap"]["status"] = "paused"
        self.triggers["native-ap"][0]["cron_expression"] = "*/99 * * * *"
        self.triggers["native-ap"].append(dict(self.triggers["native-ap"][0], id="extra-trigger"))
        self.args.force = True
        reconcile = native_autopilots.reconcile_triggers
        def fail_after_confirmation(api, rule_id, *args, **kwargs):
            result = reconcile(api, rule_id, *args, **kwargs)
            if rule_id == "native-ap":
                raise RuntimeError("later setup phase failed")
            return result
        with self.assertRaisesRegex(RuntimeError, "later setup phase failed"):
            with native.execution_checkpoint(self.home, dict(self.team, owner="owner"), native.cli, enabled=True):
                native.pause_native(self.home, dict(self.team, owner="owner"), force=True)
                with patch.object(native_autopilots, "reconcile_triggers", side_effect=fail_after_confirmation):
                    self.install()
        self.assertEqual(self.autos["native-ap"]["status"], "active")
        self.assertEqual(self.autos["qa-ap"]["status"], "paused")
        self.assertEqual([t["id"] for t in self.triggers["native-ap"]], ["trigger"])
        self.assertEqual(self.triggers["native-ap"][0]["cron_expression"], "*/5 * * * *")

    def test_force_trigger_write_with_lost_response_stays_pending_without_replay(self):
        self.install()
        self.triggers["native-ap"][0]["cron_expression"] = "*/99 * * * *"
        self.args.force = True
        base = self.remote
        writes = []
        def lose_response(*args, **kwargs):
            result = base(*args, **kwargs)
            if args[:3] == ("autopilot", "trigger-update", "native-ap"):
                writes.append(args)
                raise RuntimeError("trigger response lost")
            return result
        with self.assertRaisesRegex(RuntimeError, "trigger response lost") as raised:
            with native.execution_checkpoint(self.home, dict(self.team, owner="owner"), native.cli, enabled=True):
                native.pause_native(self.home, dict(self.team, owner="owner"), force=True)
                with patch.object(native, "cli", side_effect=lose_response):
                    self.install()
        self.assertTrue(any("recovery incomplete" in note.lower() for note in raised.exception.__notes__))
        self.assertEqual(len(writes), 1)
        self.assertEqual(self.autos["native-ap"]["status"], "paused")
        self.assertEqual(self.triggers["native-ap"][0]["cron_expression"], "*/5 * * * *")
        records = list((self.home / "force-updates").glob("*/manifest.json"))
        self.assertEqual(len(records), 1)
        manifest = json.loads(records[0].read_text(encoding="utf8"))
        self.assertEqual(manifest["phase"], "recovery_pending")
        self.assertIn("native-ap", manifest["recovery"]["pending"])
        with patch.object(native, "cli", side_effect=lose_response):
            self.install()
        self.assertEqual(len(writes), 1)
        self.assertEqual(self.autos["native-ap"]["status"], "active")
        recovered = json.loads(records[0].read_text(encoding="utf8"))
        self.assertTrue(recovered["settled"])
        self.assertEqual(recovered["recovery"]["pending"], [])

    def test_force_updates_publish_pinned_configs_without_overwriting_legacy_run_inputs(self):
        from dispatch_snapshot import config_path
        self.install()
        original_state = native.native_state(self.home)
        original_path = config_path(self.home, original_state["embedded"])
        original = original_path.read_bytes()
        legacy = self.home / "dispatch-config.json"
        legacy.write_bytes(b'{ "legacy": "queued-run-contract" }\n')
        legacy_bytes = legacy.read_bytes()
        self.args.force = True
        self.args.merge_policy = "manual"
        self.install()
        state = native.native_state(self.home)
        path = config_path(self.home, state["embedded"])
        self.assertNotEqual(path, original_path)
        self.assertEqual(original_path.read_bytes(), original)
        self.assertEqual(legacy.read_bytes(), legacy_bytes)
        self.assertEqual(json.loads(path.read_bytes()), state["embedded"])
        for aid in ("dispatch", "explorebot"):
            text = self.remote("agent", "get", aid)["instructions"]
            self.assertIn(str(path), text)
            self.assertNotIn(str(legacy), text)

    def test_force_update_keeps_inflight_merge_claim_and_runs_unchanged(self):
        self.install()
        slot = '{ "issue": "delivery", "run": "verify-live", "nonce": "merge-nonce" }'
        self.issues["control"]["metadata"][MERGE_SLOT_KEY] = slot
        self.issues["delivery"] = dict(
            id="delivery", project_id="project", status="in_review", assignee_id="verify",
            metadata=dict(mtw_native_scope=scope_digest(self.team),
                          mtw_ticket="100.n.verify.verify", mtw_native_claim='{"agent":"verify","run_id":"verify-live"}',
                          mtw_result="100.n.verify.verify:awaiting_merge", mtw_merge_result="unchanged"),
        )
        self.issue_runs["delivery"] = [dict(id="verify-live", agent_id="verify", status="running"),
                                       dict(id="verify-queued", agent_id="verify", status="queued")]
        self.runs["native-ap"] = [dict(id="dispatch-live", autopilot_id="native-ap", status="running")]
        self.runs["qa-ap"] = [dict(id="explore-queued", autopilot_id="qa-ap", status="queued")]
        self.triggers["native-ap"][0]["cron_expression"] = "*/99 * * * *"
        next(a for a in self.agents if a["id"] == "dispatch")["status"] = "running"
        original = copy.deepcopy((self.issues["delivery"], self.issue_runs, self.runs))
        self.args.force = True
        self.calls.clear()
        self.install()
        self.assertEqual((self.issues["delivery"], self.issue_runs, self.runs), original)
        self.assertEqual(self.issues["control"]["metadata"][MERGE_SLOT_KEY], slot)
        self.assertEqual(self.triggers["native-ap"][0]["cron_expression"], "*/5 * * * *")
        self.assertEqual({ap["status"] for ap in self.autos.values()}, {"active"})
        self.assertNotIn("legacy_run_fence", native.native_state(self.home)["embedded"])
        self.assertFalse(any(call[:3] in (("issue", "metadata", "delete"), ("issue", "metadata", "set"))
                             and call[call.index("--key") + 1] in (MERGE_SLOT_KEY, "mtw_native_claim", "mtw_ticket", "mtw_result", "mtw_merge_result")
                             for call in self.calls))

    def test_force_update_does_not_restore_a_merge_slot_advanced_during_update(self):
        self.install()
        self.args.force = True
        original_fetch = native.fetch_branch
        for replacement in ('{ "issue": "next", "nonce": "new-owner" }', None):
            with self.subTest(replacement=replacement):
                self.issues["control"]["metadata"][MERGE_SLOT_KEY] = '{"nonce":"old-owner"}'
                def advance(*args):
                    metadata = self.issues["control"]["metadata"]
                    if replacement is None:
                        metadata.pop(MERGE_SLOT_KEY, None)
                    else:
                        metadata[MERGE_SLOT_KEY] = replacement
                    return original_fetch(*args)
                with patch.object(native, "fetch_branch", side_effect=advance):
                    self.install()
                self.assertEqual(self.issues["control"]["metadata"].get(MERGE_SLOT_KEY), replacement)

    def test_normal_update_rejects_a_merge_slot_created_during_update(self):
        self.install()
        original_fetch = native.fetch_branch
        slot = '{"nonce":"new-live-merge"}'
        def reserve(*args):
            self.issues["control"]["metadata"][MERGE_SLOT_KEY] = slot
            return original_fetch(*args)
        with patch.object(native, "fetch_branch", side_effect=reserve):
            with self.assertRaisesRegex(ValueError, "merge policy read-back"):
                self.install()
        self.assertEqual(self.issues["control"]["metadata"][MERGE_SLOT_KEY], slot)

    def test_force_legacy_qa_migration_installs_a_persistent_drain_fence(self):
        self.install()
        state = native.native_state(self.home)
        state["embedded"].pop("unified_intake")
        save(self.home / "native.json", state)
        self.runs["qa-ap"] = [dict(id="legacy-qa-running", autopilot_id="qa-ap", status="running"),
                              dict(id="legacy-qa-queued", autopilot_id="qa-ap", status="queued")]
        with self.assertRaisesRegex(ValueError, "Legacy QA dispatch"):
            native.pause_native(self.home, dict(self.team, owner="owner"))
        self.args.force = True
        self.install()
        state = native.native_state(self.home)
        expected = [dict(autopilot_id="qa-ap", run_ids=["legacy-qa-queued", "legacy-qa-running"])]
        self.assertEqual(state["legacy_run_fence"], expected)
        self.assertEqual(state["embedded"]["legacy_run_fence"], expected)
        self.assertEqual([row["status"] for row in self.runs["qa-ap"]], ["running", "queued"])
        self.assertEqual({ap["status"] for ap in self.autos.values()}, {"active"})
        self.install()
        self.assertEqual(native.native_state(self.home)["embedded"]["legacy_run_fence"], expected)

    def test_force_retires_legacy_rule_without_removing_its_live_runs(self):
        self.install()
        self.add_legacy_scan()
        self.runs["scan-ap"] = [dict(id="old-scan", autopilot_id="scan-ap", status="running")]
        self.args.force = True
        self.install()
        state = native.native_state(self.home)
        self.assertEqual(state["retired_scan_autopilot_id"], "scan-ap")
        self.assertEqual(state["embedded"]["legacy_run_fence"], [dict(autopilot_id="scan-ap", run_ids=["old-scan"])])
        self.assertEqual(self.autos["scan-ap"]["status"], "paused")
        self.install()
        self.assertEqual(self.runs["scan-ap"], [dict(id="old-scan", autopilot_id="scan-ap", status="running")])
        self.assertIn("scan-ap", self.autos)
        entries = json.loads((self.home / "resources.json").read_text(encoding="utf8"))["created"]
        self.assertTrue(any(row["id"] == "scan-ap" for row in entries))

    def test_native_control_identity_and_active_update_are_guarded(self):
        self.install()
        self.issues["control"]["metadata"]["mtw_dispatcher_id"]="other"
        with self.assertRaisesRegex(ValueError,"ownership metadata"):
            self.install()
        self.issues["control"]["metadata"]["mtw_dispatcher_id"]="dispatch"
        next(a for a in self.agents if a["id"] == "dispatch")["status"]="running"
        with self.assertRaisesRegex(ValueError,"still active"):
            native.pause_native(self.home,dict(self.team,owner="owner"))
        self.assertEqual(self.autos["native-ap"]["status"],"paused")

    def test_cleanup_removes_native_autopilot_control_and_coordinator(self):
        team=self.install()
        (self.home/"team.json").write_text(json.dumps(team),encoding="utf-8")
        args=argparse.Namespace(state_dir=str(self.home),repo_dir=str(self.repo),profile=None,apply=True)
        with patch.object(cleanup,"cli",side_effect=self.remote),patch.object(cleanup,"check_scope"),patch.object(cleanup,"ensure_released",return_value=None):
            cleanup.cleanup(args)
        self.assertFalse(self.home.exists())
        self.assertFalse(self.autos)
        self.assertFalse(self.issues)
        self.assertEqual(self.agents[-1]["archived_at"],"now")
        self.assertEqual({a["id"] for a in self.agents if a.get("archived_at")}, {"dispatch", "issuebot", "scanbot", "explorebot"})

    def test_cleanup_blocks_with_clear_error_on_inflight_ci_intake_or_merge_slot(self):
        team = self.install()
        (self.home / "team.json").write_text(json.dumps(team), encoding="utf-8")
        args = argparse.Namespace(state_dir=str(self.home), repo_dir=str(self.repo), profile=None, apply=False)
        for key, value in (("mtw_native_ci_intake", '{"nonce":"n1"}'), (MERGE_SLOT_KEY, '{"pr":1}')):
            self.issues["control"]["metadata"][key] = value
            with self.subTest(key=key), \
                    patch.object(cleanup, "cli", side_effect=self.remote), \
                    patch.object(cleanup, "check_scope"), \
                    patch.object(cleanup, "ensure_released", return_value=None), \
                    self.assertRaisesRegex(ValueError, "CI intake or merge slot"):
                cleanup.cleanup(args)
            del self.issues["control"]["metadata"][key]

    def test_saved_quota_block_is_not_resumed_by_an_update(self):
        self.install()
        state=native.native_state(self.home)
        state["activation"]={"status":"quota_blocked"}
        save(self.home/"native.json",state)
        self.autos["native-ap"]["status"]="paused"
        team=self.install()
        self.assertEqual(team["runtime_status"],"quota_blocked")
        self.assertEqual(self.autos["native-ap"]["status"],"paused")
        self.assertEqual(native.native_state(self.home)["activation"]["status"],"quota_blocked")

    def cleanup_after_one_deleted_rule(self, deleted):
        team=self.install()
        (self.home/"team.json").write_text(json.dumps(team),encoding="utf-8")
        self.autos.pop(deleted)
        self.triggers.pop(deleted)
        args=argparse.Namespace(state_dir=str(self.home),repo_dir=str(self.repo),profile=None,apply=True)
        with patch.object(cleanup,"cli",side_effect=self.remote),patch.object(cleanup,"check_scope"),patch.object(cleanup,"ensure_released",return_value=None):
            cleanup.cleanup(args)
        self.assertFalse(self.home.exists())
        self.assertFalse(self.autos)
        self.assertFalse(self.issues)

    def test_cleanup_resumes_after_qa_rule_was_deleted(self):
        self.cleanup_after_one_deleted_rule("qa-ap")

    def test_cleanup_resumes_after_dev_rule_was_deleted(self):
        self.cleanup_after_one_deleted_rule("native-ap")

    def test_companion_runtime_switch_recovers_only_the_recorded_target(self):
        self.install()
        self.rows.extend(dict(self.rows[0], id=id_) for id_ in ("next", "unrelated"))
        for agent_id, target in (("issuebot", "next"), ("scanbot", "runtime")):
            with self.subTest(agent=agent_id):
                agent = next(a for a in self.agents if a["id"] == agent_id)
                original = agent["runtime_id"]
                self.args.dispatch_engine = target
                # A matching requested target alone cannot explain an unrecorded change.
                agent["runtime_id"] = target
                with self.assertRaisesRegex(ValueError, "identity changed"):
                    self.install(False)
                agent["runtime_id"] = original
                native.pause_native(self.home, dict(self.team, owner="owner"))

                def lost(*args, **kw):
                    result = self.remote(*args, **kw)
                    if args[:3] == ("agent", "update", agent_id):
                        raise RuntimeError("response lost")
                    return result

                with patch.object(provision, "cli", side_effect=lost), self.assertRaisesRegex(RuntimeError, "lost"):
                    self.install()
                self.assertEqual(agent["runtime_id"], target)
                agent["runtime_id"] = "unrelated"
                with self.assertRaisesRegex(ValueError, "identity changed"):
                    self.install(False)
                agent["runtime_id"] = target
                self.calls.clear()
                self.install(False)
                self.install()
                state = native.native_state(self.home)
                self.assertEqual(set(state["bindings"].values()), {target})
                self.assertNotIn("pending_runtime_updates", state)
                self.assertFalse(any(a[:3] == ("agent", "update", agent_id) for a in self.calls))
                self.assertTrue(all(a["status"] == "active" for a in self.autos.values()))

    def test_dispatch_provider_switch_keeps_identity_and_quota_pause(self):
        self.install()
        before = native.native_state(self.home)
        before["activation"] = {"status": "quota_blocked"}
        save(self.home / "native.json", before)
        self.autos["native-ap"]["status"] = "paused"
        self.rows.append(dict(self.rows[0], id="agy", provider="antigravity"))
        self.args.engine_switches = {"codex": "antigravity"}
        self.args.dispatch_model = "gemini-test"
        self.args.dispatch_effort = "none"
        result = self.install()
        after = native.native_state(self.home)
        for key in ("agent_id", "agent_name", "local_name", "working_directory"):
            self.assertEqual(after["agents"][0][key], before["agents"][0][key])
        self.assertEqual(after["bindings"], {a["agent_name"]: "agy" for a in before["agents"]})
        self.assertEqual(result["runtime_status"], "quota_blocked")
        self.assertEqual(self.autos["native-ap"]["status"], "paused")
        self.assertEqual(self.agents[-1]["thinking_level"], "")
        # The API may return null after an empty CLI value clears a field.
        self.agents[-1]["thinking_level"] = None
        update_count = sum(a[:2] == ("agent", "update") for a in self.calls)
        self.install()
        self.assertEqual(sum(a[:2] == ("agent", "update") for a in self.calls), update_count)
        self.assertEqual(len(self.agents), 8)
        self.assertEqual(len(self.autos), 2)

    def test_native_role_tiering_for_codex_and_antigravity_and_model_tier_rebalance(self):
        rich_codex = [
            dict(slug="gpt-6.3-astra", priority=1, visibility="list", default_reasoning_level="medium",
                 supported_reasoning_levels=[{"effort": e} for e in ("low", "medium", "high", "xhigh")]),
            dict(slug="gpt-6.2-sol", priority=3, visibility="list", default_reasoning_level="low",
                 supported_reasoning_levels=[{"effort": e} for e in ("low", "medium", "high")]),
        ]
        with patch.object(model_settings, "codex_catalog", return_value=rich_codex):
            self.install()
            state = native.native_state(self.home)
            by_role = {a["role"]: (a["model"], a["thinking_level"]) for a in state["agents"]}
            self.assertEqual(by_role["Dispatchbot"], ("gpt-6.2-sol", "low"))
            self.assertEqual(by_role["Issuebot"], ("gpt-6.2-sol", "low"))
            self.assertEqual(by_role["Featurebot"], ("gpt-6.2-sol", "low"))
            self.assertEqual(by_role["Explorebot"], ("gpt-6.2-sol", "low"))
            self.args.model_tier = "quality"
            self.install()
            state_q = native.native_state(self.home)
            by_role_q = {a["role"]: (a["model"], a["thinking_level"]) for a in state_q["agents"]}
            self.assertEqual(by_role_q["Dispatchbot"], ("gpt-6.2-sol", "medium"))
            self.assertEqual(by_role_q["Issuebot"], ("gpt-6.2-sol", "medium"))
            self.assertEqual(by_role_q["Featurebot"], ("gpt-6.2-sol", "medium"))
            self.assertEqual(by_role_q["Explorebot"], ("gpt-6.2-sol", "medium"))
            self.args.model_tier = "fast"
            self.install()
            state_f = native.native_state(self.home)
            self.assertEqual(state_f["agents"][0]["thinking_level"], "low")

    def test_saved_work_schedule_overrides_stale_online_value_on_update(self):
        saved = dict(version=1, enabled=True, start="09:00", end="19:00",
                     days=["mon", "tue"], timezone="Asia/Shanghai")
        online = native.encode_work_schedule(dict(saved, end="22:00"))
        meta = {native.WORK_SCHEDULE_KEY: online}
        none = argparse.Namespace(work_window=None, work_days=None, work_timezone=None)
        self.assertEqual(native.work_schedule_setting(dict(work_schedule=saved), meta, none), saved)
        # No saved value: fall back to the online one, then to the default.
        self.assertEqual(native.work_schedule_setting({}, meta, none)["end"], "22:00")
        self.assertEqual(native.work_schedule_setting({}, {}, none), native.default_work_schedule())
        # An explicit option still wins and keeps the saved days.
        explicit = argparse.Namespace(work_window="08:00-18:00", work_days=None, work_timezone=None)
        result = native.work_schedule_setting(dict(work_schedule=saved), meta, explicit)
        self.assertEqual(result["version"], 2)
        self.assertEqual(result["windows"], [dict(start="08:00", end="18:00", days=["mon", "tue"], mode="explore")])
        # Local edit after the last sync (online still equals what this machine wrote): local wins.
        synced_old = native.encode_work_schedule(dict(saved, end="22:00"))
        local_edit = dict(work_schedule=saved, **{native.WORK_SCHEDULE_SYNCED: synced_old})
        self.assertEqual(native.work_schedule_setting(local_edit, meta, none), saved)
        # Online changed elsewhere since this machine's last sync: keep the online value.
        stale_local = dict(work_schedule=saved, **{native.WORK_SCHEDULE_SYNCED: native.encode_work_schedule(saved)})
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(native.work_schedule_setting(stale_local, meta, none)["end"], "22:00")
        self.assertIn("线上被修改", out.getvalue())
        # An explicit option still overrides the adopted online value without printing a fallback notice.
        with redirect_stdout(io.StringIO()) as explicit_out:
            result = native.work_schedule_setting(stale_local, meta, explicit)
        self.assertEqual(result["windows"], [dict(start="08:00", end="18:00", days=["mon", "tue"], mode="explore")])
        self.assertEqual(explicit_out.getvalue(), "")

    def test_explicit_resume_only_restarts_recorded_quota_paused_rules(self):
        self.install()
        self.autos["qa-ap"]["status"]="paused"
        state=native.native_state(self.home)
        state["activation"]={"status":"quota_blocked","paused_qa_autopilot_ids":["qa-ap"]}
        save(self.home/"native.json",state)
        self.autos["native-ap"]["status"]="paused"
        self.args.resume_native=True
        self.install()
        self.assertEqual(self.autos["native-ap"]["status"],"active")
        self.assertEqual(self.autos["qa-ap"]["status"],"active")

    def test_explicit_quota_resume_retires_scan_receipt_only_after_activation(self):
        self.install()
        self.add_legacy_scan()
        state = native.native_state(self.home)
        meta = self.issues["control"]["metadata"]
        receipt = json.dumps(dict(scope=scope_digest(state), id="pause-1", kind="quota",
                                  phase="paused", paused=["native-ap", "scan-ap"]))
        meta["mtw_native_protection"] = receipt
        state["activation"] = dict(status="quota_blocked", paused_scan_autopilot_id="scan-ap")
        save(self.home / "native.json", state)
        for rule in self.autos.values():
            rule["status"] = "paused"
        self.args.resume_native = True
        self.install(False)
        self.assertEqual(meta["mtw_native_protection"], receipt)

        def checked(*args, **kwargs):
            if args[:3] == ("issue", "metadata", "delete"):
                self.assertEqual(meta["mtw_native_activation"], "awaiting_run")
                self.assertEqual(self.autos["scan-ap"]["status"], "paused")
                self.assertEqual(self.autos["native-ap"]["status"], "active")
            return self.remote(*args, **kwargs)
        with patch.object(native, "cli", side_effect=checked):
            self.install()
        self.assertNotIn("mtw_native_protection", meta)
        self.assertEqual(self.autos["qa-ap"]["status"], "paused")
        self.assertEqual(native.native_state(self.home)["retired_scan_autopilot_id"], "scan-ap")

    def test_lost_agent_create_response_preserves_pending_identity(self):
        base=self.remote
        def lost(*a,**kw):
            result=base(*a,**kw)
            if a[:2]==("agent","create"):
                raise RuntimeError("create response lost")
            return result
        with patch.object(native,"cli",side_effect=lost),patch.object(provision,"cli",side_effect=lost):
            with self.assertRaisesRegex(RuntimeError,"response lost"):
                self.install()
        self.assertTrue(native.native_state(self.home)["pending_registration"])
        with self.assertRaisesRegex(ValueError,"Node ID missing"):
            cleanup.inventory(self.home)

    def test_rule_identity_is_recovered_after_interrupted_trigger_creation(self):
        base=self.remote
        def interrupted(*a,**kw):
            if a[:2]==("autopilot","trigger-add"):
                raise RuntimeError("trigger setup interrupted")
            return base(*a,**kw)
        with patch.object(native,"cli",side_effect=interrupted):
            with self.assertRaisesRegex(RuntimeError,"interrupted"):
                self.install()
        self.assertEqual(len(self.autos),1)
        self.install()
        self.assertEqual(sum(a[:2]==("autopilot","create") for a in self.calls),2)
        self.assertEqual(native.native_state(self.home)["autopilot_id"],"native-ap")

    def test_manual_qa_pause_and_quota_block_preserve_both_rules(self):
        self.install()
        self.autos["qa-ap"]["status"]="paused"
        self.install()
        self.assertEqual(self.autos["qa-ap"]["status"],"paused")
        self.assertEqual(self.autos["native-ap"]["status"],"active")
        state = native.native_state(self.home)
        state["activation"] = {"status": "quota_blocked"}
        save(self.home/"native.json",state)
        self.install()
        self.assertEqual({a["status"] for a in self.autos.values()},{"paused"})

    def test_update_pauses_both_entries_before_changing_workers(self):
        self.install()
        native.pause_native(self.home,dict(self.team,owner="owner"))
        self.assertEqual({a["status"] for a in self.autos.values()},{"paused"})
        self.assertEqual(set(native.native_state(self.home)["paused_for_update_ids"]),{"native-ap","qa-ap"})
        self.install()
        self.assertEqual({a["status"] for a in self.autos.values()},{"active"})

    def test_quota_resume_does_not_enable_a_manually_paused_qa_entry(self):
        self.install()
        for ap in self.autos.values():
            ap["status"] = "paused"
        state=native.native_state(self.home)
        state["activation"]={"status":"quota_blocked","paused_qa_autopilot_ids":[]}
        save(self.home/"native.json",state)
        self.args.resume_native=True
        self.install()
        self.assertEqual(self.autos["native-ap"]["status"],"active")
        self.assertEqual(self.autos["qa-ap"]["status"],"paused")

    def test_lost_update_pause_response_retains_both_original_active_states(self):
        self.install()
        base=self.remote
        def lost(*a,**kw):
            result=base(*a,**kw)
            if a[:3]==("autopilot","update","qa-ap") and "--status" in a:
                raise RuntimeError("pause response lost")
            return result
        with patch.object(native,"cli",side_effect=lost),self.assertRaisesRegex(RuntimeError,"pause response lost"):
            native.pause_native(self.home,dict(self.team,owner="owner"))
        self.assertEqual(set(native.native_state(self.home)["paused_for_update_ids"]),{"native-ap","qa-ap"})
        native.pause_native(self.home,dict(self.team,owner="owner"))
        self.install()
        self.assertEqual({a["status"] for a in self.autos.values()},{"active"})

    def test_lost_initial_rule_pause_response_is_recovered_without_duplicate_rules(self):
        base=self.remote
        def lost(*a,**kw):
            result=base(*a,**kw)
            if a[:3]==("autopilot","update","native-ap") and "--status" in a:
                raise RuntimeError("initial pause response lost")
            return result
        with patch.object(native,"cli",side_effect=lost),self.assertRaisesRegex(RuntimeError,"initial pause response lost"):
            self.install()
        self.install()
        self.assertEqual(set(self.autos),{"native-ap","qa-ap"})
        self.assertEqual({a["status"] for a in self.autos.values()},{"active"})

    def test_legacy_qa_intake_migrates_in_place_and_recovers_a_lost_response(self):
        self.install()
        self.autos["native-ap"]["title"]="Native dispatch project"
        self.autos["qa-ap"].update(title="QA intake project",assignee_id="qa",
                                     description="MTW_QA_INTAKE project 仅执行本节点说明中的 QA 排队命令，禁止直接探索。")
        ledger=json.loads((self.home/"resources.json").read_text(encoding="utf-8"))
        for e in ledger["created"]:
            if e["kind"]=="autopilot":
                ap = self.autos[e["id"]]
                e["name"] = ap["title"]
                e["details"]={k:ap[k] for k in ("assignee_id","description","execution_mode")}
        save(self.home/"resources.json",ledger)
        state = native.native_state(self.home)
        state.pop("qa_autopilot_id")
        state["activation"]={"status":"quota_blocked","paused_qa_autopilot_ids":["qa-ap"]}
        save(self.home/"native.json",state)
        for ap in self.autos.values():
            ap["status"] = "paused"
        base=self.remote
        def lost(*a,**kw):
            result=base(*a,**kw)
            if a[:3]==("autopilot","update","qa-ap") and "--title" in a:
                raise RuntimeError("migration response lost")
            return result
        with patch.object(native,"cli",side_effect=lost),self.assertRaisesRegex(RuntimeError,"response lost"):
            self.install()
        self.install()
        self.assertEqual(set(self.autos),{"native-ap","qa-ap"})
        self.assertEqual({a["assignee_id"] for a in self.autos.values()},{"dispatch","explorebot"})
        self.assertEqual({a["status"] for a in self.autos.values()},{"paused"})
        self.assertEqual(self.autos["qa-ap"]["title"],"mtw:Explorebot探索与提单")
        self.assertEqual(self.autos["native-ap"]["title"],"mtw:Dispatchbot统一派发工单")
        entries=json.loads((self.home/"resources.json").read_text(encoding="utf-8"))["created"]
        self.assertEqual({e["details"]["assignee_id"] for e in entries if e["kind"]=="autopilot"},{"dispatch","explorebot"})

    def test_repurposed_qa_entry_is_not_migrated_or_resumed(self):
        self.install()
        self.autos["qa-ap"]["description"]="unrelated business automation"
        before=copy.deepcopy(self.autos)
        with self.assertRaisesRegex(ValueError,"identity changed"):
            self.install()
        self.assertEqual(before,self.autos)

    def test_display_names_are_project_scoped_and_preserved_on_reuse(self):
        self.autos["foreign"] = dict(id="foreign", title="mtw:Dispatchbot统一派发工单", project_id="another-project")
        self.install()
        self.assertEqual(self.autos["qa-ap"]["title"],"mtw:Explorebot探索与提单")
        self.assertEqual(self.autos["native-ap"]["title"],"mtw:Dispatchbot统一派发工单")
        before=copy.deepcopy(self.autos)
        self.install()
        self.assertEqual(before,self.autos)

    def test_unprefixed_rules_rename_only_and_keep_history_references(self):
        self.install()
        self.autos["qa-ap"]["status"] = "paused"
        expected = copy.deepcopy(self.autos)
        triggers = copy.deepcopy(self.triggers)
        path = self.home / "resources.json"
        ledger = json.loads(path.read_text(encoding="utf-8"))
        for entry in ledger["created"]:
            if entry["kind"] == "autopilot":
                ap = self.autos[entry["id"]]
                entry["name"] = ap["title"] = ap["title"].removeprefix("mtw:")
        save(path, ledger)
        before = copy.deepcopy(self.autos)
        self.install(False)
        self.assertEqual(self.autos, before)
        self.calls.clear()
        self.install()
        self.assert_autopilot_contracts_equal(self.autos, expected)
        self.assertEqual(self.triggers, triggers)
        updates = [a for a in self.calls if a[:2] == ("autopilot", "update") and "--title" in a]
        self.assertCountEqual(updates, [("autopilot", "update", k, "--title", v["title"]) for k,v in expected.items()])
        records = json.loads(path.read_text(encoding="utf-8"))["created"]
        self.assertEqual({e["id"]: e["name"] for e in records if e["kind"] == "autopilot"},
                         {k:v["title"] for k,v in expected.items()})
        self.calls.clear()
        self.install()
        self.assertFalse(any(a[:2] in (("autopilot","create"),("autopilot","update")) for a in self.calls))

    def test_previous_autopilot_titles_migrate_in_place(self):
        self.assert_titles_migrate({
            "native-ap": "mtw:Dispatchbot派发Dev处理工单", "qa-ap": "mtw:Dispatchbot派发QA探索提单",
        })

    def test_dev_dispatch_titles_migrate_in_place(self):
        self.assert_titles_migrate({
            "native-ap": "mtw:Dispatchbot派发Dev",
        })

    def test_dev_development_title_migrates_in_place(self):
        self.assert_titles_migrate({"native-ap": "mtw:Dispatchbot派发Dev开发"})

    def test_qa_intake_title_migrates_in_place(self):
        self.assert_titles_migrate({"qa-ap": "mtw:Dispatchbot派发QA提单"})

    def assert_titles_migrate(self, old_titles):
        self.install()
        expected = copy.deepcopy(self.autos)
        triggers = copy.deepcopy(self.triggers)
        path = self.home / "resources.json"
        ledger = json.loads(path.read_text(encoding="utf-8"))
        for ap_id, title in old_titles.items():
            record = next(e for e in ledger["created"] if e["id"] == ap_id)
            record["name"] = self.autos[ap_id]["title"] = title
        save(path, ledger)
        self.install()
        self.assert_autopilot_contracts_equal(self.autos, expected)
        self.assertEqual(self.triggers, triggers)
        records = json.loads(path.read_text(encoding="utf-8"))["created"]
        for ap_id in old_titles:
            self.assertEqual(next(e["name"] for e in records if e["id"] == ap_id), expected[ap_id]["title"])

    def test_previous_english_titles_migrate_without_new_ids_or_triggers(self):
        self.install()
        ledger=json.loads((self.home/"resources.json").read_text(encoding="utf-8"))
        old_titles={"native-ap":"Dev dispatch project","qa-ap":"QA dispatch project"}
        for id_, title in old_titles.items():
            self.autos[id_]["title"] = title
        for entry in ledger["created"]:
            if entry["kind"] == "autopilot" and entry["id"] in old_titles:
                entry["name"] = old_titles[entry["id"]]
        save(self.home/"resources.json",ledger)
        triggers=copy.deepcopy(self.triggers)
        self.install()
        self.assertEqual(set(self.autos),set(old_titles))
        self.assertEqual(self.triggers,triggers)
        self.assertEqual(self.autos["native-ap"]["title"],"mtw:Dispatchbot统一派发工单")
        self.assertEqual(self.autos["qa-ap"]["title"],"mtw:Explorebot探索与提单")

    def test_pinned_english_references_without_creation_ledger_are_preserved(self):
        self.install()
        self.autos["native-ap"]["title"]="Dev dispatch project"
        self.autos["qa-ap"]["title"]="QA dispatch project"
        ledger=json.loads((self.home/"resources.json").read_text(encoding="utf-8"))
        ledger["created"]=[e for e in ledger["created"] if e["kind"]!="autopilot"]
        save(self.home/"resources.json",ledger)
        self.install()
        self.assertEqual(self.autos["native-ap"]["title"],"mtw:Dispatchbot统一派发工单")
        self.assertEqual(self.autos["qa-ap"]["title"],"mtw:Explorebot探索与提单")
        self.assertFalse(any(e["kind"]=="autopilot" for e in json.loads((self.home/"resources.json").read_text(encoding="utf-8"))["created"]))

    def test_rule_repurposed_before_activation_is_left_paused(self):
        base=self.remote
        def changed(*a,**kw):
            if a[:3]==("autopilot","get","native-ap") and self.triggers.get("qa-ap"):
                self.autos["native-ap"]["description"]="changed by another owner"
            return base(*a,**kw)
        with patch.object(native,"cli",side_effect=changed),self.assertRaisesRegex(ValueError,"identity changed before activation"):
            self.install()
        self.assertEqual({a["status"] for a in self.autos.values()},{"paused"})

    def test_second_rule_drift_rolls_back_the_first_activated_rule(self):
        base=self.remote
        activated=False
        def changed(*a,**kw):
            nonlocal activated
            if a[:3]==("autopilot","update","native-ap") and a[-2:]==("--status","active"):
                activated=True
            if activated and a[:3]==("autopilot","get","qa-ap"):
                self.autos["qa-ap"]["description"]="changed after Dev activation"
            return base(*a,**kw)
        with patch.object(native,"cli",side_effect=changed),self.assertRaisesRegex(ValueError,"identity changed before activation"):
            self.install()
        self.assertTrue(activated)
        self.assertEqual({a["status"] for a in self.autos.values()},{"paused"})

    def test_lost_second_activation_response_rolls_back_both_entries(self):
        base=self.remote
        def lost(*a,**kw):
            result=base(*a,**kw)
            if a[:3]==("autopilot","update","qa-ap") and a[-2:]==("--status","active"):
                raise RuntimeError("activation response lost")
            return result
        with patch.object(native,"cli",side_effect=lost),self.assertRaisesRegex(RuntimeError,"activation response lost"):
            self.install()
        self.assertEqual({a["status"] for a in self.autos.values()},{"paused"})

    def test_control_issue_created_cancelled_and_legacy_blocked_migrates(self):
        self.install()
        self.assertEqual(self.issues["control"]["status"], "cancelled")
        self.assertEqual(self.remote("issue", "list")["issues"], [])
        self.assertEqual(len(self.remote("issue", "list", "--include-closed")["issues"]), 1)
        self.assertIn("matches_control", (setup.ROOT / "scripts/native_dispatch.py").read_text(encoding="utf-8"))
        self.assertIn("MTW_NATIVE_PY_DISPATCH 1", self.remote("agent", "get", "dispatch")["instructions"])
        self.issues["control"]["status"] = "blocked"
        self.install(False)
        self.assertEqual(self.issues["control"]["status"], "blocked")
        self.install(True)
        self.assertEqual(self.issues["control"]["status"], "cancelled")

    def test_legacy_control_migration_refuses_assigned_or_repurposed_issue(self):
        self.install()
        item = self.issues["control"]
        for status, assignee in (("blocked", "human"), ("cancelled", "agent"), ("todo", None)):
            with self.subTest(status=status, assignee=assignee):
                item.update(status=status, assignee_id=assignee)
                self.calls.clear()
                for apply in (False, True):
                    with self.assertRaisesRegex(ValueError, "control Issue identity changed"):
                        self.install(apply)
                self.assertFalse(any(a[:2] == ("issue", "status") for a in self.calls))
                self.assertEqual(item["status"], status)

    def test_scan_bootstrap_rejects_duplicate_and_incomplete_run_pages(self):
        self.install()
        self.add_legacy_scan()
        state = native.native_state(self.home)
        self.calls.clear()
        row = dict(id="run", autopilot_id="scan-ap", status="completed")
        for page in (dict(runs=[row], total=2), dict(runs=[row, row], total=2),
                     dict(runs=[dict(row, autopilot_id=None)], total=1),
                     dict(runs=[dict(row, id=None)], total=1), dict(runs=[]), None):
            with self.subTest(page=page):
                def api(*a):
                    return page if a[:2] == ("autopilot", "runs") else self.remote(*a)
                with self.assertRaisesRegex(ValueError, "Duplicate|Incomplete"):
                    native.bootstrap_scan_if_needed(state, api, apply=True)
        self.assertFalse(any(a[:2] == ("autopilot", "trigger") for a in self.calls))

    def test_windows_dispatch_commands_fit_with_realistic_ids_and_pools(self):
        self.install()
        state = native.native_state(self.home)
        embedded = state["embedded"]
        def uid():
            return str(uuid.uuid4())
        for key in ("workspace", "project", "tech_lead", "dispatcher_agent", "control_issue"):
            embedded[key] = uid()
        embedded.update(repository="github.com/example/product", profile="production", ci_workers={})
        for role, pool in embedded["pools"].items():
            pool[:] = [dict(pool[0], id=uid(), runtime_id=uid(), name=f"{role}-{member}-office-cd")
                       for member in ("alice", "bob")]
            if role == "qa":
                embedded["qa_origin_agent_ids"] = [worker["id"] for worker in pool]
            else:
                for worker in pool:
                    embedded["ci_workers"][worker["id"]] = "deny" if role == "verify" else role
        state.update(embedded)
        self.addCleanup(multica_api.profile.reset, multica_api.profile.set(embedded["profile"]))
        self.addCleanup(multica_api.workspace_id.reset, multica_api.workspace_id.set(embedded["workspace"]))
        actions = set()
        for call in self.calls:
            if "--instructions" not in call or "MTW_NATIVE_DISPATCHER 1" not in call[call.index("--instructions")+1]:
                continue
            args = list(call)
            actions.add(args[1])
            if args[1] == "update":
                args[2] = embedded["dispatcher_agent"]
            args[args.index("--runtime-id")+1] = uid()
            config = embedded if args[1] == "update" else dict(embedded, dispatcher_agent="PENDING_DISPATCH_ID")
            args[args.index("--instructions")+1] = native.render_dispatch(state, args[args.index("--name")+1], config)
            command = multica_api.cli_command(*args)
            units = len(subprocess.list2cmdline(command).encode("utf-16-le")) // 2 + 1
            self.assertLessEqual(units, 32767, args[1])
        self.assertEqual(actions, {"create", "update"})

    def test_windows_command_limit_counts_escaping_and_utf16_before_launch(self):
        with patch.object(sys, "platform", "win32"), patch.object(subprocess, "run") as run:
            multica_api.check_command_length(["x" * 32766])
            with self.assertRaisesRegex(ValueError, "Windows command-line limit"):
                multica_api.cli("agent", "create", "--instructions", '📋"' * 9000)
            run.assert_not_called()

    def test_scanbot_bootstrap_triggers_when_features_missing_or_empty_and_respects_guards(self):
        # Unified intake defers missing/empty catalog bootstrap to Explorebot -> Issuebot -> Featurebot.
        self.args.scan_publish = "split"
        preview = self.install(False)
        self.assertEqual(preview["scan_bootstrap"]["action"], "deferred_unified_intake")
        self.assertEqual(preview["scan_bootstrap"]["catalog"]["status"], "missing")
        self.assertFalse(any(a[:2] == ("autopilot", "trigger") for a in self.calls))

        team = self.install(True)
        self.assertEqual(team["scan_bootstrap"]["action"], "deferred_unified_intake")
        self.assertFalse(any(a[:2] == ("autopilot", "trigger") for a in self.calls))

        # Legacy scan_autopilot_id path still checks guards, pagination, and trigger cleanly.
        self.add_legacy_scan()
        state = native.native_state(self.home)
        self.calls.clear()
        triggered = native.bootstrap_scan_if_needed(state, self.remote, apply=True)
        self.assertEqual(triggered["action"], "triggered")
        self.assertEqual(triggered["run_id"], "scan-run")
        self.assertEqual([a for a in self.calls if a[:2] == ("autopilot", "trigger")],
                         [("autopilot", "trigger", "scan-ap")])

        self.calls.clear()
        self.runs["scan-ap"] = [
            dict(id=f"done-{i}", autopilot_id="scan-ap", status="completed") for i in range(105)
        ] + [dict(id="scan-run", autopilot_id="scan-ap", status="running")]
        again = native.bootstrap_scan_if_needed(state, self.remote, apply=True)
        self.assertEqual(again["action"], "already_running")
        self.assertFalse(any(a[:2] == ("autopilot", "trigger") for a in self.calls))
        self.runs["scan-ap"] = [dict(id="scan-run", autopilot_id="scan-ap", status="completed")]

        self.autos["scan-ap"]["status"] = "paused"
        self.assertEqual(native.bootstrap_scan_if_needed(state, self.remote, apply=True)["action"], "skipped_paused")
        self.autos["scan-ap"]["status"] = "active"
        self.install(True)  # retires scan-ap

        # Valid or behind catalog returns ready; readonly/maintenance/hold/quota_blocked guards still apply.
        for status, expected in (("empty", "deferred_unified_intake"), ("valid", "ready"), ("behind", "ready")):
            needs = status == "empty"
            with patch.object(native, "catalog_needs_bootstrap",
                              return_value=(needs, dict(status=status, path=".mtw/features/index.json"))):
                res = self.install(True)
            self.assertEqual(res["scan_bootstrap"]["action"], expected)

        self.args.scan_publish = "deny"
        self.assertEqual(self.install(False)["scan_bootstrap"]["action"], "skipped_readonly")
        self.assertEqual(self.install(True)["scan_bootstrap"]["action"], "skipped_readonly")
        self.args.scan_publish = "split"
        self.install(True)

        self.issues["control"]["metadata"]["mtw_native_maintenance"] = "handoff-only"
        self.assertEqual(self.install(True)["scan_bootstrap"]["action"], "skipped_maintenance")
        self.issues["control"]["metadata"].pop("mtw_native_maintenance")

        self.issues["control"]["metadata"]["mtw_native_operator_hold"] = "optimization"
        self.assertEqual(self.install(True)["scan_bootstrap"]["action"], "skipped_hold")
        self.issues["control"]["metadata"].pop("mtw_native_operator_hold")

        state = native.native_state(self.home)
        state.pop("operator_hold", None)
        state["activation"] = {"status": "quota_blocked"}
        save(self.home / "native.json", state)
        self.assertEqual(self.install(True)["scan_bootstrap"]["action"], "skipped_quota_blocked")

    def test_issuebot_concurrency_marker_legacy_scan_model_preservation_and_companion_switch(self):
        from datetime import datetime, timezone
        from native_contract import worker_concurrency_matches
        from native_dispatch import DispatcherIO, NativeDispatcher

        self.install(True)
        issuebot_agent = self.remote("agent", "get", "issuebot")
        self.assertEqual(issuebot_agent["max_concurrent_tasks"], 2)
        self.assertIn("MTW_NATIVE_CONCURRENCY 2", issuebot_agent["instructions"].splitlines())
        self.assertTrue(worker_concurrency_matches("issue", issuebot_agent))

        # Verify NativeDispatcher._inspect_pools() accepts real provision_native Issuebot instructions
        state = native.native_state(self.home)
        def dispatch_cli(*a, **kw):
            if a[:2] == ("agent", "tasks"):
                return []
            return self.remote(*a, **kw)
        io = DispatcherIO(cli_fn=dispatch_cli, now_fn=lambda: datetime(2026, 12, 24, 6, 0, 0, tzinfo=timezone.utc))
        disp = NativeDispatcher(state["embedded"], mode="dev", io=io)
        disp._control_meta = dict(self.issues["control"]["metadata"])
        pool_status = disp._inspect_pools()
        self.assertEqual(pool_status["issue"][0]["reasons"], [])
        self.assertEqual(pool_status["issue"][0]["limit"], 2)

        # Simulate legacy Scanbot with saved custom model -> upgrade preserves custom model on Featurebot
        state = native.native_state(self.home)
        for entry in state["agents"]:
            if entry["role"] == "Featurebot":
                entry["role"] = "Scanbot"
                entry["model"] = "native-model"
                entry["thinking_level"] = "high"
        save(self.home / "native.json", state)
        self.install(True)
        upgraded = native.native_state(self.home)
        feat_entry = next(n for n in upgraded["agents"] if n["role"] == "Featurebot")
        self.assertEqual(feat_entry["model"], "native-model")

        # --switch-engine explore.codex=runtime2 switches Explorebot runtime independently of Dispatchbot
        self.rows.append(dict(id="runtime2", provider="claude", owner_id="owner", status="online"))
        self.args.engine_switches = {"explore.codex": "runtime2"}
        self.args.models = "explore.claude=claude-haiku-4-5"
        self.install(True)
        switched_state = native.native_state(self.home)
        exp_entry = next(n for n in switched_state["agents"] if n["role"] == "Explorebot")
        self.assertEqual(exp_entry["engine"], "claude")
        self.assertEqual(switched_state["bindings"][exp_entry["agent_name"]], "runtime2")
        self.assertEqual(self.remote("agent", "get", "explorebot")["runtime_id"], "runtime2")


class NativePolicy(unittest.TestCase):
    def test_post_merge_requires_verified_evidence_for_new_commits(self):
        for size in (40, 64):
            published = dict(pr_state="MERGED", base="a"*size, commit="b"*size, head="b"*size,
                             merged="b"*size, base_is_ancestor=True, in_target=True,
                             published_verified=True, ci_passed=True)
            self.assertEqual(post_merge_plan(**published), dict(
                action="fast_forward", status="done", stage=None, evidence="mtw_fast_forward"))
            changed = dict(published, merged="c"*size, commit_tree="d"*size, merged_tree="e"*size)
            self.assertEqual(post_merge_plan(**changed), {"action": "wait"})
            self.assertEqual(post_merge_plan(**changed, file_overlap=False), dict(
                action="fast_forward", status="done", stage=None, evidence="mtw_fast_forward", disjoint_files=True))
            self.assertEqual(post_merge_plan(**dict(changed, ci_passed=False), file_overlap=False), {"action": "human"})
            self.assertEqual(post_merge_plan(**changed, file_overlap=True), dict(
                action="new_commit", status="in_review", stage="mtw:verify:stage-2", evidence="mtw_merged"))
            self.assertEqual(post_merge_plan(**dict(published, pr_state="OPEN")), {"action": "wait"})
            for change in (dict(head="c"*size), dict(merged=None), dict(merged="0"*size),
                           dict(merged="b"*7), dict(merged="c"*(104-size)), dict(base="b"*size),
                           dict(pr_state="CLOSED"), dict(base_is_ancestor=False), dict(in_target=False),
                           dict(published_verified=False), dict(ci_passed=None), dict(ci_passed=False)):
                with self.subTest(change=change):
                    self.assertEqual(post_merge_plan(**dict(published, **change)), {"action": "human"})

    def test_only_verify_may_publish_from_a_delivery_ticket(self):
        self.assertEqual(POLICY["stage_roles"]["mtw:verify:deliver"], "verify")
        for stage in (None, "mtw:dev:deliver", *POLICY["stage_roles"]):
            self.assertEqual(transition("dev", "published", stage=stage)["action"], "human")
        self.assertEqual(transition("verify", "published", stage="mtw:dev:deliver")["action"], "human")
        self.assertEqual(transition("verify", "outdated", 2, stage="mtw:verify:deliver")["attempts"], 2)

    def test_delivery_order_including_rejected_review_and_remote_merge(self):
        stage, attempts = None, 0
        for role, result, expected in (
            ("dev", "review", "mtw:review:pending"),
            ("review", "reject", None),
            ("dev", "review", "mtw:review:pending"),
            ("review", "approved", "mtw:verify:stage-1"),
            ("verify", "tested", "mtw:verify:deliver"),
            ("verify", "outdated", None),  # non-fast-forward
            ("dev", "review", "mtw:review:pending"),
            ("review", "approved", "mtw:verify:stage-1"),
            ("verify", "reject", None),
            ("dev", "review", "mtw:review:pending"),
            ("review", "approved", "mtw:verify:stage-1"),
            ("verify", "tested", "mtw:verify:deliver"),
            ("verify", "published", "mtw:verify:ci"),
        ):
            plan = transition(role, result, attempts, stage=stage)
            self.assertEqual(plan["action"], "handoff")
            self.assertEqual(plan["stage"], expected)
            stage, attempts = plan["stage"], plan["attempts"]
        self.assertEqual(attempts, 2)
        self.assertEqual(transition("verify", "awaiting_merge", attempts, stage=stage)["action"], "wait")
        self.assertEqual(transition("verify", "passed", attempts, stage="mtw:verify:stage-2")["status"], "done")

    def test_early_manual_merge_still_requires_ci_before_dispatch_decides(self):
        for published_state in ("OPEN", "MERGED"):
            ci = transition("verify", "published", stage="mtw:verify:deliver", pr_state=published_state)
            self.assertEqual(ci["stage"], "mtw:verify:ci")
            self.assertEqual(transition("verify", "passed", stage=ci["stage"], pr_state="MERGED")["action"], "human")
            wait = transition("verify", "awaiting_merge", stage=ci["stage"], pr_state="MERGED")
            self.assertEqual(wait["action"], "wait")
        for role, result, stage, state in (
            ("verify", "published", "mtw:verify:deliver", "CLOSED"),
            ("verify", "awaiting_merge", "mtw:verify:ci", "CLOSED"),
            ("verify", "passed", "mtw:verify:stage-2", "OPEN"),
        ):
            self.assertEqual(transition(role, result, stage=stage, pr_state=state)["action"], "human")
        self.assertEqual(transition("verify", "passed", stage="mtw:verify:stage-2", pr_state="MERGED")["status"], "done")

    def test_no_shortcuts_to_publish_or_close(self):
        self.assertEqual(POLICY["stage_inputs"].keys(), POLICY["stage_roles"].keys())
        for role, result, allowed in (
            ("review", "approved", {"mtw:review:pending"}), ("verify", "tested", {"mtw:verify:stage-1"}),
            ("verify", "published", {"mtw:verify:deliver"}), ("verify", "awaiting_merge", {"mtw:verify:ci", "mtw:merge:pending"}),
            ("verify", "passed", {"mtw:verify:stage-2"}), ("verify", "merged", {"mtw:merge:pending"}),
        ):
            for stage in (None, "unknown", *POLICY["stage_roles"]):
                if stage not in allowed:
                    with self.subTest(stage=stage, result=result):
                        self.assertEqual(transition(role, result, stage=stage)["action"], "human")
        owners = [key for key, rule in POLICY["transitions"].items() if rule.get("stage") == "mtw:verify:deliver"]
        self.assertEqual(owners, ["verify:tested"])
        self.assertEqual(POLICY["stage_inputs"]["mtw:verify:deliver"], "mtw_tested")

    def test_three_strike_budget_and_stage_order(self):
        self.assertEqual(transition("dev","review")["stage"],"mtw:review:pending")
        self.assertEqual(transition("review","approved",stage="mtw:review:pending")["stage"],"mtw:verify:stage-1")
        for role,result,stage in (("dev","fail",None),("review","reject","mtw:review:pending"),
                                  ("verify","regression","mtw:verify:stage-2")):
            self.assertEqual(transition(role,result,2,stage=stage),{"action":"human","attempts":3})
        self.assertEqual(transition("verify","awaiting_merge",2,stage="mtw:verify:ci")["action"],"wait")
        self.assertEqual(transition("verify","outdated",2,stage="mtw:verify:stage-1")["attempts"],2)
        self.assertEqual(transition("verify","reverify",2,stage="mtw:verify:stage-2")["stage"],"mtw:verify:stage-2")
        self.assertEqual(transition("dev","passed")["action"],"human")

    def test_safety_policy_and_no_external_worker_commands(self):
        self.assertEqual(POLICY["claim_grace_seconds"],120)
        self.assertEqual(POLICY["claim_absence_reads"],3)
        self.assertEqual(POLICY["infrastructure_retry_budget"],3)
        text=instructions.template("multica-dispatchbot-coordinator")
        self.assertIn("MTW_NATIVE_PY_DISPATCH 1", text.splitlines())
        for key in ("--trigger EVENT SCOPE", "--task-id TASK_ID", "native_dispatch.py"):
            self.assertIn(key, text)
        qa=instructions.template("multica-qabot-runner")
        self.assertNotIn("MTW_QA_INTAKE",qa)
        self.assertIn("不承接定时造单入口",qa)
        for path in (setup.ROOT/"templates").glob("*.tmpl"):
            body=path.read_text(encoding="utf-8")
            self.assertNotRegex(body,r"python\s+.*(?:node|gate|dispatcher)\.py")
            self.assertNotIn("NODE ",body)

    def test_manual_pause_is_preserved_and_update_pause_can_resume(self):
        self.assertEqual(native.activation_decision({"autopilot_id":"a"},"paused"),("paused",False))
        self.assertEqual(native.activation_decision({"autopilot_id":"a","paused_for_update":True},"paused"),("awaiting_run",True))
