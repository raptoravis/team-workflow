import argparse
import json
import sys
import tempfile
import unittest
from pathlib import Path

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"scripts"))
from installation_sets import host_name, select_set, sync_first_set_id
import wizard


class InstallationSets(unittest.TestCase):
    def args(self,base,**kw):
        data=dict(state_dir=str(base),mode="member",team=False,set_id=None,new_set=False,reuse=False,apply=False,machine=None,
                  workspace=None,project=None,branch=None,profile=None,tech_lead=None)
        data.update(kw)
        return argparse.Namespace(**data)

    def test_a_relocated_cache_family_creates_a_new_local_set_without_following_old_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            base = root / ".multica/cache/project"
            base.mkdir(parents=True)
            descriptor=dict(set_id="default",base_dir=r"Z:\old-computer\.multica\cache\project",hostname="old-computer")
            (base/"set.json").write_text(json.dumps(descriptor),encoding="utf-8")
            old=dict(member="alice",machine="home",workspace="ws",project="p",repository="origin",branch="dev",owner="owner")
            (base/"local-node-alice.json").write_text(json.dumps(old),encoding="utf-8")
            args=self.args(base,new_set=True,set_id="office")
            selected=select_set(args,root,wizard.choose)
            self.assertEqual(selected,root/".multica/cache/project--office")
            self.assertFalse(selected.exists())
            self.assertEqual((args.workspace,args.project,args.branch),("ws","p","dev"))
            self.assertEqual(json.loads((base/"set.json").read_text()),descriptor)

    def test_an_independent_project_with_a_similar_directory_prefix_is_not_a_set(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            base = root / ".multica/cache/project"
            base.mkdir(parents=True)
            (base/"set.json").write_text(json.dumps(dict(set_id="default",base_dir=str(base),base_name="project")),encoding="utf-8")
            other = base.parent / "project--different"
            other.mkdir()
            (other/"set.json").write_text(json.dumps(dict(set_id="default",base_dir=str(other),base_name=other.name)),encoding="utf-8")
            args=self.args(base,reuse=True)
            self.assertEqual(select_set(args,root,wizard.choose),base)

    def test_multiple_sets_require_an_explicit_choice_and_do_not_guess(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            base = root / ".multica/cache/project"
            base.mkdir(parents=True)
            for id_,folder in (("default",base),("office",base.parent/"project--office")):
                folder.mkdir(exist_ok=True)
                (folder/"set.json").write_text(json.dumps(dict(set_id=id_,base_dir=str(base),base_name=base.name)),encoding="utf-8")
            with self.assertRaises(wizard.ChoiceRequired):
                select_set(self.args(base,reuse=True),root,wizard.choose)
            self.assertEqual(select_set(self.args(base,set_id="office"),root,wizard.choose),base.parent/"project--office")

    def test_first_setup_uses_admin_set_id_in_admin_mode_and_default_in_member_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            base = root / ".multica/cache/project"

            admin_args = self.args(base, mode="admin")
            self.assertEqual(select_set(admin_args, root, wizard.choose), base)
            self.assertEqual(admin_args.set_id, "admin")

            team_args = self.args(base, mode=None, team=True)
            self.assertEqual(select_set(team_args, root, wizard.choose), base)
            self.assertEqual(team_args.set_id, "admin")

            member_args = self.args(base, mode="member")
            self.assertEqual(select_set(member_args, root, wizard.choose), base)
            self.assertEqual(member_args.set_id, "default")

            interactive_args = self.args(base, mode=None, team=False)
            import io
            from contextlib import redirect_stdout
            buf = io.StringIO()
            with redirect_stdout(buf):
                self.assertEqual(select_set(interactive_args, root, wizard.choose), base)
            self.assertEqual(buf.getvalue(), "")
            self.assertEqual(interactive_args.set_id, "default")
            interactive_args.mode = "admin"
            interactive_args.team = True
            with redirect_stdout(buf):
                self.assertTrue(sync_first_set_id(interactive_args, base))
            self.assertEqual(buf.getvalue().count("配置套件"), 1)
            self.assertIn("配置套件 admin", buf.getvalue())
            self.assertEqual(interactive_args.set_id, "admin")
            interactive_args.mode = "member"
            interactive_args.team = False
            self.assertTrue(sync_first_set_id(interactive_args, base))
            self.assertEqual(interactive_args.set_id, "default")

            member_interactive = self.args(base, mode=None, team=False)
            buf2 = io.StringIO()
            with redirect_stdout(buf2):
                select_set(member_interactive, root, wizard.choose)
                member_interactive.mode = "member"
                self.assertFalse(sync_first_set_id(member_interactive, base))
            self.assertEqual(buf2.getvalue().count("配置套件 default"), 1)

            admin_new_on_empty = self.args(base, mode="admin", new_set=True, set_id="admin")
            self.assertEqual(select_set(admin_new_on_empty, root, wizard.choose), base)
            self.assertEqual(admin_new_on_empty.set_id, "admin")

            cleanup_base_admin = self.args(base, mode="cleanup", set_id="admin")
            self.assertEqual(select_set(cleanup_base_admin, root, wizard.choose), base)
            suffixed_default = base.parent / "project--default"
            suffixed_default.mkdir(parents=True)
            (suffixed_default / "cleanup-state.json").write_text("{}", encoding="utf-8")
            cleanup_suffixed_default = self.args(base, mode="cleanup", set_id="default")
            self.assertEqual(select_set(cleanup_suffixed_default, root, wizard.choose), suffixed_default)
            (suffixed_default / "cleanup-state.json").unlink()
            suffixed_default.rmdir()

    def test_cached_admin_set_in_base_reuses_and_isolates_additional_sets(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            base = root / ".multica/cache/project"
            base.mkdir(parents=True)
            (base / "set.json").write_text(
                json.dumps(dict(set_id="admin", base_dir=str(base), base_name=base.name, hostname=host_name())),
                encoding="utf-8",
            )
            reuse_args = self.args(base, mode="admin", reuse=True)
            self.assertEqual(select_set(reuse_args, root, wizard.choose), base)
            self.assertEqual(reuse_args.set_id, "admin")
            self.assertFalse(sync_first_set_id(reuse_args, base))

            explicit_args = self.args(base, mode="admin", set_id="admin")
            self.assertEqual(select_set(explicit_args, root, wizard.choose), base)
            self.assertEqual(explicit_args.set_id, "admin")

            recreate_same = self.args(base, mode="admin", new_set=True, set_id="admin")
            self.assertEqual(select_set(recreate_same, root, wizard.choose), base)
            self.assertTrue(recreate_same.reuse)

            second_default = self.args(base, mode="member", new_set=True, set_id="default")
            self.assertEqual(select_set(second_default, root, wizard.choose), base.parent / "project--default")
            self.assertEqual(second_default.set_id, "default")

            foreign_base = root / ".multica/cache/foreign"
            foreign_base.mkdir(parents=True)
            (foreign_base / "set.json").write_text(
                json.dumps(dict(set_id="admin", base_dir=str(foreign_base), base_name=foreign_base.name, hostname="other-host")),
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                select_set(self.args(foreign_base, mode="admin", new_set=True, set_id="admin"), root, wizard.choose)

            dup = base.parent / "project--admin"
            dup.mkdir()
            (dup / "set.json").write_text(
                json.dumps(dict(set_id="admin", base_dir=str(base), base_name=base.name, hostname=host_name())),
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                select_set(self.args(base, mode="admin", reuse=True), root, wizard.choose)
