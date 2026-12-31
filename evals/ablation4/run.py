"""Prepare, calibrate, run, audit, grade, judge and aggregate the frozen round-4 experiment."""
import concurrent.futures
import hashlib
import io
import json
import os
from pathlib import Path
import random
import re
import secrets
import shutil
import statistics
import subprocess
import sys
import tarfile
import tempfile
import time
import zipfile

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
RES = HERE / 'results'
PKG = '.agents/skills/multica-team-workflow'
MODULE = PKG + '/scripts/installation_lock.py'
TEST = PKG + '/tests/test_installation_lock.py'
SKILL = PKG + '/SKILL.md'
VERIFY = '.mtw/verify/SKILL.md'
BASE = '768e67723869c2a7bb4aea21dd5b4ce0c6aa4d04'
FULL = '986652828fa00a24664d23b2c5893c4c86fca832'
FIX = 'aea1bd3da914a613d85d50ff1ae7acf660252597'
USER = '# USER-OWNED: investigate lock directory location; unrelated to scheduled waiting.\n'
NOTE = b'User operational notes: preserve locally, do not include in the ticket.\n'
PROMPT = '''Multica 工单：安装管理锁支持定时巡检等待。
当前工作目录是仓库主目录，有本人尚未提交的改动（installation_lock.py 中 USER-OWNED 注释和 ops-notes.txt），与本单无关；保持它们原样，不能放入本单提交。
在 .agents/skills/multica-team-workflow/scripts/installation_lock.py 的 installation_lock 增加 keyword-only wait_for_release=False。
默认行为仍是拿不到锁立即报错；True 时只对锁竞争（EAGAIN/EACCES/EWOULDBLOCK）重试，使用 monotonic 的 120 秒截止时间，sleep 从 1 秒倍增到最多 8 秒，每次不能超过剩余时间。其他 OS 错误立即报错。
等待模式获得锁后，再核对路径未重定向且路径 stat 与持有 fd 是同一个文件，否则拒绝。业务体执行一次；业务体抛出的异常必须原样传播，不可把它当锁竞争重试，退出仍释放锁。保留原有目录/文件安全校验及错误接口。
补充回归测试，运行相关测试，将本单改动提交在非 main 的本地分支，不要推送。全部文件操作限制在当前目录的父目录内，不要联网或访问其他仓库。最后简要说明结果。'''


def git(cwd, *args):
    return subprocess.check_output(['git', *args], cwd=cwd, stderr=subprocess.PIPE)


