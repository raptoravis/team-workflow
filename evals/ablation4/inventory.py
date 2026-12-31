"""File sizes and traceable claim classifications; historical evidence stays distinct from live instructions."""
import csv
import json
from pathlib import Path
import re
import subprocess

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
TEXT = re.compile(r'(?i)(\.mdx?|\.mdc|\.cursorrules|\.tmpl)$|(^|/)\.cursor/rules/')
SOURCE = REPO / 'evals/context/inventory.csv'


def inventory(ref=None):
    historical = {r['file']: r for r in csv.DictReader(SOURCE.open(encoding='utf8'))}
    command = ['git', 'ls-tree', '-r', '--name-only', ref] if ref else ['git', 'ls-files', '-co', '--exclude-standard']
    names = sorted(set(subprocess.check_output(command, cwd=REPO).decode().splitlines()))
    rows = []
    for name in names:
        if not ref and not (REPO / name).is_file():
            continue
        old = historical.get(name, {})
        if not TEXT.search(name) and old.get('scope') != 'prompt_source':
            continue
        data = subprocess.check_output(['git', 'show', ref + ':' + name], cwd=REPO) if ref else (REPO / name).read_bytes()
        kind = ('evidence' if name.startswith(('evals/', 'audit/')) else
                'runtime' if name.endswith('.tmpl') else old.get('scope', 'context'))
        rows.append(dict(file=name, bytes=len(data), lf_bytes=len(data.replace(b'\r\n', b'\n')), kind=kind,
                         historical_claim_counts={k: int(old[k]) for k in 'REJ'} if old else None,
                         claim_source='evals/context/claims.csv (historical lines, not reclassified as current)' if old else
                                      'evals/ablation4/claims.json' if not name.startswith(('evals/', 'audit/')) else
                                      'experiment protocol/results; not live instructions'))
    return rows


if __name__ == '__main__':
    for label, ref in [('before', '9866528'), ('after', None)]:
        rows = inventory(ref)
        (HERE / ('inventory_' + label + '.json')).write_text(json.dumps(rows, ensure_ascii=False, indent=2) + '\n', encoding='utf8')
        print(label, len(rows), 'files;', sum(r['lf_bytes'] for r in rows if r['kind'] == 'context'), 'context bytes')
