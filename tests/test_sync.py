"""Tests für scripts/ai-knowledge-sync.sh in vollständig isolierter Umgebung.

Alles läuft in einem Temp-Verzeichnis: eigenes HOME, Bare-Remote, Klon, Log, State und
Hermes-Home. Das echte Repo, ~/.claude, ~/.hermes und das echte Log werden nie berührt.
"""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "scripts" / "ai-knowledge-sync.sh"


def have(tool):
    return shutil.which(tool) is not None


class SyncTestCase(unittest.TestCase):
    def setUp(self):
        for tool in ("git", "rsync", "flock", "bash"):
            if not have(tool):
                self.skipTest(f"{tool} fehlt")
        self.tmp = Path(tempfile.mkdtemp(prefix="sync-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.gitconfig = self.tmp / "gitconfig"
        self.gitconfig.write_text("[user]\n\tname = Test\n\temail = test@example.invalid\n"
                                  "[init]\n\tdefaultBranch = main\n")
        self.env = {
            "PATH": os.environ["PATH"],
            "HOME": str(self.home),
            "XDG_STATE_HOME": str(self.home / "state"),
            "HERMES_HOME": str(self.home / ".hermes"),
            "GIT_CONFIG_GLOBAL": str(self.gitconfig),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_TERMINAL_PROMPT": "0",
            "AI_KNOWLEDGE_HOST": "testhost",
            "AI_KNOWLEDGE_PYTHON": sys.executable,
        }
        self.remote = self.tmp / "remote.git"
        self.git(self.tmp, "init", "--bare", "-q", "-b", "main", str(self.remote))
        seed = self.tmp / "seed"
        self.git(self.tmp, "clone", "-q", str(self.remote), str(seed))
        (seed / "memory").mkdir()
        (seed / "memory" / "eine.md").write_text("# eine\n")
        shutil.copytree(REPO_ROOT / "scripts", seed / "scripts",
                        ignore=shutil.ignore_patterns("__pycache__"))
        self.git(seed, "add", "-A")
        self.git(seed, "commit", "-q", "-m", "seed")
        self.git(seed, "push", "-q", "origin", "HEAD:main")
        self.repo = self.tmp / "clone"
        self.git(self.tmp, "clone", "-q", str(self.remote), str(self.repo))
        self.env["AI_KNOWLEDGE_DATA_DIR"] = str(self.repo)
        self.env["AI_KNOWLEDGE_STATE_DIR"] = str(self.home / "sync-state")
        self.log = self.home / ".local" / "share" / "ai-knowledge-sync.log"

    def git(self, cwd, *args):
        r = subprocess.run(["git", *args], cwd=cwd, env=self.env, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, f"git {args}: {r.stderr}")
        return r.stdout.strip()

    def run_sync(self, *args):
        r = subprocess.run(["bash", str(SCRIPT), *args], env=self.env, capture_output=True,
                           text=True, timeout=120)
        return r

    def log_text(self):
        return self.log.read_text() if self.log.exists() else ""

    def remote_head(self):
        return self.git(self.tmp, "--git-dir", str(self.remote), "rev-parse", "main")

    def test_isolation(self):
        self.assertTrue(str(self.repo).startswith(str(self.tmp)))
        self.assertNotEqual(self.home, Path.home())

    def test_a_change_is_committed_and_pushed(self):
        (self.repo / "memory" / "eine.md").write_text("# eine\ngeändert\n")
        r = self.run_sync()
        self.assertEqual(r.returncode, 0, self.log_text())
        self.assertEqual(self.git(self.repo, "rev-parse", "HEAD"), self.remote_head())
        self.assertIn("memory: auto-sync", self.git(self.repo, "log", "-1", "--format=%s"))
        self.assertIn("memory/eine.md", self.git(self.repo, "show", "--name-only", "--format=", "HEAD"))
        self.assertIn("Gepusht", self.log_text())

    def test_a2_empty_inbox_does_not_break_commit(self):
        (self.repo / "inbox").mkdir()
        (self.repo / "memory" / "eine.md").write_text("# eine\nmit leerer inbox\n")
        r = self.run_sync()
        self.assertEqual(r.returncode, 0, self.log_text())
        self.assertEqual(self.git(self.repo, "rev-parse", "HEAD"), self.remote_head())

    def test_b_remote_unreachable(self):
        self.git(self.repo, "remote", "set-url", "origin", str(self.tmp / "gibt-es-nicht.git"))
        before = self.git(self.repo, "rev-parse", "HEAD")
        (self.repo / "memory" / "eine.md").write_text("# eine\noffline\n")
        r = self.run_sync()
        self.assertEqual(r.returncode, 0, self.log_text())
        self.assertNotEqual(self.git(self.repo, "rev-parse", "HEAD"), before)
        self.assertIn("WARN", self.log_text())

    def test_c_foreign_staged_file_not_committed(self):
        (self.repo / "fremd.txt").write_text("nicht meins\n")
        self.git(self.repo, "add", "fremd.txt")
        (self.repo / "memory" / "eine.md").write_text("# eine\nneu\n")
        r = self.run_sync()
        self.assertEqual(r.returncode, 0, self.log_text())
        files = self.git(self.repo, "show", "--name-only", "--format=", "HEAD").splitlines()
        self.assertIn("memory/eine.md", files)
        self.assertNotIn("fremd.txt", files)
        self.assertIn("fremd.txt", self.git(self.repo, "diff", "--cached", "--name-only"))

    def test_d_feature_branch_untouched(self):
        self.git(self.repo, "checkout", "-q", "-b", "feature")
        before = self.git(self.repo, "rev-parse", "HEAD")
        remote_before = self.remote_head()
        (self.repo / "memory" / "eine.md").write_text("# eine\nfeature\n")
        r = self.run_sync()
        self.assertEqual(r.returncode, 0, self.log_text())
        self.assertEqual(self.git(self.repo, "rev-parse", "HEAD"), before)
        self.assertEqual(self.remote_head(), remote_before)
        self.assertIn("nicht main", self.log_text())

    def test_e_conflict_marker_blocks(self):
        before = self.git(self.repo, "rev-parse", "HEAD")
        remote_before = self.remote_head()
        (self.repo / "memory" / "eine.md").write_text("<<<<<<< HEAD\na\n=======\nb\n>>>>>>> x\n")
        r = self.run_sync()
        self.assertEqual(r.returncode, 1, self.log_text())
        self.assertEqual(self.git(self.repo, "rev-parse", "HEAD"), before)
        self.assertEqual(self.remote_head(), remote_before)
        self.assertIn("FEHLER", self.log_text())


if __name__ == "__main__":
    unittest.main()
