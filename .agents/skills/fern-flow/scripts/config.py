"""FernFlow 配置发现；所有入口只读，不创建项目或数据目录。"""

import os
import re
from dataclasses import asdict, dataclass
from pathlib import Path

from repos import is_remote_url, validate_repo_relpath, validate_scope_name
from storage import (
    RUNTIME_DIR_NAME,
    UPGRADE_BACKUP_DIR_NAME,
    UPGRADE_BACKUP_PREFIX,
    is_link,
    load_strict_json,
)


TRELLIS_CONFIG = ".trellis/fernflow.json"
SHARED_CONFIGS = (".agents/fernflow.json", ".agents/fernflow/config.json",
                  ".fernflow.json", TRELLIS_CONFIG, ".fernflow/config.json")
_SHARED = SHARED_CONFIGS
_LOCAL = (".agents/fernflow.local.json", ".trellis/fernflow.local.json", ".fernflow/config.local.json")
COMMIT_GROUPS = ("collaborative", "autonomous", "archive")
_SPEC_DEFAULTS = {"collaborative": "ask", "autonomous": "auto"}
_POLICIES = ("ask", "reuse", "spec-only", "ignore")
_CMD_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
_CI_MODES = ("off", "watch", "required")
_CI_PROVIDERS = ("auto", "github", "command")
_CI_EVENTS = ("push", "pr", "tag")
_CI_ON_FAILURE = ("report", "fix")
_SUBAGENT_POLICIES = ("off", "prefer", "required")
_REVIEW_MODES = ("off", "self", "independent")
_HOOK_STAGES = ("brainstorm", "implement", "review", "finish")
_EXECUTION_DEFAULTS = {"subagent": "prefer"}
_REVIEW_DEFAULTS = {"mode": "off", "minChangedFiles": None, "paths": []}
_WORKSPACE_DEFAULTS = {"requireScope": False, "sharedSpec": [], "scopes": {}}
_PUSH_MODES = ("off", "feature-only", "all")
_PUSH_DEFAULTS = {
    "mode": "feature-only",
    "protectedBranches": ["main", "master"],
    "remote": "origin",
    "setUpstream": True,
}
_TELEMETRY_DEFAULTS = {
    "enabled": True,
    "retentionDays": 0,
}
_FEEDBACK_MODES = ("off", "on-friction", "always")
_FEEDBACK_DEFAULTS = {
    "mode": "off",
}
_SPEC_CONFIG_DEFAULTS = {
    "maxLines": 400,
    "maxBytes": 20480,
    "staleDays": 180,
    "maxPerDir": 20,
}
_VERIFY_CI_DEFAULTS = {
    "mode": "off",
    "provider": "auto",
    "command": None,
    "events": ["push", "pr", "tag"],
    "timeoutSeconds": 600,
    "startupGraceSeconds": 30,
    "onFailure": "report",
    "maxFixRounds": 2,
}


class TrellisChoiceRequired(ValueError):
    """项目尚未决定复用 Trellis 还是使用独立数据目录。"""


@dataclass
class Config:
    """生效配置，路径均为绝对路径；sources 标明各字段的来源。"""

    project: Path
    root: Path
    tasks: Path
    spec: Path
    trellis: str
    language: str
    commits: dict[str, bool]
    update_spec: dict[str, str]
    verify: dict[str, object]
    execution: dict[str, object]
    review: dict[str, object]
    stage_hooks: dict[str, list[dict[str, object]]]
    workspace: dict[str, object]
    push: dict[str, object]
    telemetry: dict[str, object]
    feedback: dict[str, object]
    spec_config: dict[str, int]
    sources: dict[str, str]
    warnings: list[str]

    def as_dict(self) -> dict:
        """返回可直接序列化为 JSON 的配置快照。"""
        result = asdict(self)
        result["stageHooks"] = result.pop("stage_hooks")
        result["specConfig"] = result.pop("spec_config")
        for key, enabled in result.pop("commits").items():
            result[key] = {"commit": enabled}
        for mode, policy in result.pop("update_spec").items():
            result[mode]["updateSpec"] = policy
        return {k: str(v) if isinstance(v, Path) else v for k, v in result.items()}