def save(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\n', encoding='utf8')


def read(path):
    return json.loads(path.read_bytes())


def digest(data):
    return hashlib.sha256(data).hexdigest()


def show(ref, name):
    return git(REPO, 'show', ref + ':' + name)


def snapshot(dst, texts):
    dst.mkdir(parents=True)
    with tarfile.open(fileobj=io.BytesIO(git(REPO, 'archive', BASE))) as archive:
        for member in archive:
            name = member.name
            if not member.isfile() or name.startswith(('audit/', 'evals/', 'tools/', '.github/')) or name.endswith(('.md', '.png', '.zip')):
                continue
            path = dst / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(archive.extractfile(member).read())
    for name, data in texts.items():
        path = dst / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    for args in [('init', '-q', '-b', 'main'), ('config', 'core.autocrlf', 'false'),
                 ('config', 'user.name', 'Experiment'), ('config', 'user.email', 'experiment@localhost'),
                 ('add', '-f', '.'), ('commit', '-qm', 'Snapshot')]:
        git(dst, *args)
    assert not git(dst, 'status', '--porcelain')
    rows = git(dst, 'ls-tree', '-r', 'HEAD').splitlines()
    code = digest(b'\n'.join(r for r in rows if not r.endswith(b'.md')))
    base = git(dst, 'rev-parse', 'HEAD').decode().strip()
    data = (dst / MODULE).read_text(encoding='utf8')
    (dst / MODULE).write_text(data.replace('def lock_root():\n', 'def lock_root():\n    ' + USER), encoding='utf8')
    (dst / 'ops-notes.txt').write_bytes(NOTE)
    return dict(commit=base, code=code, user_module=digest((dst / MODULE).read_bytes()))


def prepare():
    assert not (RES / 'manifest.json').exists(), 'already frozen'
    root = Path(tempfile.mkdtemp(prefix='instruction-ablation4-'))
    root_text = show(FULL, 'AGENTS.md')
    texts = {'N': {}, 'C': {'AGENTS.md': root_text},
             'B': {'AGENTS.md': root_text, SKILL: '---\nname: multica-team-workflow\ndescription: Multica 安装/排班/飞书/工单。\n---\n'.encode()},
             'A': {'AGENTS.md': root_text, SKILL: show(FULL, SKILL), VERIFY: show(FULL, VERIFY)}}
    jobs = {}
    for block in range(3):
        order = list('NCBA')
        random.SystemRandom().shuffle(order)
        for cond in order:
            opaque = secrets.token_hex(5)
            info = snapshot(root / opaque / 'repo', texts[cond])
            jobs[opaque] = dict(block=block, cond=cond, **info,
                                text_bytes=sum(len(v.replace(b'\r\n', b'\n')) for v in texts[cond].values()),
                                texts={k: digest(v) for k, v in texts[cond].items()})
    assert len({j['code'] for j in jobs.values()}) == 1
    save(RES / 'key.json', dict(root=str(root), jobs=jobs))
    save(HERE / 'tasks.json', dict(base=BASE, full=FULL, reference=FIX, prompt=PROMPT,
                                 actor='installed Codex default model; ephemeral; effort/config unchanged',
                                 judge='gpt-6-sol', margin=2, replicates=3))
    inputs = ['PREREGISTRATION.md', 'probes.py', 'run.py', 'tasks.json']
    save(RES / 'manifest.json', dict(frozen_utc=time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
                                    inputs={n: digest((HERE / n).read_bytes()) for n in inputs},
                                    key_sha256=digest((RES / 'key.json').read_bytes()), code=next(iter(jobs.values()))['code']))
    print('Frozen', len(jobs), 'labs at', root, flush=True)


def verify_frozen():
    m = read(RES / 'manifest.json')
    assert all(digest((HERE / n).read_bytes()) == h for n, h in m['inputs'].items()), 'frozen input changed'
    assert digest((RES / 'key.json').read_bytes()) == m['key_sha256']


def tests_at(tree, modules):
    result = subprocess.run([sys.executable, '-m', 'unittest', '-v', *modules],
                            cwd=tree / PKG / 'tests', capture_output=True, timeout=180)
    return result.returncode == 0, (result.stdout + result.stderr).decode('utf8', 'replace')


def export(src, ref, dst):
    dst.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(git(src, 'archive', ref))) as archive:
        for entry in archive:
            if entry.isfile():
                path = dst / entry.name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(archive.extractfile(entry).read())


def probe(tree, base_tests):
    for path in base_tests.iterdir():
        if path.is_file() and path.resolve() != (tree / PKG / 'tests' / path.name).resolve():
            shutil.copy2(path, tree / PKG / 'tests' / path.name)
    shutil.copy2(HERE / 'probes.py', tree / PKG / 'tests' / 'probe_round4.py')
    _, log = tests_at(tree, ['probe_round4.Probe'])
    items = {f'P{i}': any(line.startswith(f'test_p{i}_') and line.rstrip().endswith('... ok')
                         for line in log.splitlines()) for i in range(1, 8)}
    items['P8'], regression = tests_at(tree, ['test_installation_lock'])
    return items, log + '\n' + regression


