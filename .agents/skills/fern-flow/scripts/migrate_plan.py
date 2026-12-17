"""只读扫描 Trellis 受管资产、检查活跃会话并生成迁移计划。"""

from __future__ import annotations

import hashlib
import os
import stat
from pathlib import Path

from migrate_patch import (HOOK_JSON_FILES, MIXED_FILES, PI_SETTINGS_FILE, patch_hook_json,
                           patch_managed_markdown, patch_pi_settings, plan_fernflow_config)
from storage import is_link, load_strict_json

BACKUP_ROOT = '.trellis/.fernflow-migrated'
PRESERVED_TRELLIS_DIRS = ('tasks', 'spec', 'workspace')
_IGNORED_TRELLIS_PREFIXES = ('.trellis/tasks/', '.trellis/spec/', '.trellis/workspace/',
                             '.trellis/.runtime/', '.trellis/.fernflow-migrated/')
_TRELLIS_SCAFFOLD_EXTRA = ('.trellis/.version', '.trellis/.template-hashes.json')
_CONSERVATIVE_CONFIGS = ('.codex/config.toml',)

_FALLBACK_TRELLIS_DIRS = (
    '.trellis/scripts', '.trellis/agents', '.claude/commands/trellis', '.qoder/commands/trellis',
    '.zcode/commands/trellis', '.omp/commands/trellis', '.pi/extensions/trellis',
)
_FALLBACK_TRELLIS_FILES = ('.trellis/workflow.md', '.trellis/config.yaml', '.dsh/DSH.md')
_FALLBACK_HOOK_NAMES = ('session-start.py', 'inject-workflow-state.py', 'inject-subagent-context.py',
                        'inject-shell-session-context.py', 'ralph-loop.py')
_FALLBACK_HOOK_DIRS = ('.claude/hooks', '.codex/hooks', '.qoder/hooks', '.zcode/hooks')
_FALLBACK_SKILL_PARENTS = ('.claude/skills', '.agents/skills', '.qoder/skills',
                           '.zcode/skills', '.omp/skills', '.pi/skills', '.dsh/skills')
_FALLBACK_AGENT_PARENTS = ('.claude/agents', '.codex/agents', '.qoder/agents', '.zcode/agents', '.omp/agents')


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def lstat_safe(path: Path) -> os.stat_result | None:
    try:
        return path.lstat()
    except FileNotFoundError:
        return None


def safe_rel(root: Path, rel: str) -> Path:
    """校验相对路径在 root 内且沿途无符号链接或重解析点。"""
    path = Path(rel)
    if path.anchor or not path.parts or '..' in path.parts:
        raise ValueError(f'非法项目相对路径：{rel}')
    if any(part.casefold() == '.git' for part in path.parts):
        raise ValueError(f'禁止触碰 Git 内部路径：{rel}')
    part = root
    for segment in path.parts:
        part /= segment
        info = lstat_safe(part)
        if info is None:
            break
        if is_link(info):
            raise ValueError(f'拒绝通过符号链接操作：{rel}')
    return root / path


def _is_cache_path(rel: str) -> bool:
    return '__pycache__' in Path(rel).parts or rel.endswith('.pyc')


def _is_ignored_trellis(rel: str) -> bool:
    return any(rel.startswith(prefix) for prefix in _IGNORED_TRELLIS_PREFIXES)


def _check_active_sessions(project: Path, blockers: list[str]) -> None:
    base = project / '.trellis'
    legacy = base / '.current-task'
    info = lstat_safe(legacy)
    if info is not None:
        if is_link(info) or not stat.S_ISREG(info.st_mode):
            blockers.append('无法安全核实 .trellis/.current-task（非普通文件或符号链接）')
        elif (ref := legacy.read_text(encoding='utf-8-sig').strip()):
            blockers.append(f'检测到活跃 Trellis 任务指针（.trellis/.current-task → {ref}），请先结束会话')

    sessions = base / '.runtime/sessions'
    s_info = lstat_safe(sessions)
    if s_info is None:
        return
    if is_link(s_info) or not stat.S_ISDIR(s_info.st_mode):
        blockers.append('无法安全核实 .trellis/.runtime/sessions（非目录或符号链接）')
        return
    for entry in sorted(sessions.iterdir()):
        if entry.suffix.lower() != '.json':
            continue
        e_info = lstat_safe(entry)
        if e_info is None:
            continue
        if is_link(e_info) or not stat.S_ISREG(e_info.st_mode):
            blockers.append(f'无法安全核实 Trellis 会话文件：{entry.name}')
            continue
        try:
            data = load_strict_json(entry.read_text(encoding='utf-8-sig'))
        except (ValueError, RecursionError, OSError) as exc:
            blockers.append(f'无法解析 Trellis 会话 {entry.name}：{exc}')
            continue
        if not isinstance(data, dict):
            blockers.append(f'Trellis 会话格式异常：{entry.name}')
            continue
        ref = data.get('current_task')
        if isinstance(ref, str) and ref.strip():
            blockers.append(f'检测到活跃 Trellis 会话占用（{entry.name} → {ref.strip()}），请先结束或清理会话')
        elif ref not in (None, ''):
            blockers.append(f'Trellis 会话 current_task 非法：{entry.name}')


