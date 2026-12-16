#!/usr/bin/env python3
"""Hermes-Memories mit ai-knowledge-data abgleichen und alle Memories prüfen.

Unterbefehle (vom Sync-Skript und vom Hermes-Dashboard-Plugin genutzt):

  mirror          Default- und Profil-Memories nach <repo>/hermes-memories/<host>/ spiegeln
  propagate-user  USER.md des Default-Profils in alle Profile mit eigenem Memory verteilen
  lint            Hermes-, Quell- und Claude-Memories prüfen, Befunde nach status.json schreiben

Schreibzugriffe auf ~/.hermes/**/memories/*.md laufen wie in Hermes selbst
(tools/memory_tool_store.py): exklusiver flock auf <datei>.lock, dann Temp-Datei
+ atomares rename. Hermes liest bei jedem Memory-Write unter demselben Lock neu ein,
dadurch gibt es keine verlorenen Updates.
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from datetime import date, datetime
from pathlib import Path

ENTRY_DELIMITER = "\n§\n"
DEFAULT_LIMITS = {"MEMORY.md": 2200, "USER.md": 1375}
LIMIT_KEYS = {"MEMORY.md": "memory_char_limit", "USER.md": "user_char_limit"}

HERMES_HOME = Path(os.environ.get("HERMES_HOME", Path.home() / ".hermes"))
CLAUDE_PROJECTS = Path(os.environ.get("CLAUDE_PROJECTS_DIR", Path.home() / ".claude" / "projects"))
STATE_DIR = Path(os.environ.get("AI_KNOWLEDGE_STATE_DIR",
                                Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state"))
                                / "ai-knowledge-sync"))

# Stand-Kopf: höchstens so viele Tage alt, sonst Warnung
STAND_MAX_DAYS = {"CURRENT_CONTEXT.md": 31}
STAND_MAX_DAYS_DEFAULT = 120
MONTHS = {m: i for i, m in enumerate(
    ["januar", "februar", "märz", "april", "mai", "juni", "juli", "august",
     "september", "oktober", "november", "dezember"], start=1)}
MONTHS["maerz"] = 3
PATH_RE = re.compile(r"(?<![\w/.~-])((?:~|/home/[\w.-]+)/[\w./-]*[\w/])")


# ---------------------------------------------------------------- Hermes-Dateien

def profiles() -> dict[str, Path]:
    """Name -> HERMES_HOME aller Profile, ``default`` zuerst."""
    homes = {"default": HERMES_HOME}
    root = HERMES_HOME / "profiles"
    if root.is_dir():
        for child in sorted(root.iterdir()):
            if child.is_dir() and (child / "config.yaml").exists():
                homes[child.name] = child
    return homes


def _memory_config(home: Path) -> dict:
    cfg_file = home / "config.yaml"
    if not cfg_file.exists():
        return {}
    text = cfg_file.read_text(encoding="utf-8")
    try:
        import yaml
    except ImportError:  # ohne PyYAML: flache Schlüssel des memory:-Blocks selbst lesen
        return _memory_block_fallback(text)
    try:
        data = yaml.safe_load(text) or {}
    except yaml.YAMLError:
        return {}
    mem = data.get("memory") if isinstance(data, dict) else None
    return mem if isinstance(mem, dict) else {}


def _memory_block_fallback(text: str) -> dict:
    block, inside = {}, False
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if not line[0].isspace():
            inside = line.split("#")[0].strip() == "memory:"
            continue
        if inside and (m := re.match(r"\s+(\w+):\s*([^#]*)", line)):
            value = m[2].strip().strip("'\"")
            low = value.lower()
            block[m[1]] = (True if low == "true" else False if low == "false"
                           else int(value) if value.isdigit() else value)
    return block


def memory_enabled(home: Path) -> bool:
    cfg = _memory_config(home)
    return cfg.get("memory_enabled", True) is not False or cfg.get("user_profile_enabled", True) is not False


def char_limit(home: Path, name: str) -> int:
    value = _memory_config(home).get(LIMIT_KEYS[name])
    return value if isinstance(value, int) and value > 0 else DEFAULT_LIMITS[name]


def parse_entries(raw: str) -> list[str]:
    return [e.strip() for e in raw.split(ENTRY_DELIMITER) if e.strip()]


def render_entries(entries: list[str]) -> str:
    return ENTRY_DELIMITER.join(entries)


def sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


@contextmanager
def hermes_lock(path: Path):
    """Derselbe Lock wie Hermes: flock auf ``<datei>.lock`` neben der Datei."""
    lock_path = path.with_name(path.name + ".lock")
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def atomic_write(path: Path, text: str) -> None:
    fd, tmp = tempfile.mkstemp(prefix=".tmp_", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


# ---------------------------------------------------------------- mirror

def default_host() -> str:
    return os.environ.get("AI_KNOWLEDGE_HOST") or socket.gethostname().split(".")[0].lower()


def cmd_mirror(repo: Path, host: str | None = None) -> list[str]:
    """Spiegelt default -> hermes-memories/<host>/default/, Profile -> .../<host>/profiles/<name>/.

    Gelöscht wird nur unter dem eigenen Host-Ordner. Dateien im alten Layout ohne Host-Ebene
    (hermes-memories/{default,profiles}/…, hermes-memories/*.md) werden nur entfernt, wenn
    dieser Rechner dieselbe Datei inzwischen selbst unter <host>/ führt.
    """
    host = host or default_host()
    mirror_root = repo / "hermes-memories"
    target_root = mirror_root / host
    wanted: dict[Path, Path] = {}
    for name, home in profiles().items():
        src_dir = home / "memories"
        files = sorted(src_dir.glob("*.md")) if src_dir.is_dir() else []
        if not files:
            continue
        dest_dir = target_root / "default" if name == "default" else target_root / "profiles" / name
        for f in files:
            wanted[dest_dir / f.name] = f

    changed = []
    for dest, src in wanted.items():
        data = src.read_bytes()
        if not dest.exists() or dest.read_bytes() != data:
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)
            changed.append(str(dest.relative_to(repo)))

    stale: list[Path] = []
    if target_root.is_dir():
        stale += [f for f in target_root.rglob("*.md") if f not in wanted]
    legacy = [mirror_root / "default", mirror_root / "profiles"]
    for f in [*mirror_root.glob("*.md"), *(x for d in legacy if d.is_dir() for x in d.rglob("*.md"))]:
        rel = f.relative_to(mirror_root)
        if rel.parts[0] not in ("default", "profiles"):
            rel = Path("default") / rel  # ganz altes flaches Layout: hermes-memories/MEMORY.md
        if target_root / rel in wanted:
            stale.append(f)
    for f in sorted(stale):
        f.unlink()
        changed.append(f"-{f.relative_to(repo)}")
    for root in (target_root, *legacy):
        if root.is_dir():
            for d in sorted((p for p in root.rglob("*") if p.is_dir()), reverse=True):
                if not any(d.iterdir()):
                    d.rmdir()
            if not any(root.iterdir()):
                root.rmdir()
    return changed


# ---------------------------------------------------------------- propagate-user

def _load_state() -> dict:
    try:
        return json.loads((STATE_DIR / "propagation.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save_state(state: dict) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    atomic_write(STATE_DIR / "propagation.json", json.dumps(state, indent=2, ensure_ascii=False) + "\n")


def cmd_propagate_user(dry_run: bool = False) -> list[dict]:
    """Default-USER.md ist die Quelle. Profile mit aktivem Memory bekommen eine Kopie.

    Hat ein Profil seine Kopie seit der letzten Verteilung selbst geändert, wird die alte
    Fassung vorher gesichert und ihre zusätzlichen Einträge werden gemeldet, damit nichts
    stillschweigend verloren geht.
    """
    src = HERMES_HOME / "memories" / "USER.md"
    if not src.exists():
        return []
    with hermes_lock(src):
        source_text = src.read_text(encoding="utf-8")
    source_entries = parse_entries(source_text)
    state = _load_state()
    results = []
    for name, home in profiles().items():
        if name == "default" or not memory_enabled(home):
            continue
        dest = home / "memories" / "USER.md"
        if not dest.exists():  # nur Profile, die bewusst ein Nutzerprofil führen
            continue
        with hermes_lock(dest):
            current = dest.read_text(encoding="utf-8") if dest.exists() else ""
            if parse_entries(current) == source_entries:
                state[name] = sha(source_text)
                continue
            info = {"profile": name, "action": "updated", "backup": None, "extra_entries": []}
            local_edit = bool(current.strip()) and state.get(name) != sha(current)
            if local_edit:
                info["extra_entries"] = [e for e in parse_entries(current) if e not in source_entries]
                if not dry_run and info["extra_entries"]:
                    backup_dir = STATE_DIR / "backups"
                    backup_dir.mkdir(parents=True, exist_ok=True)
                    backup = backup_dir / f"{name}-USER-{time.strftime('%Y%m%d-%H%M%S')}.md"
                    backup.write_text(current, encoding="utf-8")
                    info["backup"] = str(backup)
            if not dry_run:
                atomic_write(dest, source_text)
                state[name] = sha(source_text)
            else:
                info["action"] = "would-update"
            results.append(info)
    if not dry_run:
        _save_state(state)
    return results


# ---------------------------------------------------------------- lint

def _finding(level: str, area: str, file: str, message: str) -> dict:
    return {"level": level, "area": area, "file": file, "message": message}


def _git_last_change(repo: Path, rel: str) -> date | None:
    try:
        out = subprocess.run(["git", "-C", str(repo), "log", "-1", "--format=%cs", "--", rel],
                             capture_output=True, text=True, timeout=10).stdout.strip()
        return date.fromisoformat(out) if out else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def parse_stand(text: str) -> date | None:
    """``<!-- Stand: Juli 2026 -->``, ``Stand: 2026-10-12`` oder ``Stand: 12.10.2026``.

    Gibt None zurück, wenn kein Stand-Kopf existiert; wirft ValueError, wenn einer
    existiert, aber nicht lesbar ist (Monat 13, unbekannter Monatsname …).
    """
    m = re.search(r"Stand:\s*([^\n>-][^\n>]*?)\s*(?:-->|$)", "\n".join(text.splitlines()[:8]), re.M)
    if not m:
        return None
    value = m.group(1).strip().lower()
    if iso := re.search(r"(\d{4})-(\d{2})-(\d{2})", value):
        return date(int(iso[1]), int(iso[2]), int(iso[3]))
    if de := re.search(r"(\d{1,2})\.(\d{1,2})\.(\d{4})", value):
        return date(int(de[3]), int(de[2]), int(de[1]))
    if mon := re.search(r"([a-zäöü]+)\s+(\d{4})", value):
        if mon[1] in MONTHS:
            return date(int(mon[2]), MONTHS[mon[1]], 1)
        raise ValueError(f"unbekannter Monatsname „{mon[1]}“")
    raise ValueError(f"Datum nicht lesbar: „{value[:40]}“")


def _months_between(a: date, b: date) -> int:
    return (b.year - a.year) * 12 + b.month - a.month


def lint_hermes() -> tuple[list[dict], list[dict]]:
    findings, overview = [], []
    default_user = HERMES_HOME / "memories" / "USER.md"
    default_user_entries = parse_entries(default_user.read_text(encoding="utf-8")) if default_user.exists() else []
    for name, home in profiles().items():
        enabled = memory_enabled(home)
        for fname in ("MEMORY.md", "USER.md"):
            path = home / "memories" / fname
            label = f"{name}/{fname}"
            if not path.exists():
                continue
            raw = path.read_text(encoding="utf-8")
            entries = parse_entries(raw)
            limit = char_limit(home, fname)
            used = len(render_entries(entries))
            overview.append({"profile": name, "file": fname, "enabled": enabled, "entries": entries,
                             "chars": used, "limit": limit, "path": str(path)})
            if used > limit:
                findings.append(_finding("error", "hermes", label, f"{used}/{limit} Zeichen – über dem Limit, Hermes verweigert neue Einträge"))
            elif used > 0.85 * limit:
                findings.append(_finding("warn", "hermes", label, f"{used}/{limit} Zeichen ({used * 100 // limit} %) – bald voll, konsolidieren"))
            if raw.strip() and ENTRY_DELIMITER.strip() not in raw and len(raw) > 400:
                findings.append(_finding("warn", "hermes", label, "kein §-Trenner – Freitext statt Einträgen? Hermes behandelt das als Drift"))
            dupes = {e for e in entries if entries.count(e) > 1}
            if dupes:
                findings.append(_finding("warn", "hermes", label, f"{len(dupes)} doppelte Einträge"))
            for entry in entries:
                for p in PATH_RE.findall(entry):
                    resolved = Path(os.path.expanduser(p))
                    if not resolved.exists():
                        findings.append(_finding("warn", "hermes", label, f"Pfad existiert nicht: {p}"))
            if fname == "USER.md" and name != "default" and enabled and entries != default_user_entries:
                findings.append(_finding("info", "hermes", label, "weicht von default/USER.md ab – wird beim nächsten Sync angeglichen"))
    return findings, overview


def _read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def lint_sources(repo: Path, today: date) -> list[dict]:
    findings = []
    mem_dir = repo / "memory"
    for path in sorted(mem_dir.glob("*.md")):
        rel = f"memory/{path.name}"
        try:
            text = _read_text(path)
        except (UnicodeDecodeError, OSError) as exc:
            findings.append(_finding("warn", "quelle", rel, f"nicht lesbar/dekodierbar ({type(exc).__name__})"))
            continue
        try:
            stand = parse_stand(text)
        except ValueError as exc:
            findings.append(_finding("warn", "quelle", rel, f"ungültiger <!-- Stand: … -->-Kopf – {exc}"))
            continue
        changed = _git_last_change(repo, rel)
        if stand is None:
            findings.append(_finding("info", "quelle", rel, "kein <!-- Stand: … -->-Kopf"))
            continue
        max_days = STAND_MAX_DAYS.get(path.name, STAND_MAX_DAYS_DEFAULT)
        age = (today - stand).days
        if age > max_days:
            findings.append(_finding("warn", "quelle", rel, f"Stand {stand:%m/%Y} ist {age} Tage alt (Grenze {max_days}) – Inhalt prüfen"))
        if changed and _months_between(stand, changed) >= 1:
            findings.append(_finding("warn", "quelle", rel, f"zuletzt geändert {changed:%d.%m.%Y}, Stand-Kopf aber {stand:%m/%Y} – Kopf nachziehen"))
    return findings


# ---------------------------------------------------------------- Secret-Scan

SECRET_PATTERNS = {
    "GitHub-Token (ghp_)": r"(?<![A-Za-z0-9])ghp_[A-Za-z0-9]{36}",
    "GitHub-Fine-grained-PAT": r"(?<![A-Za-z0-9])github_pat_[A-Za-z0-9_]{40,}",
    "GitHub-Token (gho/ghu/ghs/ghr)": r"(?<![A-Za-z0-9])gh[ousr]_[A-Za-z0-9]{36}",
    "API-Key (sk-)": r"(?<![A-Za-z0-9])sk-[A-Za-z0-9_-]{24,}",
    "AWS-Access-Key": r"(?<![A-Za-z0-9])AKIA[0-9A-Z]{16}",
    "Private Key": r"-----BEGIN [A-Z ]*PRIVATE KEY-----",
    "Bearer-Token": r"Bearer\s+[A-Za-z0-9._~+/-]{24,}",
    "Slack-Token": r"(?<![A-Za-z0-9])xox[baprs]-[A-Za-z0-9-]{10,}",
    "Hugging-Face-Token": r"(?<![A-Za-z0-9])hf_[A-Za-z0-9]{30,}",
    "Google-API-Key": r"(?<![A-Za-z0-9])AIza[0-9A-Za-z_-]{35}",
}
SECRET_RES = {name: re.compile(rx) for name, rx in SECRET_PATTERNS.items()}
SECRET_DIRS = ("memory", "knowledge-base", "claude-memories", "hermes-memories", "prompts")
SECRET_SUFFIXES = {".md", ".json", ".txt", ".yaml", ".yml"}


def lint_secrets(repo: Path) -> list[dict]:
    """Token-Muster in den versionierten Wissensordnern. Meldet nie den Fundwert, nur Datei:Zeile + Muster."""
    findings = []
    for top in SECRET_DIRS:
        root = repo / top
        if not root.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = sorted(d for d in dirnames if d not in (".git", "private", "exports"))
            for fname in sorted(filenames):
                path = Path(dirpath) / fname
                if path.suffix.lower() not in SECRET_SUFFIXES:
                    continue
                rel = str(path.relative_to(repo))
                try:
                    text = path.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                hits: dict[tuple[int, str], None] = {}
                for lineno, line in enumerate(text.splitlines(), start=1):
                    for name, rx in SECRET_RES.items():
                        if rx.search(line):
                            hits[(lineno, name)] = None
                for lineno, name in hits:
                    findings.append(_finding("error", "secret", f"{rel}:{lineno}", f"mögliches Secret – Muster „{name}“"))
    return findings


# ---------------------------------------------------------------- Prompt-Alter

PROMPT_MAX_LAG = 24 * 3600


def _change_ts(repo: Path, rel: str) -> float | None:
    """Zeitpunkt der letzten Änderung: mtime bei uncommittetem/ungetracktem Stand, sonst letzter Commit."""
    path = repo / rel
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return None
    try:
        dirty = subprocess.run(["git", "-C", str(repo), "status", "--porcelain", "--", rel],
                               capture_output=True, text=True, timeout=10).stdout.strip()
        if dirty:
            return mtime
        out = subprocess.run(["git", "-C", str(repo), "log", "-1", "--format=%ct", "--", rel],
                             capture_output=True, text=True, timeout=10).stdout.strip()
        if out:
            return float(out)
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return mtime


def lint_prompts(repo: Path) -> list[dict]:
    cfg_file = repo / "config.json"
    if not cfg_file.exists():
        return [_finding("info", "prompts", "config.json", "fehlt – Prompt-Alter nicht prüfbar")]
    try:
        cfg = json.loads(_read_text(cfg_file))
    except (ValueError, OSError) as exc:
        return [_finding("info", "prompts", "config.json", f"nicht lesbar ({type(exc).__name__}) – Prompt-Alter nicht prüfbar")]
    prompts_dir = cfg.get("prompts_dir", "prompts") if isinstance(cfg, dict) else "prompts"
    memory_files = cfg.get("memory_files", []) if isinstance(cfg, dict) else []
    prompt_rel = f"{prompts_dir}/claude_project.md"
    prompt_ts = _change_ts(repo, prompt_rel)
    if prompt_ts is None:
        return [_finding("info", "prompts", prompt_rel, "fehlt – Prompt-Alter nicht prüfbar")]
    findings = []
    for rel in memory_files if isinstance(memory_files, list) else []:
        ts = _change_ts(repo, str(rel))
        if ts is not None and ts - prompt_ts > PROMPT_MAX_LAG:
            findings.append(_finding("warn", "prompts", prompt_rel,
                                     f"prompts/ älter als {rel} – `python -m scripts.pipeline` laufen lassen"))
    return findings


# ---------------------------------------------------------------- Ladetabelle

IMPORT_RE = re.compile(r"^@(\S+)\s*$", re.M)
BACKTICK_MD_RE = re.compile(r"`([^`\n]+\.md)`")


def lint_load_table(repo: Path) -> list[dict]:
    mem_dir = repo / "memory"
    claude_md = mem_dir / "CLAUDE.md"
    if not claude_md.exists():
        return [_finding("info", "ladetabelle", "memory/CLAUDE.md", "fehlt – Ladetabelle nicht prüfbar")]
    try:
        text = _read_text(claude_md)
    except (UnicodeDecodeError, OSError) as exc:
        return [_finding("warn", "ladetabelle", "memory/CLAUDE.md", f"nicht lesbar/dekodierbar ({type(exc).__name__})")]
    findings = []
    imports = IMPORT_RE.findall(text)
    import_names = {Path(i).name for i in imports}
    mentioned = import_names | set(BACKTICK_MD_RE.findall(text)) | {Path(b).name for b in BACKTICK_MD_RE.findall(text)}
    for path in sorted(mem_dir.glob("*.md")):
        if path.name != "CLAUDE.md" and path.name not in mentioned:
            findings.append(_finding("warn", "ladetabelle", f"memory/{path.name}", "nicht in der Ladetabelle (weder @-Import noch Backtick-Eintrag in memory/CLAUDE.md)"))
    for imp in imports:
        if "/memory/" in imp and not (mem_dir / Path(imp).name).exists():
            findings.append(_finding("error", "ladetabelle", "memory/CLAUDE.md", f"@-Import zeigt auf fehlende Datei {Path(imp).name}"))
    in_section, in_table = False, False
    for line in text.splitlines():
        if "Themenabhängig laden" in line:
            in_section, in_table = True, False
            continue
        if not in_section:
            continue
        if line.lstrip().startswith("|"):
            in_table = True
            cell = line.strip().strip("|").split("|", 1)[0]
            m = BACKTICK_MD_RE.search(cell)
            if m and not (mem_dir / Path(m[1]).name).exists():
                findings.append(_finding("error", "ladetabelle", "memory/CLAUDE.md", f"Ladetabelle nennt fehlende Datei {m[1]}"))
        elif in_table and line.strip():
            break
        elif in_table and not line.strip():
            break
    return findings


# ---------------------------------------------------------------- Claude-Memories

FRONTMATTER_RE = re.compile(r"^---\n(.*?)\n---", re.S)
LINK_RE = re.compile(r"\]\(([^)#\s]+\.md)\)")
METADATA_BLOCK_RE = re.compile(r"^metadata:[ \t]*\n((?:[ \t]+.*(?:\n|$))*)", re.M)


def _has_type(frontmatter: str) -> bool:
    if re.search(r"^type:", frontmatter, re.M):
        return True
    block = METADATA_BLOCK_RE.search(frontmatter)
    return bool(block and re.search(r"^[ \t]+type:", block[1], re.M))


def _lint_claude_dir(mem_dir: Path, label: str, cap_warn: bool = False) -> list[dict]:
    findings = []
    files = {p.name for p in mem_dir.glob("*.md")} - {"MEMORY.md"}
    index = mem_dir / "MEMORY.md"
    if not files and not index.exists():
        return findings

    def add(level: str, file: str, msg: str) -> None:
        findings.append(_finding("warn" if cap_warn and level == "error" else level, "claude", file, msg))

    def read(path: Path) -> str | None:
        try:
            return _read_text(path)
        except (UnicodeDecodeError, OSError) as exc:
            add("warn", f"{label}/{path.name}", f"nicht lesbar/dekodierbar ({type(exc).__name__})")
            return None

    index_text = read(index) if index.exists() else ""
    linked = {Path(l).name for l in LINK_RE.findall(index_text or "")}
    for missing in sorted(linked - files):
        add("warn", f"{label}/MEMORY.md", f"Index verweist auf fehlende Datei {missing}")
    for orphan in sorted(files - linked):
        add("info", f"{label}/{orphan}", "nicht im MEMORY.md-Index")
    for fname in sorted(files):
        text = read(mem_dir / fname)
        if text is None:
            continue
        fm = FRONTMATTER_RE.match(text)
        if not fm:
            add("warn", f"{label}/{fname}", "kein Frontmatter")
        elif not re.search(r"^name:", fm[1], re.M) or not re.search(r"^description:", fm[1], re.M):
            add("warn", f"{label}/{fname}", "Frontmatter ohne name/description")
        elif not _has_type(fm[1]):
            add("warn", f"{label}/{fname}", "Frontmatter ohne type")
    return findings


def lint_claude(repo: Path | None = None, host: str | None = None) -> list[dict]:
    """Live-Verzeichnis dieses Rechners plus der Spiegel claude-memories/<host>/<projekt>/ im Repo.

    Der eigene Host wird nur live geprüft (kein Doppel); fremde Hosts höchstens als warn.
    """
    findings = []
    if CLAUDE_PROJECTS.is_dir():
        for mem_dir in sorted(CLAUDE_PROJECTS.glob("*/memory")):
            findings += _lint_claude_dir(mem_dir, mem_dir.parent.name)
    if repo is not None:
        own = (host or default_host()).lower()
        root = repo / "claude-memories"
        if root.is_dir():
            for host_dir in sorted(p for p in root.iterdir() if p.is_dir()):
                if host_dir.name.lower() == own:
                    continue
                for proj in sorted(p for p in host_dir.iterdir() if p.is_dir()):
                    findings += _lint_claude_dir(proj, f"{host_dir.name}/{proj.name}", cap_warn=True)
    return findings


def _safe(name: str, fn, *args) -> list[dict]:
    try:
        return fn(*args)
    except Exception as exc:  # ein kaputter Teil-Check darf die übrigen nicht verhindern
        return [_finding("error", "lint", name, f"Check {name} abgestürzt: {type(exc).__name__}: {exc}")]


def cmd_lint(repo: Path, out: Path | None) -> dict:
    today = date.today()
    try:
        hermes_findings, overview = lint_hermes()
    except Exception as exc:
        hermes_findings = [_finding("error", "lint", "hermes", f"Check hermes abgestürzt: {type(exc).__name__}: {exc}")]
        overview = []
    findings = list(hermes_findings)
    findings += _safe("quellen", lint_sources, repo, today)
    findings += _safe("claude", lint_claude, repo)
    findings += _safe("secrets", lint_secrets, repo)
    findings += _safe("prompts", lint_prompts, repo)
    findings += _safe("ladetabelle", lint_load_table, repo)
    order = {"error": 0, "warn": 1, "info": 2}
    findings.sort(key=lambda f: (order[f["level"]], f["area"], f["file"]))
    report = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "counts": {lvl: sum(f["level"] == lvl for f in findings) for lvl in order},
        "findings": findings,
        "hermes": overview,
    }
    if out:
        out.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(out, json.dumps(report, indent=2, ensure_ascii=False) + "\n")
    return report


