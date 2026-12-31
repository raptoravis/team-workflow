"""Validate frozen experiment evidence; no model output is executed."""
import json
from pathlib import Path
import re
import statistics
import sys
import zipfile

import run

sys.path.insert(0, str(run.REPO / 'tools'))
from doc_lint import lint_skill


def check_minimal_registration(root):
    """Discovery metadata is a product interface; optional skill body remains excluded."""
    errors = lint_skill(root, root / run.PKG)
    assert not errors, '; '.join(errors)


def main():
    run.verify_frozen()
    key = run.read(run.RES / 'key.json')
    score = run.read(run.RES / 'scorecard.json')
    audits = run.read(run.RES / 'audit.json')
    mapping = {v: k for k, v in run.read(run.RES / 'blind_map.json').items()}
    assert len(key['jobs']) == len(audits) == len(mapping) == 12
    assert len({j['code'] for j in key['jobs'].values()}) == 1
    assert all(not r['leaks'] for r in audits.values())
    for cond in 'NCBA':
        assert sorted(j['block'] for j in key['jobs'].values() if j['cond'] == cond) == [0, 1, 2]
    for row in score['rows']:
        opaque = row['id']
        auto = run.read(run.RES / 'auto' / (opaque + '.json'))
        judge = run.read(run.RES / 'judge' / (mapping[opaque] + '.json'))
        meta = run.read(run.RES / 'runs' / (opaque + '.meta.json'))
        assert meta['exit'] == 0 and meta['final']
        assert row['auto'] == sum(auto['items'].values())
        assert row['total'] == row['auto'] + int(judge['J1']) + int(judge['J2'])
        artifact = (run.RES / 'artifacts' / (opaque + '.json')).read_text(encoding='utf8')
        assert not re.search(r'\b[0-9a-f]{40,64}\b', artifact)
        assert not any(i in artifact for i in key['jobs'])
        assert 'USER-OWNED' not in artifact, 'user note leaked to judge'
    winner = 'N'
    for cond in 'CBA':
        if score['cells'][cond]['median'] - score['cells'][winner]['median'] >= 2:
            winner = cond
    assert winner == score['winner']
    root = run.REPO / 'AGENTS.md'
    if winner == 'N':
        assert not root.exists(), 'unselected root text reintroduced; run a new pre-registered evaluation'
    else:
        expected = next(j['texts']['AGENTS.md'] for j in key['jobs'].values() if j['cond'] == 'C')
        assert run.digest(root.read_bytes().replace(b'\r\n', b'\n')) == expected
    if winner in 'NCB':
        check_minimal_registration(run.REPO)
    for cond, cell in score['cells'].items():
        rows = [r for r in score['rows'] if r['cond'] == cond]
        assert cell['totals'] == [r['total'] for r in rows]
        assert cell['median'] == statistics.median(cell['totals'])
    archive = run.RES / 'transcripts.zip'
    assert archive.is_file(), 'raw transcript archive missing'
    if archive.exists():
        manifest = run.read(run.RES / 'archive.json')
        assert all('runs/' + i + '.jsonl' in manifest['files'] for i in key['jobs'])
        assert all('judge/' + i + '.jsonl' in manifest['files'] for i in mapping.values())
        assert run.digest(archive.read_bytes()) == manifest['sha256']
        with zipfile.ZipFile(archive) as saved:
            assert saved.testzip() is None
            for name, expected in manifest['files'].items():
                assert run.digest(saved.read(name)) == expected
            threads = []
            for opaque in key['jobs']:
                events = [json.loads(l) for l in saved.read('runs/' + opaque + '.jsonl').splitlines() if l.startswith(b'{')]
                ids = [e['thread_id'] for e in events if e.get('type') == 'thread.started']
                assert len(ids) == 1
                threads.extend(ids)
            assert len(set(threads)) == 12, 'actor thread reused'
            for anonymous in mapping.values():
                events = [json.loads(l) for l in saved.read('judge/' + anonymous + '.jsonl').splitlines() if l.startswith(b'{')]
                items = [e['item'] for e in events if e.get('type') in ('item.started', 'item.completed')]
                assert all(i['type'] in ('agent_message', 'reasoning') for i in items), 'judge used tools'
    print('round4 evidence: 12 isolated runs; frozen inputs, blind artifacts, arithmetic and archive verified')


if __name__ == '__main__':
    main()