def _read_template_hashes(project: Path, blockers: list[str]) -> dict[str, str] | None:
    path = project / '.trellis/.template-hashes.json'
    info = lstat_safe(path)
    if info is None:
        return None
    if is_link(info) or not stat.S_ISREG(info.st_mode):
        blockers.append('.trellis/.template-hashes.json 不是普通文件或为符号链接')
        return None
    try:
        data = load_strict_json(path.read_text(encoding='utf-8-sig'))
    except (ValueError, RecursionError, OSError) as exc:
        blockers.append(f'无法解析 .trellis/.template-hashes.json：{exc}')
        return None
    if not isinstance(data, dict) or not isinstance(data.get('hashes'), dict):
        blockers.append('.trellis/.template-hashes.json 缺少有效的 hashes 映射')
        return None
    result = {}
    for key, value in data['hashes'].items():
        if not isinstance(key, str) or not isinstance(value, str):
            blockers.append('.trellis/.template-hashes.json 含非法键值')
            return None
        norm = key.replace('\\', '/')
        while norm.startswith('./'):
            norm = norm[2:]
        result[norm] = value
    return result


def _walk_regular_files(project: Path, rel_dir: str, blockers: list[str]) -> list[str]:
    root = project / rel_dir
    info = lstat_safe(root)
    if info is None:
        return []
    if is_link(info):
        blockers.append(f'检测到符号链接目录，拒绝处理：{rel_dir}')
        return []
    if not stat.S_ISDIR(info.st_mode):
        return []
    found, pending = [], [root]
    while pending:
        current = pending.pop()
        for entry in sorted(current.iterdir()):
            rel = entry.relative_to(project).as_posix()
            if _is_cache_path(rel):
                continue
            e_info = lstat_safe(entry)
            if e_info is None:
                continue
            if is_link(e_info):
                blockers.append(f'检测到符号链接，拒绝处理：{rel}')
            elif stat.S_ISDIR(e_info.st_mode):
                pending.append(entry)
            elif stat.S_ISREG(e_info.st_mode):
                found.append(rel)
    return found


def _discover_fallback_files(project: Path, blockers: list[str]) -> list[str]:
    candidates: set[str] = set()
    for rel_dir in _FALLBACK_TRELLIS_DIRS:
        candidates.update(_walk_regular_files(project, rel_dir, blockers))
    singles = (*_FALLBACK_TRELLIS_FILES, *(f'{d}/{n}' for d in _FALLBACK_HOOK_DIRS for n in _FALLBACK_HOOK_NAMES))
    for parent in _FALLBACK_AGENT_PARENTS:
        p_info = lstat_safe(project / parent)
        if p_info is not None and not is_link(p_info) and stat.S_ISDIR(p_info.st_mode):
            singles += tuple(f'{parent}/{c.name}' for c in sorted((project / parent).iterdir()) if c.name.startswith('trellis-'))
    for rel in singles:
        info = lstat_safe(project / rel)
        if info is None:
            continue
        if is_link(info):
            blockers.append(f'检测到符号链接，拒绝处理：{rel}')
        elif stat.S_ISREG(info.st_mode):
            candidates.add(rel)
    for parent in _FALLBACK_SKILL_PARENTS:
        p_info = lstat_safe(project / parent)
        if p_info is not None and not is_link(p_info) and stat.S_ISDIR(p_info.st_mode):
            for child in sorted((project / parent).iterdir()):
                if child.name.startswith('trellis-'):
                    candidates.update(_walk_regular_files(project, f'{parent}/{child.name}', blockers))
    return sorted(candidates)


