# 配置与 Trellis 接入

## 先定位，再决定是否配置

运行 `task config current`，读 `project`、`root`、`tasks`、`spec`、`sources`、`warnings`。从调用目录向上找共享或本地配置及数据目录，在用户主目录前停止。子仓可以使用父仓的统一任务库；仅含安装器生成的 `.gitignore`、升级备份 `.backup/`（含旧版平铺备份）和运行期 `.runtime/` 的 `.fernflow/` 不算独立任务库。多处命中须用 `task --project /项目根 config current` 或环境变量 `FERNFLOW_PROJECT` 消歧；没有标志则用最近 Git 根或当前目录。显式参数放在动作之前，确认后每次调用沿用同一目标。

无需初始化，也不必创建配置文件。新建共享配置时，复用 `.trellis/` 的项目用 `.trellis/fernflow.json`，独立项目用 `.fernflow/config.json`。首次建项才创建任务目录。路径相对于项目根（不是配置所在目录），不得越界、重叠或指向 Git 内部。普通配置不自动迁移项目资料；用户明确要求停用 Trellis hook 并切到 FernFlow 时，按[迁移指南](migrate-trellis.md)执行。

## 字段来源（从高到低）

1. 单次 `--project`（项目根）、`--root`（数据目录）、`--trellis`（接入策略）。
2. `FERNFLOW_PROJECT`、`FERNFLOW_ROOT`、`FERNFLOW_TRELLIS`、`FERNFLOW_FEEDBACK`。
3. 本机配置按以下顺序只读取第一个已存在的文件（确认已忽略再保存）：`.agents/fernflow.local.json`、`.trellis/fernflow.local.json`、`.fernflow/config.local.json`。重复本机配置不混合并警告。
4. 共享配置按以下顺序只读取第一个已存在的文件：`.agents/fernflow.json`、`.agents/fernflow/config.json`、`.fernflow.json`、`.trellis/fernflow.json`、`.fernflow/config.json`。重复配置不混合。
5. 用户级 `$XDG_CONFIG_HOME/fernflow/config.json`，默认 `$HOME/.config/fernflow/config.json`；Windows `%APPDATA%/fernflow/config.json`。
6. 项目探测与内置默认。

JSON 按字段覆盖，`paths.tasks` 和 `paths.spec` 独立覆盖根目录推导值。可选 `version` 仅支持数字 1，未知键会警告。`language` 默认 `auto`，由 Agent 按用户与项目语言写正文。不要把凭据写入配置。

安装与换版使用生效的 `root` 存放技能备份和对应的 `.gitignore`，不跟随单独覆盖的任务或规范目录。一次性参数不会持久化；手动 `install` 或 `update` 时可同样传入 `--root` 或 `--trellis`。

## 选择目标

- `ask`（默认）：发现 Trellis 后首次写入前确认，未选时的空列表不代表旧项目没有任务。
- `reuse`：复用已存在的 Trellis，兼容性检查通过后才写入；新项目仍用独立目录。
- `spec-only`：沿用 `.trellis/spec/`，任务独立保存。
- `ignore`：使用独立数据，不取消仓库规则。若同时存在两个任务库，不仅凭全局偏好写入。

例如某项目仅复用规范并指定文档语言：

```json
{"version": 1, "trellis": "spec-only", "language": "zh-CN"}
```

- **显式路径覆盖**：可用 `{"root":".trellis"}` 明确共用已有数据，或用 `{"paths":{"spec":"docs/rules"}}` 引用独立工程文档。切换前核实旧任务和生效路径，冲突先询问，不为同一任务建两份。
- **单流程边界**：只兼容 Trellis 数据，不代替原生开工、分支、上下文和活跃会话检查；选用 FernFlow 后只走这一套流程。
- **冲突即停**：若项目强制其他流程、版本不兼容或任务仍被会话占用，说明具体冲突并停止相应写入；绝不改会话指针，也不另开任务库绕过。

## 收尾策略

可省略的默认值：

```json
{
  "collaborative": {"commit": true, "updateSpec": "ask"},
  "autonomous": {"commit": true, "updateSpec": "auto"},
  "archive": {"commit": true}
}
```

- `commit` 必须是布尔值，独立控制协作工作、全自主工作及归档记录的[本地提交](commits.md)。关闭提交不跳过规范复核。
- `updateSpec` 仅支持 `ask` / `auto`，用于控制有候选时的[写入策略](update-spec.md)；只对 `collaborative`、`autonomous` 有效，`archive` 不接受此字段。例：让全自主也先确认只需设置 `{"autonomous":{"updateSpec":"ask"}}`。
- 组内未知字段或非法值报错。本机、共享、用户、默认逐字段取值，`task config current` 在 `sources` 以 `autonomous.updateSpec` 等标明来源。配置不能切换模式或扩大授权，本次明确要求优先。

