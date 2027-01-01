import base64
from collections import Counter
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
from test_native_dispatch import FakeIO, SHA_BASE, SHA_TIP, make_config, nd
import exploration_policy as policy
import feature_catalog
import general_quality
import publisher_plan
import qa_paths
from setup_workflow import git


NOW = datetime(2026, 12, 31, 12, tzinfo=timezone.utc)


def feature(fid, sha=SHA_BASE, priority="P0"):
    return dict(id=fid, name=fid, change="feature change", focus="verify", commit=sha, priority=priority)


def document(io, version=1):
    doc = dict(format=f"mtw-features-v{version}", repository=io.config["repository"],
               branch="dev", scope=io.scope, head=SHA_BASE,
               exploration=dict(archived_prefixes={"v3-": "用户暂停 V3 创作和试玩"}))
    features = [feature("v3-retired", SHA_TIP), feature("h5-new", "c" * 40, "P2"),
                feature("bot-week", "d" * 40), feature("cli-old")]
    if version == 1:
        doc["categories"] = {"product": features}
    else:
        doc["parts"] = {"part-product": "product"}
        part = dict(format="mtw-features-part-v1", scope=io.scope, category="product", features=features)
        io.gh_responses["contents/.mtw/features/part-product.json"] = content(part)
    io.gh_responses["contents/.mtw/features/index.json"] = content(doc)
    io.gh_responses["git/ref/heads/dev"] = dict(object=dict(sha=SHA_TIP))
    return doc, features


def content(data):
    return dict(type="file", content=base64.b64encode(json.dumps(data).encode()).decode())