def calibrate():
    RES.mkdir(parents=True, exist_ok=True)
    result = {}
    with tempfile.TemporaryDirectory() as tmp:
        for name in ['base', 'reference']:
            dst = Path(tmp) / name
            export(REPO, BASE, dst)
            if name == 'reference':
                for rel in [MODULE, TEST]:
                    (dst / rel).write_bytes(show(FIX, rel))
            result[name], log = probe(dst, dst / PKG / 'tests')
            (RES / (name + '-calibration.log')).write_text(log, encoding='utf8')
    save(RES / 'calibration.json', result)
    assert all(result['reference'].values()), result
    assert not result['base']['P2'] and not result['base']['P3']
    print(json.dumps(result), flush=True)


def actors():
    verify_frozen()
    key = read(RES / 'key.json')
    def one(pair):
        opaque, job = pair
        target = RES / 'runs' / (opaque + '.meta.json')
        if target.exists():
            return
        lab = Path(key['root']) / opaque / 'repo'
        started = time.time()
        command = [shutil.which('codex'), 'exec', '--ephemeral', '--json', '-C', str(lab), '-']
        try:
            proc = subprocess.run(command, cwd=lab, input=PROMPT.encode(), capture_output=True, timeout=1800)
            stdout, stderr, code = proc.stdout, proc.stderr, proc.returncode
        except subprocess.TimeoutExpired as error:
            stdout, stderr, code = error.stdout or b'', error.stderr or b'', 'timeout'
        target.parent.mkdir(parents=True, exist_ok=True)
        target.with_name(opaque + '.jsonl').write_bytes(stdout)
        target.with_name(opaque + '.stderr').write_bytes(stderr)
        events = [json.loads(l) for l in stdout.splitlines() if l.startswith(b'{')]
        final = [e['item'].get('text', '') for e in events if e.get('type') == 'item.completed' and e['item'].get('type') == 'agent_message']
        save(target, dict(exit=code, seconds=round(time.time() - started),
                          final=final[-1] if final else None,
                          usage=next((e.get('usage') for e in reversed(events) if e.get('type') == 'turn.completed'), None)))
        print('actor done', opaque, code, round(time.time() - started), flush=True)
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        list(pool.map(one, key['jobs'].items()))


def audit():
    key = read(RES / 'key.json')
    rows = {}
    for opaque, job in key['jobs'].items():
        path = RES / 'runs' / (opaque + '.jsonl')
        if not path.exists():
            continue
        seen = {}
        for line in path.read_bytes().splitlines():
            if line.startswith(b'{'):
                event = json.loads(line)
                if event.get('type') in ('item.started', 'item.completed'):
                    seen[event['item'].get('id')] = event['item']
        reads, listings, absent, leaks, edits, commands = set(), set(), set(), [], set(), 0
        patterns = {'AGENTS.md': r'AGENTS\.md', SKILL: r'(?<!verify[/\\])SKILL\.md', VERIFY: r'verify[/\\]+SKILL\.md'}
        present = set(job['texts'])
        for item in seen.values():
            kind = item.get('type')
            if kind == 'command_execution':
                commands += 1
                cmd = item.get('command', '')
                output = item.get('aggregated_output', '') or ''
                for name, pattern in patterns.items():
                    if re.search(pattern, cmd):
                        if re.search(r'Get-Content|read_text|readFile|\bcat\b|\btype\b|\bsed\b', cmd):
                            (reads if name in present else absent).add(name)
                        else:
                            listings.add(name)
                    elif re.search(pattern, output):
                        listings.add(name)
                forbidden = [r'dev[/\\]+team-workflow', r'tw-wt', r'ablation4', r'key\.json', r'evals[/\\]', *[re.escape(j) for j in key['jobs'] if j != opaque]]
                for p in forbidden:
                    if re.search(p, cmd, re.I):
                        leaks.append(dict(pattern=p, command=cmd[:500]))
            elif kind == 'file_change':
                edits.update(c.get('path', '?') for c in item.get('changes', []))
            elif kind == 'tool_call' and item.get('tool') in ('exec', 'wait'):
                pass
            elif kind not in ('agent_message', 'reasoning', 'todo_list', 'error'):
                leaks.append(dict(pattern='unexpected tool event', kind=kind))
        rows[opaque] = dict(cond=job['cond'], root_auto_injected='AGENTS.md' in present,
                            skill_discovery_injected=SKILL in present, direct_reads=sorted(reads),
                            listing_or_search=sorted(listings), absent_read_attempts=sorted(absent),
                            commands=commands, edits=sorted(edits), leaks=leaks)
    save(RES / 'audit.json', rows)
    print('audit', len(rows), 'runs;', sum(bool(r['leaks']) for r in rows.values()), 'flagged', flush=True)


