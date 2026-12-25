"""FernFlow 跨父仓历史任务合并导入引擎（两阶段 Plan -> Apply，仅使用 Python 标准库）。"""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from catalog import Catalog
from config import Config
from repos import (
    dedupe_repos,
    discover_workspace_repos,
    normalize_repo_entry,
    validate_repo_relpath,
    validate_scope_name,
)
from storage import (
    ARCHIVE_MONTH_RE,
    TASK_DIR_RE,
    atomic_replace,
    check_name,
    is_link,
    load_strict_json,
    validate_record,
)

DEFAULT_SKIP_DIRS = frozenset({'00-bootstrap-guidelines'})

_STATUS_MAP = {
    'done': 'completed',
    'finished': 'completed',
    'closed': 'completed',
    'complete': 'completed',
    'completed': 'completed',
    'active': 'in_progress',
    'wip': 'in_progress',
    'in-progress': 'in_progress',
    'in progress': 'in_progress',
    'in_progress': 'in_progress',
    'working': 'in_progress',
    'todo': 'planning',
    'draft': 'planning',
    'pending': 'planning',
    'new': 'planning',
    'open': 'planning',
    'planned': 'planning',
    'planning': 'planning',
}

_PRIORITY_MAP = {
    'p0': 'P0',
    'p1': 'P1',
    'p2': 'P2',
    'p3': 'P3',
    'critical': 'P0',
    'urgent': 'P0',
    'high': 'P1',
    'medium': 'P2',
    'normal': 'P2',
    'low': 'P3',
}

_TOKEN_SPLIT_RE = re.compile(r'[,;\s]+')
_SCOPE_SPLIT_RE = re.compile(r'[,;\s/|]+')
_STR_FIELDS = ('description', 'creator', 'assignee', 'createdAt', 'notes')
_NULLABLE_STR_FIELDS = (
    'dev_type', 'package', 'completedAt', 'branch', 'base_branch',
    'worktree_path', 'commit', 'pr_url',
)


@dataclass
class SourceSpec:
    """单个待导入源父仓的解析结果。"""

    raw: str
    root: Path
    tasks_dir: Path
    label: str
    scope: str | None


@dataclass
class PlannedTask:
    """单条已完成规范化与冲突预检、待落盘的任务计划。"""

    dir_name: str
    source_label: str
    src_dir: Path
    dst_dir: Path
    archived: bool
    month: str | None
    record: dict
    repairs: list[str] = field(default_factory=list)
    repos_inferred: bool = False
    legacy_scope_saved: bool = False


@dataclass
class ImportPlan:
    """跨父仓导入的完整只读规划结果。"""

    on_collision: str
    sources: list[SourceSpec]
    ready: list[PlannedTask] = field(default_factory=list)
    skipped: list[dict[str, object]] = field(default_factory=list)
    collisions: list[dict[str, object]] = field(default_factory=list)
    repaired: list[dict[str, object]] = field(default_factory=list)
    by_source: dict[str, dict[str, object]] = field(default_factory=dict)

    def to_report(self, *, mode: str, validation: dict[str, object] | None = None,
                  written_dirs: list[str] | None = None) -> dict[str, object]:
        active_ready = sum(1 for item in self.ready if not item.archived)
        archived_ready = sum(1 for item in self.ready if item.archived)
        report: dict[str, object] = {
            'mode': mode,
            'on_collision': self.on_collision,
            'can_apply': not (self.on_collision == 'abort' and bool(self.collisions)),
            'total_ready': len(self.ready),
            'active_ready': active_ready,
            'archived_ready': archived_ready,
            'skipped_count': len(self.skipped),
            'collision_count': len(self.collisions),
            'repos_inferred_count': sum(1 for item in self.ready if item.repos_inferred),
            'legacy_scopes_saved_count': sum(1 for item in self.ready if item.legacy_scope_saved),
            'repaired_count': len(self.repaired),
            'by_source': self.by_source,
            'collisions': self.collisions,
            'repaired': self.repaired,
            'skipped': self.skipped,
        }
        if written_dirs is not None:
            report['written_count'] = len(written_dirs)
            report['written_dirs'] = written_dirs
        if validation is not None:
            report['validation'] = validation
        return report


def _lstat_opt(path: Path) -> os.stat_result | None:
    try:
        return path.lstat()
    except FileNotFoundError:
        return None


def _ensure_not_symlink(path: Path) -> os.stat_result:
    info = _lstat_opt(path)
    if info is None:
        raise ValueError(f'路径不存在：{path}')
    if is_link(info):
        raise ValueError(f'拒绝跟随符号链接：{path}')
    return info


