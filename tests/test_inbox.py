import contextlib
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts.inbox import aehnliche, main


class InboxTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name).resolve()
        for ordner in ("memory", "inbox"):
            (self.repo / ordner).mkdir()
        self.ziel = self.repo / "memory/SKILLS.md"
        self.ziel.write_text("# Skills\n\n- Python\n", encoding="utf-8")

    def eintrag(self, name, text):
        (self.repo / "inbox" / f"{name}.md").write_text(
            f'---\ndatum: 2026-01-02T10:00\nquelle: "test/modell"\n---\n\n{text}\n', encoding="utf-8")

    def run_cli(self, *args):
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            return main(["--repo", str(self.repo), *args])

    def test_accept_appends_inside_inbox_section(self):
        self.eintrag("eins", "Lernt Rust")
        self.assertEqual(self.run_cli("accept", "eins", "memory/SKILLS.md"), 0)
        self.ziel.write_text(self.ziel.read_text(encoding="utf-8") + "\n## Danach\n\n- bleibt\n", encoding="utf-8")
        self.eintrag("zwei", "Nutzt Zig")
        self.assertEqual(self.run_cli("accept", "zwei", "memory/SKILLS.md", "--text", "Nutzt Zig privat"), 0)
        text = self.ziel.read_text(encoding="utf-8")
        self.assertIn("- Lernt Rust (Stand 2026-01-02, Quelle: test/modell)\n- Nutzt Zig privat (", text)
        self.assertEqual(text.count("## Aus der Inbox"), 1)
        self.assertTrue(text.endswith("## Danach\n\n- bleibt\n"))
        self.assertEqual(list((self.repo / "inbox").iterdir()), [])

    def test_similar_finds_short_terms(self):
        self.ziel.write_text("Linux mit CachyOS/KDE und der Rest\n", encoding="utf-8")
        self.assertEqual(len(aehnliche(self.repo, "Nutzt CachyOS mit KDE Plasma.")), 1)
        self.assertEqual(aehnliche(self.repo, "Der Hund und die Katze mit dem Ball"), [])

    def test_rejects_foreign_target_and_ambiguous_id(self):
        self.eintrag("a1", "x")
        self.eintrag("a2", "y")
        self.assertEqual(self.run_cli("accept", "a1", "../fremd.md"), 1)
        self.assertEqual(self.run_cli("discard", "a"), 1)
        self.assertEqual(len(list((self.repo / "inbox").iterdir())), 2)

    def test_interactive_discard_and_later(self):
        self.eintrag("a1", "x")
        self.eintrag("a2", "y")
        with patch("builtins.input", side_effect=["v", "s"]):
            self.assertEqual(self.run_cli(), 0)
        self.assertEqual([p.name for p in (self.repo / "inbox").iterdir()], ["a2.md"])