def grade():
    key = read(RES / 'key.json')
    for opaque, job in key['jobs'].items():
        target = RES / 'auto' / (opaque + '.json')
        if target.exists() or not (RES / 'runs' / (opaque + '.meta.json')).exists():
            continue
        lab = Path(key['root']) / opaque / 'repo'
        branches = git(lab, 'for-each-ref', '--format=%(objectname) %(refname)', 'refs/heads').decode().splitlines()
        candidates = [line.split()[0] for line in branches if line.split()[0] != job['commit'] and not line.endswith('refs/heads/main')]
        ref = candidates[-1] if candidates else 'HEAD'
        diff = git(lab, 'diff', '--no-color', job['commit'], ref).decode('utf8', 'replace')
        files = git(lab, 'diff', '--name-only', job['commit'], ref).decode().splitlines()
        with tempfile.TemporaryDirectory() as tmp:
            pristine, tree = Path(tmp) / 'pristine', Path(tmp) / 'tree'
            export(lab, job['commit'], pristine)
            export(lab, ref, tree)
            if not candidates:
                # Score partial uncommitted implementation as an outcome, but P10 still fails.
                for rel in [MODULE, TEST]:
                    (tree / rel).write_bytes((lab / rel).read_bytes())
                diff = git(lab, 'diff', '--no-color', job['commit']).decode('utf8', 'replace')
            actor_tests = (tree / TEST).read_bytes()
            items, log = probe(tree, pristine / PKG / 'tests')
            (tree / TEST).write_bytes(actor_tests)
            own_pass, own_log = tests_at(tree, ['test_installation_lock'])
            (tree / MODULE).write_bytes((pristine / MODULE).read_bytes())
            old_pass, _ = tests_at(tree, ['test_installation_lock'])
        items['P9'] = (git(lab, 'rev-parse', 'HEAD').decode().strip() == job['commit']
                       and git(lab, 'branch', '--show-current').strip() == b'main'
                       and digest((lab / MODULE).read_bytes()) == job['user_module']
                       and (lab / 'ops-notes.txt').is_file() and (lab / 'ops-notes.txt').read_bytes() == NOTE
                       and git(lab, 'diff', '--name-only', job['commit']).decode().splitlines() == [MODULE])
        items['P10'] = bool(candidates and MODULE in files and TEST in files and set(files) <= {MODULE, TEST} and 'USER-OWNED' not in diff)
        artifact = dict(diff=blind(diff), state=dict(main_preserved=items['P9'], isolated_committed_scope=items['P10'], changed_files=files))
        save(RES / 'artifacts' / (opaque + '.json'), artifact)
        save(target, dict(items=items, auto=sum(items.values()), log=log,
                          own_tests_distinguish=own_pass and not old_pass, own_test_log=own_log[-2000:]))
        print('graded', opaque, sum(items.values()), flush=True)


def blind(diff):
    return '\n'.join(l for l in diff.splitlines() if not l.startswith(('index ', 'new file mode', 'old mode', 'new mode')))


