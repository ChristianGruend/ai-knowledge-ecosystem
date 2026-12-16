"""Prüft den Server über das echte MCP-Protokoll."""
import asyncio
import sys
import uuid
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


async def main():
    server = StdioServerParameters(command=sys.executable, args=[str(Path(__file__).with_name("server.py"))])
    async with stdio_client(server) as (r, w), ClientSession(r, w) as s:
        await s.initialize()
        namen = [t.text for t in (await s.call_tool("list_memory", {})).content]
        print("sichtbar:", namen)
        assert "memory/WORK_SKILLS.md" in namen
        repo = Path(__file__).resolve().parent.parent
        gesperrt = [p.relative_to(repo).as_posix() for p in (repo / "memory").glob("*.md")]
        gesperrt = [n for n in gesperrt if n not in namen]
        assert gesperrt, "Kein gesperrtes Memory zum Prüfen vorhanden"
        # Direkt, über Umwege und als absoluter Pfad: alles muss abgelehnt werden
        for name in gesperrt:
            for versuch in (name, "memory/../" + name, str(repo / name)):
                assert (await s.call_tool("get_memory", {"name": versuch})).isError, versuch
        funde = (await s.call_tool("search_memory", {"query": "a e"})).content
        assert all(f.text.split(":", 1)[0] in namen for f in funde), "Suche liefert gesperrte Dateien"
        # Schreiben: Ungültiges wird abgelehnt, ohne eine Datei anzulegen
        for text in ("", "x" * 2000, "Passwort: geheim123"):
            assert (await s.call_tool("remember", {"text": text, "source": "test"})).isError, text[:20]
        marke = f"Testeintrag {uuid.uuid4()}"
        antwort = await s.call_tool("remember", {"text": marke, "source": "../../test"})
        assert not antwort.isError
        neu = [p for p in (repo / "inbox").glob("*.md") if marke in p.read_text(encoding="utf-8")]
        assert len(neu) == 1
        neu[0].unlink()
        assert not (await s.call_tool("search_memory", {"query": marke.split()[1]})).content
    print("OK")


asyncio.run(main())
