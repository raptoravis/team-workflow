"""Controller-owned local Git transactions. Remote publication has a separate gate."""
import hashlib
import json
from pathlib import Path
import re
import subprocess

from resources import save
from setup_workflow import repository_id

SKILL = Path('.agents/skills/multica-team-workflow')
RECORD = 'workflow-worktree.json'


class SourceNotReady(ValueError):
    """A temporary source-checkout condition; no worktree has been created."""


def require(ok, message):
    if not ok:
        raise ValueError(message)


def git(repo, *args):
    return subprocess.check_output(['git', '--no-replace-objects', '--no-optional-locks', '-C', str(repo), *args], stdin=subprocess.DEVNULL,
                                   stderr=subprocess.PIPE, timeout=120).decode('utf-8').strip()


def primary(source):
    source = Path(source)
    common = Path(git(source, 'rev-parse', '--path-format=absolute', '--git-common-dir')).resolve()
    repo = common.parent
    require(common.name == '.git' and (repo / SKILL).is_dir(), '需要 team-workflow 主仓库')
    require(repository_id(repo) == 'github.com/raptoravis/team-workflow',
            'RSI 只能创建 team-workflow 修复工作树')
    return repo


def candidate(root):
    return root / 'workflow' / SKILL if (root / RECORD).is_file() else root / 'candidate'


def prepare(binding, root):
    """The signed administrator option is separate from business-repository Git grants."""
    require(binding.get('repair_worktrees') is True, '未授权工作流修复的本地提交和合并')
    repo = primary(binding['source'])
    if git(repo, 'status', '--porcelain'):
        raise SourceNotReady('workflow_source_dirty')
    if git(repo, 'branch', '--show-current') != 'main':
        raise SourceNotReady('workflow_source_not_main')
    base = git(repo, 'rev-parse', 'main')
    require(re.fullmatch('[a-f0-9]{32}', root.name), '案例编号无效')
    path = root / 'workflow'
    require(path.resolve() == path and not path.exists(), '案例 worktree 已存在或重定向')
    branch = 'mtw-rsi/' + root.name
    record = dict(repo=str(repo), path=str(path), branch=branch, base=base, state='creating')
    save(root / RECORD, record)
    git(repo, 'worktree', 'add', '-b', branch, str(path), base)
    record['state'] = 'ready'
    save(root / RECORD, record)
    return candidate(root)


def inspect(root):
    record = json.loads((root / RECORD).read_text(encoding='utf-8'))
    repo, path = Path(record['repo']), Path(record['path'])
    require(path == root / 'workflow' and path.resolve() == path, '案例 worktree 路径变化')
    require(primary(path / SKILL) == repo and git(path, 'branch', '--show-current') == record['branch'],
            '案例 worktree 归属变化')
    require(record['branch'] == 'mtw-rsi/' + root.name, '案例分支变化')
    return record, repo, path


def content_hashes(changed):
    # Checkout files can use CRLF while the Git index stores LF.
    return {p: hashlib.sha256(body.replace(b'\r\n', b'\n')).hexdigest() for p, body in changed.items()}


def verify_delta(repo, base, tree, expected):
    """Check the actual Git objects, including mode changes and unexpected paths."""
    paths = {(SKILL / name).as_posix(): digest for name, digest in expected.items()}
    names = git(repo, 'diff', '--no-renames', '--name-only', '-z', base, tree, '--').split('\0')
    require(paths and set(names[:-1]) == set(paths) and names[-1] == '', '提交包含未验证的改动')
    for path, digest in paths.items():
        entry = git(repo, 'ls-tree', tree, '--', path)
        require(entry.startswith('100644 blob ') and entry.endswith('\t' + path), '补丁不是普通文件')
        body = subprocess.check_output(['git', '--no-replace-objects', '-C', str(repo), 'cat-file',
                                        'blob', tree + ':' + path], stdin=subprocess.DEVNULL,
                                       stderr=subprocess.PIPE, timeout=30)
        require(content_hashes({path: body})[path] == digest, '提交内容与独立验证不符')