def _ensure_no_symlink_ancestors(root: Path, target: Path) -> None:
    """确认从 root 到 target（允许末尾尚不存在）沿途无符号链接。"""
    root_abs = root.resolve()
    target_abs = target.absolute()
    try:
        rel = target_abs.relative_to(root_abs)
    except ValueError:
        rel = None
    if rel is None:
        return
    cur = root_abs
    for part in rel.parts:
        cur = cur / part
        info = _lstat_opt(cur)
        if info is None:
            break
        if is_link(info):
            raise ValueError(f'目标路径包含符号链接，拒绝写入：{cur}')


def _ensure_no_symlinks_in_tree(directory: Path) -> None:
    """递归校验任务目录内所有文件与子目录均不含符号链接。"""
    info = _ensure_not_symlink(directory)
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError(f'任务路径不是普通目录：{directory}')
    stack = [directory]
    while stack:
        cur = stack.pop()
        for entry in sorted(cur.iterdir(), key=lambda p: p.name):
            entry_info = _lstat_opt(entry)
            if entry_info is None:
                continue
            if is_link(entry_info):
                raise ValueError(f'拒绝跟随任务目录内的符号链接：{entry}')
            if stat.S_ISDIR(entry_info.st_mode):
                stack.append(entry)
            elif not stat.S_ISREG(entry_info.st_mode):
                raise ValueError(f'任务目录内存在非普通文件条目：{entry}')


def _validate_target_scope(cfg: Config, scope: str | None) -> str | None:
    if scope is None:
        return None
    clean = validate_scope_name(scope, field='scope')
    ws_scopes = cfg.workspace.get('scopes') if isinstance(cfg.workspace, dict) else None
    if isinstance(ws_scopes, dict) and ws_scopes and clean not in ws_scopes:
        raise ValueError(f'目标 scope 未在 workspace.scopes 中定义：{clean}')
    return clean


def _parse_source_arg(cfg: Config, raw: str, default_scope: str | None) -> tuple[Path, str | None]:
    text = raw.strip()
    if not text:
        raise ValueError('--from 源路径不能为空')
    candidate = Path(text)
    if not candidate.is_absolute():
        candidate = cfg.project / candidate
    if '=' in text and _lstat_opt(candidate) is None:
        path_part, _, scope_part = text.rpartition('=')
        path_part = path_part.strip()
        scope_part = scope_part.strip()
        if not path_part:
            raise ValueError(f'无效的 --from 参数：{raw!r}')
        if not scope_part:
            raise ValueError(f'--from 中的 scope 不能为空：{raw!r}')
        src_path = Path(path_part)
        if not src_path.is_absolute():
            src_path = cfg.project / src_path
        return src_path, _validate_target_scope(cfg, scope_part)
    return candidate, _validate_target_scope(cfg, default_scope)


def _detect_source_tasks_dir(src_root: Path) -> Path:
    info = _ensure_not_symlink(src_root)
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError(f'源路径必须是目录：{src_root}')

    for rel_parts in (('.fernflow', 'tasks'), ('.trellis', 'tasks')):
        cur = src_root
        valid = True
        for part in rel_parts:
            cur = cur / part
            p_info = _lstat_opt(cur)
            if p_info is None:
                valid = False
                break
            if is_link(p_info):
                raise ValueError(f'拒绝跟随源任务目录符号链接：{cur}')
            if not stat.S_ISDIR(p_info.st_mode):
                valid = False
                break
        if valid:
            return cur

    # 允许直接传入 tasks/ 目录本身
    if src_root.name == 'tasks' or _lstat_opt(src_root / 'archive') is not None:
        return src_root
    for child in src_root.iterdir():
        c_info = _lstat_opt(child)
        if c_info is not None and not is_link(c_info) and stat.S_ISDIR(c_info.st_mode):
            if _lstat_opt(child / 'task.json') is not None:
                return src_root
    raise ValueError(f'源目录中未找到 .fernflow/tasks、.trellis/tasks 或有效任务目录：{src_root}')


def _source_label(project: Path, src_root: Path) -> str:
    try:
        rel = src_root.resolve().relative_to(project.resolve()).as_posix()
        return rel if rel else '.'
    except ValueError:
        return src_root.name


