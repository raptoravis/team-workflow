import argparse
import sys
import unittest
from pathlib import Path

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"scripts"))
from naming import bot_name,chosen_name,local_name,naming_options


class Naming(unittest.TestCase):
    def test_rsi_roles_use_shared_prefix_postfix_and_node_overrides(self):
        from project_rsi_setup import desired_agent_name
        state = dict(member="raptoravis", machine="pc-work", postfix="-{machine}", set_id="admin")
        self.assertEqual(desired_agent_name(state, "python"), "mtw:RSI-raptoravis-pc-work")
        self.assertEqual(desired_agent_name(state, "codex", repair=True), "mtw:RSIFix-raptoravis-pc-work")
        state["postfix"] = "-{machine}-{engine}-{provider}-{set}"
        self.assertEqual(desired_agent_name(state, "python"), "mtw:RSI-raptoravis-pc-work-python-python-admin")
        self.assertEqual(desired_agent_name(state, "codex", repair=True), "mtw:RSIFix-raptoravis-pc-work-cd-codex-admin")
        args = argparse.Namespace(postfix=None, node_postfix=["rsi.python=-巡检", "rsi-repair.codex=-修复"])
        _, state["node_postfix"], _ = naming_options(args, state)
        self.assertEqual(desired_agent_name(state, "python"), "mtw:RSI-raptoravis-巡检")
        self.assertEqual(desired_agent_name(state, "codex", repair=True), "mtw:RSIFix-raptoravis-修复")
        state.update(postfix="", node_postfix={})
        self.assertEqual(desired_agent_name(state, "python"), "mtw:RSI-raptoravis")

    def test_postfix_forms_and_literal_append(self):
        self.assertEqual(bot_name("qa","raptoravis","pc-work","codex"),"mtw:QA-raptoravis-pc-work-cd")
        cases={"":"QA-raptoravis","-custom":"QA-raptoravis-custom","[{machine}-{engine}]":"QA-raptoravis[pc-work-cd]",
               "-{machine}-team":"QA-raptoravis-pc-work-team"," 任意后缀 [甲]":"QA-raptoravis 任意后缀 [甲]",
               "-{set}-{provider}":"QA-raptoravis-office-codex"}
        for postfix,expected in cases.items():
            self.assertEqual(bot_name("qa","raptoravis","pc-work","codex",postfix,"office"),"mtw:"+expected)

    def test_paths_are_safe_and_stable_for_arbitrary_display_names(self):
        name=bot_name("dev","raptoravis","pc-work","codex","[电脑 A]/../custom")
        local=local_name(name)
        self.assertRegex(local,r"^[A-Za-z0-9_-]+$")
        self.assertEqual(local,local_name(name))
        self.assertNotEqual(local,local_name(name+"x"))
        for postfix in ("\nnew instructions","\x00","trailing "):
            with self.assertRaises(ValueError):
                bot_name("qa", "me", "pc", "codex", postfix)

    def test_cached_names_are_preserved_until_an_explicit_naming_change(self):
        old={"machine":"pc-work","postfix":"-{machine}-{engine}"}
        previous={"agent_name":"QA-Raptoravis-my-old-name","engine":"codex"}
        args=argparse.Namespace(postfix=None,node_postfix=None,machine=None)
        self.assertEqual(chosen_name("qa","raptoravis","pc-work","codex",args,old,previous),"mtw:"+previous["agent_name"])
        self.assertEqual(chosen_name("qa","raptoravis","pc-work","antigravity",args,old,previous),"mtw:"+previous["agent_name"])
        args.postfix=""
        self.assertEqual(chosen_name("qa","raptoravis","pc-work","codex",args,old,previous),"mtw:QA-raptoravis")

    def test_per_node_postfix_distinguishes_same_role_engines(self):
        args=argparse.Namespace(postfix="",node_postfix=["dev.codex=-A","dev.claude=-B"],machine=None)
        _,overrides,_=naming_options(args,{})
        self.assertEqual(overrides,{"dev.codex":"-A","dev.claude":"-B"})
        self.assertEqual(chosen_name("dev","me","pc","codex",args,{},{}),"mtw:Dev-me-A")
        self.assertEqual(chosen_name("dev","me","pc","claude",args,{},{}),"mtw:Dev-me-B")

    def test_general_uses_mtw_general_prefix_and_migrates_legacy_generalbot_name(self):
        self.assertEqual(bot_name("general","raptoravis","pc-work","codex","-{machine}"),"mtw:General-raptoravis-pc-work")
        old={"machine":"pc-work","postfix":"-{machine}"}
        args=argparse.Namespace(postfix=None,node_postfix=None,machine=None)
        self.assertEqual(
            chosen_name("general","raptoravis","pc-work","codex",args,old,{"agent_name":"mtw:Generalbot-raptoravis-pc-work"}),
            "mtw:General-raptoravis-pc-work",
        )
        self.assertEqual(
            chosen_name("general","raptoravis","pc-work","codex",args,old,{"agent_name":"Generalbot-raptoravis-pc-work"}),
            "mtw:General-raptoravis-pc-work",
        )

    def test_feature_scan_and_testcase_test_aliases_work_interchangeably_in_node_postfix(self):
        args = argparse.Namespace(postfix="", node_postfix=["feature.codex=-F", "testcase.claude=-T"], machine=None)
        self.assertEqual(chosen_name("scan", "me", "pc", "codex", args, {}, {}), "mtw:Feature-me-F")
        self.assertEqual(chosen_name("feature", "me", "pc", "codex", args, {}, {}), "mtw:Feature-me-F")
        self.assertEqual(chosen_name("test", "me", "pc", "claude", args, {}, {}), "mtw:Testcase-me-T")
        self.assertEqual(chosen_name("testcase", "me", "pc", "claude", args, {}, {}), "mtw:Testcase-me-T")

        args_legacy = argparse.Namespace(postfix="", node_postfix=["scan.codex=-S", "test.claude=-L"], machine=None)
        self.assertEqual(chosen_name("feature", "me", "pc", "codex", args_legacy, {}, {}), "mtw:Feature-me-S")
        self.assertEqual(chosen_name("testcase", "me", "pc", "claude", args_legacy, {}, {}), "mtw:Testcase-me-L")

        # Duplicate alias for the same node is rejected
        dup = argparse.Namespace(postfix="", node_postfix=["scan.codex=-A", "feature.codex=-B"], machine=None)
        with self.assertRaises(ValueError):
            naming_options(dup, {})
