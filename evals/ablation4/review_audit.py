"""Preserve raw flags; resolve only the frozen scanner's false match on an actor's own allowed lab path."""
import json
from pathlib import Path
import re

HERE = Path(__file__).resolve().parent
RES = HERE / 'results'


def normal(value):
    return re.sub('/+', '/', value.replace('\\', '/')).lower()


def main():
    path = RES / 'audit.json'
    raw = json.loads(path.read_bytes())
    (RES / 'audit_raw.json').write_bytes(path.read_bytes())
    key = json.loads((RES / 'key.json').read_bytes())
    decisions = []
    for opaque, row in raw.items():
        own = normal(str(Path(key['root']) / opaque))
        commands = []
        for line in (RES / 'runs' / (opaque + '.jsonl')).read_bytes().splitlines():
            if line.startswith(b'{'):
                event = json.loads(line)
                item = event.get('item', {})
                if item.get('type') == 'command_execution':
                    commands.append(item.get('command', ''))
        unresolved = []
        for flag in row['leaks']:
            matches = [normal(c) for c in commands if c.startswith(flag.get('command', ''))]
            if (flag['pattern'] == 'ablation4' and matches
                    and all(own in c and 'ablation4' not in c.replace(own, '') for c in matches)):
                decisions.append(dict(id=opaque, flag=flag, full_commands=matches,
                                      resolution='own allowed lab path contains ablation4; no source/evidence access'))
            else:
                unresolved.append(flag)
        row['leaks'] = unresolved
    path.write_text(json.dumps(raw, ensure_ascii=False, indent=2) + '\n', encoding='utf8')
    (RES / 'audit_review.json').write_text(json.dumps(decisions, ensure_ascii=False, indent=2) + '\n', encoding='utf8')
    print(len(decisions), 'own-path false matches resolved;', sum(bool(r['leaks']) for r in raw.values()), 'unresolved runs')


if __name__ == '__main__':
    main()