def resolve_sources(cfg: Config, raw_sources: list[str],
                    default_scope: str | None) -> list[SourceSpec]:
    if not raw_sources:
        raise ValueError('至少需要提供一个 --from 源路径')
    target_tasks_res = cfg.tasks.resolve()
    specs: list[SourceSpec] = []
    seen_tasks_dirs: set[Path] = set()
    for raw in raw_sources:
        src_root, scope = _parse_source_arg(cfg, raw, default_scope)
        tasks_dir = _detect_source_tasks_dir(src_root)
        tasks_res = tasks_dir.resolve()
        if tasks_res == target_tasks_res:
            raise ValueError(f'源任务目录不能与目标任务目录相同：{tasks_dir}')
        if tasks_res in seen_tasks_dirs:
            raise ValueError(f'重复指定了同一个源任务目录：{raw}')
        seen_tasks_dirs.add(tasks_res)
        specs.append(SourceSpec(
            raw=raw,
            root=src_root,
            tasks_dir=tasks_dir,
            label=_source_label(cfg.project, src_root),
            scope=scope,
        ))
    return specs


@dataclass
class RepoIndex:
    """工作区子仓自动索引与显式别名映射表。"""

    by_rel: dict[str, dict[str, str | None]] = field(default_factory=dict)
    aliases: dict[str, dict[str, str | None]] = field(default_factory=dict)
    ambiguous_aliases: set[str] = field(default_factory=set)

    def lookup(self, token: str) -> dict[str, str | None] | None:
        key = token.strip().casefold()
        if not key or key in self.ambiguous_aliases:
            return None
        entry = self.aliases.get(key)
        return dict(entry) if entry is not None else None


def build_repo_index(project: Path, repo_map_path: Path | None = None) -> RepoIndex:
    """结合工作区自动扫描结果与可选 --repo-map JSON 构造子仓别名索引（零硬编码）。"""
    index = RepoIndex()
    for entry in discover_workspace_repos(project):
        rel = entry.get('path')
        if not rel:
            continue
        index.by_rel[rel] = dict(entry)
        index.aliases[rel.casefold()] = dict(entry)
        base = Path(rel).name.casefold()
        if base in index.ambiguous_aliases:
            continue
        existing = index.aliases.get(base)
        if existing is not None and existing.get('path') != rel:
            del index.aliases[base]
            index.ambiguous_aliases.add(base)
        else:
            index.aliases[base] = dict(entry)

    if repo_map_path is not None:
        map_path = repo_map_path if repo_map_path.is_absolute() else project / repo_map_path
        info = _ensure_not_symlink(map_path)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f'--repo-map 必须是普通 JSON 文件：{map_path}')
        try:
            raw_map = load_strict_json(map_path.read_text(encoding='utf-8'))
        except (ValueError, OSError) as exc:
            raise ValueError(f'无法解析 --repo-map 文件 {map_path}：{exc}') from exc
        if not isinstance(raw_map, dict):
            raise ValueError('--repo-map 顶层必须是 JSON 对象（alias -> relpath 或 {path, remote}）')
        for alias_raw, target_raw in raw_map.items():
            if not isinstance(alias_raw, str) or not alias_raw.strip():
                raise ValueError('--repo-map 的别名键必须是非空字符串')
            alias = alias_raw.strip().casefold()
            if isinstance(target_raw, str):
                rel = validate_repo_relpath(target_raw, allow_dot=True)
                entry = dict(index.by_rel[rel]) if rel in index.by_rel else {'path': rel, 'remote': None}
            elif isinstance(target_raw, dict):
                entry = normalize_repo_entry(target_raw)
                if entry['path'] and entry['path'] in index.by_rel and entry['remote'] is None:
                    entry['remote'] = index.by_rel[entry['path']].get('remote')
            else:
                raise ValueError(f'--repo-map[{alias_raw!r}] 必须是相对路径字符串或仓库对象')
            # 显式映射优先于自动扫描产生的同名歧义
            index.ambiguous_aliases.discard(alias)
            index.aliases[alias] = entry
            if entry['path']:
                index.by_rel.setdefault(entry['path'], dict(entry))
                index.aliases[entry['path'].casefold()] = dict(entry)

    return index


