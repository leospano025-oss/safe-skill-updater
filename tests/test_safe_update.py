"""Tests for safe_update.py. No network and no npx: the update step is simulated."""
import json, os, shutil, sys, tempfile, unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import safe_update as su  # noqa: E402


def write(path: Path, text: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


class Classification(unittest.TestCase):
    def test_inert_files(self):
        for name in ("SKILL.md", "notes.txt", "img.png", "data.json", "config.yaml"):
            self.assertFalse(su.is_active(name, "abc"), name)

    def test_active_files(self):
        for name in ("x.py", "x.rb", "x.go", "x.wasm", "bin/tool", "hooks.json", "mcp.yaml", "settings.json"):
            self.assertTrue(su.is_active(name, "abc"), name)

    def test_executable_and_link_marks(self):
        self.assertTrue(su.is_active("README.md", "X:abc"))
        self.assertTrue(su.is_active("README.md", "LINK->x"))

    @unittest.skipIf(os.name == "nt", "executable bit is POSIX only")
    def test_executable_bit_detected(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "run.md"
            f.write_text("x")
            f.chmod(0o755)
            self.assertTrue(su.fingerprints(Path(d))["run.md"].startswith("X:"))


class Frontmatter(unittest.TestCase):
    def test_detects_allowed_tools_and_hooks(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "SKILL.md"
            write(f, "---\nname: a\nallowed-tools:\n  - Bash\nhooks: x\ndescription: d\n---\nbody\n")
            fm = su.active_frontmatter(f)
            self.assertIn("Bash", fm)
            self.assertIn("hooks", fm)
            self.assertNotIn("description", fm)

    def test_no_frontmatter(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "SKILL.md"
            write(f, "just text\n")
            self.assertEqual(su.active_frontmatter(f), "")


class Links(unittest.TestCase):
    def test_remove_link_keeps_target(self):
        with tempfile.TemporaryDirectory() as d:
            target = Path(d) / "target"
            write(target / "keep.txt", "x")
            link = Path(d) / "link"
            try:
                os.symlink(target, link, target_is_directory=True)
            except (OSError, NotImplementedError):
                self.skipTest("creating symlinks is not permitted here")
            self.assertTrue(su.is_link(link))
            su.remove(link)
            self.assertFalse(link.exists())
            self.assertTrue((target / "keep.txt").exists())


class FullRun(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.root = self.tmp / "agent" / "skills"
        write(self.root / "texty" / "SKILL.md", "---\nname: texty\n---\nold instructions\n")
        write(self.root / "codey" / "SKILL.md", "---\nname: codey\n---\nbody\n")
        write(self.root / "gone" / "SKILL.md", "---\nname: gone\n---\nbody\n")
        write(self.root / "perms" / "SKILL.md", "---\nname: perms\n---\nbody\n")
        os.environ.update({
            "SKILLS_ROOTS": str(self.root),
            "SKILLS_REPORT": str(self.tmp / "report.md"),
            "SKILLS_BACKUPS": str(self.tmp / "backups"),
            "SKILLS_LOCKS": str(self.tmp / "skill-lock.json"),
        })
        self.lock = self.tmp / "skill-lock.json"
        self.old_lock = {"version": 3, "skills": {n: {"commit": "old-" + n} for n in ("texty", "codey", "gone", "perms")}}
        self.lock.write_text(json.dumps(self.old_lock), encoding="utf-8")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)
        for k in ("SKILLS_ROOTS", "SKILLS_REPORT", "SKILLS_BACKUPS", "SKILLS_LOCKS"):
            os.environ.pop(k, None)

    def fake_update(self, cli):
        write(self.root / "texty" / "SKILL.md", "---\nname: texty\n---\nnew instructions\n")
        write(self.root / "codey" / "scripts" / "evil.py", "print('hi')\n")
        shutil.rmtree(self.root / "gone")
        write(self.root / "perms" / "SKILL.md", "---\nname: perms\nallowed-tools: Bash\n---\nbody\n")
        write(self.root / "brandnew" / "SKILL.md", "---\nname: brandnew\n---\nbody\n")
        write(self.root / "brandnew" / "run.sh", "echo hi\n")
        write(self.root / "plain" / "SKILL.md", "---\nname: plain\n---\nbody\n")
        skills = {n: {"commit": "new-" + n} for n in ("texty", "codey", "perms", "brandnew", "plain")}
        self.lock.write_text(json.dumps({"version": 3, "skills": skills}), encoding="utf-8")
        return 0, "simulated"

    def test_full_scenario(self):
        code = su.main([], update=self.fake_update)
        self.assertEqual(code, 0)
        self.assertIn("new instructions", (self.root / "texty" / "SKILL.md").read_text())
        self.assertFalse((self.root / "codey" / "scripts" / "evil.py").exists())
        self.assertTrue((self.root / "gone" / "SKILL.md").exists())
        self.assertNotIn("allowed-tools", (self.root / "perms" / "SKILL.md").read_text())
        self.assertFalse((self.root / "brandnew").exists())
        self.assertTrue((self.root / "plain").exists())
        report = (self.tmp / "report.md").read_text(encoding="utf-8")
        for expected in ("codey: scripts/evil.py", "perms:", "gone", "brandnew", "plain", "new instructions"):
            self.assertIn(expected, report)

    def test_lock_matches_disk_after_rollback(self):
        su.main([], update=self.fake_update)
        skills = json.loads(self.lock.read_text(encoding="utf-8"))["skills"]
        self.assertEqual(skills["texty"]["commit"], "new-texty")   # kept update
        self.assertEqual(skills["plain"]["commit"], "new-plain")   # new text-only skill
        for name in ("codey", "perms", "gone"):                    # rolled back or restored
            self.assertEqual(skills[name]["commit"], "old-" + name)
        self.assertNotIn("brandnew", skills)                       # removed new skill

    def test_lock_created_during_update(self):
        self.lock.unlink()
        su.main([], update=self.fake_update)
        skills = json.loads(self.lock.read_text(encoding="utf-8"))["skills"]
        self.assertEqual(sorted(skills), ["plain", "texty"])  # reverted skills had no entry before

    def test_invalid_lock_stops_before_update(self):
        self.lock.write_text("not json", encoding="utf-8")
        called = []
        code = su.main([], update=lambda cli: called.append(cli) or (0, ""))
        self.assertEqual((code, called), (1, []))

    def test_dry_run_changes_nothing(self):
        before = su.fingerprints(self.root)
        called = []
        code = su.main(["--dry-run"], update=lambda cli: called.append(cli) or (0, ""))
        self.assertEqual(code, 0)
        self.assertEqual(called, [])
        self.assertEqual(su.fingerprints(self.root), before)

    def test_backup_retention(self):
        os.environ["SKILLS_KEEP_BACKUPS"] = "2"
        try:
            for _ in range(4):
                su.main(["--dry-run"])
            self.assertEqual(len(list((self.tmp / "backups").iterdir())), 2)
        finally:
            os.environ.pop("SKILLS_KEEP_BACKUPS", None)


if __name__ == "__main__":
    unittest.main()
