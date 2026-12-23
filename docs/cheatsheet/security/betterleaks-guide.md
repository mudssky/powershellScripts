# Betterleaks 使用指南

## 一、它是什么

**Betterleaks** 是 Gitleaks 原作者团队推出的**新一代密钥扫描器**，用于在代码、Git 仓库、文件系统中检测被硬编码的密码、API Key、Token 等机密信息。由 Aikido Security 赞助开发。

相比 Gitleaks 主要的进化点：

| 特性 | 说明 |
|------|------|
| **CEL 过滤** | 用 [CEL（Common Expression Language）](https://cel.dev) 写规则过滤，可访问 git author、commit message、文件路径等上下文 —— 比 Gitleaks 的 `[[allowlist]]` 表达力强得多 |
| **密钥有效性验证** | 在规则里直接发 HTTP 请求，验证扫到的密钥是不是**真的活跃可用** |
| **Token 效率过滤** | 用 BPE 分词判断字符串「像不像人类自然语言」，降低自然语言导致的误报 |
| **极速扫描** | 默认并行化 + Aho-Corasick 关键字预过滤 + RE2 |
| **轻量便携** | 单个小体积二进制，可嵌入任何系统 |

---

## 二、安装

按你的环境选一种即可：

```bash
# macOS / Linux（Homebrew）
brew install betterleaks
# 或
brew install betterleaks/tap/betterleaks

# Fedora
sudo dnf install betterleaks

# Docker
docker pull ghcr.io/betterleaks/betterleaks:latest

# 源码构建（需要 Go）
git clone https://github.com/betterleaks/betterleaks
cd betterleaks
make build
```

---

## 三、基本用法（Betterleaks 2.x）

> **重要变更（2.x）**：Betterleaks 2.x **永不自动加载**当前目录的 `.betterleaks.toml` 和 `.betterleaksignore`，必须按存在性显式传入 `-c .betterleaks.toml` 与 `--ignore-file .betterleaksignore`。

### 1. 扫描 Git 仓库（最常用）

```bash
# 全量历史扫描
betterleaks git --redact --no-banner --no-color -c .betterleaks.toml /path/to/repo

# 仅扫描指定提交区间（推荐用于 CI）
betterleaks git --redact --no-banner --no-color --revision="origin/main..HEAD" -c .betterleaks.toml .
```

- `--redact`：脱敏输出命中的密钥片段
- `--revision="A..B"`：只扫描区间提交（省略则扫描全量历史）
- `-j` / `--jobs`：并行检测 worker 数

### 2. 扫描本地非 Git 目录或构建产物

```bash
betterleaks fs --redact --no-banner --no-color /path/to/dist
```

> **注意**：2.x 已移除旧 `dir` 子命令并改名为 `fs`；**不要**对 Git 仓库根目录直接执行 `betterleaks fs .`（`fs` 会递归解压扫描 `.git/objects/`），Git 仓库应使用 `betterleaks git`。

### 3. 扫描 GitHub 组织 / 用户 / 资源

```bash
# 扫整个组织
betterleaks github https://github.com/betterleaks

# 扫某用户，并包含 issue / PR / actions / release / gist
betterleaks github https://github.com/cooluser123456789 \
  --include issues,prs,actions,releases,gists

# 扫某个具体 PR
betterleaks github https://github.com/betterleaks/betterleaks/pull/113
```

> 扫 GitHub 需要 Token，通常通过环境变量 `GITHUB_TOKEN` 提供。

### 4. 扫描标准输入 / pre-commit 暂存区

```bash
# 普通文本流
cat some_file.txt | betterleaks stdin --redact --no-banner --no-color

# pre-commit 扫描 Git 暂存区 diff（2.x 移除了 git --pre-commit/--staged）
git diff --cached --no-color | betterleaks stdin --git-diff --redact --no-banner --no-color -c .betterleaks.toml
```

### 5. 校验配置与退出码

```bash
# 校验 .betterleaks.toml 配置与 CEL 表达式语法
betterleaks config check -c .betterleaks.toml
```

```text
0    - 没有泄漏
1    - 发现泄漏或出错
```

CI 流水线直接靠非 0 退出码阻断合并。

---

## 四、配置文件 `.betterleaks.toml`

Betterleaks 的精髓在于配置 —— **过滤和验证都是用 CEL 写的代码逻辑**，不是简单的正则白名单。

> 建议先花 30 分钟看一遍 [CEL 语言](https://cel.dev) 再写过滤规则。

把以下文件放到仓库根目录命名为 `.betterleaks.toml`：

```toml
# 全局 prefilter：在做正则匹配之前先跑，可访问 attributes
# 用于快速排除明显不需要扫的资源（图片、node_modules、机器人提交等）
prefilter = '''
(matchesAny(attributes[?"path"].orValue(""), [
  r"""(?i)\.(?:bmp|gif|jpe?g|png|svg|tiff|pdf|exe)$""",
  r"""(?:^|/)node_modules(?:/.*)?$""",
  r"""(?:^|/)vendor(?:/.*)?$"""
]))
|| attributes[?"git.author_name"].orValue("") == "renovate[bot]"
'''

# 全局 filter：对每一条 candidate secret 跑一次
# 命中此条件的 finding 会被丢弃（视为误报）
filter = '''
containsAny(finding["secret"], [
  "EXAMPLE",
  "CHANGEME",
  "YOUR_API_KEY_HERE",
  "0000000000000000"
])
'''

# === 规则定义 ===
[[rules]]
id          = "github-fine-grained-pat"
description = "GitHub Fine-Grained PAT，可能导致仓库未授权访问"
regex       = '''github_pat_\w{82}'''
keywords    = ["github_pat_"]

# 规则级 filter：只对当前规则生效
filter = '''
(
    attributes[?"git.author_name"].orValue("") == "ci-runner" &&
    attributes[?"path"].orValue("").startsWith("mocks/") &&
    finding["secret"].contains("TESTING")
)
|| (entropy(finding["secret"]) <= 3.0)
'''

# 异步验证：发请求看密钥是否真的有效
validate = '''
cel.bind(r,
  http.get("https://api.github.com/user", {
    "Accept": "application/vnd.github+json",
    "Authorization": "token " + secret
  }),
  r.status == 200 && r.json.?login.orValue("") != "" ? {
    "result": "valid",
    "username": r.json.?login.orValue(""),
    "name": r.json.?name.orValue(""),
    "scopes": r.headers[?"x-oauth-scopes"].orValue("")
  } : r.status in [401, 403] ? {
    "result": "invalid",
    "reason": "Unauthorized"
  } : unknown(r)
)
'''
```

**几个关键概念，务必区分清楚**：

| 项 | 执行时机 | 可访问数据 | 用途 |
|---|---|---|---|
| `prefilter` | 正则匹配**之前** | 只能访问 `attributes`（路径、作者、commit msg 等） | 快速跳过无需扫的资源，省 CPU |
| `filter` | 正则匹配**之后** | `attributes` + `finding`（如 `finding["secret"]`、`finding["match"]`） | 排除误报 |
| `validate` | filter 通过**之后** | finding 数据 + `http.*` 等 | 异步发 HTTP 验证密钥是否真有效 |

完整默认规则可参考官方仓库 [`config/betterleaks.toml`](https://github.com/betterleaks/betterleaks/blob/main/config/betterleaks.toml)，详细配置文档见 [`docs/config.md`](https://github.com/betterleaks/betterleaks/blob/main/docs/config.md)。

---

## 五、典型 CI 集成（GitHub Actions 示例）

```yaml
name: secret-scan
on: [push, pull_request]

permissions:
  contents: read

env:
  BETTERLEAKS_VERSION: '2.0.3'
  BETTERLEAKS_SHA256: '08300905d9c526a19712779ba05084a734ed9fdcc633da72a8ec4a708a6ba2ac'

jobs:
  betterleaks:
    runs-on: ubuntu-latest
    timeout-minutes: 10
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
        with:
          fetch-depth: 0
          persist-credentials: false
      - name: Install pinned betterleaks
        run: |
          set -euo pipefail
          tmp="$(mktemp -d)"
          url="https://github.com/betterleaks/betterleaks/releases/download/v${BETTERLEAKS_VERSION}/betterleaks_${BETTERLEAKS_VERSION}_linux_x64.tar.gz"
          curl -fsSL -o "${tmp}/betterleaks.tar.gz" "$url"
          echo "${BETTERLEAKS_SHA256}  ${tmp}/betterleaks.tar.gz" | sha256sum -c -
          tar -xzf "${tmp}/betterleaks.tar.gz" -C "$tmp"
          install -m 0755 "${tmp}/betterleaks" /usr/local/bin/betterleaks
          betterleaks version
      - name: Run Betterleaks
        env:
          BASE_SHA: ${{ github.event_name == 'pull_request' && github.event.pull_request.base.sha || github.event.before }}
          HEAD_SHA: ${{ github.event_name == 'pull_request' && github.event.pull_request.head.sha || github.sha }}
        run: |
          set -euo pipefail
          cfg_args=()
          if [[ -f .betterleaks.toml ]]; then
            betterleaks config check -c .betterleaks.toml
            cfg_args+=(-c .betterleaks.toml)
          fi
          [[ -f .betterleaksignore ]] && cfg_args+=(--ignore-file .betterleaksignore)

          range="$HEAD_SHA"
          if [[ "$BASE_SHA" =~ ^[0-9a-f]{40}([0-9a-f]{24})?$ && ! "$BASE_SHA" =~ ^0+$ ]] \
            && git cat-file -e "${BASE_SHA}^{commit}" 2> /dev/null; then
            range="${BASE_SHA}..${HEAD_SHA}"
          fi
          betterleaks git --redact --no-banner --no-color --revision="$range" "${cfg_args[@]}" .
```

扫到任何泄漏即非 0 退出，PR 会被自动标红、阻断合并。

---

## 六、忽略文件 `.betterleaksignore`

Betterleaks 2.x 的 `.betterleaksignore` 使用 **64 位十六进制 SHA-256 值指纹**（每行一个，理由写在上一行 `#` 注释），**不再**使用 1.x 的 `commit:path:rule:line` 格式，且必须通过 `--ignore-file .betterleaksignore` 显式传入：

```bash
# 计算已知测试假值的值指纹
printf '%s' '<synthetic-test-value>' | betterleaks fingerprint
```

仅可将核实过的测试假值或公开占位符写入 `.betterleaksignore`；真实凭据绝不可入册，应立刻轮换并清理历史。

---

## 七、建议的上手路线

1. 安装 `betterleaks` 2.x（如 `mise install` 或官方固定版本二进制）
2. 进项目目录运行 `betterleaks git --redact --no-banner --no-color .`，先看默认规则能扫出什么
3. 路径级排除写入 `.betterleaks.toml` 顶部的 `prefilter`（写在 `[extend]` 之前），核实后的假值误报按 64-hex 指纹写入 `.betterleaksignore` 或加行内 `betterleaks:allow`
4. 运行 `betterleaks config check -c .betterleaks.toml` 校验配置
5. 在本地 hook（`betterleaks stdin --git-diff`）与 CI（`betterleaks git --revision`）中显式传参接入，做合并前阻断

---

参考来源：

- [Betterleaks 官方 GitHub 仓库 README](https://github.com/betterleaks/betterleaks)
- [Regex is (almost) all you need —— 检测引擎原理博客](https://lookingatcomputer.substack.com/p/regex-is-almost-all-you-need)
- [CEL 表达式语言官网](https://cel.dev)