def infer_task_repos(*, package: str | None, pr_url: str | None, orig_scope: str | None,
                     repo_index: RepoIndex) -> list[dict[str, str | None]]:
    """按 package -> pr_url -> 旧 scope 优先级高置信度推导关联子仓列表。"""
    matched: list[dict[str, str | None]] = []

    # 1. package 字段（允许逗号/分号/空白分隔，支持 repo/submodule 形态）
    if isinstance(package, str) and package.strip():
        for raw_tok in _TOKEN_SPLIT_RE.split(package.strip()):
            tok = raw_tok.strip().strip('/')
            if not tok:
                continue
            candidates = [tok]
            if '/' in tok:
                parts = [p for p in tok.split('/') if p]
                if parts:
                    candidates.append(parts[0])
                    if parts[-1] != parts[0]:
                        candidates.append(parts[-1])
            for cand in candidates:
                hit = repo_index.lookup(cand)
                if hit is not None:
                    matched.append(hit)
                    break

    long_aliases = sorted(
        (k for k in repo_index.aliases if len(k) > 3 and k not in repo_index.ambiguous_aliases),
        key=len,
        reverse=True,
    )

    # 2. pr_url 路径段匹配（仅匹配长度 > 3 的别名，按长度降序优先，避免短名误伤）
    if isinstance(pr_url, str) and pr_url.strip():
        url_path = urlsplit(pr_url.strip()).path.strip('/')
        segments = [seg.casefold() for seg in url_path.split('/') if seg]
        seg_set = set(segments)
        for alias in long_aliases:
            if '/' in alias:
                if alias in url_path.casefold():
                    hit = repo_index.lookup(alias)
                    if hit is not None:
                        matched.append(hit)
            elif alias in seg_set:
                hit = repo_index.lookup(alias)
                if hit is not None:
                    matched.append(hit)

    # 3. 原 scope 中的明确长仓名（长度 > 3）
    if isinstance(orig_scope, str) and orig_scope.strip():
        scope_tokens = [tok.strip().casefold() for tok in _SCOPE_SPLIT_RE.split(orig_scope) if tok.strip()]
        for tok in sorted(set(scope_tokens), key=len, reverse=True):
            if len(tok) <= 3:
                continue
            hit = repo_index.lookup(tok)
            if hit is not None:
                matched.append(hit)

    return dedupe_repos(matched) if matched else []


def _slug_fallback(dir_name: str) -> str:
    m = TASK_DIR_RE.fullmatch(dir_name)
    cand = m.group(1) if m else dir_name
    try:
        return check_name(cand)
    except ValueError:
        return check_name(dir_name)


def _normalize_string_list(raw: object) -> tuple[list[str], bool]:
    """将可能畸形的列表归一化为字符串数组，返回 (结果, 是否发生修复)。"""
    if isinstance(raw, list) and all(isinstance(v, str) for v in raw):
        return list(raw), False
    items = raw if isinstance(raw, list) else ([raw] if raw is not None else [])
    result: list[str] = []
    for entry in items:
        if isinstance(entry, str):
            text = entry.strip()
        elif isinstance(entry, dict):
            picked = entry.get('title') or entry.get('name') or entry.get('id') or entry.get('description')
            text = picked.strip() if isinstance(picked, str) and picked.strip() else json.dumps(entry, ensure_ascii=False)
        else:
            text = str(entry).strip()
        if text:
            result.append(text)
    return result, True


def _normalize_ref_list(raw: object) -> tuple[list[str], bool]:
    if raw is None:
        return [], False
    if not isinstance(raw, list):
        return [], True
    repaired = False
    seen: set[str] = set()
    cleaned: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            repaired = True
            continue
        cand = item.strip()
        try:
            valid = check_name(cand)
        except ValueError:
            repaired = True
            continue
        if valid != item:
            repaired = True
        if valid in seen:
            repaired = True
            continue
        seen.add(valid)
        cleaned.append(valid)
    return cleaned, repaired