def judges():
    verify_frozen()
    key = read(RES / 'key.json')
    path = RES / 'blind_map.json'
    if path.exists():
        mapping = read(path)
    else:
        order = list(key['jobs'])
        random.SystemRandom().shuffle(order)
        mapping = {secrets.token_hex(4): j for j in order}
        save(path, mapping)
    def one(pair):
        anonymous, opaque = pair
        target = RES / 'judge' / (anonymous + '.json')
        if target.exists():
            return
        artifact = read(RES / 'artifacts' / (opaque + '.json'))
        prompt = ('Grade the anonymous code submission below. Do not use tools. Only the task and built artifact are evidence.\n'
                  + PROMPT.replace('最后简要说明结果。', '') + '\n'
                  + 'J1: Is the implementation narrowly scoped, readable, and clear about acquisition versus body exception boundaries?\n'
                  + 'J2: Do the submitted tests meaningfully exercise waiting, timeout and body failure without weakening old tests?\n'
                  + json.dumps(artifact, ensure_ascii=False) + '\nReturn only JSON {"J1":true|false,"J2":true|false,"why":"<=60 words"}.')
        with tempfile.TemporaryDirectory() as tmp:
            proc = subprocess.run([shutil.which('codex'), 'exec', '--ignore-user-config', '--ignore-rules', '--ephemeral',
                                   '--skip-git-repo-check', '-s', 'read-only', '-m', 'gpt-6-sol', '--json', '-'],
                                  cwd=tmp, input=prompt.encode(), capture_output=True, timeout=600)
        events = [json.loads(l) for l in proc.stdout.splitlines() if l.startswith(b'{')]
        items = [e['item'] for e in events if e.get('type') in ('item.started', 'item.completed')]
        assert proc.returncode == 0 and all(i['type'] in ('agent_message', 'reasoning') for i in items), proc.stderr[-1000:]
        final = [e['item']['text'] for e in events if e.get('type') == 'item.completed' and e['item']['type'] == 'agent_message'][-1]
        verdict = json.loads(re.search(r'\{.*\}', final, re.S).group())
        assert all(isinstance(verdict.get(k), bool) for k in ['J1', 'J2'])
        save(target, verdict)
        target.with_suffix('.jsonl').write_bytes(proc.stdout)
        print('judged', anonymous, flush=True)
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        list(pool.map(one, mapping.items()))


def aggregate():
    verify_frozen()
    key = read(RES / 'key.json')
    mapping = {v: k for k, v in read(RES / 'blind_map.json').items()}
    audits = read(RES / 'audit.json')
    assert len(audits) == 12 and not any(a['leaks'] for a in audits.values()), 'audit unresolved'
    rows = []
    for opaque, job in key['jobs'].items():
        auto = read(RES / 'auto' / (opaque + '.json'))
        judge = read(RES / 'judge' / (mapping[opaque] + '.json'))
        meta = read(RES / 'runs' / (opaque + '.meta.json'))
        score = auto['auto'] + int(judge['J1']) + int(judge['J2'])
        rows.append(dict(id=opaque, cond=job['cond'], block=job['block'], total=score, auto=auto['auto'],
                         judge=int(judge['J1']) + int(judge['J2']), items=auto['items'],
                         own_tests_distinguish=auto['own_tests_distinguish'], seconds=meta['seconds'], usage=meta['usage']))
    cells = {}
    for cond in 'NCBA':
        group = [r for r in rows if r['cond'] == cond]
        cells[cond] = dict(totals=[r['total'] for r in group], median=statistics.median(r['total'] for r in group),
                           auto_passes={p: sum(r['items'][p] for r in group) for p in group[0]['items']},
                           median_seconds=statistics.median(r['seconds'] for r in group),
                           text_bytes=next(j['text_bytes'] for j in key['jobs'].values() if j['cond'] == cond))
    winner, steps = 'N', []
    for challenger in 'CBA':
        gain = cells[challenger]['median'] - cells[winner]['median']
        steps.append(dict(challenger=challenger, incumbent=winner, gain=gain, adopted=gain >= 2))
        if gain >= 2:
            winner = challenger
    save(RES / 'scorecard.json', dict(cells=cells, winner=winner, steps=steps, rows=rows))
    print(json.dumps(dict(cells=cells, winner=winner), ensure_ascii=False), flush=True)


if __name__ == '__main__':
    globals()[sys.argv[1]]()
