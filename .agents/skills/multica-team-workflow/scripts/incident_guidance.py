"""On-demand, fixed diagnostic advice; never probe, grant access, or replay a task."""
import argparse
from copy import deepcopy
import json


GUIDES = {
    "dependency-integrity": [
        "锁文件、依赖摘要和 Next 入口存在只证明缓存可匹配，不能证明包内文件完整。"
        "组件收集为 0 且回执为 module_resolution 时，先定位缺失模块，不重复整轮业务矩阵。",
        "在同一受管依赖目录和解释器中复核失败包的原生导入，区分版本不符、包内缺件和解析配置。"
        "先保留固定错误类别及包名；不要先修改 Vitest 配置或用更多分类重跑来代替依赖核对。",
        "核对当前锁中的确切版本与 integrity，并比较对应发行包和已安装文件。"
        "摘要匹配不能排除复制后的缺件；没有差异证据时不要宣称缓存损坏。",
        "修复沿用已有授权，先核对共享实例和其他租约。可在独立目录按原锁重建，"
        "或经授权补齐已验证的缺件；保留现有差异，不在活跃共享 node_modules 上直接重装。",
        "原生导入恢复只说明依赖恢复。随后以同业务 SHA 的完整受管入口复验后端、组件和浏览器，"
        "分别记录收集数、执行数及真实异常，上传回执。",
    ],
    "service-timeout": [
        "绑定原节点、业务 SHA、受管实例和运行包版本，先查已有阶段回执；无新证据不重复整轮 QA。"
        "Doki 本地实例优先用 doki_local_server.py diagnose 的公开读取探针，诊断前后核对实例身份。",
        "按启动、数据库、目录元数据、对象连接与正文、后端 HTTP、前端代理逐层缩小范围。"
        "目录 200 不能证明对象可读；锁或初始化故障须有就绪状态、线程或调用栈证据。",
        "同版对照应使用同对象、同语言和同路径，记录请求顺序、首部耗时及正文身份/哈希。"
        "串行请求可能预热共享缓存；首次 HTTP 请求不等于冷对象读取，缓存前提未知须明确标注。",
        "Shell 的代理实验不代表受管服务环境。核对实际启动器的环境过滤、客户端 trust_env 和"
        "大小写代理变量/NO_PROXY 优先级，仅输出是否配置、是否生效和验证结果，不读取或输出凭据。",
        "已有本地代理的隔离对照只用于验证假设。配置修改沿用原授权及仓库要求，限定项目和键，"
        "保留 TLS 校验并说明同实例其他 HTTPS 客户端的影响；不将单节点代理修复改成全局默认。"
        "需要重建实例时先核对其他租约，保留私有备份并回读新实例。",
        "公开读取或合成账号健康检查通过后，仍交原节点、原账号和原槽位完成完整业务验收，"
        "恢复测试前提并释放租约。保持原超时和断言；技术问题查证后再判断是否需要人工。",
    ],
    "qa-recovery": [
        "批量排障从当前平台状态开始，动作前重新核对目标单和已知 Run。并行维护可能已修复或关闭原单；"
        "不要以本机旧评论继续判断阻塞。检索先限源码和当前工单材料，历史缓存按需定点读取。",
        "先复用已有回执和只读诊断。原工单上的一次性唤醒、提及和评论也可能新增 Run；"
        "诊断前确认是否确需新的执行，避免重复唤醒和评论造成恢复条件变化。",
        "核对完整运行历史、来源与副作用。截断输出只支持局部结论，不能当作完整审计，"
        "也不能用摘要补成审计通过。管理员事实记录须注明 Codex 执行及未知范围，不能代签业务或安全批准。",
        "恢复前核原票、claim、账号/槽位、历史次数和所有活动 Run。使用 general_control.py 的"
        "处理记录、预览和校验码入口；拒绝时修复所列缺口，保留原记录，不能导入内部函数绕过门禁。",
        "新票、新 claim 和真实 Run 仅证明复验开始。最终核实 QA 结果、工单状态、票据消费、"
        "账号前提恢复和资源释放。环境健康与业务验收分别记录；无关修复避免中途改变受测 SHA，"
        "必要版本变更后重新绑定版本并补验。",
        "跟踪已知 Run 时优先读取状态或增量消息，等待有界且随活动调整；同一状态没有新证据时，"
        "不反复下载完整执行历史或重跑已通过的同版检查。新增失败先做能区分假设的最小复现。",
        "安装输出不是持续有效的绑定证明。并行同步后重新读取实际节点指令及不可变 release，"
        "比较已验代码摘要和业务 SHA；不修改旧 release，也不把其他维护者的结果记为自己的操作。",
    ],
    "metadata-capacity": [
        "读取原单、最近真实调度结果、失败字段及 metadata 字节数，核实是否为 8 KB 限制。"
        "prepared、退出码 0 和 dry-run 可交接均不能证明下一阶段已创建。",
        "交接 dry-run 的 metadata_forecast 按实际计划顺序估算中间写入峰值，"
        "用 first_over_limit 定位字段；最终大小较小不代表中间写入可完成。"
        "预测只是当前快照的只读估值，不回收字段、不授予恢复权限；无预测或 not_executed 不代表容量已修复。",
        "交接记录会与 mtw_next、mtw_consumed 短暂共存。保留当前票据、候选和全部验收证据；"
        "只按受管入口归档可证明过期的记录，先备份、核对无活动 Run，再写入并回读。",
        "返工清单只做有完整性校验的无损编码，先更新所有接单节点的读取器，再由新调度器转换。"
        "已压缩且无可安全归档字段时，记录具体容量缺口，不删减案例、不重放旧票、不反复唤醒。",
        "节点在线、排班允许、窗口在收尾及队列可推进分别核对；使用 work_window.py 的只读状态"
        "区分排班暂停和技术延后，drain.ready 仍可能带 deferred，不能称所有工单已完成，"
        "也不能仅因机器人空闲而恢复人工暂停。",
    ],
}


def guide(topic):
    if topic not in GUIDES:
        raise ValueError("Unknown incident topic")
    return dict(topic=topic, advisory_only=True, checks=deepcopy(GUIDES[topic]))


def for_case(packet, claim):
    """Select by exact structured facts, never by issue titles or arbitrary comments."""
    if packet.get("mode") == "retrospective":
        return {}
    facts = packet.get("facts") or {}
    topics = []
    tickets = [facts.get(key) for key in ("mtw_ticket", "mtw_consumed")]
    timeout = any(isinstance(ticket, str) and ticket
                  and facts.get("mtw_qa_retry_reason") == ticket + ":service_timeout" for ticket in tickets)
    if claim.get("role") == "qa" and (timeout or (claim.get("qa_restart") is True
                                                  and claim.get("qa_restart_reason") == "service_timeout")):
        topics.append("service-timeout")
    if claim.get("role") == "qa" and packet.get("cause") == "qa_resume_exhausted":
        topics.append("qa-recovery")
    return {"diagnostic_guidance": [guide(topic) for topic in topics]} if topics else {}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--topic", choices=sorted(GUIDES), required=True)
    args = parser.parse_args(argv)
    print(json.dumps(guide(args.topic), ensure_ascii=False, separators=(",", ":")))


if __name__ == "__main__":
    main()