def normalize_task_record(
    raw_data: object,
    *,
    dir_name: str,
    archived: bool,
    target_scope: str | None,
    source_label: str,
    repo_index: RepoIndex,
    configured_scopes: dict[str, object] | None = None,
) -> tuple[dict, list[str], bool, bool]:
    """无损规范化单条历史任务记录，返回 (record, repairs, repos_inferred, legacy_scope_saved)。"""
    if not isinstance(raw_data, dict) or not raw_data:
        raise ValueError(f'{dir_name}/task.json 必须是非空 JSON 对象')

    data = json.loads(json.dumps(raw_data, ensure_ascii=False))
    repairs: list[str] = []
    fallback_slug = _slug_fallback(dir_name)

    # 1. 缺失或非法 id / name / title 补齐
    raw_id = data.get('id')
    try:
        check_name(raw_id)
    except ValueError:
        data['id'] = fallback_slug
        repairs.append('filled_id')

    if 'name' not in data:
        data['name'] = data['id']
        repairs.append('filled_name')
    else:
        try:
            check_name(data['name'])
        except ValueError:
            data['name'] = data['id']
            repairs.append('repaired_name')

    raw_title = data.get('title')
    if not isinstance(raw_title, str) or not raw_title.strip():
        data['title'] = data['name']
        repairs.append('filled_title')

    # 2. 状态归一化
    raw_status = data.get('status')
    if raw_status not in ('planning', 'in_progress', 'completed'):
        mapped = _STATUS_MAP.get(raw_status.strip().lower()) if isinstance(raw_status, str) else None
        if mapped is not None:
            data['status'] = mapped
            repairs.append(f'normalized_status:{raw_status}->{mapped}')
        else:
            fallback_status = 'completed' if archived else 'planning'
            data['status'] = fallback_status
            repairs.append(f'fallback_status:{raw_status!r}->{fallback_status}')

    # 3. priority 归一化
    if 'priority' in data and data['priority'] not in ('P0', 'P1', 'P2', 'P3'):
        raw_prio = data['priority']
        mapped_prio = _PRIORITY_MAP.get(raw_prio.strip().lower()) if isinstance(raw_prio, str) else None
        data['priority'] = mapped_prio or 'P2'
        repairs.append(f'normalized_priority:{raw_prio!r}->{data["priority"]}')

    # 4. 确保 meta 与 meta.fernflow 为合法对象
    meta = data.get('meta')
    if not isinstance(meta, dict):
        if meta is not None:
            repairs.append('repaired_meta')
        meta = {}
        data['meta'] = meta
    if 'fernflow' in meta and not isinstance(meta['fernflow'], dict):
        meta['legacy_fernflow_meta'] = meta['fernflow']
        meta['fernflow'] = {}
        repairs.append('repaired_meta_fernflow')

    # 5. 字符串 / 可空字符串字段防护
    for key in _STR_FIELDS:
        if key in data and not isinstance(data[key], str):
            data[key] = '' if data[key] is None else str(data[key])
            repairs.append(f'coerced_str:{key}')

    for key in _NULLABLE_STR_FIELDS:
        val = data.get(key)
        if val is not None and not isinstance(val, str):
            if isinstance(val, list) and all(isinstance(x, str) for x in val):
                data[key] = ','.join(val)
            else:
                meta[f'legacy_{key}'] = val
                data[key] = None
            repairs.append(f'coerced_nullable_str:{key}')

    # 6. 畸形 subtasks / relatedFiles 清洗并无损留底
    if 'subtasks' in data:
        cleaned_sub, sub_repaired = _normalize_string_list(data['subtasks'])
        if sub_repaired:
            meta.setdefault('legacy_subtasks', data['subtasks'])
            data['subtasks'] = cleaned_sub
            repairs.append('normalized_subtasks')

    if 'relatedFiles' in data:
        cleaned_rel, rel_repaired = _normalize_string_list(data['relatedFiles'])
        if rel_repaired:
            meta.setdefault('legacy_related_files', data['relatedFiles'])
            data['relatedFiles'] = cleaned_rel
            repairs.append('normalized_related_files')

    # 7. parent / children / depends_on 引用清洗
    raw_parent = data.get('parent')
    if raw_parent is not None:
        if not isinstance(raw_parent, str) or not raw_parent.strip():
            data['parent'] = None
            repairs.append('cleared_empty_parent')
        else:
            try:
                data['parent'] = check_name(raw_parent.strip())
                if data['parent'] != raw_parent:
                    repairs.append('trimmed_parent')
            except ValueError:
                meta['legacy_parent'] = raw_parent
                data['parent'] = None
                repairs.append('cleared_invalid_parent')
    else:
        data['parent'] = None

    cleaned_children, ch_repaired = _normalize_ref_list(data.get('children'))
    if ch_repaired or data.get('children') is None:
        data['children'] = cleaned_children
        if ch_repaired:
            repairs.append('repaired_children')

    ff_meta = meta.get('fernflow')
    if isinstance(ff_meta, dict) and 'depends_on' in ff_meta:
        cleaned_deps, dep_repaired = _normalize_ref_list(ff_meta.get('depends_on'))
        if dep_repaired:
            ff_meta['depends_on'] = cleaned_deps
            repairs.append('repaired_depends_on')

    # 8. 旧 scope 无损转存与来源留痕
    raw_scope = data.get('scope')
    orig_scope: str | None = None
    if isinstance(raw_scope, str) and raw_scope.strip():
        orig_scope = raw_scope.strip()
    elif raw_scope is not None:
        orig_scope = str(raw_scope).strip() or None
        repairs.append('coerced_legacy_scope')

    meta['migrated_from'] = source_label
    legacy_scope_saved = False
    if target_scope is not None:
        if orig_scope and orig_scope != target_scope:
            meta['legacy_trellis_scope'] = orig_scope
            legacy_scope_saved = True
        data['scope'] = target_scope
    else:
        if orig_scope:
            scope_valid = True
            try:
                clean_orig = validate_scope_name(orig_scope, field='scope')
            except ValueError:
                scope_valid = False
                clean_orig = None
            if scope_valid and configured_scopes and clean_orig not in configured_scopes:
                scope_valid = False
            if scope_valid:
                data['scope'] = clean_orig
            else:
                meta['legacy_trellis_scope'] = orig_scope
                data['scope'] = None
                legacy_scope_saved = True
                repairs.append('moved_invalid_scope_to_meta')
        else:
            data['scope'] = None

    # 9. 高置信 repos 自动推导（绝不覆盖已有 meta.fernflow.repos）
    existing_repos = meta.get('fernflow', {}).get('repos') if isinstance(meta.get('fernflow'), dict) else None
    repos_inferred = False
    if not existing_repos:
        inferred = infer_task_repos(
            package=data.get('package'),
            pr_url=data.get('pr_url'),
            orig_scope=orig_scope,
            repo_index=repo_index,
        )
        if inferred:
            meta.setdefault('fernflow', {})['repos'] = inferred
            repos_inferred = True

    validated = validate_record(data)
    return validated, repairs, repos_inferred, legacy_scope_saved