def _user_config() -> Path:
    if os.name == "nt":
        base = os.environ.get("APPDATA") or Path.home() / "AppData/Roaming"
    else:
        base = os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config"
    return Path(base) / "fernflow/config.json"


def _has_trellis(project: Path) -> bool:
    base = project / ".trellis"
    return ((base / "tasks").is_dir() or (base / "spec").is_dir()
            or (base / ".version").is_file() or (project / TRELLIS_CONFIG).is_file())


def _has_fernflow(project: Path) -> bool:
    root = project / ".fernflow"
    if not root.exists():
        return False
    # 安装器单独创建的忽略文件、升级备份目录/旧备份和运行期遥测目录不代表子仓另有任务库。保留空目录的旧标记语义。
    if is_link(root.lstat()) or not (root / ".gitignore").is_file():
        return True
    return any(p.name not in (".gitignore", RUNTIME_DIR_NAME, UPGRADE_BACKUP_DIR_NAME)
               and not p.name.startswith(UPGRADE_BACKUP_PREFIX)
               for p in root.iterdir())


def _discover(cwd: Path) -> Path:
    home = Path.home().resolve()
    git_root = None
    found = None
    for directory in (cwd, *cwd.parents):
        if directory == home:
            break
        if git_root is None and (directory / ".git").exists():
            git_root = directory
        # 子仓的 Git 边界不一定是父仓统一管理任务的边界。
        if (_has_fernflow(directory) or _has_trellis(directory)
                or any((directory / key).exists() for key in (*_LOCAL, *_SHARED))):
            if found is not None:
                raise ValueError(
                    f"发现多个项目：最近子仓 {found}、上层工作区 {directory}，"
                    f"请用 --project {found}（或 --project {directory}）指定，或设置 FERNFLOW_PROJECT"
                )
            found = directory
    if cwd == home:
        raise ValueError("不能将用户主目录作为项目，请用 --project 指定")
    return found or git_root or cwd


def _inside(project: Path, value: str, *, write: bool = False) -> Path:
    path = Path(value)
    if path.anchor or ".." in path.parts or not path.parts:
        raise ValueError(f"路径必须是项目内的相对路径：{value}")
    # 先核对原始路径，再 resolve；否则仓内链接会掩盖 Trellis 数据源的身份。
    if write:
        part = project
        for segment in path.parts:
            part /= segment
            try:
                info = part.lstat()
            except FileNotFoundError:
                break
            if is_link(info):
                raise ValueError(f'拒绝通过目录链接写入：{part}')
    try:
        target = (project / path).resolve()
    except RuntimeError as exc:
        raise ValueError(f"符号链接循环：{value}") from exc
    if project not in target.parents:
        raise ValueError(f"路径超出项目范围：{value}")
    return target


def _parse_verify_command(name: str, raw: object, source: str) -> dict[str, object]:
    if not isinstance(name, str) or not _CMD_NAME_RE.fullmatch(name):
        raise ValueError(f"{source} 的 verify.commands 命令名无效：{name!r}")
    if isinstance(raw, str):
        if not raw.strip():
            raise ValueError(f"{source} 的 verify.commands.{name} 必须是非空字符串")
        return {"cmd": raw.strip(), "cwd": None, "timeout": 300, "required": True}
    if not isinstance(raw, dict):
        raise ValueError(f"{source} 的 verify.commands.{name} 必须是字符串或 JSON 对象")
    allowed = {"cmd", "cwd", "timeout", "required"}
    if raw.keys() - allowed or "cmd" not in raw:
        raise ValueError(f"{source} 的 verify.commands.{name} 仅支持 {', '.join(sorted(allowed))} 且必须含 cmd")
    cmd = raw["cmd"]
    if not isinstance(cmd, str) or not cmd.strip():
        raise ValueError(f"{source} 的 verify.commands.{name}.cmd 必须是非空字符串")
    cwd = raw.get("cwd")
    if cwd is not None and (not isinstance(cwd, str) or not cwd.strip()):
        raise ValueError(f"{source} 的 verify.commands.{name}.cwd 必须是非空相对路径字符串或 null")
    timeout = raw.get("timeout", 300)
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout <= 0:
        raise ValueError(f"{source} 的 verify.commands.{name}.timeout 必须是正数")
    required = raw.get("required", True)
    if not isinstance(required, bool):
        raise ValueError(f"{source} 的 verify.commands.{name}.required 必须是布尔值")
    return {"cmd": cmd.strip(), "cwd": cwd.strip() if cwd else None, "timeout": timeout, "required": required}