class ExplorationPolicyTests(unittest.TestCase):
    def test_validation_and_reactivation_require_an_explicit_policy_edit(self):
        for raw in (None, [], {"recent_days": 30}, {"freshness_max_weight": True},
                    {"freshness_half_life_days": 0}, {"history_days": 366},
                    {"archived_features": {"old": ""}}, {"archived_prefixes": {"": "pause"}}):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                policy.policy_from_catalog(dict(exploration=raw))
        original = policy.policy_from_catalog(dict(exploration=dict(archived_prefixes={"v3-": "pause"})))
        self.assertEqual(policy.archive_reason(original, "general", feature("v3-new")), "pause")
        self.assertIsNone(policy.archive_reason(original, "general", feature("v30-new")))
        for new in (policy.policy_from_catalog({}), policy.policy_from_catalog(
                dict(exploration=dict(archived_prefixes={"v3-": "different reason"})))):
            with self.assertRaisesRegex(ValueError, "reactivate|remove or rewrite"):
                policy.preserve_archives(original, new)
        policy.preserve_archives(original, original)

    def test_continuous_weights_use_pinned_product_commits_and_ignore_catalog_edits(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            git(repo, "init")
            git(repo, "config", "user.name", "Test")
            git(repo, "config", "user.email", "test@localhost")
            git(repo, "config", "commit.gpgsign", "false")
            shas = []
            for name, age in (("old", 90), ("month", 30), ("week", 7), ("new", 0)):
                (repo / "product.txt").write_text(name)
                git(repo, "add", "--", "product.txt")
                stamp = (NOW - timedelta(days=age)).isoformat()
                with patch.dict("os.environ", dict(GIT_AUTHOR_DATE=stamp, GIT_COMMITTER_DATE=stamp)):
                    git(repo, "commit", "-m", "feat: " + name)
                shas.append(git(repo, "rev-parse", "HEAD"))
            folder = repo / ".mtw/features"
            folder.mkdir(parents=True)
            (folder / "index.json").write_text("{}")
            git(repo, "add", "--", ".mtw/features/index.json")
            with patch.dict("os.environ", dict(GIT_AUTHOR_DATE=NOW.isoformat(), GIT_COMMITTER_DATE=NOW.isoformat())):
                git(repo, "commit", "-m", "catalog refresh")
            catalog_sha = git(repo, "rev-parse", "HEAD")
            weights = policy.feature_weights(repo, catalog_sha, policy.policy_from_catalog({}), now=NOW)
            self.assertEqual(weights[shas[-1]], 8)
            self.assertEqual(weights[shas[-2]], 4.5)
            self.assertGreater(weights[shas[1]], weights[shas[0]])
            self.assertNotIn(catalog_sha, weights)
            self.assertNotIn(shas[-1], policy.feature_weights(repo, shas[-2], policy.policy_from_catalog({}), now=NOW))
            (repo / "product.txt").write_text("dirty uncommitted changes")
            self.assertEqual(weights, policy.feature_weights(repo, catalog_sha, policy.policy_from_catalog({}), now=NOW))

    def test_weighted_rounds_increase_with_freshness_and_keep_older_features_running(self):
        features = [feature("new", "n"), feature("week", "w"), feature("old", "o")]
        weights, counts = {"n": 8, "w": 4.5, "o": 1}, Counter()
        for _ in range(135):
            picked = min(features, key=lambda f: policy.exploration_score(f, weights, counts))
            counts[picked["id"]] += 1
        self.assertEqual(counts, dict(new=80, week=45, old=10))
        changed_old = dict(feature("old", "n"), introduced_commit="o")
        self.assertEqual(policy.exploration_score(changed_old, weights, {}), 1)
        self.assertLess(policy.exploration_score(feature("new", "n"), weights, {}),
                        policy.exploration_score(changed_old, weights, {}))

    def test_archive_scope_is_bound_to_new_qa_claims(self):
        io = FakeIO(make_config())
        document(io)
        report = nd.NativeDispatcher(io.config, mode="qa", io=io).run()
        self.assertEqual(report["dispatched"], 3, report)
        for item in [row for row in io.issues.values() if row["id"].startswith("issue-")]:
            claim = json.loads(item["metadata"]["mtw_native_claim"])
            self.assertEqual(claim["exploration_archive"]["archived_prefixes"], ["v3-"])
            self.assertEqual(item["metadata"]["mtw_qa_feature_id"], item["title"].split(" ", 1)[1].split(" / ")[0])

    def test_history_ignores_cancelled_stale_and_incidental_mentions(self):
        rows = [dict(title="mtw:[explore] h5-new", status="done", created_at=NOW.isoformat()),
                dict(title="mtw:[explore] h5-new", status="cancelled", created_at=NOW.isoformat()),
                dict(title="mtw:[explore] h5-new", status="done", created_at=(NOW-timedelta(days=31)).isoformat()),
                dict(title="check", description="功能 ID：`cli-old`\nCompare h5-new", created_at=NOW.isoformat())]
        self.assertEqual(policy.feature_counts(rows, {"h5-new", "cli-old"}, policy.policy_from_catalog({}), now=NOW),
                         dict(**{"h5-new": 1, "cli-old": 1}))

    def test_history_prefers_structured_feature_and_keeps_legacy_issues(self):
        rows = [
            dict(title="mtw:[explore] old", description="- 功能 ID：`old`",
                 metadata={"mtw_qa_feature_id": "new", "mtw_qa_path_id": "checkout"},
                 status="done", created_at=NOW.isoformat()),
            dict(title="mtw:[explore] old", status="done", created_at=NOW.isoformat()),
            dict(title="mtw:[explore] new", metadata={"mtw_qa_feature_id": "new"},
                 status="cancelled", created_at=NOW.isoformat()),
        ]
        self.assertEqual(policy.feature_counts(rows, {"old", "new"}, policy.policy_from_catalog({}), now=NOW),
                         {"new": 1, "old": 1})

    def test_both_catalog_formats_archive_qa_and_schedule_newer_features_more_often(self):
        for version in (1, 2):
            with self.subTest(version=version):
                io = FakeIO(make_config())
                document(io, version)
                dispatcher = nd.NativeDispatcher(io.config, mode="qa", io=io)
                dispatcher._inspect_pools()
                history, counts = [], Counter()
                with patch.object(policy, "feature_weights", return_value={"c" * 40: 8, "d" * 40: 4.5}):
                    for index in range(27):
                        target = dispatcher._select_next_qa_target(SHA_TIP, history)
                        fid = target["feature"]["id"]
                        counts[fid] += 1
                        history.append(dict(id=f"qa-{index}", title=f"mtw:[explore] {fid}", status="done",
                                            created_at=io.now().isoformat(),
                                            description=dispatcher._build_qa_session_description(str(index), SHA_TIP, target)))
                self.assertEqual(counts, {"h5-new": 16, "bot-week": 9, "cli-old": 2})
                self.assertNotIn("v3-retired", counts)
                note = dispatcher._exploration_scope_note(SHA_TIP)
                self.assertIn("v3-", note)

    def test_archive_holds_queued_work_but_leaves_explicit_bug_work_available(self):
        io = FakeIO(make_config())
        document(io)
        dispatcher = nd.NativeDispatcher(io.config, mode="dev", io=io)
        for kind in ("explore", "testcase", "opt", "bug"):
            label = nd.QA_OPTIMIZATION_LABEL if kind == "opt" else "mtw:type:" + kind
            item = io.add_issue(kind, title=f"mtw:[{kind}] v3-retired", labels=[label],
                                metadata=dict(mtw_native_scope=io.scope))
            self.assertEqual(dispatcher._hold_archived_exploration(item), kind != "bug")
        note = dispatcher.report["archived_exploration"]
        self.assertEqual(set(note), {"explore", "testcase", "opt"})

    def test_path_archive_preserves_other_paths_and_waits_when_policy_is_unavailable(self):
        io = FakeIO(make_config())
        doc, _ = document(io)
        doc["exploration"]["archived_paths"] = {"h5-new/legacy": "pause V3 compatibility preview"}
        doc["categories"]["product"] = [dict(feature("h5-new"), paths=[
            dict(id=pid, profile="guest", requires=[], focus="verify", expected="ok") for pid in ("legacy", "modern")])]
        io.gh_responses["contents/.mtw/features/index.json"] = content(doc)
        io.agents[0]["instructions"] += "\n" + qa_paths.PATH_MARKER
        dispatcher = nd.NativeDispatcher(io.config, mode="qa", io=io)
        dispatcher._inspect_pools()
        target = dispatcher._select_next_qa_target(SHA_TIP, [])
        self.assertEqual(target["path"]["id"], "modern")
        queued = io.add_issue("legacy", title="mtw:[explore] h5-new", labels=[nd.EXPLORE_LABEL],
                              description='MTW_QA_SESSION scope nonce\nMTW_QA_PATH {"id":"legacy","profile":"guest","requires":[]}',
                              metadata=dict(mtw_native_scope=io.scope))
        self.assertTrue(dispatcher._hold_archived_exploration(queued))
        with patch.object(dispatcher, "_gh_branch_tip", side_effect=nd.GitHubReadUnavailable("offline")):
            self.assertTrue(dispatcher._hold_archived_exploration(queued))

    def test_archived_features_do_not_trigger_tests_or_coverage_gap_followups(self):
        io = FakeIO(make_config())
        doc, features = document(io)
        state = dict(io.config, repo_dir="repo")
        summary = dict(status="valid", features=4, tip=SHA_TIP, path=".mtw/features/index.json", delta="none")
        manifest = dict(format="mtw-tests-manifest-v1", scope=io.scope, items={}, last_verified_sha=SHA_TIP)

        def read(repo, tip, path):
            return manifest if path == ".mtw/tests/manifest.json" else doc

        with patch.object(feature_catalog, "read_catalog_file", side_effect=read), \
                patch.object(publisher_plan, "ancestry", return_value=lambda a, b: True), \
                patch.object(publisher_plan, "feature_weights", return_value={"c" * 40: 8, "d" * 40: 4.5}):
            targets = publisher_plan.recommended_targets(state, summary)
            self.assertEqual([x["id"] for x in targets], ["h5-new", "bot-week", "cli-old"])
            for fid in ("h5-new", "bot-week", "cli-old"):
                manifest["items"][fid] = dict(feature_commit=next(f["commit"] for f in features if f["id"] == fid),
                                               status="covered", last_passed_sha=SHA_TIP, unit=["case"])
            self.assertTrue(publisher_plan.covered(state, summary))
            doc["exploration"] = {}
            self.assertFalse(publisher_plan.covered(state, summary))
        source = dict(tip=SHA_TIP, baseline=SHA_BASE, groups={"product": features}, manifest={},
                      includes=lambda a, b: True,
                      exploration=policy.policy_from_catalog(dict(exploration=dict(archived_prefixes={"v3-": "pause"}))))
        report = general_quality.coverage(state, [], source, NOW)
        self.assertEqual(report["totals"]["archived"], 1)
        self.assertEqual(report["totals"]["features"], 3)
        self.assertNotIn("v3-retired", [gap["feature"] for gap in report["gaps"]])


if __name__ == "__main__":
    unittest.main()
