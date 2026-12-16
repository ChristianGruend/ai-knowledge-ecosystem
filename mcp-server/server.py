"""MCP-Server über dem Memory-Repo (stdio): lesen nach Freigabe, schreiben nur in die Inbox.

Sichtbar ist ausschließlich, was in freigabe.json steht; alles andere ist gesperrt.
"""
import hashlib
import json
import re
from datetime import datetime
from pathlib import Path

from mcp.server.fastmcp import FastMCP

REPO = Path(__file__).resolve().parent.parent
FREIGABE = Path(__file__).with_name("freigabe.json")

INBOX = REPO / "inbox"
MAX_NOTIZ = 1000
# Zugangsdaten haben im Memory nichts verloren
GEHEIM = re.compile(r"gh[pousr]_\w{20,}|sk-[\w-]{20,}|hf_\w{20,}|PRIVATE KEY|(passwort|password)\s*[:=]", re.I)
STAND = re.compile(r"<!--\s*(Stand:.*?)\s*-->")

mcp = FastMCP("memory")


def dateien() -> dict[str, Path]:
    """Freigegebene Dateien; wird pro Aufruf neu gelesen, damit Änderungen sofort gelten."""
    treffer = {}
    for muster in json.loads(FREIGABE.read_text(encoding="utf-8"))["freigegeben"]:
        for pfad in REPO.glob(muster):
            # Symlinks, die aus dem freigegebenen Pfad hinauszeigen, nicht ausliefern
            if pfad.is_file() and pfad.resolve() == pfad:
                treffer[pfad.relative_to(REPO).as_posix()] = pfad
    return dict(sorted(treffer.items()))


@mcp.tool()
def list_memory() -> list[str]:
    """Listet alle Memory-Dateien über den Nutzer, die gelesen werden dürfen."""
    return list(dateien())


@mcp.tool()
def get_memory(name: str) -> str:
    """Liest eine Memory-Datei. name muss aus list_memory oder search_memory stammen."""
    pfad = dateien().get(name)
    if pfad is None:
        raise ValueError(f"Nicht freigegeben oder nicht vorhanden: {name}")
    return pfad.read_text(encoding="utf-8")


@mcp.tool()
def search_memory(query: str, limit: int = 20) -> list[str]:
    """Sucht im Memory über den Nutzer (Skills, Projekte, Technik).

    Liefert Zeilen mit Datei und Zeilennummer, die mindestens ein Suchwort enthalten,
    die besten zuerst.
    """
    worte = query.casefold().split()
    funde = []
    for name, pfad in dateien().items():
        text = pfad.read_text(encoding="utf-8")
        kopf = STAND.search(text)
        datum = f" ({kopf.group(1)})" if kopf else ""
        abschnitt = ""
        for nr, zeile in enumerate(text.splitlines(), 1):
            if zeile.startswith("#"):
                abschnitt = zeile.lstrip("# ")
            if zeile.startswith("<!--"):
                continue
            # Abschnittstitel zählt mit, sonst fehlen die Zeilen darunter
            umfeld = f"{abschnitt} {zeile}".casefold()
            punkte = sum(w in umfeld for w in worte)
            if punkte and zeile.strip():
                funde.append((-punkte, name, nr, f"[{abschnitt}]{datum} {zeile.strip()}"))
    return [f"{name}:{nr}: {treffer}" for _, name, nr, treffer in sorted(funde)[:limit]]


@mcp.tool()
def remember(text: str, source: str) -> str:
    """Legt eine neue Information über den Nutzer zur späteren Prüfung in die Inbox.

    Nur auf Wunsch des Nutzers oder bei dauerhaft relevanten Fakten aufrufen, ein Fakt
    pro Aufruf. source nennt Tool und Modell, z. B. "claude-code/sonnet".
    Niemals Zugangsdaten speichern.
    """
    text, source = text.strip(), " ".join(source.split())[:80]
    if not text or len(text) > MAX_NOTIZ:
        raise ValueError(f"Text muss 1 bis {MAX_NOTIZ} Zeichen lang sein")
    if GEHEIM.search(text):
        raise ValueError("Sieht nach Zugangsdaten aus und wird nicht gespeichert")
    INBOX.mkdir(exist_ok=True)
    # Dateiname nur aus Datum und Inhalt: gleicher Text am selben Tag landet nur einmal
    jetzt = datetime.now()
    ziel = INBOX / f"{jetzt:%Y-%m-%d}-{hashlib.sha256(text.encode()).hexdigest()[:12]}.md"
    if ziel.exists():
        return "Schon in der Inbox"
    ziel.write_text(f"---\ndatum: {jetzt:%Y-%m-%dT%H:%M}\nquelle: {json.dumps(source, ensure_ascii=False)}\n---\n\n{text}\n",
                    encoding="utf-8")
    return f"In der Inbox: {ziel.name} (noch nicht geprüft)"


if __name__ == "__main__":
    mcp.run()
