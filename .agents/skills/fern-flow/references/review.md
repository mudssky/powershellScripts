# Review：独立审查与阶段挂钩

审查阶段位于 `in_progress` 实施自测之后、Finish 标记 `completed` 之前，**不新增任务状态**（保持与 Trellis 三态完全兼容）。

## 1. 组装审查包

在实施自测通过后运行：

```sh
task context <任务> --phase review
```

脚本会结合当前业务代码 `git diff`、Spec Frontmatter `scope` 与配置中的 `review` / `execution` / `stageHooks` 确定性返回 `review` 字段，包含：

- `dispatch`（`subagent` 或 `inline`）与 `fallback`（`inline_checklist` / `block_and_report` / `null`）；
- `triggered` 与 `trigger_reasons`；
- `changed_files`、`matched_specs`、`recommended_skills` 与 `hooks`。

## 2. 执行审查（配置算计划，宿主按协议调度）

- **子代理优先（`dispatch: "subagent"`）**：若当前宿主支持子代理，拉起一个**无实现过程历史**的新鲜子代理，仅传入审查包（验收条件、`git diff`、`matched_specs` 及命中的 `hooks` / `recommended_skills`）。
- **优雅降级**：宿主无子代理能力时按 `fallback` 处理——`inline_checklist` 在当前会话按只读审查视角逐项复核；`block_and_report` 停下报阻塞，不静默降级。
- **只读与分级输出**：审查方**只读不改代码**，只输出分级问题：
  - `Blocker`：违反验收条件、安全/权限边界、严重回归或致命交互缺陷，**必须修复并重跑验证**；
  - `Major`：边界缺失、可维护性或明显体验瑕疵，建议修复或在交付记录说明取舍；
  - `Minor`：轻量优化建议，可留待后续。

## 3. 多任务并行调度（`task plan`）

处理多个具备 `depends_on` 依赖关系的任务时，运行 `task plan [--parent PARENT] [--task ID ...]` 获取确定性 `parallel_batches`：

- 同一批次内的任务彼此无依赖，可在确认**文件边界互斥**后并行派发；
- 严格遵守写边界：子代理仅修改各自互斥代码范围并返回验证证据；**所有 `.trellis/tasks/` 或 `.fernflow/tasks/` 元数据写入及 `task commit` 统一由主代理串行收口**，避免写锁与 Git index 冲突。