def _parse_stage_hook(stage: str, raw: object, source: str) -> dict[str, object]:
    allowed = {"when", "skill", "checklist", "note", "required"}
    if not isinstance(raw, dict) or raw.keys() - allowed:
        raise ValueError(f"{source} 的 stageHooks.{stage} 条目必须是仅支持 {', '.join(sorted(allowed))} 的 JSON 对象")
    skill = raw.get("skill")
    if skill is not None and (not isinstance(skill, str) or not skill.strip()):
        raise ValueError(f"{source} 的 stageHooks.{stage}.skill 必须是非空字符串")
    checklist = raw.get("checklist")
    if checklist is not None:
        if (not isinstance(checklist, list) or not checklist
                or any(not isinstance(item, str) or not item.strip() for item in checklist)):
            raise ValueError(f"{source} 的 stageHooks.{stage}.checklist 必须是非空字符串数组")
        checklist = [item.strip() for item in checklist]
    if skill is None and checklist is None:
        raise ValueError(f"{source} 的 stageHooks.{stage} 条目必须至少包含 skill 或 checklist")
    when = raw.get("when", [])
    if not isinstance(when, list) or any(not isinstance(pat, str) or not pat.strip() for pat in when):
        raise ValueError(f"{source} 的 stageHooks.{stage}.when 必须是非空字符串数组")
    note = raw.get("note")
    if note is not None and (not isinstance(note, str) or not note.strip()):
        raise ValueError(f"{source} 的 stageHooks.{stage}.note 必须是非空字符串")
    required = raw.get("required", False)
    if not isinstance(required, bool):
        raise ValueError(f"{source} 的 stageHooks.{stage}.required 必须是布尔值")
    entry: dict[str, object] = {
        "when": [pat.strip() for pat in when],
        "required": required,
    }
    if skill is not None:
        entry["skill"] = skill.strip()
    if checklist is not None:
        entry["checklist"] = checklist
    if note is not None:
        entry["note"] = note.strip()
    return entry


def _parse_workspace_scope(name: str, raw: object, source: str) -> dict[str, list[str]]:
    validate_scope_name(name, field=f"{source} 的 workspace.scopes 名称")
    allowed = {"spec", "repos"}
    if not isinstance(raw, dict) or raw.keys() - allowed:
        raise ValueError(f"{source} 的 workspace.scopes.{name} 必须是仅支持 {', '.join(sorted(allowed))} 的 JSON 对象")
    parsed: dict[str, list[str]] = {"spec": [], "repos": []}
    for key in ("spec", "repos"):
        if key not in raw:
            continue
        items = raw[key]
        if not isinstance(items, list) or any(not isinstance(item, str) or not item.strip() for item in items):
            raise ValueError(f"{source} 的 workspace.scopes.{name}.{key} 必须是非空字符串数组")
        if key == "spec":
            parsed[key] = [validate_repo_relpath(item, allow_dot=False) for item in items]
        else:
            norm_repos = []
            for item in items:
                val = item.strip()
                if is_remote_url(val):
                    norm_repos.append(val)
                else:
                    norm_repos.append(validate_repo_relpath(val, allow_dot=True))
            parsed[key] = norm_repos
    return parsed


