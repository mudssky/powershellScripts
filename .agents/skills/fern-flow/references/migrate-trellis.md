# 从 Trellis 迁移到 FernFlow

仅在用户明确要求迁移时执行；普通建项、配置或查询不自动迁移项目资料。迁移命令不自动提交或推送 Git。

## 两种方式（默认归档备份）

- **`archive`（默认推荐）**：保留 `.trellis/tasks/`、`.trellis/spec/` 与 `.trellis/workspace/` 原地不动，将 Trellis 平台文件与流程脚手架移入 `.trellis/.fernflow-migrated/<timestamp>/` 并生成 `manifest.json` 与混合配置原件快照，便于随时一键恢复。
- **`clean`（精简清理）**：仅删除确认归属 Trellis 的独占文件与清理后变空的目录，精确摘除混合配置中的 Trellis hook 与受管块，同样原地保留 `.trellis/tasks/`、`.trellis/spec/` 与 `.trellis/workspace/`。绝不误删各 Agent 平台配置目录中的非 Trellis 资产。

## 执行步骤

1. **先预览**：运行 `task migrate trellis`（默认 `--mode archive --trellis reuse`，不写盘）。
   - 向用户汇报 `source`（`template-hashes` 或 `heuristic`）、`preserved`、`move`/`delete`、`patch`、`config`、`manual` 和 `blockers`。
   - 遇到 `blockers`（活跃 Trellis 会话占用、损坏的混合配置、未配对的 `<!-- TRELLIS:START/END -->` 标记或符号链接）先解决阻塞项，绝不强行绕过。
   - 被用户手工改过的受管文件会列在 `manual` 中默认跳过；逐项确认需要一并迁出时才加 `--include-modified`。
2. **获准后落盘**：确认方式（`archive` 或 `clean`）与策略（默认原地复用 `--trellis reuse`，或 `--trellis spec-only`）后执行 `task migrate trellis --apply`（精简清理加 `--mode clean`）。
   - 已有共享配置原位更新，保留无关字段。首次写入时，`reuse` 使用 `.trellis/fernflow.json`，`spec-only` 使用 `.fernflow/config.json`。
3. **核验迁移结果**：重跑 `task config current` 与 `task list --tree`，确认原有任务与规范可读且无意外告警；提示用户检查 `git status` 并决定是否提交。

## 恢复原 Trellis

仅适用于 `archive` 模式产生的备份。先运行 `task migrate restore`（多个备份时加 `--backup <ID>`）预览；确认 `conflicts` 为空并获用户确认后执行 `task migrate restore --apply`。若迁移后混合配置被再次手工修改或原路径已出现同名新文件，脚本会拒绝覆盖并列出冲突路径。

## 多父仓历史任务合并导入（`task migrate import`）

当需要将多个历史分散的 Trellis 或 FernFlow 父仓任务汇聚到统一多仓工作区时，使用 `task migrate import`（源目录严格只读、默认仅预演不写盘）：

```bash
# 1. 只读预演（支持多个 --from <path>[=<scope>]、可选 --repo-map 与 --skip-dir）
task migrate import \
  --from hubs/domain-a-trellis=domain-a \
  --from hubs/domain-b-trellis=domain-b \
  --repo-map repo-map.json

# 2. 确认预演报告无冲突（或显式传入 --on-collision skip）后落盘
task migrate import \
  --from hubs/domain-a-trellis=domain-a \
  --from hubs/domain-b-trellis=domain-b \
  --on-collision skip \
  --apply
```

- **默认安全护栏**：拒绝跟随任何符号链接；绝不修改源目录；目标已存在同名任务（含跨活跃/归档区）自动跳过不覆盖；同批次跨源碰撞默认 `abort` 阻断落盘。
- **无损规范化**：自动跳过模板空壳（默认 `00-bootstrap-guidelines`）、`archive/` 下散落的非月份条目与缺失 `task.json` 的空目录；旧状态与畸形 `subtasks` 自动修复并在 `meta` 中留底；原非空 `scope` 转存至 `meta.legacy_trellis_scope` 并记录 `meta.migrated_from`；未声明 `meta.fernflow.repos` 时按 `package → pr_url → 旧 scope` 结合工作区子仓扫描与 `--repo-map` 自动推导并脱敏远端 URL。
- **落盘校验**：`--apply` 完成后自动全量加载（含 `archive/`）并执行 `Catalog.verify`，在 JSON 报告中返回 `validation` 结果。

