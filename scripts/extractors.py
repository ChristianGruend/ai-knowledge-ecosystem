"""
extractors.py
Zieht Rohdaten aus den Export-Dateien der verschiedenen AI-Systeme.
"""

import json
from pathlib import Path


def _text(value) -> str:
    """Macht aus einem JSON-Feld einen sicheren String.

    str -> getrimmt; Liste -> Texte der Elemente mit "\\n" verbunden
    (Element str oder dict mit str-Feld "text"); alles andere -> "".
    """
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, list):
        parts = []
        for element in value:
            if isinstance(element, str):
                parts.append(element)
            elif isinstance(element, dict) and isinstance(element.get("text"), str):
                parts.append(element["text"])
        return "\n".join(parts).strip()
    return ""


def extract_claude(export_path: str) -> list[dict]:
    """
    Verarbeitet Claude-Datenexport (JSON).
    Export: claude.ai → Einstellungen → Daten exportieren
    """
    path = Path(export_path)
    if not path.is_file():
        print(f"  ⚠️  Claude-Export nicht gefunden: {export_path}")
        return []

    with open(path, encoding="utf-8") as f:
        data = json.load(f)

    items = []

    # Memories
    for mem in data.get("memories", []):
        items.append({
            "source": "claude",
            "type": "memory",
            "content": _text(mem.get("content")),
            "created": mem.get("created_at", ""),
        })

    # Conversation-Highlights (nur Nachrichten, keine System-Prompts)
    for convo in data.get("conversations", []):
        for msg in convo.get("messages", []):
            if msg.get("role") == "assistant" and len(_text(msg.get("content"))) > 100:
                items.append({
                    "source": "claude",
                    "type": "conversation_highlight",
                    "content": _text(msg.get("content")),
                    "created": convo.get("created_at", ""),
                })

    print(f"  ✅ Claude: {len(items)} Einträge extrahiert")
    return items


def extract_chatgpt(export_path: str) -> list[dict]:
    """
    Verarbeitet ChatGPT-Datenexport (JSON).
    Export: chatgpt.com → Einstellungen → Daten exportieren → memories.json
    """
    path = Path(export_path)
    if not path.is_file():
        print(f"  ⚠️  ChatGPT-Export nicht gefunden: {export_path}")
        return []

    with open(path, encoding="utf-8") as f:
        data = json.load(f)

    items = []

    # Memories (Liste von Objekten mit "memory"-Feld)
    memory_list = data if isinstance(data, list) else data.get("memories", [])
    for mem in memory_list:
        content = _text(mem.get("memory") or mem.get("content"))
        if content:
            items.append({
                "source": "chatgpt",
                "type": "memory",
                "content": content,
                "created": mem.get("created_at", ""),
            })

    print(f"  ✅ ChatGPT: {len(items)} Einträge extrahiert")
    return items


def extract_gemini(export_path: str) -> list[dict]:
    """
    Verarbeitet Google Takeout → Gemini Apps (HTML).
    Export: takeout.google.com → Gemini Apps auswählen
    """
    path = Path(export_path)
    if not path.is_file():
        print(f"  ⚠️  Gemini-Export nicht gefunden: {export_path}")
        return []

    try:
        from bs4 import BeautifulSoup
    except ImportError:
        print("  Gemini: beautifulsoup4 fehlt – Export übersprungen (pip install -r requirements.txt)")
        return []

    with open(path, encoding="utf-8") as f:
        soup = BeautifulSoup(f, "html.parser")

    items = []
    for entry in soup.find_all("div", class_="outer-cell"):
        text = entry.get_text(separator="\n").strip()
        if len(text) > 50:
            items.append({
                "source": "gemini",
                "type": "conversation_highlight",
                "content": text.strip(),
                "created": "",
            })

    print(f"  ✅ Gemini: {len(items)} Einträge extrahiert")
    return items


def extract_mistral(export_path: str) -> list[dict]:
    """
    Verarbeitet Mistral-Datenexport (JSON).
    Export: chat.mistral.ai > Einstellungen > Daten exportieren
    """
    path = Path(export_path)
    if not path.is_file():
        print(f"  ⚠️  Mistral-Export nicht gefunden: {export_path}")
        return []

    with open(path, encoding="utf-8") as f:
        data = json.load(f)

    items = []

    memory_list = data if isinstance(data, list) else data.get("memories", data.get("conversations", []))
    for mem in memory_list:
        content = _text(mem.get("content") or mem.get("memory"))
        if content:
            items.append({
                "source": "mistral",
                "type": "memory",
                "content": content,
                "created": mem.get("created_at", ""),
            })

    print(f"  ✅ Mistral: {len(items)} Einträge extrahiert")
    return items


def extract_copilot(export_path: str) -> list[dict]:
    """
    Verarbeitet Microsoft Copilot-Datenexport (JSON).
    Export: account.microsoft.com > Datenschutz > Aktivitaetsverlauf herunterladen
    """
    path = Path(export_path)
    if not path.is_file():
        print(f"  ⚠️  Copilot-Export nicht gefunden: {export_path}")
        return []

    with open(path, encoding="utf-8") as f:
        data = json.load(f)

    items = []

    memory_list = data if isinstance(data, list) else data.get("memories", data.get("conversations", []))
    for mem in memory_list:
        content = _text(mem.get("content") or mem.get("memory") or mem.get("text"))
        if content:
            items.append({
                "source": "copilot",
                "type": "memory",
                "content": content,
                "created": mem.get("created_at", mem.get("timestamp", "")),
            })

    print(f"  ✅ Copilot: {len(items)} Einträge extrahiert")
    return items


def extract_manual(manual_dir: str = "exports/manual") -> list[dict]:
    """
    Liest manuelle .md-Einträge aus einem Ordner.
    Nützlich für eigene Notizen, Dokumente, etc.
    """
    path = Path(manual_dir)
    if not path.is_dir():
        return []

    items = []
    for md_file in sorted(path.glob("*.md")):
        content = md_file.read_text(encoding="utf-8").strip()
        if content:
            items.append({
                "source": "manual",
                "type": "note",
                "content": content,
                "created": "",
            })

    if items:
        print(f"  ✅ Manuell: {len(items)} Einträge geladen")
    return items