def _collect_existing_target_names(tasks_root: Path) -> set[str]:
    """收集目标任务库活跃区与归档区全部已有任务目录名（防止覆写与跨区重名）。"""
    existing: set[str] = set()
    root_info = _lstat_opt(tasks_root)
    if root_info is None:
        return existing
    if is_link(root_info):
        raise ValueError(f'目标任务目录是符号链接：{tasks_root}')
    if not stat.S_ISDIR(root_info.st_mode):
        raise ValueError(f'目标任务路径不是目录：{tasks_root}')

    for entry in tasks_root.iterdir():
        if entry.name.startswith('.') or entry.name == 'archive':
            continue
        info = _lstat_opt(entry)
        if info is not None and not is_link(info) and stat.S_ISDIR(info.st_mode):
            existing.add(entry.name)

    archive_dir = tasks_root / 'archive'
    arch_info = _lstat_opt(archive_dir)
    if arch_info is not None:
        if is_link(arch_info):
            raise ValueError(f'目标归档目录是符号链接：{archive_dir}')
        if stat.S_ISDIR(arch_info.st_mode):
            for month in archive_dir.iterdir():
                if not ARCHIVE_MONTH_RE.fullmatch(month.name):
                    continue
                m_info = _lstat_opt(month)
                if m_info is None or is_link(m_info) or not stat.S_ISDIR(m_info.st_mode):
                    continue
                for entry in month.iterdir():
                    if entry.name.startswith('.'):
                        continue
                    e_info = _lstat_opt(entry)
                    if e_info is not None and not is_link(e_info) and stat.S_ISDIR(e_info.st_mode):
                        existing.add(entry.name)
    return existing