def publish(root, changed, identifier, authorize):
    """Only independently verified paths enter the commit; a moved main requests revalidation."""
    record, repo, path = inspect(root)
    receipt_file = root / 'git-publication.json'
    receipt = json.loads(receipt_file.read_text()) if receipt_file.exists() else {}
    require(not git(repo, 'status', '--porcelain') and git(repo, 'branch', '--show-current') == 'main',
            'team-workflow 主检出已变化')
    hashes = content_hashes(changed)
    if receipt.get('commit'):
        commit = receipt['commit']
        require(git(path, 'rev-list', '--parents', '-1', commit).split() == [commit, record['base']],
                '已验证提交的父版本不符')
        verify_delta(path, record['base'], commit, hashes)
        require(git(path, 'rev-parse', 'HEAD') == commit and not git(path, 'status', '--porcelain'),
                '已验证提交之后出现修改')
        if git(repo, 'rev-parse', 'main') == commit:
            receipt['merged'] = True
            save(receipt_file, receipt)
            return receipt
    else:
        require(git(path, 'rev-parse', 'HEAD') == record['base'], '模型不得提交案例分支')
        require(not git(path, 'diff', '--cached', '--name-only') and not git(path, 'ls-files', '-u'),
                '模型不得暂存或合并')
        expected = {str(SKILL / rel).replace('\\', '/') for rel in changed}
        tracked = set(git(path, 'diff', '--name-only').splitlines())
        new = set(git(path, 'ls-files', '--others', '--exclude-standard').splitlines())
        require(tracked | new == expected, '案例含未经验证的文件')
        require(git(repo, 'rev-parse', 'main') == record['base'], 'main 已推进，需重新验证修复')
        authorize()
        git(path, 'add', '--', *sorted(expected))
        git(path, 'diff', '--cached', '--check')
        tree = git(path, 'write-tree')
        verify_delta(path, record['base'], tree, hashes)
        authorize()
        git(path, 'commit', '-m', f'fix({identifier}): RSI 自动修复异常流转')
        commit = git(path, 'rev-parse', 'HEAD')
        require(git(path, 'rev-parse', 'HEAD^{tree}') == tree
                and git(path, 'rev-list', '--parents', '-1', commit).split() == [commit, record['base']],
                '提交期间暂存内容或父版本变化')
        receipt = dict(commit=commit, base=record['base'], branch=record['branch'], merged=False)
        save(receipt_file, receipt)
    require(git(repo, 'rev-parse', 'main') == record['base'], 'main 已推进，保留已验证提交待复查')
    authorize()
    require(git(path, 'rev-parse', 'HEAD') == commit and not git(path, 'status', '--porcelain'),
            '合入前案例分支变化')
    git(repo, 'merge', '--ff-only', commit)
    require(git(repo, 'rev-parse', 'main') == commit, 'main 合并回读失败')
    receipt['merged'] = True
    save(receipt_file, receipt)
    return receipt


def cleanup(root):
    """Called after immutable deployment. Keep reports and all unfinished/dirty worktrees."""
    receipt_file = root / 'git-publication.json'
    receipt = json.loads(receipt_file.read_text())
    require(receipt.get('merged'), '未合并的修复不得清理')
    record = json.loads((root / RECORD).read_text())
    repo, path = Path(record['repo']), root / 'workflow'
    if path.exists():
        inspect(root)
        require(not git(path, 'status', '--porcelain', '--untracked-files=all'), '修复目录有新增修改')
        require_known_caches(path)
        git(repo, 'merge-base', '--is-ancestor', receipt['commit'], 'main')
        git(repo, 'worktree', 'remove', '--', str(path))
    # A prior partial cleanup may already have deleted the branch.
    if git(repo, 'branch', '--list', record['branch']):
        require(git(repo, 'rev-parse', record['branch']) == receipt['commit'], '修复分支已被其他任务修改')
        git(repo, 'branch', '-d', '--', record['branch'])
    receipt['cleaned'] = True
    save(receipt_file, receipt)


def require_known_caches(path):
    ignored = git(path, 'ls-files', '--others', '--ignored', '--exclude-standard').splitlines()
    require(all(any(part in {'__pycache__', '.pytest_cache', '.mypy_cache', '.ruff_cache'}
                    for part in Path(name).parts) for name in ignored), '保留未知忽略文件，禁止清理')


def cleanup_unused(root):
    if not (root / RECORD).is_file() or (root / 'git-publication.json').exists():
        return
    record = json.loads((root / RECORD).read_text())
    path = root / 'workflow'
    if not path.exists():
        return
    _, repo, path = inspect(root)
    if git(path, 'status', '--porcelain', '--untracked-files=all') or git(path, 'rev-parse', 'HEAD') != record['base']:
        return  # Preserve partial work; diagnosis alone never discards a patch.
    require_known_caches(path)
    git(repo, 'merge-base', '--is-ancestor', record['base'], 'main')
    git(repo, 'worktree', 'remove', '--', str(path))
    git(repo, 'branch', '-d', '--', record['branch'])
    record['state'] = 'cleaned_unused'
    save(root / RECORD, record)
