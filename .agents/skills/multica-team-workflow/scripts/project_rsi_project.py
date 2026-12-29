"""RSI business repairs use the original Issue worktree and the original delivery pipeline."""
import hashlib
import json
from pathlib import Path
import re

from issue_workspace import validate_record, workspace_policy
from native_contract import RUN_TERMINAL, scope_digest
from setup_workflow import repository_id
from project_rsi import human_decision, obj, require, scoped
from project_rsi_worktrees import git

HOLD = 'mtw_rsi_project_repair'
PROTECTED = {'mtw_pr', 'mtw_merged', 'mtw_delivery', 'mtw_published', 'mtw_merge_request',
             'mtw_candidate', 'mtw_native_handoff', 'mtw_intake_requests'}


def pending(item, scope):
    meta = item.get('metadata') or {}
    hold = obj(meta.get(HOLD))
    # Only the scanner clears a hold after the real RSI Run terminates. Time alone
    # cannot permit a new Dev Run to overwrite a still-running RSI worker.
    return bool(hold.get('scope') == scope == meta.get('mtw_native_scope')
                and hold.get('issue') == item['id'] and hold.get('ticket') == meta.get('mtw_ticket')
                and re.fullmatch('[a-f0-9]{32}', str(hold.get('case', ''))))


def workspace(state, binding, item, api):
    require(binding.get('project_repairs') is True and scoped(item, state), '未授权目标仓库修复')
    m = item.get('metadata') or {}
    claim = obj(m.get('mtw_native_claim'))
    require(not human_decision(m) and not PROTECTED.intersection(m) and not item.get('blocked_count')
            and not claim.get('stage') and claim.get('role') in {'dev', 'testcase', 'scan'}
            and m.get('mtw_ticket') and claim.get('run_id')
            and m.get('mtw_ticket') == m.get('mtw_consumed') == claim.get('ticket'),
            '原单仍有交接、交付、依赖或人工决策')
    require(not (item.get('assignee_type') == 'member' and item.get('assignee_id')
                 and item['assignee_id'] != state.get('tech_lead', state['owner'])), '原单已由其他成员认领')
    runs = api('issue', 'runs', item['id'])
    require(runs and all(r.get('status') in RUN_TERMINAL for r in runs), '原工单仍有在途 Run，继续诊断等待')
    record = obj(m.get('mtw_issue_workspace'))
    runtime = [r for r in api('runtime', 'list') if r.get('id') == record.get('dev_runtime_id')]
    require(len(runtime) == 1 and runtime[0].get('owner_id') == state['owner']
            and runtime[0].get('daemon_id') == binding['daemon'], '工单工作树不属于本机受管运行身份')
    repo = Path(state['repo_dir']).resolve()
    common = git(repo, 'rev-parse', '--path-format=absolute', '--git-common-dir')
    policy = workspace_policy(repo, state, common)
    path = validate_record(record, policy, item['id'], binding['daemon'], identifier=item['identifier'])
    require(record['state'] == 'ready' and path.is_dir() and path.resolve() == path, '原工单 worktree 未就绪')
    require(git(path, 'branch', '--show-current') == record['branch']
            and Path(git(path, 'rev-parse', '--path-format=absolute', '--git-common-dir')).resolve() == Path(common).resolve(),
            '原工单 worktree 的分支或仓库变化')
    require(repository_id(path) == state["repository"], "目标仓库身份变化")
    return path, record


def index_digest(path):
    return hashlib.sha256(git(path, 'ls-files', '--stage', '-z').encode()).hexdigest()


def hashes(path):
    names = set(git(path, 'diff', '--name-only', 'HEAD').splitlines())
    names.update(git(path, 'ls-files', '--others', '--exclude-standard').splitlines())
    result = {}
    for name in sorted(names):
        rel = Path(name)
        require(not rel.is_absolute() and '..' not in rel.parts and not any(
            part.startswith('.') or part in {'AGENTS.md', 'node_modules'} for part in rel.parts)
            and rel.suffix.lower() not in {'.pem', '.key', '.p12', '.pfx'}
            and not re.search(r'(?:secret|credential|token)', rel.name, re.I),
            'RSI 不读取或修改凭据、交付设置和工作区规则')
        file = path / rel
        require(file.is_file() and file.resolve() == file, 'RSI 业务修复不得删除或重定向文件')
        result[name] = hashlib.sha256(file.read_bytes().replace(b'\r\n', b'\n')).hexdigest()
    return result


