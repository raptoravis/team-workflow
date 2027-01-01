"""Authorize only DOKI-321's active verifier to inspect its original save."""
import json
import os
from pathlib import Path
import sys

from dispatch_runtime import verify_worker_claim
import doki_local_server as server
from native_contract import parse_candidate, scope_digest
import multica_api as api
from project_rsi import obj, require
from issue_workspace import validate_record, workspace_policy
from project_rsi_worktrees import git
from isolated_qa import (versions, DOKI_321_ISSUE as ISSUE, DOKI_321_TREE as TREE, DOKI_321_TITLE as TITLE,
                         DOKI_321_SAVE_SLOT, DOKI_321_SLOT)
from project_policy import LIVE_DOKI


def authorize(issue, run, repo, sha):
    home = server.installed_home(__file__)
    state = server._home_state()
    require(home and state and issue == ISSUE and not os.getenv('MTW_DOKI_QA_ORIGIN')
            and not os.getenv('MTW_DOKI_LOCAL_SERVER_DIR'), '需要本机受管原存档复查')
    api.workspace_id.set(state['workspace'])
    api.profile.set(state.get('profile') or None)
    item, meta, claim, _, _ = verify_worker_claim(
        api.cli, issue, roles=('verify',), stage='mtw:verify:stage-1',
        workspace=state['workspace'], project=state['project'], scope=scope_digest(state),
        forbid_result=True, expected_run_id=run)
    candidate = parse_candidate(meta.get('mtw_candidate'))
    require(claim['agent'] in state['verify'] and candidate and candidate['tree'] == TREE
            and meta.get('mtw_review_input') == meta.get('mtw_reviewed') == claim.get('input')
            and str(claim.get('input')).endswith(':' + candidate['raw'])
            and not any(k in meta for k in ('mtw_pr', 'mtw_merged', 'mtw_delivery', 'mtw_human_action')),
            '原候选或审查身份变化')
    root = Path(repo).resolve()
    require(root == Path(state['repo_dir']).resolve() and (state['repository'], state['branch']) == LIVE_DOKI, '仓库范围变化')
    version = versions(root)
    require(version.get('mode') == 'local' and version['deployed_sha'] == sha, '部署版本变化')
    common = git(root, 'rev-parse', '--path-format=absolute', '--git-common-dir')
    binding = api.load(home / 'project-rsi-binding.json')
    record = obj(meta.get('mtw_issue_workspace'))
    path = validate_record(record, workspace_policy(root, state, common), issue,
                           binding['daemon'], identifier=item['identifier'])
    require(git(path, 'write-tree') == TREE and not git(path, 'diff', '--name-only', '--'),
            '候选工作树变化')
    return dict(slot=DOKI_321_SLOT, saveSlot=DOKI_321_SAVE_SLOT, title=TITLE, tree=TREE)


if __name__ == '__main__':
    try:
        print(json.dumps(authorize(*sys.argv[1:])))
    except Exception:
        sys.exit('原存档核查身份不能确认')
