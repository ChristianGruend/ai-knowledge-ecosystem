import json
import tempfile
import unittest
from pathlib import Path

from scripts.injectors import generate_all_prompts


class FreigabeTest(unittest.TestCase):
    def test_only_allowed_files_reach_prompts(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            for name in ('memory/offen.md', 'memory/geheim.md', 'knowledge-base/privat/x.md'):
                (root / name).parent.mkdir(parents=True, exist_ok=True)
                (root / name).write_text(f'Inhalt von {name}', encoding='utf-8')
            (root / 'mcp-server').mkdir()
            (root / 'mcp-server/freigabe.json').write_text(json.dumps({'freigegeben': ['memory/offen.md']}))
            generate_all_prompts(str(root / 'knowledge-base'), str(root / 'prompts'), {
                'memory_files': [str(root / 'memory/offen.md'), str(root / 'memory/geheim.md')],
                'freigabe': str(root / 'mcp-server/freigabe.json')})
            prompt = (root / 'prompts/claude_project.md').read_text(encoding='utf-8')
            self.assertIn('offen.md', prompt)
            self.assertNotIn('geheim', prompt)
            self.assertNotIn('privat', prompt)
