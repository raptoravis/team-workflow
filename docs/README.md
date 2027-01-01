# MTW 使用文档

这些页面面向安装者、成员和日常维护者。先看[仓库首页](../README.md)，再按任务阅读：

- [安装与更新](setup.md)：首次安装、成员接入、预览、更新及卸载。
- [自托管服务器更新与成员接入](yunxing-onboarding.md)：服务端升级、Multica Desktop、CLI profile 与 MTW 成员节点。
- [工单流程](workflow.md)：签收、派发、审查、独立验收与交付证据。
- [日常运行](operations.md)：排班、巡检、暂停、QA 运行包修复、原单恢复与清理。
- [RSI 指南](rsi-guide.md)：项目内修复与独立自我演进环境。

这些页面按现行 `multica-team-workflow` 技能包整理。2026 年 12 月之前的 `docs/zh_CN/` 与 `docs/en_US/` 讲的是已经移除的 Starter 模板和旧平台壳，历史内容仍在 Git 中，但不应按旧命令直接运行。

根 README 和上述指南是给人阅读的产品文档。`tools/doc_lint.py` 在 CI 中要求它们存在且不是空壳；精简智能体上下文不能作为删除这些页面的理由。新增重要的人类指南时，也应加入 `REQUIRED_HUMAN_DOCS` 并从本页提供入口。
