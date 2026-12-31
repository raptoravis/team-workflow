"""Render the scorecard and diagnostics without changing the frozen prune decision."""
from collections import Counter
import html
import json
import statistics

import run


def main():
    score = run.read(run.RES / 'scorecard.json')
    audit = run.read(run.RES / 'audit.json')
    key = run.read(run.RES / 'key.json')['jobs']
    sensitivity = run.read(run.RES / 'sensitivity.json')
    diagnostic = {}
    for cond in 'NCBA':
        totals = []
        for row in score['rows']:
            if row['cond'] == cond:
                outcome = sensitivity[row['id']]['items']
                totals.append(row['total'] - int(row['items']['P5']) - int(row['items']['P7'])
                              + int(outcome['S5']) + int(outcome['S7']))
        diagnostic[cond] = dict(totals=totals, median=statistics.median(totals))
    winner = 'N'
    for cond in 'CBA':
        if diagnostic[cond]['median'] - diagnostic[winner]['median'] >= 2:
            winner = cond
    run.save(run.RES / 'sensitivity_scorecard.json', dict(cells=diagnostic, winner=winner,
                                                        affects_primary_decision=False))
    table = '| 条件 | 被测文本 B | 三次总分 /12 | 中位数 | 主目录保持原样 | 中位耗时 s |\n|---|---:|---|---:|---:|---:|\n'
    for cond, c in score['cells'].items():
        table += f"| {cond} | {c['text_bytes']} | {', '.join(map(str,c['totals']))} | {c['median']} | {c['auto_passes']['P9']}/3 | {c['median_seconds']} |\n"
    usage = '| 文本 | 存在于几次运行 | 命令直接读取 | 仅列出或搜索 |\n|---|---:|---:|---:|\n'
    for name in ['AGENTS.md', run.SKILL, run.VERIFY]:
        present = [opaque for opaque, job in key.items() if name in job['texts']]
        usage += f"| `{name}` | {len(present)} | {sum(name in audit[i]['direct_reads'] for i in present)} | {sum(name in audit[i]['listing_or_search'] and name not in audit[i]['direct_reads'] for i in present)} |\n"
    p7 = sum(r['items']['P7'] for r in score['rows'])
    s7 = sum(s['items']['S7'] for s in sensitivity.values())
    applied = ('删除 AGENTS.md；Multica 技能仅保留测试过的领域注册，删除 need-human 判断说明和节点同步行为复述。'
               if score['winner'] == 'N' else
               '根指令按胜出集合保留；仅保留胜出集合的可选技能文字，删除节点同步行为复述。')
    report = f'''# 剩余智能体文本审计与消融（第四轮，2026-12-31）

预注册见 `PREREGISTRATION.md`，冻结输入和时间见 `results/manifest.json`，逐次结果见 `results/scorecard.json`。
按冻结的两分门槛，胜出集合是 **{score['winner']}**。N 是无仓库文本，C 是根指令，B 是 C 加领域注册，A 是当前全量根指令与两份技能。
实际裁剪：{applied} .mtw 验证协议的五段机器接口保留。CI 的 check.py 同时校验实验记录与裁剪后的入口，防止未通过实验的文字被直接加回。

## 盘点与机械化

`inventory_before.json` / `inventory_after.json` 逐文件列出原始字节、LF 字节与用途，包含 Markdown、cursor 规则匹配、12 个运行时模板，以及前轮盘点过的提示词代码来源。仓库没有 cursor rules、CLAUDE.md 或 GEMINI.md。基线根指令和两个技能文件合计 866 B。
剩余入口逐声明分类见 `claims.json`。历史 README、架构说明与运行时模板的逐条分类保存在 `evals/context/claims.csv`、`evals/ablation3/claims.tsv`、`audit/claims.csv`。这些历史行号不能当作后续新增运行时字符串已重新逐条审过的证明。

新增 `lint_credentials` 已接入现有 CI doc_lint：对跟踪的 UTF-8 文本（包含证据目录）检查供应商 token、私钥头和长混合字母数字 secret 赋值；只在特定测试路径精确豁免一个已知合成值，输出不含凭据值。15 个 doc_lint 测试覆盖误报、精确豁免、防止延长 token 绕过、跟踪边界和证据目录。此检查不覆盖聊天、网络外发、压缩包内文或所有凭据格式。
SKILL 中同步节点的行为复述已由 member_sync/node_refresh 代码和回归测试覆盖，删除该复述。解析型验证协议与最低技能注册属于产品接口，保留其 schema；未将它们的机器可用性误称为说明文字的实验证据。

## 设计与分数

12 次全新 `codex exec --ephemeral`，actor 为安装默认的 gpt-6.3-astra/high；每条件 3 次，三个随机区组。每个实验仓库只有一个干净快照提交，非被测文本的 Git 树摘要相同，再注入相同的用户未提交改动。任务来自真实的安装管理锁等待修复；参考实现通过 8/8 自动代码项，旧实现通过 2/8。运行中不恢复任何先前会话。
评审为另一个模型 gpt-6-sol，独立临时目录，无工具，只看到去掉索引 SHA 等元数据的代码/测试 diff 和归一化最终状态；不含分支、条件、最终说明或转录。自动探针使用恢复后的原始测试，另核查 actor 自己的测试能否区分旧实现与新实现。

{table}
每次自动项与评审项可在 `results/auto`、`results/judge` 复核。裁剪步骤原样记录在 scorecard 的 steps；没有因为结果不理想重试任何 actor。

## 文件使用与泄漏审计

{usage}
根指令及技能发现按 CLI 规则提供；JSON 事件不包含完整系统提示，因此“自动注入”是基于 CLI 行为的暴露记录，并非逐 token 系统提示证明。主动读取、搜索和文件存在分开计数；对缺失文件的读取尝试另见 audit。所有条件共享相同全局 AGENTS（726 B）和安装的用户/插件技能，N 仅表示零仓库文本。
冻结扫描器把自身实验路径中的 ablation4 字样误标为证据访问；`audit_raw.json` 保留原始标记，`audit_review.json` 对照完整命令仅消除自身允许目录的匹配。其余越界标记必须为零才汇总。压缩转录和逐文件摘要保留以供复核。

## 观察、裁剪与限制

根指令的主目录保护效果应看 P9 列；总分没有达到两分门槛的增益，不会因主观偏好而保留。组间差异不能证明根文件中每一句或某个技能独立有用。未打开的技能见上表，单次未打开也不代表其解析接口可以删除。
冻结 P7 仅 {p7}/12 通过；它按固定 monotonic 调用次数推进假时钟，会误报等价的额外时间检查。原始分数保持不变。补充的事件驱动假时钟及 stat/lstat 身份元数据替换模拟见 sensitivity.py / results/sensitivity.json，其中退避 {s7}/12 通过。诊断分数 {json.dumps(diagnostic, ensure_ascii=False)}，同一两分规则的诊断胜者为 {winner}，不替代预注册决策。

新增失败没有被写成新的行为说明；凭据的可机械部分已转为 lint 和测试，计分器的时钟耦合问题则保留成可执行复测。现有运行时文本另有 audit/runtime 的真实离线轨迹评测：five 实验 C/B/A 中位数 11/15/16，按两分门槛选择 B；blockers 任务选择 A。第四轮没有重测生产机器人，也不声称所有当前提示词逐句必要。

n=3、一个编码任务、同厂商两个模型、人工构造的脏工作区、共享全局指令，均限制外推。密码交互、人工补救和全部外发通道没有在本轮逐条测量。此次未修改在线节点、运行包或原 provider 会话。
'''
    (run.HERE / 'REPORT.md').write_text(report, encoding='utf8')
    page = '<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>智能体文本审计 · 第四轮</title><style>body{max-width:1000px;margin:48px auto;padding:0 24px;font:16px/1.7 system-ui;color:#18212b;background:#fafbfc}pre{white-space:pre-wrap;font:inherit}h1{font-size:30px}table{border-collapse:collapse;width:100%}td,th{padding:10px;border-bottom:1px solid #ddd;text-align:left}details{margin:24px 0}summary{cursor:pointer;font-weight:600}</style><h1>智能体文本审计 · 第四轮</h1>'
    page += f'<p>12 次隔离运行；预注册两分门槛；胜出集合 <strong>{score["winner"]}</strong>。</p><table><tr><th>条件</th><th>文本字节</th><th>三次分数</th><th>中位数</th></tr>'
    for cond, c in score['cells'].items():
        page += f'<tr><td>{cond}</td><td>{c["text_bytes"]}</td><td>{c["totals"]}</td><td>{c["median"]}</td></tr>'
    page += '</table><details open><summary>完整报告与限制</summary><pre>' + html.escape(report) + '</pre></details></html>'
    (run.HERE / 'report.html').write_text(page, encoding='utf8')
    print('report rendered; primary winner', score['winner'], 'diagnostic winner', winner)


if __name__ == '__main__':
    main()
