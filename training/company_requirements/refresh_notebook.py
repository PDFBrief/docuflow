"""Refresh the self-contained notebook's embedded helper files after editing them."""
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent
FILES = ['core.py', 'pipeline.py', 'prepare_annotations.py', 'export_gguf.py', 'evaluate_ollama.py',
         'requirements-colab.txt', 'contract.json', 'config.example.json', 'demo_annotations.jsonl', 'sources.example.jsonl']


def refresh():
    path = ROOT / 'company_requirements_qlora.ipynb'
    notebook = json.loads(path.read_text(encoding='utf-8'))
    embedded = {name: (ROOT / name).read_text(encoding='utf-8-sig') for name in FILES}
    cell = next(c for c in notebook['cells'] if c['cell_type'] == 'code')
    cell['source'] = ('from pathlib import Path\nimport json, os\n'
        'WORK = Path("/content/company_requirements")\nWORK.mkdir(parents=True, exist_ok=True)\n'
        f'BUNDLED_FILES = {embedded!r}\n'
        'for name, content in BUNDLED_FILES.items():\n    (WORK / name).write_text(content, encoding="utf-8")\n'
        'os.chdir(WORK)\nprint("학습 도구 준비:", WORK)').splitlines(True)
    path.write_text(json.dumps(notebook, ensure_ascii=False, indent=1), encoding='utf-8')

if __name__ == '__main__': refresh()
