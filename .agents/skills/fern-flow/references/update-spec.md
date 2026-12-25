# Update Spec：沉淀工程规范

## 何时写入

- 单独初始化或维护须用户明确要求，不必先建任务。没有规范目录也能正常开发。
- 收尾先判断，再按[当前模式的策略](configuration.md#收尾策略)处理。第 1–3 步适用于每次复核；已有规范、检查或测试覆盖则直接引用，无需沉淀则说明理由。仅新增或修订候选进入写入判断。
- `ask`：无明确授权先记建议、依据和目标位置，交给 Finish 批末确认。已获准不重复问。`auto`：仅在本次获准开发的范围内自动增补已验证的规则；只验收或只收尾不因此获得写权限。
- 本次明确限制和项目门禁优先。禁止更新、只读、数据源未确认、越界或有冲突时不写，说明原因，继续无关交付。删除或废弃须另行明确确认，不替用户裁决冲突。

## 沉淀标准

1. **确定范围**：区分全项目、指定模块和单条经验。先看项目指引、已选规范目录及相关索引，再核对代表性实现、测试、lint/format 及静态检查配置与正式文档。已有 Trellis 规范沿用原布局；没有索引时按文件名和内容定位。
2. **能用工具兜底就不写进规范**：凡是能通过代码检查/静态分析、类型检查、lint、format、自动化测试或 Git hooks / CI 门禁稳定兜底的约束，优先落入对应工具配置或测试，不单独沉淀为文字规则；已有工具或测试覆盖的条款不重复写进 Spec，仅保留工具无法表达的业务语义、架构取舍与设计原因。若发现某条规则适合工具化但尚未配置，在获准开发范围内可直接补齐检查或测试，否则作为工具化建议提出，不为了留痕硬写进 Spec。
3. **判断是否值得保留**：只收录经过验证、后续任务可复用的工程约束、架构决策、业务规则或易复发问题。能直接从代码查到的实现清单不抄进规范，单次进度和临时绕行留在任务中。没有可复用的规则就跳过，不为收尾凑条目。实践不一致时列出证据和选择，不自行宣布标准。
4. **选择唯一维护位置**：已有权威文档优先引用或修订；相近条目合并前核对差异。确需新增才创建对应文档和必要索引，不铺空目录。
5. **写成可执行规则**：交代适用场景、约束、原因和验证方式。比如「导出必须复用列表数据权限，用不同权限账号对比结果」，而不是「注意安全」。
6. **核对结果**：检查索引可达、引用有效、无冲突和重复，报告变更位置与依据。目标不明、只读或受项目流程限制时只给出建议，不另建平行规范库。

## Frontmatter 与生命周期治理

为支持按变更范围精准召回和定期清理堆积规范，新写或整理的 Spec 可在顶部添加轻量 YAML Frontmatter（无 Frontmatter 的存量 Trellis 规范默认视为 `active`，完全向后兼容）：

```yaml
---
status: active # active | deprecated | superseded | archived
repo: apps/portal/portal-web # 多仓可选：单仓相对路径（跨仓可用 repos 数组）
remote: git@github.com:org/portal-web.git # 多仓可选：迁移/合并时的唯一仓库锚点
scope:
  - "src/api/**" # 声明 repo 后可直接写仓内相对路径，无需重复拼接前缀
  - "scripts/pack.py"
last_verified: 2026-12-17
tags: [backend, contract]
---
```

- **按范围与仓库召回**：`task spec match [--file PATH ...] [--git-diff] [--repo REPO ...] [--task ID]` 支持按显式路径、当前 Git 变更、具体子仓或任务关联仓库召回活跃规范；多仓工作区中指定 `--repo` / `--task`（或在嵌套子仓内调用）时会自动读取对应子仓 `git status` 并以仓内/工作区双口径匹配 `scope`。命中结果会附带精简 `health` 摘要（`size_bytes`、`line_count`、`oversized`、`stale_paths_count`、`verified_status`）。
- **日常微清洗（“先减后增”童子军规则）**：Finish 阶段复核本次命中的 1–3 篇 Spec 时，严格按以下顺序执行，不跨范围把无关大扫除混入功能提交：
  1. **先查推翻与淘汰**：核对本次代码改动是否推翻、替代或废弃命中 Spec 中的既有条款；
  2. **顺手瘦身修旧**：对照 `match` 返回的 `health` 线索（如 `stale_paths`、`oversized`、`verified_status: stale|missing`），清理明显失效的路径引用、已过时的旧段落，以及已被现有代码检查、测试或 lint/format 兜底的冗余条款（适合转为工具/测试兜底但尚未配置的旧规则，可记入建议供后续下沉）；
  3. **再做增补并刷日期**：补充本次验证过的新增约束，并对**本次实际核验过且仍有效**的 Spec 同步刷新 `last_verified` 为当日（禁止盲目全仓刷日期）。
  - 写入权限沿用既有 `updateSpec` 策略（`collaborative` 默认 `ask`，`autonomous` 默认 `auto` 仅限本次获准开发范围）；**整篇归档或删除始终须用户显式确认**。
- **只读体检**：`task spec audit [--max-per-dir N] [--stale-days N] [--max-lines N] [--max-bytes N] [--repo REPO] [--scope SCOPE]` 检查 `index.md` 死链、孤儿文档、引用失效代码路径（声明了唯一本地 `repo` 时自动按子仓根校验）、`drifted_repos`（声明仓库缺失或 `origin` 漂移）、单目录膨胀、单篇膨胀（`oversized_docs`）、空壳模板（`template_stubs`）、缺失核验（`unverified_docs`）、重复候选（`duplicate_candidates`）、滞留待归档（`pending_archive_specs`）和过期核验日期；若项目存在 `.runtime/` 调用日志，自动附带 `telemetry_hints`（僵尸/易碎 Spec）；不修改任何文件。
- **归档隔离与索引联动**：删除或归档规范须经用户明确确认。先运行 `task spec archive <path> [path2 ...] [--superseded-by PATH] [--reason TEXT] [--update-index]` 预览完整归档清单、`index_references` 与待移除的 `index.md` 链接行，获准后加 `--apply` 移入 `spec/_archive/`、更新 Frontmatter 状态并安全同步清理 `index.md`（混排段落标记为需人工复核，不盲删）；`task context` 默认跳过 `spec/_archive/` 及 `status: archived` 文档。
- **独立批量清洗**：多仓迁移前大扫除或周期性 Spec 治理，请按 [Spec Clean 清洗指南](clean-spec.md) 独立推进。