def reserve(state, binding, item, key, api, authorize, persist):
    path, record = workspace(state, binding, item, api)
    value = dict(scope=scope_digest(state), issue=item['id'], ticket=item['metadata']['mtw_ticket'], case=key)
    require(not item['metadata'].get(HOLD), '已有 RSI 业务修复预约')
    before = dict(path=str(path), record=record, ticket=value['ticket'], head=git(path, 'rev-parse', 'HEAD'),
                  index=index_digest(path), hashes=hashes(path))
    persist(before)
    authorize()
    api('issue', 'metadata', 'set', item['id'], '--key', HOLD, '--type', 'string',
        '--value', json.dumps(value, separators=(',', ':')))
    fresh = api('issue', 'get', item['id'])
    require(obj(fresh['metadata'].get(HOLD)) == value, 'RSI 预约回读失败')
    try:
        workspace(state, binding, fresh, api)  # Reject a Dev Run racing the reservation.
    except Exception:
        if obj(api('issue', 'get', item['id'])['metadata'].get(HOLD)) == value:
            authorize()
            api('issue', 'metadata', 'delete', item['id'], '--key', HOLD)
        raise
    return before


def inspect(state, binding, case, key, api):
    item = api('issue', 'get', case['issue'])
    path, record = workspace(state, binding, item, api)
    original = case['packet']['project_worktree']
    require(item['metadata'].get('mtw_ticket') == original['ticket'] and pending(item, scope_digest(state))
            and str(path) == original['path'] and record == original['record']
            and git(path, 'rev-parse', 'HEAD') == original['head']
            and index_digest(path) == original['index']
            and obj(item['metadata'].get(HOLD)).get('case') == key,
            'RSI 修复期间工单工作树、暂存区或预约变化')
    current = hashes(path)
    changed = []
    for name, digest in current.items():
        before = original['hashes'].get(name)
        if before is None:
            import subprocess
            r = subprocess.run(['git', '-C', str(path), 'show', original['head'] + ':' + name],
                               capture_output=True, timeout=30)
            before = hashlib.sha256(r.stdout.replace(b'\r\n', b'\n')).hexdigest() if not r.returncode else None
        if before != digest:
            changed.append(name)
    require(set(original['hashes']) <= set(current), '不得移除或还原原工单已有改动')
    return item, path, changed


def apply_proposal(root, path, authorize):
    """Apply declarative text edits in the original worktree, with per-file compare-and-swap."""
    from project_rsi_cases import replace_bytes
    from resources import save
    proposal = root / 'project-patch.json'
    require(proposal.is_file() and proposal.resolve() == proposal and proposal.stat().st_size <= 2_000_000,
            '业务补丁缺失、重定向或超限')
    rows = json.loads(proposal.read_text(encoding='utf-8-sig'))
    require(isinstance(rows, list) and 1 <= len(rows) <= 12, '业务补丁必须是有界文件列表')
    edits = {}
    for row in rows:
        require(isinstance(row, dict) and set(row) == {'path', 'before_sha256', 'content'}
                and isinstance(row['path'], str) and isinstance(row['content'], str), '业务补丁格式无效')
        name = row['path'];rel = Path(name);target = path / rel
        require(not rel.is_absolute() and rel.as_posix() == name and not any(ord(c) < 32 or c in ':\\' for c in name)
                and '..' not in rel.parts and target.resolve() == target
                and path in target.parents and name not in edits
                and not any(part.startswith('.') or part in {'AGENTS.md', 'node_modules'} for part in rel.parts)
                and rel.suffix.lower() not in {'.pem', '.key', '.p12', '.pfx'}
                and not re.search(r'(?:secret|credential|token)', rel.name, re.I), '业务补丁路径越界或受保护')
        body = row['content'].encode('utf-8')
        require(len(body) <= 250_000, '业务补丁文件超限')
        expected = row['before_sha256']
        require(expected is None or isinstance(expected, str) and re.fullmatch('[a-f0-9]{64}', expected), '缺少原文件哈希')
        current = target.read_bytes() if target.is_file() else None
        actual = hashlib.sha256(current).hexdigest() if current is not None else None
        digest = hashlib.sha256(body).hexdigest()
        require(actual == expected or actual == digest, '业务文件已被并发修改，需重新诊断')
        if name.endswith('.py'):
            compile(body, name, 'exec')
        edits[name] = (target, body, current, actual, digest)
    require(any(re.search(r'(?:^|/)(?:tests?|__tests__)/|(?:^|/)test_|\.test\.', name) for name in edits),
            '业务修复必须包含回归测试')
    authorize()
    applied = []
    try:
        for name, (target, body, before, actual, digest) in edits.items():
            live = hashlib.sha256(target.read_bytes()).hexdigest() if target.is_file() else None
            require(live in {actual, digest}, '写入前业务文件变化')
            if live == digest:
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            replace_bytes(target, body)
            applied.append(name)
    except Exception:
        for name in reversed(applied):
            target, body, before, _, digest = edits[name]
            if target.is_file() and hashlib.sha256(target.read_bytes()).hexdigest() == digest:
                if before is None:
                    target.unlink()
                else:
                    replace_bytes(target, before)
        raise
    save(root / 'project-patch-receipt.json', dict(files={n: e[-1] for n,e in edits.items()},
                                                 status='awaiting_original_pipeline'))


