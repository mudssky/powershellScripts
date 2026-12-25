# 路线图（Roadmap）与外部 Issue / Milestone 关联

## Roadmap 讨论流程（先收敛路线图，再批量拆任务）

与单任务 `brainstorm.md`（聚焦单个功能的代码边界与验证命令）不同，讨论路线图时聚焦**多能力排期、分期取舍与验收节奏**：

1. **摸清现状与基线**：先运行 `task roadmap list`、`task list --tree` 与 `task list --archived`（归档默认返回最近 50 条，可加 `--month YYYY-MM`、`--limit N` 或 `--all`），盘点已交付能力、进行中任务和既有规划，不凭记忆假设现状。
2. **分期与砍范围（Now / Next / Later）**：按价值与依赖把候选功能排入中版本里程碑（如 `v0.3`、`v0.4`），明确写出本阶段**不做/暂缓项**与关键风险，避免把路线图写成无限愿望单；日常修 bug 与小补丁不纳入路线图。
3. **定检查点与外部关联**：与用户确认默认 `checkpoint_policy`（通常为 `milestone`）、需要提前停下看原型或核验的关键任务（`--checkpoint review`），以及是否绑定外部 GitHub/GitLab Milestone 或 Issue。
4. **先落盘路线图，再拆任务并预演批次**：用户认可路线图后，再批量创建 `planning` 任务、建立 `depends_on` 并挂载进对应里程碑，最后运行 `task plan --roadmap <id>` 核对并行批次与 `next_stop`。仅认可路线图或拆分不等于开工实施；获准连续推进时，每到一个 `checkpoint`（`next_stop`）暂停并向用户汇报验收。

## 组织原则与内置命名模式

- **Roadmap 管大版本时代 / 产品演进主线**，**Milestone 管中版本 / 主题迭代**，**Task 管功能级交付**（日常修 bug、小重构与补丁版本无需绑定路线图，保持 `roadmap: null`）。
- **三种内置命名模式（`--naming`，默认 `version`）**：选定后写死在 `roadmap.json` 中，`task roadmap validate` 会按该模式提醒偏离项，保持后期一致：
  - `version`（推荐默认）：Roadmap 用 `v<major>-<theme>`（如 `v0-workbench`），Milestone 用 `v<major>-<minor>-<slug>`（如 `v0-3-artifacts`），对应 `target_version: v0.3.0`；
  - `cycle`：Roadmap 用 `YYYY-qN` / `YYYY-hN`（如 `2026-q2`），Milestone 用 `m<N>-<slug>` 或 `YYYY-MM-<slug>`；
  - `release`：Roadmap 用 `v<major>-<minor>-<slug>`（如 `v1-0-launch`），Milestone 用 `m1-mvp` / `m2-beta` / `m3-ga`；
  - `custom`：不做命名模式告警。
- **文字归位与锚点约定**：单个功能的详细背景与设计直接归位到各自 `tasks/<dir>/prd.md`（天然 1:1 映射）；`roadmap.md` 只写跨功能战略取舍、暂缓/非目标，并按 `## <milestone_id>` 组织里程碑级说明。
- **历史基线**：可将 `.fernflow/tasks/archive/YYYY-MM/` 中已归档的关键任务只读挂载进历史基线里程碑（不改写归档文件），一页看清“已交付 → 进行中 → 后续规划”。

## 常用命令

```bash
# 创建主路线图（默认按里程碑设验收检查点）
task roadmap create "V0 工作台演进路线图" --slug v0-workbench \
  --checkpoint-policy milestone \
  --external-ref "https://github.com/owner/repo/milestone/3"

# 新增历史基线或规划里程碑（--task 同时支持活跃与归档任务）
task roadmap add-milestone v0-workbench v0-2-baseline "v0.2 历史已交付基线" \
  --target-version v0.2.0 --task 12-20-desktop-popup

task roadmap add-milestone v0-workbench v0-3-artifacts "v0.3 统一产物中心" \
  --target-version v0.3.0 --checkpoint review \
  --acceptance "统一产物中心与图片画框批注跑通端到端验收"

# 挂载、跨里程碑挪动、移除任务
task roadmap add-task v0-workbench v0-3-artifacts 12-21-unified-artifact-library
task roadmap move-task v0-workbench 12-21-image-annotation-boxes --to v0-4-next
task roadmap remove-task v0-workbench 12-21-image-annotation-boxes

# 查看与校验
task roadmap list
task roadmap show v0-workbench
task roadmap validate
```

## 外部 Issue 关联（1 Issue ↔ 1 Task，单向拉取）

- **静态绑定**（离线可用）：
  ```bash
  task create "支持统一产物中心" -d "聚合展示并跨条目对比产物" \
    --external-ref "https://gitlab.example.com/group/proj/-/issues/128"
  ```
- **单向拉取起草**（复用本机已登录的 `gh` / `glab` CLI）：
  ```bash
  task create --from-issue "https://github.com/owner/repo/issues/42"
  ```
- **原生关单联动**：已绑定 Issue 的任务会在 `task list` / `task show` 与 `task commit` 预览中输出 `close_trailer` / `suggested_trailers`（如 `Closes owner/repo#42`；若加 `--no-close-on-merge` 则为 `Refs ...`）。

## 按路线图与检查点分批执行

```bash
# 输出按里程碑与 depends_on 排好的无冲突批次、gate 暂停点与 next_stop
task plan --roadmap v0-workbench
task plan --roadmap v0-workbench --milestone v0-3-artifacts
```

- `checkpoint_policy` 支持 `task`（逐批/逐任务停）、`milestone`（每个里程碑收口停，推荐默认）、`release`（整份路线图收口停）、`manual`（仅在显式标记 `checkpoint: "review"` 的节点停）。
- 单个关键任务可通过 `task update <id> --checkpoint review` 强制插入验收暂停点，或用 `--checkpoint none` 跳过暂停。
- 全自主连续推进时，读 `next_stop` 即可明确“先一口气跑完哪些批次，再在哪个验收节点停下来向用户汇报”。
