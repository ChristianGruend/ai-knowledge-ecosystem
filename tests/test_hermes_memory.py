import contextlib
import io
import json
import os
import tempfile
import time
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

from scripts import hermes_memory as hm


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


class HermesMemoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.home = root / "hermes"
        self.state = root / "state"
        self.repo = root / "repo"
        _write(self.home / "config.yaml", "model: {}\n")
        self.patches = [patch.object(hm, "HERMES_HOME", self.home), patch.object(hm, "STATE_DIR", self.state),
                        patch.object(hm, "CLAUDE_PROJECTS", root / "claude")]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def _profile(self, name: str, user: str | None = None, config: str = "model: {}\n") -> Path:
        home = self.home / "profiles" / name
        _write(home / "config.yaml", config)
        if user is not None:
            _write(home / "memories" / "USER.md", user)
        return home

    def test_parse_stand_formats(self):
        self.assertEqual(hm.parse_stand("# X\n<!-- Stand: Juli 2026 -->\n"), date(2026, 7, 1))
        self.assertEqual(hm.parse_stand("<!-- Stand: 2026-10-12 -->"), date(2026, 10, 12))
        self.assertEqual(hm.parse_stand("Stand: 3.9.2026"), date(2026, 9, 3))
        self.assertEqual(hm.parse_stand("<!-- Stand: März 2026 -->"), date(2026, 3, 1))
        self.assertIsNone(hm.parse_stand("# ohne Kopf\n"))

    def test_propagate_backs_up_local_profile_edits_and_skips_profiles_without_user_md(self):
        _write(self.home / "memories" / "USER.md", "A\n§\nB")
        coder = self._profile("team-coder", user="A\n§\nalt und eigen")
        self._profile("testlab")  # ohne USER.md: bekommt keins
        self._profile("lokal", user="X", config="memory:\n  memory_enabled: false\n  user_profile_enabled: false\n")

        results = hm.cmd_propagate_user()

        self.assertEqual([r["profile"] for r in results], ["team-coder"])
        self.assertEqual(results[0]["extra_entries"], ["alt und eigen"])
        self.assertEqual(Path(results[0]["backup"]).read_text(encoding="utf-8"), "A\n§\nalt und eigen")
        self.assertEqual((coder / "memories" / "USER.md").read_text(encoding="utf-8"), "A\n§\nB")
        self.assertFalse((self.home / "profiles" / "testlab" / "memories" / "USER.md").exists())
        self.assertEqual((self.home / "profiles" / "lokal" / "memories" / "USER.md").read_text(encoding="utf-8"), "X")
        # zweiter Lauf: nichts mehr zu tun
        self.assertEqual(hm.cmd_propagate_user(), [])

    def test_propagate_dry_run_changes_nothing(self):
        _write(self.home / "memories" / "USER.md", "neu")
        coder = self._profile("team-coder", user="alt")
        results = hm.cmd_propagate_user(dry_run=True)
        self.assertEqual(results[0]["action"], "would-update")
        self.assertEqual((coder / "memories" / "USER.md").read_text(encoding="utf-8"), "alt")
        self.assertFalse((self.state / "propagation.json").exists())

    def _mirrored(self):
        return sorted(str(p.relative_to(self.repo)) for p in (self.repo / "hermes-memories").rglob("*.md"))

    def test_mirror_uses_host_and_profile_layout(self):
        _write(self.home / "memories" / "MEMORY.md", "m")
        self._profile("team-coder", user="u")
        _write(self.repo / "hermes-memories" / "pc1" / "profiles" / "weg" / "USER.md", "verwaist")

        hm.cmd_mirror(self.repo, "pc1")

        self.assertEqual(self._mirrored(), ["hermes-memories/pc1/default/MEMORY.md",
                                            "hermes-memories/pc1/profiles/team-coder/USER.md"])

    def test_mirror_never_touches_other_hosts(self):
        _write(self.repo / "hermes-memories" / "pc2" / "default" / "MEMORY.md", "fremd")
        _write(self.repo / "hermes-memories" / "default" / "USER.md", "alt, fremd")  # Altlayout ohne Gegenstück

        self.assertEqual(hm.cmd_mirror(self.repo, "pc1"), [])  # pc1 hat gar kein Hermes-Memory

        self.assertEqual(self._mirrored(), ["hermes-memories/default/USER.md",
                                            "hermes-memories/pc2/default/MEMORY.md"])

    def test_mirror_removes_legacy_files_this_host_now_owns(self):
        _write(self.home / "memories" / "MEMORY.md", "m")
        _write(self.repo / "hermes-memories" / "MEMORY.md", "alt")  # ganz altes flaches Layout
        _write(self.repo / "hermes-memories" / "default" / "MEMORY.md", "alt")

        hm.cmd_mirror(self.repo, "pc1")

        self.assertEqual(self._mirrored(), ["hermes-memories/pc1/default/MEMORY.md"])

    def test_lint_flags_limit_and_missing_paths(self):
        _write(self.home / "memories" / "USER.md", "x" * 1300)
        _write(self.home / "memories" / "MEMORY.md", "Skript liegt in ~/gibt-es-nicht/tool.py")
        report = hm.cmd_lint(self.repo, self.state / "lint.json")
        messages = [f["message"] for f in report["findings"]]
        self.assertTrue(any("bald voll" in m for m in messages))
        self.assertTrue(any("~/gibt-es-nicht/tool.py" in m for m in messages))
        self.assertEqual(json.loads((self.state / "lint.json").read_text())["counts"], report["counts"])

    # ------------------------------------------------------------ neue Checks

    def _lint(self):
        return hm.cmd_lint(self.repo, None)["findings"]

    def test_invalid_stand_header_warns_without_crash(self):
        _write(self.repo / "memory" / "A.md", "<!-- Stand: 2026-13-45 -->\nx")
        _write(self.repo / "memory" / "B.md", "<!-- Stand: Smarch 2026 -->\nx")
        _write(self.repo / "memory" / "C.md", "<!-- Stand: Monat 13.13.2026 -->\nx")
        (self.repo / "memory" / "D.md").write_bytes(b"\xff\xfe\x00bad")
        found = hm.lint_sources(self.repo, date(2026, 11, 1))
        by_file = {f["file"]: f for f in found}
        for name in ("A", "B", "C", "D"):
            self.assertEqual(by_file[f"memory/{name}.md"]["level"], "warn")
        self.assertFalse(any("abgestürzt" in f["message"] for f in self._lint()))

    def test_cmd_lint_isolates_crashing_check(self):
        with patch.object(hm, "lint_secrets", side_effect=RuntimeError("kaputt")):
            findings = self._lint()
        self.assertTrue(any(f["level"] == "error" and "Check secrets abgestürzt" in f["message"] for f in findings))

    def test_secret_scan_finds_token_without_leaking_value(self):
        token = "gh" + "p_" + "a" * 36
        _write(self.repo / "knowledge-base" / "x.md", f"ok\nkey = {token}\n")
        _write(self.repo / "private" / "geheim.md", f"{token}\n")
        _write(self.repo / "memory" / "sauber.md", "kein Token, nur disk-based-cache-something-very-long-name\n")
        found = hm.lint_secrets(self.repo)
        self.assertEqual([f["file"] for f in found], ["knowledge-base/x.md:2"])
        self.assertEqual(found[0]["level"], "error")
        self.assertNotIn(token, json.dumps(found))
        self.assertNotIn("a" * 20, json.dumps(found))

    def test_prompt_age_warns_only_when_memory_file_is_newer_than_a_day(self):
        _write(self.repo / "config.json", json.dumps({"memory_files": ["memory/CORE.md"]}))
        mem = _write(self.repo / "memory" / "CORE.md", "x")
        prompt = _write(self.repo / "prompts" / "claude_project.md", "p")
        now = time.time()
        os.utime(prompt, (now - 3 * 86400, now - 3 * 86400))
        os.utime(mem, (now, now))
        found = hm.lint_prompts(self.repo)
        self.assertEqual([f["level"] for f in found], ["warn"])
        self.assertIn("memory/CORE.md", found[0]["message"])
        os.utime(prompt, (now - 3600, now - 3600))
        self.assertEqual(hm.lint_prompts(self.repo), [])

    def test_prompt_age_missing_inputs_are_info(self):
        self.assertEqual([f["level"] for f in hm.lint_prompts(self.repo)], ["info"])
        _write(self.repo / "config.json", json.dumps({"memory_files": ["memory/CORE.md"]}))
        self.assertEqual([f["level"] for f in hm.lint_prompts(self.repo)], ["info"])

    def test_load_table_missing_and_unlisted_files(self):
        _write(self.repo / "memory" / "CLAUDE.md",
               "@~/Projekte/ai-knowledge-data/memory/CORE.md\n@~/Projekte/ai-knowledge-data/memory/WEG.md\n\n"
               "**Themenabhängig laden** — x\n\n| Datei | Inhalt |\n|---|---|\n"
               "| `LISTED.md` | a |\n| `FEHLT.md` | b |\n\nText danach `NOCH.md`\n")
        for name in ("CORE", "LISTED", "UNLISTED"):
            _write(self.repo / "memory" / f"{name}.md", "x")
        found = hm.lint_load_table(self.repo)
        errors = sorted(f["message"] for f in found if f["level"] == "error")
        warns = [f for f in found if f["level"] == "warn"]
        self.assertEqual(len(errors), 2)
        self.assertTrue(any("WEG.md" in m for m in errors) and any("FEHLT.md" in m for m in errors))
        self.assertEqual([f["file"] for f in warns], ["memory/UNLISTED.md"])
        self.assertIn("nicht in der Ladetabelle", warns[0]["message"])

    def test_claude_mirror_foreign_host_and_type_under_metadata(self):
        good = "---\nname: a\ndescription: b\nmetadata:\n  type: feedback\n---\nx"
        bad = "---\nname: a\ndescription: b\n---\nx"
        root = self.repo / "claude-memories"
        _write(root / "fremd" / "proj" / "MEMORY.md", "- [g](good.md)\n- [w](weg.md)\n")
        _write(root / "fremd" / "proj" / "good.md", good)
        _write(root / "fremd" / "proj" / "bad.md", bad)
        _write(root / "eigen" / "proj" / "bad.md", bad)
        with patch.object(hm, "default_host", return_value="eigen"):
            found = hm.lint_claude(self.repo)
        self.assertTrue(found)
        self.assertTrue(all(f["file"].startswith("fremd/proj/") and f["level"] in ("warn", "info") for f in found))
        msgs = " | ".join(f["message"] for f in found)
        self.assertIn("ohne type", msgs)
        self.assertIn("fehlende Datei weg.md", msgs)
        self.assertNotIn("good.md", " ".join(f["file"] for f in found if f["level"] == "warn"))

    def test_strict_exit_code(self):
        _write(self.repo / "knowledge-base" / "x.md", "gh" + "p_" + "b" * 36)
        argv = ["--repo", str(self.repo), "lint", "--out", str(self.state / "l.json"), "--quiet"]
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(hm.main(argv), 0)
            self.assertEqual(hm.main(argv + ["--strict"]), 1)
            (self.repo / "knowledge-base" / "x.md").write_text("sauber", encoding="utf-8")
            self.assertEqual(hm.main(argv + ["--strict"]), 0)


if __name__ == "__main__":
    unittest.main()