def handoff(home, state, binding, case, key, api, authorize):
    """Static validation is preliminary; original Dev/Review/Verify perform acceptance."""
    from project_rsi import control, reopen
    from rsi_queue import held
    from general_control import unblock_plan
    from general_quality import labels
    from project_rsi_cases import JOURNAL, journal_with_case, case_dir
    from resources import save
    from datetime import datetime, timezone
    if case.get('project_retest_queued'):
        return
    item, path, _ = inspect(state, binding, case, key, api)
    apply_proposal(case_dir(home, key), path, authorize)
    item, path, changed = inspect(state, binding, case, key, api)
    require(changed and any(re.search(r'(?:^|/)(?:tests?|__tests__)/|(?:^|/)test_|\.test\.', p) for p in changed),
            '目标仓库修复须保留可复验的回归测试')
    git(path, 'diff', '--check')
    case['project_patch_ready'] = True
    save(home / JOURNAL, journal_with_case(home, state, key, case))
    require(not control(state, api, datetime.now(timezone.utc), drain_ids=[item["id"]])[1], '项目仍在暂停或保护中')
    if held(item):
        def probe():
            authorize()
            require(not control(state, api, datetime.now(timezone.utc), drain_ids=[item["id"]])[1], '恢复期间项目保护状态变化')
            fresh, _, _ = inspect(state, binding, case, key, api)
            return unblock_plan(state, api, fresh, state['embedded']['dispatcher_agent'], None, rsi=True)
        plan = probe()
        case['project_resume_intent'] = True
        save(home / JOURNAL, journal_with_case(home, state, key, case))
        reopen(state, api, plan, probe)
    else:
        require(item['status'] == 'todo' and not item.get('assignee_id'), '原单尚未回到原开发队列')
    case.setdefault('applied_at', datetime.now(timezone.utc).isoformat())
    case.update(status='diagnosed', application='project_retest_queued', project_retest_queued=True,
                resumed=True, project_changed_files=changed)


def release(state, data, runs, api, authorize, *, binding=None):
    terminal = {r['id'] for r in runs if r['status'] in RUN_TERMINAL}
    for key, case in data['cases'].items():
        if not (case.get('project_reservation') or case.get('packet', {}).get('project_worktree')) or not (
                case.get('analysis_run') in terminal or (not case.get('analysis_run') and case.get('status') == 'failed'
                and all(r['status'] in RUN_TERMINAL for r in runs))):
            continue
        item = api('issue', 'get', case['issue'])
        if not scoped(item, state):
            continue
        if (case.get('project_patch_ready') and not case.get('project_retest_queued')
                and case.get('status') == 'waiting' and not human_decision(item.get('metadata') or {})
                and (binding is None or binding.get('project_repairs') is True)):
            continue
        if obj((item.get('metadata') or {}).get(HOLD)).get('case') == key:
            authorize()
            api('issue', 'metadata', 'delete', item['id'], '--key', HOLD)