## 分支推送策略（`push`）

控制提交完成后的远端推送边界，由 `task push` 确定性判定并执行安全普通推送（可省略的默认值）：

```json
{
  "push": {
    "mode": "feature-only",
    "protectedBranches": ["main", "master"],
    "remote": "origin",
    "setUpstream": true
  }
}
```

- `push.mode`：支持 `feature-only`（默认）/ `off` / `all`。默认 `feature-only` 允许个人/需求分支在调用 `task push` 时直接安全推送，并自动拦截主分支、受保护分支、`<remote>/HEAD` 指向的远端默认分支及 detached HEAD。
- `push.protectedBranches`：受保护分支名称或 glob 数组（如 `["main", "master", "release/*"]`）。即使未列入此数组，`<remote>/HEAD` 指向的默认分支也会自动受保护。
- `push.remote`：默认推送远端名（默认 `origin`）；`push.setUpstream`：首次推送新分支时是否自动加 `-u`（默认 `true`）。
- **安全红线**：任何模式下均只执行普通 fast-forward 推送，严禁自动 `--force`、`--tags` 或删除远端分支；详见 [Commits](commits.md#分支推送与远程操作授权)。

## 验证与 CI 门禁（`verify`）

未配置 `verify` 时保持完全兼容，不阻断既有流程。按需声明本地验证命令与推送/PR/Tag 后的远端 CI 策略：

```json
{
  "verify": {
    "gate": true,
    "commands": {
      "unit": "python3 -B -m unittest discover -s tests -v",
      "e2e": {"cmd": "npm run e2e", "cwd": "apps/web", "timeout": 300, "required": false}
    },
    "ci": {
      "mode": "watch",
      "provider": "auto",
      "command": null,
      "events": ["push", "pr", "tag"],
      "timeoutSeconds": 600,
      "startupGraceSeconds": 30,
      "onFailure": "report",
      "maxFixRounds": 2
    }
  }
}
```

- `verify.commands`：字符串简写默认 `required: true`、`timeout: 300`；对象形式支持 `cmd`、`cwd`（项目内相对路径）、`timeout`、`required`。
- `verify.gate`：省略时若存在任意 `required: true` 命令则自动开启；开启后 `task update --status completed --verified` 会校验 `verify.json` 已通过且业务代码指纹未过期。
- `verify.ci`：`mode` 支持 `off` / `watch` / `required`；`provider` 支持 `auto`（探测 GitHub origin，否则回退 `command`）/ `github` / `command`（传入 `FERNFLOW_CI_SHA`、`FERNFLOW_CI_REF`、`FERNFLOW_CI_PR` 环境变量）；`onFailure` 支持 `report` / `fix`。仅在已获准并执行远程推送、PR 或 tag 后触发，不改变本地优先边界。

## 调度、独立审查与阶段挂钩（`execution` / `review` / `stageHooks`）

脚本负责按配置确定性算出计划（`dispatch`、`fallback`、`parallel_batches`、`matched_specs`、`hooks`），由宿主 Agent 按自身能力调度或降级：

```json
{
  "execution": {"subagent": "prefer"},
  "review": {
    "mode": "independent",
    "minChangedFiles": 5,
    "paths": ["**/*.tsx", "**/*.css", "**/migrations/**"]
  },
  "stageHooks": {
    "review": [
      {"when": ["**/*.tsx", "**/*.css"], "skill": "workbench-ux", "required": true},
      {"when": ["**/*.py"], "skill": "testing-standards", "note": "核对关键分支测试覆盖"}
    ]
  }
}
```

- `execution.subagent`：`off` / `prefer`（默认）/ `required`。决定审查和 `task plan` 优先派发子代理还是在当前会话降级。
- `review.mode`：`off`（默认）/ `self` / `independent`；可配合 `minChangedFiles`（正整数）和 `paths`（glob 数组）声明触发条件，二者均省略且 `mode != "off"` 时默认触发。
- `stageHooks`：键仅限 `brainstorm` / `implement` / `review` / `finish`，每条至少含 `skill` 或 `checklist`，可选 `when`（glob 数组，省略时无条件命中）、`note`、`required`。详情见 [Review](review.md)。

## 多仓工作区与作用域路由（`workspace`）

单仓项目与独立子仓无需配置此段即可正常使用（直接通过 `task create --repo <子仓路径或远端URL>` 绑定具体 Git 仓库即可）。当统一父仓同时管理多个业务域与大量子仓、需要把多个仓库归为集合并按作用域裁剪 Spec 时，可按需声明 `workspace`：

```json
{
  "workspace": {
    "requireScope": false,
    "sharedSpec": ["shared"],
    "scopes": {
      "ai": { "spec": ["ai"], "repos": ["apps/ai/*"] },
      "portal": { "spec": ["portal"], "repos": ["apps/portal/*"] },
      "workspace": { "spec": ["shared"], "repos": [] }
    }
  }
}
```

- `workspace.requireScope`：布尔值，默认 `false`。开启后新任务必须显式指定 `--scope` 或能由 `--repo` 唯一推导；存量未标任务在 `task validate` 中以告警提示，不阻断迁移。
- `workspace.sharedSpec`：相对 `spec` 根的通用规范目录数组（如 `["shared"]`），每次 `task context` 均会附带。
- `workspace.scopes.<name>`：声明可选的仓库集合 / 业务域映射；`spec` 为相对 `spec` 根的子目录数组，`repos` 为项目内子仓路径/glob 或 Git 远端地址数组。配置非空时作为 `scope` 白名单，并在 `task create` 传入 `--repo` 或在嵌套子仓目录自动推断出仓库且唯一命中某集合时自动填充 `scope`。
- **任务与仓库绑定**：`task create` / `update` 支持 `--repo <子仓路径或远端URL>`（自动向上定位具体 Git 仓库根并抓取脱敏 `origin`，拒绝非 Git 普通目录）与可选 `--scope`；`task list` 支持 `--scope <name|unscoped>`、`--repo <路径|仓名|远端>` 与 `--here`；`task validate` 会检出非法 `scope` 并告警本地缺失或远端漂移的仓库。

## 运行期统计（`telemetry`）、Agent 反馈（`feedback`）与 Spec 体检阈值（`spec`）

均为可选配置段，省略时使用内置默认值：

```json
{
  "telemetry": {
    "enabled": true,
    "retentionDays": 0
  },
  "feedback": {
    "mode": "off"
  },
  "spec": {
    "maxLines": 400,
    "maxBytes": 20480,
    "staleDays": 180,
    "maxPerDir": 20
  }
}
```

- `telemetry.enabled`：布尔值，默认 `true`。开启后 `task.py` 在数据根已存在时 best-effort 向 `<root>/.runtime/events-YYYY-MM.jsonl`（复用 `.trellis` 时隔离在 `.trellis/.runtime/fernflow/`）追加脱敏调用事件；`.runtime/` 自动受 `.gitignore` 忽略不入库，写入异常永不中断主命令；`task stats` 与 `task feedback list` 自身不写入事件避免自膨胀。
- `telemetry.retentionDays`：非负整数，默认 `0`（永久保留，绝不在后台静默删除历史日志）。仅在主动执行 `task stats --prune [--days N] [--apply]` 且生效天数 `> 0` 时按月预览或清理过期事件文件。
- `feedback.mode`：支持 `off`（默认）/ `on-friction` / `always`，可由 `FERNFLOW_FEEDBACK` 环境变量覆盖。关闭时零输出开销；开启后在 `task update --status completed --verified` 与 `task context --phase finish` 返回中附带简短 `feedback_hint`，引导 Agent 遇真实摩擦时通过 `task feedback add` 记录到同一 `.runtime/events-YYYY-MM.jsonl`（单一真源，兼容 Askify 观测台直采）。个人跨仓使用可在 `~/.config/fernflow/config.json` 配置 `{"version": 1, "feedback": {"mode": "on-friction"}}`，团队/多设备同步则写入项目共享配置 `.fernflow/config.json`。
- `spec`：统一控制 `task spec match` 健康摘要与 `task spec audit` 的默认阈值（`maxLines` 单篇行数上限、`maxBytes` 单篇字节上限、`staleDays` 核验过期天数、`maxPerDir` 单目录规范数上限），均支持通过 CLI 参数单次覆盖。

## 一次配置

用户要求配置时，先展示解析来源，确认存储策略、语言、规范路径及收尾偏好。个人偏好写用户层。项目已有共享配置时，原位维护当前生效的文件，不另建或迁移；没有共享配置且确需覆盖默认值时，才在任务库所在的数据目录新建共享配置。先预览差异并获准；备份已有文件、保留无关字段、原子替换。重跑 `task config current` 与 `task list`，报告实际来源、跳过项和限制。无差异不创建文件。
