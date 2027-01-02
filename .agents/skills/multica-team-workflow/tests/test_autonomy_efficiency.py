"""Regression coverage for fresh reads and bounded, complete worker evidence."""
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from copy import deepcopy
import json
from pathlib import Path
import subprocess
import sys
import threading
import tracemalloc
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
import multica_api as api
import worker_context as context
import dispatch_runtime


class AutonomyEfficiency(unittest.TestCase):
    def test_snapshot_never_writes_a_dirty_index_or_ignores_an_unknown_merge_parent(self):
        for failure in ("diff", "ls-files", "merge"):
            with self.subTest(failure=failure):
                calls = []

                def git(*args):
                    calls.append(args)
                    if args[0] == "rev-parse":
                        return "a" * 40
                    if args[0] == "write-tree":
                        return "b" * 40
                    return "dirty" if args[0] == failure else ""

                bad = subprocess.CompletedProcess([], 128, "", "read error")
                with patch.object(dispatch_runtime.subprocess, "run", return_value=bad), self.assertRaises(ValueError):
                    dispatch_runtime.snapshot_staged_tree("a" * 40, include_merge=True, git_fn=git)
                self.assertEqual(("write-tree",) in calls, failure == "merge")
                if failure == "merge":
                    self.assertEqual(calls[-1], ("write-tree",))

    def test_inflight_readers_both_observe_concurrent_permission_change(self):
        started, release = threading.Event(), threading.Event()
        reads = []
        state = dict(id="worker", permission_mode="workspace")

        def run(command, **kwargs):
            if "update" in command:
                state["permission_mode"] = "private"
                data = dict(state)
            else:
                data = dict(state)
                reads.append(data)
                if len(reads) == 1:
                    started.set()
                    if not release.wait(5):
                        raise RuntimeError("Test read was not released")
            return subprocess.CompletedProcess(command, 0, json.dumps(data), "")

        with patch.object(api.subprocess, "run", side_effect=run), api.api_session():
            with ThreadPoolExecutor(max_workers=2) as pool:
                first = pool.submit(copy_context().run, api.cli, "agent", "get", "worker")
                second = pool.submit(copy_context().run, api.cli, "agent", "get", "worker")
                try:
                    self.assertTrue(started.wait(5))
                    api.cli("agent", "update", "worker", "--permission-mode", "private")
                finally:
                    release.set()
                self.assertEqual(first.result(timeout=5)["permission_mode"], "private")
                self.assertEqual(second.result(timeout=5)["permission_mode"], "private")
            self.assertEqual(len(reads), 2)
            self.assertEqual(api.cli("agent", "get", "worker")["permission_mode"], "private")
            self.assertEqual(len(reads), 2)

    def test_pinned_diagnosis_survives_newer_bot_reports_and_separate_answer(self):
        rows = [dict(id="pin", content="reproduction", created_at="1"),
                dict(id="human", author_type="member", content="acceptance", created_at="2"),
                dict(id="question", question_answer_comment_id="answer", created_at="3")]
        rows += [dict(id=f"bot-{n}", content="status", created_at=str(n + 4)) for n in range(4)]
        result = context.recent_threads(lambda *args: rows, "issue", pinned_comments=[dict(id="pin")])
        self.assertEqual(len(result["threads"]), 4)
        self.assertTrue({"pin", "human", "question"} <= {r["id"] for r in result["threads"]})

    def test_new_clarification_and_prior_answer_share_two_replies_without_serial_reads(self):
        roots = [dict(id="old", created_at="1", question_answer_comment_id="answer", reply_count=1),
                 dict(id="new", created_at="2", reply_count=2)]
        barrier = threading.Barrier(2, timeout=3)

        def read(*args):
            if "--roots-only" in args:
                return [*roots, roots[1]]
            barrier.wait()
            if args[5] == "old":
                return [roots[0], dict(id="answer", parent_id="old", content="scope")]
            return [roots[1], dict(id="clarify", parent_id="new", author_type="user", content="goal\ntoken=private"),
                    dict(id="bot", parent_id="new", content="ack")]

        with patch.object(api, "is_real_cli", return_value=True):
            result = context.recent_threads(read, "issue")
        self.assertEqual(result["older_threads"], 0)
        self.assertEqual([r["id"] for t in result["threads"] for r in t["replies"]], ["answer", "clarify"])
        self.assertNotIn("private", str(result))
        self.assertEqual(result["threads"][1]["older_replies"], 1)

    def test_accepted_answer_before_latest_replies_is_recovered_with_bounded_read(self):
        calls = []
        root = dict(id="question", reply_count=8, question_answer_comment_id="answer")
        recent = [dict(id="bot-1", parent_id="question", created_at="7", content="status"),
                  dict(id="bot-2", parent_id="question", created_at="8", content="latest")]

        def read(*args):
            calls.append(args)
            if "--roots-only" in args:
                return [root]
            if args[args.index("--tail") + 1] == "2":
                return [root, *recent]
            return [root, dict(id="answer", parent_id="question", author_type="member",
                               content="use the existing scope\npassword=private"), *recent]

        result = context.recent_threads(read, "issue")
        thread, = result["threads"]
        self.assertEqual([r["id"] for r in thread["replies"]], ["answer", "bot-2"])
        self.assertIn("existing scope", thread["replies"][0]["preview"])
        self.assertNotIn("replies_unavailable", thread)
        self.assertNotIn("private", json.dumps(result))
        self.assertEqual(len(calls), 2)  # One bounded read can include the answer and recent status.
        self.assertEqual(calls[-1][-3:], ("--tail", "16", "--summary"))

    def test_two_accepted_answers_share_the_reply_budget_when_both_are_relevant(self):
        roots = [dict(id=str(i), reply_count=2, question_answer_comment_id=f"a{i}") for i in range(3)]
        calls = []
        def read(*args):
            calls.append(args)
            if "--roots-only" in args:
                return roots
            key = args[5]
            return [roots[int(key)], dict(id=f"a{key}", parent_id=key, content="answer"),
                    dict(id=f"bot{key}", parent_id=key, content="ack")]
        result = context.recent_threads(read, "issue")
        self.assertEqual([r["id"] for row in result["threads"] for r in row.get("replies", [])], ["a1", "a2"])
        self.assertEqual(len(calls), 3)

    def test_evidence_references_are_lossless_and_do_not_change_the_source(self):
        evidence = "verify-ticket:" + "review-ticket:" + "a" * 2000
        claim = dict(input=evidence)
        meta = dict(mtw_tested=evidence, mtw_review_input="b" * 1000, mtw_reviewed="b" * 1000,
                    mtw_candidate="c" * 1000, mtw_native_retries="0", unrelated="private")
        original = deepcopy(meta)
        result = context.compact_metadata(meta, claim)
        reconstructed = dict(result["metadata"])
        for key, reference in result["metadata_refs"].items():
            source, name = reference.split(".")
            reconstructed[key] = (claim if source == "claim" else result["metadata"])[name]
        expected = {k: v for k, v in meta.items() if k != "unrelated"}
        self.assertEqual(reconstructed, expected)
        self.assertEqual(meta, original)
        self.assertNotIn("private", json.dumps(result))
        self.assertLess(len(json.dumps(result)), len(json.dumps(expected)) * .6)

    def test_failed_answer_expansion_keeps_recent_evidence_and_marks_the_gap(self):
        root = dict(id="question", reply_count=8, question_answer_comment_id="missing")
        for fault in ("unavailable", "wrong_root", "foreign_issue"):
            with self.subTest(fault=fault):
                def read(*args):
                    if "--roots-only" in args:
                        return [root]
                    if args[args.index("--tail") + 1] == "2":
                        return [root, dict(id="latest", parent_id="question", content="progress")]
                    if fault == "unavailable":
                        raise RuntimeError("temporary outage")
                    answer = dict(id="missing", parent_id="question", content="untrusted")
                    return ([dict(id="wrong"), answer] if fault == "wrong_root"
                            else [root, dict(answer, issue_id="foreign")])

                result = context.recent_threads(read, "issue")
                thread, = result["threads"]
                self.assertEqual(thread["replies"][0]["preview"], "progress")
                self.assertTrue(thread["replies_unavailable"])
                self.assertNotIn("untrusted", json.dumps(result))

    def test_short_values_do_not_grow_into_larger_references(self):
        meta = dict(mtw_candidate="short", mtw_reviewed="short", mtw_tested="short")
        self.assertEqual(context.compact_metadata(meta, dict(input="short")), dict(metadata=meta))

    def test_large_preview_does_not_allocate_the_unvisited_log(self):
        body = "acceptance\n" + "irrelevant status line\n" * 100000
        tracemalloc.start()
        try:
            result = context.preview(body, 20)
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        self.assertEqual(result, body[:20])
        self.assertLess(peak, 65536)

    def test_preview_keeps_all_splitlines_boundaries_and_redaction(self):
        body = "\r\n".join("line" + c for c in "\n\r\v\f\x1c\x1d\x1e\x85\u2028\u2029")
        expected = "\n".join(body.splitlines())
        for limit in range(len(expected) + 2):
            self.assertEqual(context.preview(body, limit), expected[:limit])
        self.assertNotIn("private", context.preview("token=private\nacceptance", 20))