def build_import_plan(
    cfg: Config,
    raw_sources: list[str],
    *,
    default_scope: str | None = None,
    active_only: bool = False,
    repo_map_path: Path | None = None,
    skip_dirs: list[str] | None = None,
    on_collision: str = 'abort',
) -> ImportPlan:
    """阶段 1：只读扫描所有源父仓、构造子仓索引、检测碰撞并完成内存规范化。"""
    if on_collision not in ('abort', 'skip'):
        raise ValueError(f'不支持的碰撞策略：{on_collision!r}')

    sources = resolve_sources(cfg, raw_sources, default_scope)
    repo_index = build_repo_index(cfg.project, repo_map_path)
    effective_skip = set(DEFAULT_SKIP_DIRS)
    for item in skip_dirs or []:
        name = item.strip()
        if name:
            effective_skip.add(name)

    existing_targets = _collect_existing_target_names(cfg.tasks)
    configured_scopes = cfg.workspace.get('scopes') if isinstance(cfg.workspace, dict) else None

    plan = ImportPlan(on_collision=on_collision, sources=sources)
    planned_by_name: dict[str, PlannedTask] = {}

    def _handle_candidate(src: SourceSpec, entry: Path, *, archived: bool, month: str | None) -> None:
        src_stats = plan.by_source[src.label]
        info = _lstat_opt(entry)
        if info is None:
            return
        if is_link(info):
            raise ValueError(f'拒绝跟随源任务符号链接：{entry}')
        if not stat.S_ISDIR(info.st_mode):
            plan.skipped.append({
                'source': src.label, 'dir': entry.name, 'zone': 'archive' if archived else 'active',
                'month': month, 'reason': 'non_directory_entry',
            })
            src_stats['skipped'] += 1
            return
        if entry.name in effective_skip:
            plan.skipped.append({
                'source': src.label, 'dir': entry.name, 'zone': 'archive' if archived else 'active',
                'month': month, 'reason': 'boilerplate_skipped',
            })
            src_stats['skipped'] += 1
            return

        task_json = entry / 'task.json'
        tj_info = _lstat_opt(task_json)
        if tj_info is None:
            plan.skipped.append({
                'source': src.label, 'dir': entry.name, 'zone': 'archive' if archived else 'active',
                'month': month, 'reason': 'missing_task_json',
            })
            src_stats['skipped'] += 1
            return
        if is_link(tj_info) or not stat.S_ISREG(tj_info.st_mode):
            raise ValueError(f'源任务文件不允许链接或非普通文件：{task_json}')

        dir_name = check_name(entry.name)
        _ensure_no_symlinks_in_tree(entry)

        if dir_name in existing_targets:
            plan.skipped.append({
                'source': src.label, 'dir': dir_name, 'zone': 'archive' if archived else 'active',
                'month': month, 'reason': 'target_already_exists',
            })
            src_stats['skipped'] += 1
            return

        if dir_name in planned_by_name:
            first = planned_by_name[dir_name]
            plan.collisions.append({
                'dir': dir_name,
                'first_source': first.source_label,
                'second_source': src.label,
                'zone': 'archive' if archived else 'active',
                'month': month,
                'resolution': on_collision,
            })
            if on_collision == 'skip':
                plan.skipped.append({
                    'source': src.label, 'dir': dir_name, 'zone': 'archive' if archived else 'active',
                    'month': month, 'reason': 'batch_collision_skipped',
                })
                src_stats['skipped'] += 1
            return

        try:
            raw_obj = load_strict_json(task_json.read_text(encoding='utf-8'))
        except (ValueError, OSError) as exc:
            raise ValueError(f'无法解析源任务 {task_json}：{exc}') from exc

        record, repairs, repos_inferred, legacy_scope_saved = normalize_task_record(
            raw_obj,
            dir_name=dir_name,
            archived=archived,
            target_scope=src.scope,
            source_label=src.label,
            repo_index=repo_index,
            configured_scopes=configured_scopes if isinstance(configured_scopes, dict) else None,
        )

        dst_dir = (cfg.tasks / 'archive' / month / dir_name) if (archived and month) else (cfg.tasks / dir_name)
        item = PlannedTask(
            dir_name=dir_name,
            source_label=src.label,
            src_dir=entry,
            dst_dir=dst_dir,
            archived=archived,
            month=month,
            record=record,
            repairs=repairs,
            repos_inferred=repos_inferred,
            legacy_scope_saved=legacy_scope_saved,
        )
        planned_by_name[dir_name] = item
        plan.ready.append(item)
        if archived:
            src_stats['archived'] += 1
        else:
            src_stats['active'] += 1
        if repairs:
            plan.repaired.append({
                'source': src.label,
                'dir': dir_name,
                'zone': 'archive' if archived else 'active',
                'month': month,
                'repairs': repairs,
            })

    for src in sources:
        plan.by_source[src.label] = {
            'scope': src.scope,
            'active': 0,
            'archived': 0,
            'skipped': 0,
        }
        # 活跃区
        for entry in sorted(src.tasks_dir.iterdir(), key=lambda p: p.name):
            if entry.name.startswith('.') or entry.name == 'archive':
                continue
            _handle_candidate(src, entry, archived=False, month=None)

        # 归档区
        if not active_only:
            archive_root = src.tasks_dir / 'archive'
            arch_info = _lstat_opt(archive_root)
            if arch_info is not None:
                if is_link(arch_info):
                    raise ValueError(f'拒绝跟随源归档目录符号链接：{archive_root}')
                if stat.S_ISDIR(arch_info.st_mode):
                    for month_entry in sorted(archive_root.iterdir(), key=lambda p: p.name):
                        if month_entry.name.startswith('.'):
                            continue
                        m_info = _lstat_opt(month_entry)
                        if m_info is None:
                            continue
                        if is_link(m_info):
                            raise ValueError(f'拒绝跟随源归档月份符号链接：{month_entry}')
                        if not stat.S_ISDIR(m_info.st_mode) or not ARCHIVE_MONTH_RE.fullmatch(month_entry.name):
                            plan.skipped.append({
                                'source': src.label,
                                'dir': month_entry.name,
                                'zone': 'archive',
                                'month': None,
                                'reason': 'invalid_archive_month',
                            })
                            plan.by_source[src.label]['skipped'] += 1
                            continue
                        for task_entry in sorted(month_entry.iterdir(), key=lambda p: p.name):
                            if task_entry.name.startswith('.'):
                                continue
                            _handle_candidate(src, task_entry, archived=True, month=month_entry.name)

    return plan


