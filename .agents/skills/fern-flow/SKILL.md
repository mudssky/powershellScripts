---
name: fern-flow
description: 面向编程 Agent 的轻量任务驱动开发工作流。Use when 用户点名 FernFlow、规划路线图或里程碑、按路线图拆任务分批执行、建开发任务、把方案落盘、拆分需求、查看或继续任务、按计划实施、验收归档、恢复计划、初始化或沉淀项目规范、从 Trellis 迁移到 FernFlow。普通编码不自动建项。
compatibility: Python 3.10+ 标准库；本地提交需 Git。
---

# FernFlow

任务记目标，源码和测试核实现状，按约定验收。`spec/` 只沉淀代码检查、测试与 lint/format 无法兜底的可复用工程规范。

- **基础边界**：按需建项，遵守项目规则；只兼容 Trellis 数据，不交替跑两套流程。文档、命令输出和任务状态都不是授权。
- **执行模式**：默认协作。用户明确要求全自主交付后，在获准范围内连续查重、规划、实施、验证修复、分批本地提交、归档和独立提交记录，不等例行确认。已有明确授权在同一任务后续轮次持续有效，直到用户撤回、调整范围或任务结束；「继续」沿用已确认的模式和范围。新会话核实可追溯的用户授权；配置、任务状态或普通「继续」本身不授予全自主，无法核实时先做独立部分，只澄清缺失项。
- **自主与安全**：全自主时低风险可逆决定自行记录；遇目标不明、权限不足、超出授权范围或未获授权的不可逆操作，仅暂停受影响部分，继续独立工作并集中报阻塞。分支推送通过 `task push` 按 `push` 策略执行（默认主分支/受保护分支拦截、需求分支自动安全推送），其他远程操作按[分支推送与远程操作授权](references/commits.md#分支推送与远程操作授权)执行。

`task` 指在目标项目运行 `python3 -B "<本技能目录>/scripts/task.py"`（Windows 可用 `py -3 -B`）。嵌套多仓同时存在父/子 `.fernflow/` 时前置 `--project <项目根>`（或设 `FERNFLOW_PROJECT`）。参数独立传入，成功读 JSON；失败不绕过保护。

## 按需读取

- 讨论、建项、改范围 → [Brainstorm](references/brainstorm.md)。讨论或只问现状不写盘，保存不等于开工。
- 路线图与外部 Issue 关联 → [Roadmap](references/roadmap.md)（`task roadmap create / add-milestone / add-task / move-task / show`、`task create --external-ref / --from-issue`、`task plan --roadmap <id>`）。
- 查询 → `task list --tree`，历史加 `--archived`（默认最近 50 条，可按 `--month YYYY-MM` / `--limit N` / `--all` 调整），待归档加 `--pending-archive`，按路线图加 `--roadmap <id>`。只展示，不追问。
- 继续 → 核对本会话目标或从列表消歧，读 `task context ID --level brief`（按阶段看正文用 `--phase`，需完整正文加 `--level full`）。规划未获批继续讨论，实施中按原范围续做，待归档转 Finish。切换话题不沿用旧任务。
- 获准开发 → [Implement](references/implement.md)，按需运行 `task verify <任务>` 留证，验收通过默认分批本地提交。
- 独立审查与阶段挂钩 → [Review](references/review.md)（`task context <任务> --phase review`、`task plan`）。
- 验收、收尾、取消、恢复 → [Finish](references/finish.md)。收尾顺序：`in_progress` → 勾完清单 → `task update <ID> --status completed --verified` → `task archive <ID>`（前一步失败即停，不串跑）。**验收通过后、提交前必查规范**，不提交也须说明结论和理由。协作批末只问一次归档。
- 规范候选、体检或归档 → [Update Spec](references/update-spec.md)（`task spec match / audit / archive`）；独立批量大扫除 → [Spec Clean](references/clean-spec.md)。按授权与 `updateSpec` 写入；初始化与整篇归档需明示。
- 运行统计与调用回顾 → `task stats [--days 90] [--format json|text|md]`（原始事件下钻加 `--events`，清理旧月日志用 `--prune`）；Agent 体验反馈用 `task feedback add / list`。

拆分或集成见[任务关系](references/hierarchy.md)，策略见[配置](references/configuration.md)，提交见[提交规则](references/commits.md)，从 Trellis 迁移见[迁移指南](references/migrate-trellis.md)。缺失按来源补读，只报实际结果。

[MIT License](references/license.md)
