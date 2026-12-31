"""Regression tests for cross-OS baseline-regression handling and origin-daemon preference."""

import sys
import unittest
from pathlib import Path

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import instructions
import native_dispatch as nd
from setup_workflow import ROLES


def _worker(aid, role, daemon_id, *, occupied=0, limit=4, paused=False, reasons=()):
    return dict(
        id=aid,
        name=aid,
        role=role,
        agent={"id": aid, "runtime_id": f"rt-{daemon_id}"},
        runtime={"id": f"rt-{daemon_id}", "daemon_id": daemon_id, "status": "online"},
        daemon_id=daemon_id,
        ws_policy={"root": "/ws/" + daemon_id},
        lines=[],
        limit=limit,
        maximum=limit,
        capacity_until=None,
        occupied=occupied,
        active_keys=set(),
        reserved=0,
        paused=paused,
        cooldown_until=0,
        reasons=list(reasons),
    )


class BaselineCrossOsRegressionTests(unittest.TestCase):
    def _dispatcher(self, *, dev_workers, verify_workers):
        d = nd.NativeDispatcher.__new__(nd.NativeDispatcher)
        d.config = {}
        d.runtime_home = None
        d.scope = "scope-test"
        d._last_assigned = {}
        d._pool_status = {"dev": dev_workers, "verify": verify_workers, "deliver": []}
        d._runtimes_by_id = {
            w["runtime"]["id"]: w["runtime"] for w in (*dev_workers, *verify_workers)
        }
        d._worker_matches_creator = lambda item, w: True
        return d

    def test_verify_review_dev_instructions_cover_cross_os_baseline_regression(self):
        verify_body = instructions.worker_template("multica-" + ROLES["verify"], "verify")
        verify_role = instructions.template("multica-verifybot-gatekeeper")
        self.assertTrue(verify_body.startswith(verify_role))
        self.assertLess(len(verify_role), 4500)
        for snippet in (
            "[基线回归]（MTW_BASELINE / mtw:source:verifybot）",
            "无法跨 OS 切换主机",
            "平台无关的业务逻辑或单测预期问题",
            "不得仅因宿主机 OS 与复测环境不同",
            "若失败确属 OS 专属行为或无法在当前 OS 的 BASE 复现相同失败，仍保留证据报 human",
        ):
            self.assertIn(snippet, verify_role)

        review_role = instructions.template("multica-reviewbot-reviewer")
        self.assertIn("勿要求一阶段 Verify 跨 OS 复测原单复测环境中的宿主机", review_role)
        self.assertIn("仅确属 OS 专属缺陷时才要求原 OS 复测", review_role)

        dev_role = instructions.template("multica-devbot-fixer")
        self.assertIn("本机 OS 与复测环境不同时", dev_role)
        self.assertIn("是否涉及 OS 专属路径/API", dev_role)

    def test_baseline_regression_todo_prefers_origin_verify_daemon_without_starving(self):
        dev_mac = _worker("dev-mac", "dev", "daemon-mac", occupied=0, limit=4)
        dev_win = _worker("dev-win", "dev", "daemon-win", occupied=1, limit=4)
        ver_win = _worker("ver-win", "verify", "daemon-win")
        d = self._dispatcher(dev_workers=[dev_mac, dev_win], verify_workers=[ver_win])

        item = {
            "id": "issue-484",
            "description": "",
            "creator_type": "agent",
            "creator_id": "ver-win",
            "labels": [{"name": "mtw:type:bug"}, {"name": "mtw:source:verifybot"}],
        }
        labels = {"mtw:type:bug", "mtw:source:verifybot"}
        origin_daemon = d._verify_origin_daemon_id(item, labels)
        self.assertEqual(origin_daemon, "daemon-win")

        chosen = d._select_worker("dev", preferred_daemon_id=origin_daemon, item=item)
        self.assertEqual(chosen["id"], "dev-win")

        # When the originating daemon is full, dispatch falls back to another online daemon.
        dev_win["occupied"] = 4
        fallback = d._select_worker("dev", preferred_daemon_id=origin_daemon, item=item)
        self.assertEqual(fallback["id"], "dev-mac")

    def test_non_verifybot_issue_does_not_apply_verify_daemon_preference(self):
        dev_mac = _worker("dev-mac", "dev", "daemon-mac", occupied=0, limit=4)
        dev_win = _worker("dev-win", "dev", "daemon-win", occupied=1, limit=4)
        ver_win = _worker("ver-win", "verify", "daemon-win")
        d = self._dispatcher(dev_workers=[dev_mac, dev_win], verify_workers=[ver_win])

        item = {
            "id": "issue-regular",
            "description": "",
            "creator_type": "agent",
            "creator_id": "ver-win",
            "labels": [{"name": "mtw:type:bug"}, {"name": "mtw:source:qabot"}],
        }
        origin_daemon = d._verify_origin_daemon_id(item, {"mtw:type:bug", "mtw:source:qabot"})
        self.assertIsNone(origin_daemon)
        chosen = d._select_worker("dev", preferred_daemon_id=origin_daemon, item=item)
        self.assertEqual(chosen["id"], "dev-mac")


if __name__ == "__main__":
    unittest.main()