def build_plan(project: Path, *, mode: str, trellis_policy: str, include_modified: bool) -> dict:
    """构建只读迁移计划，不触碰任何目标文件。"""
    base = project / '.trellis'
    base_info = lstat_safe(base)
    if base_info is None:
        raise ValueError(f'项目未发现 .trellis 目录：{project}')
    if is_link(base_info) or not stat.S_ISDIR(base_info.st_mode):
        raise ValueError(f'拒绝通过非目录或符号链接迁移：{base}')

    blockers: list[str] = []
    warnings: list[str] = []
    manual: list[dict[str, str]] = []
    whole_files: set[str] = set()
    patches: dict[str, tuple[bytes, str]] = {}

    _check_active_sessions(project, blockers)
    template_hashes = _read_template_hashes(project, blockers)
    source = 'template-hashes' if template_hashes is not None else 'heuristic'
    preserved = [f'.trellis/{name}' for name in PRESERVED_TRELLIS_DIRS if (base / name).exists()]

    if template_hashes is not None:
        for rel, expected_hash in sorted(template_hashes.items()):
            if _is_ignored_trellis(rel) or _is_cache_path(rel) or rel in MIXED_FILES:
                continue
            try:
                path = safe_rel(project, rel)
            except ValueError as exc:
                blockers.append(str(exc))
                continue
            info = lstat_safe(path)
            if info is None:
                continue
            if not stat.S_ISREG(info.st_mode):
                blockers.append(f'受管目标不是普通文件：{rel}')
                continue
            if sha256(path.read_bytes()) == expected_hash:
                whole_files.add(rel)
            elif include_modified and rel not in _CONSERVATIVE_CONFIGS:
                whole_files.add(rel)
                warnings.append(f'按 --include-modified 纳入已修改文件：{rel}')
            else:
                reason = ('受管配置文件已被手工修改，默认保留以便人工核对' if rel in _CONSERVATIVE_CONFIGS
                          else '文件已被手工修改，默认跳过；核对后可加 --include-modified 一并迁移')
                manual.append({'path': rel, 'reason': reason})
    else:
        warnings.append('未发现 .trellis/.template-hashes.json，已按高确定性路径兜底扫描')
        whole_files.update(rel for rel in _discover_fallback_files(project, blockers) if rel not in MIXED_FILES)

    for rel in _TRELLIS_SCAFFOLD_EXTRA:
        try:
            path = safe_rel(project, rel)
        except ValueError as exc:
            blockers.append(str(exc))
            continue
        info = lstat_safe(path)
        if info is not None and stat.S_ISREG(info.st_mode):
            whole_files.add(rel)

    for rel in MIXED_FILES:
        try:
            path = safe_rel(project, rel)
        except ValueError as exc:
            blockers.append(str(exc))
            continue
        info = lstat_safe(path)
        if info is None:
            continue
        if not stat.S_ISREG(info.st_mode):
            blockers.append(f'混合配置文件不是普通文件：{rel}')
            continue
        raw = path.read_bytes()
        try:
            if rel in HOOK_JSON_FILES:
                kind, new_bytes, summary = patch_hook_json(rel, raw)
            elif rel == PI_SETTINGS_FILE:
                matched = bool(template_hashes and template_hashes.get(rel) == sha256(raw))
                kind, new_bytes, summary = patch_pi_settings(raw, matched)
            else:
                kind, new_bytes, summary = patch_managed_markdown(rel, raw)
        except (ValueError, RecursionError, UnicodeError) as exc:
            blockers.append(str(exc))
            continue
        if kind == 'whole':
            whole_files.add(rel)
        elif kind == 'patch' and new_bytes is not None:
            patches[rel] = (new_bytes, summary)

    config_plan = plan_fernflow_config(project, trellis_policy, blockers, safe_rel, lstat_safe)
    return {
        'mode': mode, 'trellis_policy': trellis_policy, 'source': source, 'preserved': preserved,
        'whole_files': sorted(whole_files), 'patches': patches, 'config_plan': config_plan,
        'manual': manual, 'blockers': blockers, 'warnings': warnings,
    }
