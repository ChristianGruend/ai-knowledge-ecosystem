"""Nur lesender MCP-Server über dem Memory-Repo (stdio).

Sichtbar ist ausschließlich, was in freigabe.json steht; alles andere ist gesperrt.
"""
import json
from pathlib import Path

from mcp.server.fastmcp import FastMCP

REPO = Path(__file__).resolve().parent.parent
FREIGABE = Path(__file__).with_name("freigabe.json")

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
        for nr, zeile in enumerate(pfad.read_text(encoding="utf-8").splitlines(), 1):
            punkte = sum(w in zeile.casefold() for w in worte)
            if punkte:
                funde.append((-punkte, name, nr, zeile.strip()))
    return [f"{name}:{nr}: {zeile}" for _, name, nr, zeile in sorted(funde)[:limit]]


if __name__ == "__main__":
    mcp.run()