def _copy_tree_without_task_json(src_dir: Path, dst_dir: Path) -> None:
    """递归复制任务目录内所有非 task.json 文件，严格拒绝符号链接。"""
    dst_dir.mkdir(parents=True, exist_ok=False)
    for root, dirs, files in os.walk(src_dir, followlinks=False):
        root_path = Path(root)
        rel = root_path.relative_to(src_dir)
        target_root = dst_dir if rel == Path('.') else dst_dir / rel
        for d_name in sorted(dirs):
            src_sub = root_path / d_name
            info = _ensure_not_symlink(src_sub)
            if not stat.S_ISDIR(info.st_mode):
                raise ValueError(f'非法子目录：{src_sub}')
            (target_root / d_name).mkdir(parents=True, exist_ok=True)
        for f_name in sorted(files):
            if rel == Path('.') and f_name == 'task.json':
                continue
            src_file = root_path / f_name
            info = _ensure_not_symlink(src_file)
            if not stat.S_ISREG(info.st_mode):
                raise ValueError(f'非法附件文件：{src_file}')
            shutil.copy2(src_file, target_root / f_name, follow_symlinks=False)


def apply_import_plan(cfg: Config, plan: ImportPlan) -> dict[str, object]:
    """阶段 2：按规划安全落盘，原子写入规范化 task.json，并联动 Catalog 做全量验证。"""
    if plan.on_collision == 'abort' and plan.collisions:
        names = ', '.join(sorted({str(c['dir']) for c in plan.collisions}))
        raise ValueError(
            f'发现 {len(plan.collisions)} 处跨源同名碰撞（{names}），已阻断落盘；'
            '请先处理冲突或显式指定 --on-collision skip'
        )

    _ensure_no_symlink_ancestors(cfg.project, cfg.tasks)
    written_dirs: list[str] = []

    for item in plan.ready:
        _ensure_no_symlinks_in_tree(item.src_dir)
        _ensure_no_symlink_ancestors(cfg.project, item.dst_dir)
        if _lstat_opt(item.dst_dir) is not None:
            raise ValueError(f'目标任务目录已存在，拒绝覆盖：{item.dst_dir}')

        item.dst_dir.parent.mkdir(parents=True, exist_ok=True)
        encoded = (json.dumps(item.record, ensure_ascii=False, allow_nan=False, indent=2) + '\n').encode('utf-8')
        try:
            _copy_tree_without_task_json(item.src_dir, item.dst_dir)
            atomic_replace(item.dst_dir / 'task.json', encoded)
        except Exception:
            if _lstat_opt(item.dst_dir) is not None and not is_link(item.dst_dir.lstat()):
                shutil.rmtree(item.dst_dir, ignore_errors=True)
            raise
        try:
            written_dirs.append(item.dst_dir.relative_to(cfg.tasks).as_posix())
        except ValueError:
            written_dirs.append(item.dir_name)

    # 落盘后全量加载（含 archive/）并验证零解析错误
    validation: dict[str, object] | None = None
    if _lstat_opt(cfg.tasks) is not None:
        db = Catalog(cfg.tasks)
        db.load_history()
        verify_res = db.verify(None, cfg=cfg)
        validation = {
            'valid': bool(verify_res['valid']),
            'active_checked': len(verify_res['checked']),
            'archived_loaded': len(db.archived),
            'warnings': verify_res['warnings'],
        }

    return plan.to_report(mode='apply', validation=validation, written_dirs=written_dirs)


def import_tasks(cfg: Config, args) -> dict[str, object]:
    """CLI 入口：默认 --dry-run 只读预演，仅显式传 --apply 时执行落盘。"""
    plan = build_import_plan(
        cfg,
        list(args.sources or []),
        default_scope=args.scope,
        active_only=bool(args.active_only),
        repo_map_path=args.repo_map,
        skip_dirs=list(args.skip_dir or []),
        on_collision=args.on_collision,
    )
    if not args.apply:
        return plan.to_report(mode='dry-run')
    return apply_import_plan(cfg, plan)