# ---------------------------------------------------------------- CLI

def main(argv: list[str] | None = None) -> int:
    default_repo = Path(os.environ.get("AI_KNOWLEDGE_DATA_DIR", Path.home() / "Projekte" / "ai-knowledge-data"))
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--repo", type=Path, default=default_repo)
    sub = ap.add_subparsers(dest="cmd", required=True)
    mi = sub.add_parser("mirror")
    mi.add_argument("--host", default=None, help="Host-Ordner im Spiegel (Standard: Kurz-Hostname, klein)")
    pu = sub.add_parser("propagate-user")
    pu.add_argument("--dry-run", action="store_true")
    li = sub.add_parser("lint")
    li.add_argument("--out", type=Path, default=STATE_DIR / "lint.json")
    li.add_argument("--quiet", action="store_true", help="nur Zusammenfassung ausgeben")
    li.add_argument("--strict", action="store_true", help="Exit-Code 1, wenn mindestens ein Fehler vorliegt")
    args = ap.parse_args(argv)

    if args.cmd == "mirror":
        for line in cmd_mirror(args.repo, args.host):
            print(f"gespiegelt: {line}")
    elif args.cmd == "propagate-user":
        for r in cmd_propagate_user(args.dry_run):
            extra = f", {len(r['extra_entries'])} eigene Einträge" if r["extra_entries"] else ""
            extra += f" gesichert in {r['backup']}" if r["backup"] else ""
            print(f"USER.md -> {r['profile']}: {r['action']}{extra}")
    elif args.cmd == "lint":
        report = cmd_lint(args.repo, args.out)
        c = report["counts"]
        print(f"Lint: {c['error']} Fehler, {c['warn']} Warnungen, {c['info']} Hinweise")
        if not args.quiet:
            for f in report["findings"]:
                print(f"  [{f['level']}] {f['area']}: {f['file']} – {f['message']}")
        if args.strict and c["error"] > 0:
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