def _read(path: Path, warnings: list[str]) -> dict[str, object]:
    try:
        data = load_strict_json(path.read_text(encoding="utf-8-sig"))
    except (ValueError, RecursionError) as exc:
        raise ValueError(f"无法解析配置 {path}：{exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("paths", {}), dict):
        raise ValueError(f"配置及 paths 必须是 JSON 对象：{path}")
    if data.get("version", 1) != 1:
        raise ValueError(f"不支持的配置版本：{path}")
    paths = data.get("paths", {})
    known_top = {"version", "root", "language", "trellis", "paths", "verify",
                 "execution", "review", "stageHooks", "workspace", "push",
                 "telemetry", "feedback", "spec", *COMMIT_GROUPS}
    unknown = data.keys() - known_top
    unknown.update(f"paths.{key}" for key in paths.keys() - {"tasks", "spec"})
    if unknown:
        warnings.append(f"{path} 忽略未知字段：{', '.join(sorted(unknown))}")
    values: dict[str, object] = {k: data[k] for k in ("root", "language", "trellis") if k in data}
    values.update({k: paths[k] for k in ("tasks", "spec") if k in paths})
    for group in COMMIT_GROUPS:
        options = data.get(group, {})
        allowed = {"commit", "updateSpec"} if group in _SPEC_DEFAULTS else {"commit"}
        if not isinstance(options, dict) or options.keys() - allowed:
            raise ValueError(f"{path} 的 {group} 必须是仅支持 {', '.join(sorted(allowed))} 的 JSON 对象")
        values.update({f"{group}.{key}": value for key, value in options.items()})
    if "verify" in data:
        verify = data["verify"]
        allowed_verify = {"gate", "commands", "ci"}
        if not isinstance(verify, dict) or verify.keys() - allowed_verify:
            raise ValueError(f"{path} 的 verify 必须是仅支持 {', '.join(sorted(allowed_verify))} 的 JSON 对象")
        if "gate" in verify:
            values["verify.gate"] = verify["gate"]
        if "commands" in verify:
            cmds = verify["commands"]
            if not isinstance(cmds, dict):
                raise ValueError(f"{path} 的 verify.commands 必须是 JSON 对象")
            for cmd_name, spec in cmds.items():
                values[f"verify.commands.{cmd_name}"] = spec
        if "ci" in verify:
            ci = verify["ci"]
            allowed_ci = set(_VERIFY_CI_DEFAULTS)
            if not isinstance(ci, dict) or ci.keys() - allowed_ci:
                raise ValueError(f"{path} 的 verify.ci 必须是仅支持 {', '.join(sorted(allowed_ci))} 的 JSON 对象")
            for ci_key, ci_val in ci.items():
                values[f"verify.ci.{ci_key}"] = ci_val
    if "execution" in data:
        execution = data["execution"]
        allowed_exec = set(_EXECUTION_DEFAULTS)
        if not isinstance(execution, dict) or execution.keys() - allowed_exec:
            raise ValueError(f"{path} 的 execution 必须是仅支持 {', '.join(sorted(allowed_exec))} 的 JSON 对象")
        for exec_key, exec_val in execution.items():
            values[f"execution.{exec_key}"] = exec_val
    if "review" in data:
        review = data["review"]
        allowed_rev = set(_REVIEW_DEFAULTS)
        if not isinstance(review, dict) or review.keys() - allowed_rev:
            raise ValueError(f"{path} 的 review 必须是仅支持 {', '.join(sorted(allowed_rev))} 的 JSON 对象")
        for rev_key, rev_val in review.items():
            values[f"review.{rev_key}"] = rev_val
    if "stageHooks" in data:
        hooks = data["stageHooks"]
        if not isinstance(hooks, dict) or hooks.keys() - set(_HOOK_STAGES):
            raise ValueError(f"{path} 的 stageHooks 必须是仅支持 {', '.join(_HOOK_STAGES)} 的 JSON 对象")
        for stage_name, stage_items in hooks.items():
            if not isinstance(stage_items, list):
                raise ValueError(f"{path} 的 stageHooks.{stage_name} 必须是数组")
            values[f"stageHooks.{stage_name}"] = stage_items
    if "workspace" in data:
        ws = data["workspace"]
        allowed_ws = set(_WORKSPACE_DEFAULTS)
        if not isinstance(ws, dict) or ws.keys() - allowed_ws:
            raise ValueError(f"{path} 的 workspace 必须是仅支持 {', '.join(sorted(allowed_ws))} 的 JSON 对象")
        if "requireScope" in ws:
            values["workspace.requireScope"] = ws["requireScope"]
        if "sharedSpec" in ws:
            values["workspace.sharedSpec"] = ws["sharedSpec"]
        if "scopes" in ws:
            scopes = ws["scopes"]
            if not isinstance(scopes, dict):
                raise ValueError(f"{path} 的 workspace.scopes 必须是 JSON 对象")
            for scope_name, scope_spec in scopes.items():
                values[f"workspace.scopes.{scope_name}"] = scope_spec
    if "push" in data:
        push = data["push"]
        allowed_push = set(_PUSH_DEFAULTS)
        if not isinstance(push, dict) or push.keys() - allowed_push:
            raise ValueError(f"{path} 的 push 必须是仅支持 {', '.join(sorted(allowed_push))} 的 JSON 对象")
        for push_key, push_val in push.items():
            values[f"push.{push_key}"] = push_val
    if "telemetry" in data:
        telemetry = data["telemetry"]
        allowed_tel = set(_TELEMETRY_DEFAULTS)
        if not isinstance(telemetry, dict) or telemetry.keys() - allowed_tel:
            raise ValueError(f"{path} 的 telemetry 必须是仅支持 {', '.join(sorted(allowed_tel))} 的 JSON 对象")
        for tel_key, tel_val in telemetry.items():
            values[f"telemetry.{tel_key}"] = tel_val
    if "feedback" in data:
        fb = data["feedback"]
        allowed_fb = set(_FEEDBACK_DEFAULTS)
        if not isinstance(fb, dict) or fb.keys() - allowed_fb:
            raise ValueError(f"{path} 的 feedback 必须是仅支持 {', '.join(sorted(allowed_fb))} 的 JSON 对象")
        for fb_key, fb_val in fb.items():
            values[f"feedback.{fb_key}"] = fb_val
    if "spec" in data:
        spec_cfg = data["spec"]
        allowed_spec = set(_SPEC_CONFIG_DEFAULTS)
        if not isinstance(spec_cfg, dict) or spec_cfg.keys() - allowed_spec:
            raise ValueError(f"{path} 的 spec 必须是仅支持 {', '.join(sorted(allowed_spec))} 的 JSON 对象")
        for spec_key, spec_val in spec_cfg.items():
            values[f"spec.{spec_key}"] = spec_val
    return values


def resolve(cwd: Path, *, project: Path | None = None, root: str | None = None,
            trellis: str | None = None, write: bool = False) -> Config:
    """从 cwd 或指定项目解析配置。write 只检查写入前置条件，绝不落盘。"""
    env_project = os.environ.get("FERNFLOW_PROJECT", "").strip()
    if project is not None:
        target_project: Path | None = project
        project_source = "--project"
    elif env_project:
        target_project = Path(env_project)
        project_source = "FERNFLOW_PROJECT"
    else:
        target_project = None
        project_source = "discovery"
    try:
        base = (cwd / target_project if target_project is not None else cwd).resolve(strict=True)
    except RuntimeError as exc:
        raise ValueError("项目路径存在符号链接循环") from exc
    if not base.is_dir():
        raise NotADirectoryError(str(base))
    project = base if target_project is not None else _discover(base)
    warnings: list[str] = []
    values = {"trellis": "ask", "language": "auto"}
    sources = {"project": project_source,
               "trellis": "default", "language": "default"}

    commits = dict.fromkeys(COMMIT_GROUPS, True)
    update_spec = _SPEC_DEFAULTS.copy()
    verify_gate: bool | None = None
    verify_commands: dict[str, dict[str, object]] = {}
    verify_ci: dict[str, object] = {k: (list(v) if isinstance(v, list) else v)
                                    for k, v in _VERIFY_CI_DEFAULTS.items()}
    execution_cfg: dict[str, object] = dict(_EXECUTION_DEFAULTS)
    review_cfg: dict[str, object] = {k: (list(v) if isinstance(v, list) else v)
                                     for k, v in _REVIEW_DEFAULTS.items()}
    stage_hooks: dict[str, list[dict[str, object]]] = {stage: [] for stage in _HOOK_STAGES}
    workspace_cfg: dict[str, object] = {"requireScope": False, "sharedSpec": [], "scopes": {}}
    push_cfg: dict[str, object] = {k: (list(v) if isinstance(v, list) else v)
                                   for k, v in _PUSH_DEFAULTS.items()}
    telemetry_cfg: dict[str, object] = dict(_TELEMETRY_DEFAULTS)
    feedback_cfg: dict[str, object] = dict(_FEEDBACK_DEFAULTS)
    spec_cfg: dict[str, int] = dict(_SPEC_CONFIG_DEFAULTS)
    sources.update({f"{group}.commit": "default" for group in commits})
    sources.update({f"{mode}.updateSpec": "default" for mode in update_spec})
    sources["verify.gate"] = "default"
    sources.update({f"verify.ci.{key}": "default" for key in verify_ci})
    sources.update({f"execution.{key}": "default" for key in execution_cfg})
    sources.update({f"review.{key}": "default" for key in review_cfg})
    sources.update({f"stageHooks.{stage}": "default" for stage in _HOOK_STAGES})
    sources["workspace.requireScope"] = "default"
    sources["workspace.sharedSpec"] = "default"
    sources.update({f"push.{key}": "default" for key in push_cfg})
    sources.update({f"telemetry.{key}": "default" for key in telemetry_cfg})
    sources.update({f"feedback.{key}": "default" for key in feedback_cfg})
    sources.update({f"spec.{key}": "default" for key in spec_cfg})

    def apply(fields: dict, source: str) -> None:
        nonlocal verify_gate
        for key, value in fields.items():
            if key.endswith(".commit"):
                if not isinstance(value, bool):
                    raise ValueError(f"{source} 的 {key} 必须是布尔值")
                commits[key.removesuffix(".commit")] = value
            elif key.endswith(".updateSpec"):
                if value not in ("ask", "auto"):
                    raise ValueError(f"{source} 的 {key} 必须是 ask 或 auto")
                update_spec[key.removesuffix(".updateSpec")] = value
            elif key == "verify.gate":
                if not isinstance(value, bool):
                    raise ValueError(f"{source} 的 verify.gate 必须是布尔值")
                verify_gate = value
            elif key.startswith("verify.commands."):
                cmd_name = key.removeprefix("verify.commands.")
                parsed = _parse_verify_command(cmd_name, value, source)
                if parsed["cwd"] is not None:
                    _inside(project, str(parsed["cwd"]))
                verify_commands[cmd_name] = parsed
            elif key.startswith("verify.ci."):
                ci_key = key.removeprefix("verify.ci.")
                if ci_key == "mode" and value not in _CI_MODES:
                    raise ValueError(f"{source} 的 {key} 必须是 {', '.join(_CI_MODES)} 之一")
                elif ci_key == "provider" and value not in _CI_PROVIDERS:
                    raise ValueError(f"{source} 的 {key} 必须是 {', '.join(_CI_PROVIDERS)} 之一")
                elif ci_key == "command" and value is not None and (not isinstance(value, str) or not value.strip()):
                    raise ValueError(f"{source} 的 {key} 必须是非空字符串或 null")
                elif ci_key == "events":
                    if (not isinstance(value, list) or not value
                            or any(not isinstance(e, str) or e not in _CI_EVENTS for e in value)):
                        raise ValueError(f"{source} 的 {key} 必须是仅含 {', '.join(_CI_EVENTS)} 的非空数组")
                    value = list(dict.fromkeys(value))
                elif ci_key in ("timeoutSeconds", "startupGraceSeconds"):
                    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
                        raise ValueError(f"{source} 的 {key} 必须是正数")
                elif ci_key == "onFailure" and value not in _CI_ON_FAILURE:
                    raise ValueError(f"{source} 的 {key} 必须是 {', '.join(_CI_ON_FAILURE)} 之一")
                elif ci_key == "maxFixRounds":
                    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                        raise ValueError(f"{source} 的 {key} 必须是非负整数")
                verify_ci[ci_key] = value.strip() if isinstance(value, str) else value
            elif key.startswith("execution."):
                exec_key = key.removeprefix("execution.")
                if exec_key == "subagent" and value not in _SUBAGENT_POLICIES:
                    raise ValueError(f"{source} 的 {key} 必须是 {', '.join(_SUBAGENT_POLICIES)} 之一")
                execution_cfg[exec_key] = value
            elif key.startswith("review."):
                rev_key = key.removeprefix("review.")
                if rev_key == "mode" and value not in _REVIEW_MODES:
                    raise ValueError(f"{source} 的 {key} 必须是 {', '.join(_REVIEW_MODES)} 之一")
                elif rev_key == "minChangedFiles":
                    if value is not None and (isinstance(value, bool) or not isinstance(value, int) or value < 1):
                        raise ValueError(f"{source} 的 {key} 必须是正整数或 null")
                elif rev_key == "paths":
                    if not isinstance(value, list) or any(not isinstance(p, str) or not p.strip() for p in value):
                        raise ValueError(f"{source} 的 {key} 必须是非空字符串数组")
                    value = [p.strip() for p in value]
                review_cfg[rev_key] = value
            elif key.startswith("stageHooks."):
                stage_name = key.removeprefix("stageHooks.")
                stage_hooks[stage_name] = [_parse_stage_hook(stage_name, item, source) for item in value]
            elif key == "workspace.requireScope":
                if not isinstance(value, bool):
                    raise ValueError(f"{source} 的 workspace.requireScope 必须是布尔值")
                workspace_cfg["requireScope"] = value
            elif key == "workspace.sharedSpec":
                if not isinstance(value, list) or any(not isinstance(p, str) or not p.strip() for p in value):
                    raise ValueError(f"{source} 的 workspace.sharedSpec 必须是非空字符串数组")
                workspace_cfg["sharedSpec"] = [validate_repo_relpath(p, allow_dot=False) for p in value]
            elif key.startswith("workspace.scopes."):
                scope_name = key.removeprefix("workspace.scopes.")
                workspace_cfg["scopes"][scope_name] = _parse_workspace_scope(scope_name, value, source)  # type: ignore[index]
            elif key.startswith("push."):
                push_key = key.removeprefix("push.")
                if push_key == "mode" and value not in _PUSH_MODES:
                    raise ValueError(f"{source} 的 {key} 必须是 {', '.join(_PUSH_MODES)} 之一")
                elif push_key == "protectedBranches":
                    if (not isinstance(value, list)
                            or any(not isinstance(b, str) or not b.strip() for b in value)):
                        raise ValueError(f"{source} 的 {key} 必须是非空字符串数组")
                    value = [b.strip() for b in value]
                elif push_key == "remote":
                    if (not isinstance(value, str) or not value.strip()
                            or any(ch.isspace() for ch in value.strip())
                            or value.strip().startswith("-")):
                        raise ValueError(f"{source} 的 {key} 必须是有效的远端名称")
                    value = value.strip()
                elif push_key == "setUpstream":
                    if not isinstance(value, bool):
                        raise ValueError(f"{source} 的 {key} 必须是布尔值")
                push_cfg[push_key] = value
            elif key.startswith("telemetry."):
                tel_key = key.removeprefix("telemetry.")
                if tel_key == "enabled":
                    if not isinstance(value, bool):
                        raise ValueError(f"{source} 的 {key} 必须是布尔值")
                elif tel_key == "retentionDays":
                    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                        raise ValueError(f"{source} 的 {key} 必须是非负整数")
                telemetry_cfg[tel_key] = value
            elif key.startswith("feedback."):
                fb_key = key.removeprefix("feedback.")
                if fb_key == "mode" and (not isinstance(value, str) or value not in _FEEDBACK_MODES):
                    raise ValueError(f"{source} 的 {key} 必须是 {', '.join(_FEEDBACK_MODES)} 之一")
                feedback_cfg[fb_key] = value
            elif key.startswith("spec."):
                spec_key = key.removeprefix("spec.")
                if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                    raise ValueError(f"{source} 的 {key} 必须是正整数")
                spec_cfg[spec_key] = value
            else:
                if not isinstance(value, str) or not value.strip():
                    raise ValueError(f"{source} 的 {key} 必须是非空字符串")
                if key == "trellis" and value not in _POLICIES:
                    raise ValueError(f"{source} 的 trellis 策略无效：{value}")
                values[key] = value
            sources[key] = source

    shared = [k for k in _SHARED if (project / k).exists() or (project / k).is_symlink()]
    if len(shared) > 1:
        warnings.append(f"使用 {shared[0]}，忽略重复配置：{', '.join(shared[1:])}")
    local = [k for k in _LOCAL if (project / k).exists() or (project / k).is_symlink()]
    if len(local) > 1:
        warnings.append(f"使用 {local[0]}，忽略重复本机配置：{', '.join(local[1:])}")
    user = _user_config()
    if user.exists() or user.is_symlink():
        apply(_read(user, warnings), str(user))
    for key in (*shared[:1], *local[:1]):
        path = _inside(project, key)
        apply(_read(path, warnings), str(path))
    for key, arg in (("root", root), ("trellis", trellis)):
        env = f"FERNFLOW_{key.upper()}"
        if env in os.environ:
            apply({key: os.environ[env]}, env)
        if arg is not None:
            apply({key: arg}, f"--{key}")
    if "FERNFLOW_FEEDBACK" in os.environ:
        apply({"feedback.mode": os.environ["FERNFLOW_FEEDBACK"].strip()}, "FERNFLOW_FEEDBACK")

    policy = values["trellis"]
    existing = _has_trellis(project)
    # 两套任务同时存在时，全局偏好不足以代表本项目的数据源选择。
    dual = (project / ".fernflow/tasks").is_dir() and (project / ".trellis/tasks").is_dir()
    chosen = any(sources.get(k) not in (None, "default", str(user))
                 for k in ("root", "tasks", "trellis"))
    if (dual and not chosen) or (existing and policy == "ask" and "root" not in values):
        message = "发现已有 .trellis，请先通过 --trellis 选择接入策略或用 --root 指定数据目录"
        if write:
            raise TrellisChoiceRequired(message)
        warnings.append(message)
    if "root" not in values:
        if existing and policy == "reuse":
            apply({"root": ".trellis"}, sources["trellis"])
        else:
            apply({"root": ".fernflow"}, "default")
    if existing and policy == "spec-only" and "spec" not in values:
        apply({"spec": ".trellis/spec"}, sources["trellis"])

    # 即使没有路径覆盖，也要检查 tasks、spec 自身是否为指向项目外的链接。
    dirs = {}
    for key in ("root", "tasks", "spec"):
        path = _inside(project, values.get(key, f"{values['root']}/{key}"), write=write)
        if path.exists() and not path.is_dir():
            raise NotADirectoryError(str(path))
        dirs[key] = path
        sources.setdefault(key, sources["root"])
    tasks, spec = dirs["tasks"], dirs["spec"]
    if any(part.casefold() == '.git' for path in dirs.values() for part in path.parts):
        raise ValueError('不能将 Git 内部目录作为数据源')
    if write and any(part.casefold() == '.trellis' for part in tasks.parts):
        if tasks != project / '.trellis/tasks' or any(part.casefold() == '.trellis' for part in project.parts):
            raise ValueError('任务写入只支持当前项目的 .trellis/tasks，请用 --project 选择对应仓库')
    if tasks.is_relative_to(project / '.trellis'):
        if policy in ('ignore', 'spec-only') or tasks != project / '.trellis/tasks':
            raise ValueError('任务路径与 Trellis 接入策略冲突，请检查 root 和 paths.tasks')
    if tasks.is_relative_to(spec) or spec.is_relative_to(tasks):
        raise ValueError(f"任务和规范目录不可重叠：{tasks}、{spec}")
    if verify_ci["provider"] == "command" and not verify_ci["command"]:
        raise ValueError("verify.ci.provider 为 command 时必须配置 verify.ci.command")
    effective_gate = verify_gate if verify_gate is not None else any(
        bool(item["required"]) for item in verify_commands.values()
    )
    verify_cfg: dict[str, object] = {
        "gate": effective_gate,
        "commands": verify_commands,
        "ci": verify_ci,
    }
    return Config(project, dirs["root"], tasks, spec, policy, values["language"],
                  commits, update_spec, verify_cfg, execution_cfg, review_cfg,
                  stage_hooks, workspace_cfg, push_cfg, telemetry_cfg, feedback_cfg,
                  spec_cfg, sources, warnings)


def feedback_hint(cfg: Config) -> str | None:
    """按生效 feedback.mode 返回收尾阶段给 Agent 的轻量反馈提示；关闭时返回 None。"""
    mode = str(cfg.feedback.get("mode", "off"))
    if mode == "on-friction":
        return (
            "若本次任务中遇到 FernFlow 命令报错、文档不清或流程摩擦，请用 "
            "task feedback add --category cli|doc|workflow|bug|idea --summary \"<简述>\" 记录；"
            "一路顺畅请跳过，勿写进业务 PRD。"
        )
    if mode == "always":
        return (
            "请用 task feedback add --category cli|doc|workflow|bug|idea --summary \"<简述>\" "
            "简短记录本次使用 FernFlow 的体验或改进建议，勿写进业务 PRD。"
        )
    return None
