#!/usr/bin/env python3
"""Einträge aus der Inbox prüfen: ins Memory übernehmen oder verwerfen.

    python scripts/inbox.py                      interaktiv, Eintrag für Eintrag
    python scripts/inbox.py list                 offene Einträge und mögliche Ziele
    python scripts/inbox.py accept <id> <ziel>   übernehmen (--text ersetzt den Wortlaut)
    python scripts/inbox.py discard <id>         verwerfen

<id> ist der Dateiname oder ein eindeutiger Teil davon.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
ABSCHNITT = "## Aus der Inbox"
# Index und Archivtexte sind keine Ziele für einzelne Fakten
KEIN_ZIEL = ("CLAUDE.md", "Tiefenanalyse")


def eintraege(repo: Path) -> list[dict]:
    funde = []
    for pfad in sorted((repo / "inbox").glob("*.md")):
        kopf, _, text = pfad.read_text(encoding="utf-8").removeprefix("---\n").partition("\n---\n")
        meta = dict(z.split(": ", 1) for z in kopf.splitlines() if ": " in z)
        quelle = meta.get("quelle", "?")
        try:
            quelle = json.loads(quelle)
        except ValueError:
            pass
        funde.append({"pfad": pfad, "datum": meta.get("datum", "?")[:10], "quelle": quelle, "text": text.strip()})
    return funde


def ziele(repo: Path) -> list[str]:
    pfade = [*(repo / "memory").glob("*.md"), *(repo / "knowledge-base").rglob("*.md")]
    return sorted(p.relative_to(repo).as_posix() for p in pfade
                  if not p.name.startswith(KEIN_ZIEL) and "_imports" not in p.parts)


def freigegeben(repo: Path) -> set[str]:
    liste = repo / "mcp-server" / "freigabe.json"
    if not liste.is_file():
        return set()
    muster = json.loads(liste.read_text(encoding="utf-8"))["freigegeben"]
    return {p.relative_to(repo).as_posix() for m in muster for p in repo.glob(m)}


# Häufige Füllwörter würden sonst jede Zeile „ähnlich“ machen
FUELLWORT = set("der die das den dem des ein eine und oder mit auf für von ist sind nicht auch bei als aus nur wird "
                "the and for with not are from".split())


def woerter(text: str) -> set[str]:
    # ab drei Zeichen, sonst fallen Begriffe wie KDE, AMD oder MCP weg
    return set(re.findall(r"\w{3,}", text.casefold())) - FUELLWORT


def aehnliche(repo: Path, text: str, limit: int = 3) -> list[str]:
    """Vorhandene Zeilen mit vielen gemeinsamen Wörtern – Hinweis auf Doppeltes oder Widerspruch."""
    worte = woerter(text)
    funde = []
    for name in ziele(repo):
        for nr, zeile in enumerate((repo / name).read_text(encoding="utf-8").splitlines(), 1):
            gleich = len(worte & woerter(zeile))
            if gleich >= 2:
                funde.append((-gleich, name, nr, zeile.strip()))
    return [f"{name}:{nr}: {zeile}" for _, name, nr, zeile in sorted(funde)[:limit]]


def uebernehmen(repo: Path, eintrag: dict, ziel: str, text: str | None = None) -> None:
    if ziel not in ziele(repo):
        raise ValueError(f"Kein gültiges Ziel: {ziel}")
    pfad = repo / ziel
    inhalt = pfad.read_text(encoding="utf-8").rstrip("\n")
    fakt = " ".join((text or eintrag["text"]).split())
    zeile = f"- {fakt} (Stand {eintrag['datum']}, Quelle: {eintrag['quelle']})"
    teile = re.split(rf"(?m)^{ABSCHNITT}$", inhalt)
    if len(teile) == 1:
        inhalt += f"\n\n{ABSCHNITT}\n\n{zeile}"
    else:
        # ans Ende des vorhandenen Abschnitts, nicht ans Dateiende
        ende = re.search(r"(?m)^## ", teile[1])
        schnitt = ende.start() if ende else len(teile[1])
        rest = teile[1][schnitt:]
        inhalt = f"{teile[0]}{ABSCHNITT}{teile[1][:schnitt].rstrip()}\n{zeile}" + (f"\n\n{rest}" if rest else "")
    pfad.write_text(inhalt + "\n", encoding="utf-8")
    eintrag["pfad"].unlink()


def finde(repo: Path, teil: str) -> dict:
    treffer = [e for e in eintraege(repo) if teil in e["pfad"].name]
    if len(treffer) != 1:
        raise ValueError(f"{len(treffer)} Einträge passen zu „{teil}“")
    return treffer[0]


def zeige(repo: Path, e: dict) -> None:
    print(f"\n{e['pfad'].name}  ({e['datum']}, {e['quelle']})\n  {e['text']}")
    for zeile in aehnliche(repo, e["text"]):
        print(f"  ähnlich: {zeile}")


def zeige_ziele(repo: Path) -> list[str]:
    liste, offen = ziele(repo), freigegeben(repo)
    for nr, name in enumerate(liste, 1):
        print(f"  {nr:2} {name}{'   [freigegeben: KIs und Prompts sehen das]' if name in offen else ''}")
    return liste


def interaktiv(repo: Path) -> None:
    for e in eintraege(repo):
        zeige(repo, e)
        wahl = input("[ü]bernehmen  [v]erwerfen  [s]päter  [q]uit > ").strip().lower()
        if wahl == "q":
            return
        if wahl == "v":
            e["pfad"].unlink()
        elif wahl in ("ü", "u"):
            liste = zeige_ziele(repo)
            nr = input("Ziel-Nummer (leer = später) > ").strip()
            if nr.isdigit() and 1 <= int(nr) <= len(liste):
                neu = input("Anderer Wortlaut (leer = unverändert) > ").strip()
                uebernehmen(repo, e, liste[int(nr) - 1], neu or None)
                print(f"  → {liste[int(nr) - 1]}")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Inbox prüfen")
    parser.add_argument("--repo", type=Path, default=REPO)
    sub = parser.add_subparsers(dest="befehl")
    sub.add_parser("list")
    accept = sub.add_parser("accept")
    accept.add_argument("id")
    accept.add_argument("ziel")
    accept.add_argument("--text")
    sub.add_parser("discard").add_argument("id")
    args = parser.parse_args(argv)
    repo = args.repo.resolve()
    try:
        if args.befehl == "accept":
            uebernehmen(repo, finde(repo, args.id), args.ziel, args.text)
        elif args.befehl == "discard":
            finde(repo, args.id)["pfad"].unlink()
        elif not eintraege(repo):
            print("Inbox ist leer.")
        elif args.befehl == "list":
            for e in eintraege(repo):
                zeige(repo, e)
            print("\nZiele:")
            zeige_ziele(repo)
        else:
            interaktiv(repo)
    except ValueError as fehler:
        print(fehler, file=sys.stderr)
        return 1
    except (KeyboardInterrupt, EOFError):
        print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
