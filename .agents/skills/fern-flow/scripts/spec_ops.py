"""FernFlow Spec 生命周期治理：Frontmatter 解析、按范围召回、只读体检与归档。"""

from __future__ import annotations

import hashlib
import os
import re
import stat
import subprocess
from datetime import date
from pathlib import Path

from config import Config
from repos import (
    canonical_remote,
    check_repo_drift,
    dedupe_repos,
    detect_cwd_repo,
    glob_match,
    is_remote_url,
    match_repo_query,
    resolve_repo_input,
    sanitize_remote,
    validate_repo_relpath,
)
from storage import atomic_replace, is_link, step_fence

SPEC_STATUSES = ('active', 'deprecated', 'superseded', 'archived')
ARCHIVE_DIRS = ('_archive', 'archive')
_LINK_RE = re.compile(r'!?\[[^\]]*\]\(([^)\s]+)(?:\s+"[^"]*")?\)')
_CODE_PATH_RE = re.compile(r'`([A-Za-z0-9._-]+/[A-Za-z0-9._/@-]+)`')
_DATE_RE = re.compile(r'^\d{4}-\d{2}-\d{2}$')
_WILDCARD_CHARS = set('*?<>[]{}$~')
_PLACEHOLDER_RE = re.compile(
    r'(?:\bTODO\b|\bTBD\b|\[fill\s+in\]|\[待补充\]|\[占位\]|<!--\s*template\s*-->|<placeholder>)',
    re.I,
)
_H1_RE = re.compile(r'^#\s+(.+?)\s*$', re.M)
_TOKEN_RE = re.compile(r'[A-Za-z0-9_]+|[一-鿿]')
_LIST_OR_TABLE_LINE_RE = re.compile(r'^\s*(?:[-*+]|\d+\.)\s+|^\s*\|.*\|\s*$')


def _unquote(value: str) -> str:
    text = value.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ('"', "'"):
        return text[1:-1]
    return text


def _parse_inline_list(raw: str) -> list[str]:
    inner = raw[1:-1].strip()
    if not inner:
        return []
    items, buf, quote = [], [], ''
    for ch in inner:
        if quote:
            if ch == quote:
                quote = ''
            else:
                buf.append(ch)
        elif ch in ('"', "'"):
            quote = ch
        elif ch == ',':
            token = ''.join(buf).strip()
            if token:
                items.append(token)
            buf = []
        else:
            buf.append(ch)
    token = ''.join(buf).strip()
    if token:
        items.append(token)
    return items


def parse_frontmatter(text: str) -> tuple[dict[str, object], str, list[str]]:
    """解析 Markdown 顶部 YAML 子集 frontmatter；无 frontmatter 时原样返回空字典。"""
    clean = text.lstrip('﻿')
    lines = clean.splitlines(keepends=True)
    if not lines or lines[0].strip() != '---':
        return {}, clean, []
    end = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() in ('---', '...'):
            end = idx
            break
    if end is None:
        return {}, clean, ['frontmatter 缺少闭合标记 ---']

    meta: dict[str, object] = {}
    errors: list[str] = []
    current_list_key: str | None = None
    for lineno, raw_line in enumerate(lines[1:end], start=2):
        stripped = raw_line.strip()
        if not stripped or stripped.startswith('#'):
            continue
        if re.match(r'^-\s+', stripped):
            if current_list_key is None:
                errors.append(f'第 {lineno} 行列表项缺少上级键')
                continue
            item = _unquote(stripped[1:].strip())
            if item:
                meta[current_list_key].append(item)  # type: ignore[union-attr]
            continue
        if ':' not in stripped:
            errors.append(f'第 {lineno} 行无法解析为键值对：{stripped}')
            current_list_key = None
            continue
        key, _, rest = stripped.partition(':')
        key = key.strip()
        val = rest.strip()
        if not key:
            errors.append(f'第 {lineno} 行键名为空')
            current_list_key = None
            continue
        if not val:
            meta[key] = []
            current_list_key = key
        elif val.startswith('[') and val.endswith(']'):
            meta[key] = _parse_inline_list(val)
            current_list_key = None
        else:
            # 去掉行尾非引号注释
            if not (val.startswith('"') or val.startswith("'")):
                val = re.sub(r'\s+#.*$', '', val).strip()
            meta[key] = _unquote(val)
            current_list_key = None

    status = meta.get('status')
    if status is not None and status not in SPEC_STATUSES:
        errors.append(f"无效 status：{status!r}（仅支持 {', '.join(SPEC_STATUSES)}）")
    verified = meta.get('last_verified')
    if verified is not None:
        if not isinstance(verified, str) or not _DATE_RE.fullmatch(verified):
            errors.append(f'无效 last_verified 日期：{verified!r}（需 YYYY-MM-DD）')
        else:
            try:
                date.fromisoformat(verified)
            except ValueError:
                errors.append(f'非法日历日期 last_verified：{verified!r}')
    for list_key in ('scope', 'tags', 'repos'):
        if list_key in meta and isinstance(meta[list_key], str):
            meta[list_key] = [meta[list_key]]
    raw_repo = meta.get('repo')
    if raw_repo is not None:
        if not isinstance(raw_repo, str) or not raw_repo.strip():
            errors.append(f'无效 repo：{raw_repo!r}（需非空相对路径或 Git 远端地址）')
        elif not is_remote_url(raw_repo):
            try:
                meta['repo'] = validate_repo_relpath(raw_repo, allow_dot=True)
            except ValueError as exc:
                errors.append(str(exc))
    raw_repos = meta.get('repos')
    if raw_repos is not None:
        if not isinstance(raw_repos, list) or any(not isinstance(item, str) or not item.strip() for item in raw_repos):
            errors.append('repos 必须是非空字符串数组')
        else:
            cleaned_repos = []
            for item in raw_repos:
                if is_remote_url(item):
                    cleaned_repos.append(sanitize_remote(item))
                else:
                    try:
                        cleaned_repos.append(validate_repo_relpath(item, allow_dot=True))
                    except ValueError as exc:
                        errors.append(str(exc))
            if not errors:
                meta['repos'] = cleaned_repos
    raw_remote = meta.get('remote')
    if raw_remote is not None:
        if not isinstance(raw_remote, str) or not raw_remote.strip():
            errors.append('remote 必须是非空字符串')
        else:
            try:
                meta['remote'] = sanitize_remote(raw_remote)
            except ValueError as exc:
                errors.append(str(exc))
    body = ''.join(lines[end + 1:])
    return meta, body, errors


def extract_spec_repos(meta: dict[str, object]) -> list[dict[str, str | None]]:
    """从 Spec frontmatter 提取规范化的仓库归属列表（兼容 repo、repos、remote）。"""
    entries: list[dict[str, str | None]] = []
    remote_raw = meta.get('remote')
    remote_val: str | None = None
    if isinstance(remote_raw, str) and remote_raw.strip():
        try:
            remote_val = sanitize_remote(remote_raw)
        except ValueError:
            remote_val = None

    single = meta.get('repo')
    if isinstance(single, str) and single.strip():
        if is_remote_url(single):
            entries.append({'path': None, 'remote': sanitize_remote(single)})
        else:
            try:
                entries.append({'path': validate_repo_relpath(single, allow_dot=True), 'remote': remote_val})
                remote_val = None
            except ValueError:
                pass

    multi = meta.get('repos')
    if isinstance(multi, list):
        for item in multi:
            if not isinstance(item, str) or not item.strip():
                continue
            if is_remote_url(item):
                entries.append({'path': None, 'remote': sanitize_remote(item)})
            else:
                try:
                    entries.append({'path': validate_repo_relpath(item, allow_dot=True), 'remote': None})
                except ValueError:
                    continue

    if remote_val is not None:
        entries.append({'path': None, 'remote': remote_val})
    return dedupe_repos(entries)


def spec_repos_match(spec_repos: list[dict[str, str | None]],
                     target: dict[str, str | None] | str) -> bool:
    """判断 Spec 声明的仓库归属是否命中目标仓库对象或查询串。"""
    if isinstance(target, str):
        return any(match_repo_query(sr, target) for sr in spec_repos)
    t_path = target.get('path')
    t_remote = target.get('remote')
    t_canon = canonical_remote(t_remote) if t_remote else None
    for sr in spec_repos:
        if t_path is not None and sr.get('path') == t_path:
            return True
        sr_remote = sr.get('remote')
        if t_canon and sr_remote and canonical_remote(sr_remote) == t_canon:
            return True
        if t_path and sr.get('path') is None and sr_remote and match_repo_query(sr, t_path):
            return True
    return False


def _format_scalar(value: str) -> str:
    if not value or any(c in value for c in ':#[]{}&*!|>\'"%@`') or value != value.strip():
        escaped = value.replace('\\', '\\\\').replace('"', '\\"')
        return f'"{escaped}"'
    return value


def render_frontmatter(meta: dict[str, object], body: str) -> str:
    """将 frontmatter 字典与正文重组为标准 Markdown 文本。"""
    order = ('status', 'repo', 'repos', 'remote', 'scope', 'last_verified',
             'tags', 'superseded_by', 'archived_at', 'archive_reason')
    keys = [k for k in order if k in meta] + [k for k in meta if k not in order]
    out = ['---']
    for key in keys:
        val = meta[key]
        if isinstance(val, list):
            if not val:
                out.append(f'{key}: []')
            else:
                out.append(f'{key}:')
                for item in val:
                    out.append(f'  - {_format_scalar(str(item))}')
        else:
            out.append(f'{key}: {_format_scalar(str(val))}')
    out.append('---')
    sep = '\n' if body.startswith('\n') or not body else '\n\n'
    return '\n'.join(out) + sep + body


def is_archived_dir(name: str) -> bool:
    """判断目录名是否为 Spec 归档目录。"""
    return name.casefold() in ARCHIVE_DIRS


def read_spec_status(path: Path) -> str:
    """快速读取单篇规范的 frontmatter status；无声明或读取失败时返回 active。"""
    try:
        text = path.read_text(encoding='utf-8-sig')
    except (OSError, UnicodeError):
        return 'active'
    meta, _, _ = parse_frontmatter(text)
    status = meta.get('status')
    return status if isinstance(status, str) and status in SPEC_STATUSES else 'active'


def _safe_walk(root: Path, warnings: list[str], *, include_archived: bool = False) -> list[Path]:
    """安全遍历规范目录下的普通 .md 文件，跳过符号链接与点目录。"""
    results: list[Path] = []
    if not root.exists():
        return results
    info = root.lstat()
    if is_link(info) or not stat.S_ISDIR(info.st_mode):
        warnings.append(f'跳过非普通规范目录：{root}')
        return results
    pending = [root]
    while pending:
        directory = pending.pop()
        try:
            entries = sorted(directory.iterdir())
        except OSError as exc:
            warnings.append(f'无法列出 {directory}：{exc}')
            continue
        for entry in entries:
            if entry.name.startswith('.'):
                continue
            try:
                einfo = entry.lstat()
            except OSError as exc:
                warnings.append(f'无法访问 {entry}：{exc}')
                continue
            if is_link(einfo):
                warnings.append(f'跳过链接：{entry}')
                continue
            if stat.S_ISDIR(einfo.st_mode):
                if not include_archived and is_archived_dir(entry.name):
                    continue
                pending.append(entry)
            elif stat.S_ISREG(einfo.st_mode) and entry.suffix.lower() == '.md':
                results.append(entry)
    return sorted(results)


def git_changed_files(project: Path) -> list[str]:
    """收集工作树和暂存区中相对项目根的变更文件路径；非 Git 仓返回空列表。"""
    if not (project / '.git').exists():
        return []
    result = subprocess.run(
        ['git', '--no-optional-locks', 'status', '--porcelain=v1', '-z', '--untracked-files=all'],
        cwd=project, capture_output=True, text=True,
    )
    if result.returncode != 0:
        return []
    changed: set[str] = set()
    tokens = result.stdout.split('\0')
    i = 0
    while i < len(tokens):
        entry = tokens[i]
        i += 1
        if len(entry) < 4:
            continue
        code = entry[:2]
        path = entry[3:]
        if path:
            changed.add(path.replace('\\', '/'))
        if 'R' in code or 'C' in code:
            # 重命名在 -z 模式下紧跟旧路径，跳过它只保留新路径
            i += 1
    return sorted(changed)


def _resolve_match_repo(project: Path, raw: str) -> tuple[dict[str, str | None] | None, str]:
    """宽容解析 spec match/audit 的 --repo 参数：优先定位本地 Git 仓或 URL，未 clone 时保留查询串。"""
    text = raw.strip()
    if not text:
        raise ValueError('--repo 参数不能为空')
    try:
        return resolve_repo_input(project, text), text
    except ValueError:
        if is_remote_url(text):
            return {'path': None, 'remote': sanitize_remote(text)}, text
        return None, text


def _scope_hits(candidates: list[str], scopes: list[object], repo_prefixes: list[str]) -> list[str]:
    """同时支持工作区相对路径与仓内相对路径双口径匹配 frontmatter scope。"""
    hits: list[str] = []
    for file_path in candidates:
        variants = [file_path]
        for prefix in repo_prefixes:
            if prefix and prefix != '.' and file_path.startswith(f'{prefix}/'):
                variants.append(file_path[len(prefix) + 1:])
        if any(glob_match(variant, str(pat)) for variant in variants for pat in scopes):
            hits.append(file_path)
    return hits


_WORKFLOW_INTERNAL_PREFIXES = (
    '.fernflow/tasks',
    '.fernflow/roadmaps',
    '.fernflow/.runtime',
    '.fernflow/.backup',
    '.trellis/tasks',
    '.trellis/.runtime',
)


def _workflow_internal_prefixes(cfg: Config) -> tuple[str, ...]:
    """收集当前项目下应从 git diff 匹配中排除的工作流内部数据目录前缀。"""
    prefixes: list[str] = list(_WORKFLOW_INTERNAL_PREFIXES)
    proj = cfg.project.resolve()
    for candidate in (cfg.tasks, cfg.root / 'roadmaps', cfg.root / '.runtime', cfg.root / '.backup'):
        try:
            rel = candidate.resolve().relative_to(proj).as_posix().strip('/')
        except (OSError, ValueError):
            continue
        if rel and rel != '.' and rel not in prefixes:
            prefixes.append(rel)
    return tuple(prefixes)


def _norm_rel_path(raw: str) -> str:
    """规范化相对路径：统一斜杠并仅剥离 './' 前缀，保留 .github/.fernflow 等点目录。"""
    norm = raw.strip().replace('\\', '/')
    while norm.startswith('./'):
        norm = norm[2:]
    return norm


def _is_workflow_internal_path(rel_path: str, prefixes: tuple[str, ...] = _WORKFLOW_INTERNAL_PREFIXES) -> bool:
    """判断相对路径是否属于 FernFlow / Trellis 自身任务、路线图或运行期数据目录。"""
    norm = _norm_rel_path(rel_path)
    if not norm:
        return False
    return any(norm == p or norm.startswith(f'{p}/') for p in prefixes)


def match_specs(cfg: Config, *, files: list[str] | None = None, git_diff: bool = False,
                repos: list[str] | None = None, task_name: str | None = None,
                max_lines: int | None = None, max_bytes: int | None = None,
                stale_days: int | None = None) -> dict:
    """按文件列表、子仓或任务 git diff 与仓库归属匹配活跃 Spec，并附带命中文档健康摘要。"""
    eff_max_lines = cfg.spec_config['maxLines'] if max_lines is None else max_lines
    eff_max_bytes = cfg.spec_config['maxBytes'] if max_bytes is None else max_bytes
    eff_stale_days = cfg.spec_config['staleDays'] if stale_days is None else stale_days
    if eff_max_lines < 1 or eff_max_bytes < 1 or eff_stale_days < 1:
        raise ValueError('max_lines、max_bytes 和 stale_days 必须为正整数')
    warnings = list(cfg.warnings)
    candidates: list[str] = []
    for raw in files or ():
        norm = _norm_rel_path(raw).lstrip('/')
        if norm and norm not in candidates:
            candidates.append(norm)

    target_entries: list[dict[str, str | None]] = []
    target_queries: list[str] = []
    for raw in repos or ():
        entry, query = _resolve_match_repo(cfg.project, raw)
        if entry is not None:
            target_entries.append(entry)
        else:
            target_queries.append(query)
    if task_name:
        from catalog import Catalog, task_repos
        db = Catalog(cfg.tasks, inspect_only=True)
        selected = db.select(task_name)
        target_entries.extend(task_repos(db.records[selected]))
    target_entries = dedupe_repos(target_entries)
    explicit_repo_mode = bool(repos or task_name)

    if not explicit_repo_mode and not candidates:
        detected = detect_cwd_repo(cfg.project, Path.cwd())
        if detected is not None:
            target_entries = [detected]

    has_repo_targets = bool(target_entries or target_queries)
    internal_prefixes = _workflow_internal_prefixes(cfg)
    if git_diff or not candidates:
        if target_entries:
            for entry in target_entries:
                rel_repo = entry.get('path')
                if not rel_repo:
                    continue
                repo_dir = cfg.project if rel_repo == '.' else cfg.project / rel_repo
                if not repo_dir.is_dir():
                    continue
                for changed in git_changed_files(repo_dir):
                    if _is_workflow_internal_path(changed):
                        continue
                    full = changed if rel_repo == '.' else f'{rel_repo}/{changed}'
                    if _is_workflow_internal_path(full, internal_prefixes):
                        continue
                    if full not in candidates:
                        candidates.append(full)
        elif not target_queries:
            for path in git_changed_files(cfg.project):
                if _is_workflow_internal_path(path, internal_prefixes):
                    continue
                if path not in candidates:
                    candidates.append(path)

    docs = _safe_walk(cfg.spec, warnings, include_archived=False)
    matched = []
    fallback_indexes = []
    active_spec_count = 0
    today = date.today()
    top_dirs: set[str] | None = None
    repo_top_cache: dict[Path, set[str]] = {}
    for doc in docs:
        rel = doc.relative_to(cfg.spec).as_posix()
        if doc.name == 'index.md':
            fallback_indexes.append(str(doc))
            continue
        try:
            text = doc.read_text(encoding='utf-8-sig')
        except (OSError, UnicodeError) as exc:
            warnings.append(f'无法读取 {doc}：{exc}')
            continue
        meta, body, errors = parse_frontmatter(text)
        if errors:
            warnings.append(f'{rel} frontmatter 异常：{"；".join(errors)}')
        status = meta.get('status', 'active')
        if status != 'active':
            continue
        active_spec_count += 1
        spec_repos = extract_spec_repos(meta)
        scopes = meta.get('scope')
        has_scopes = isinstance(scopes, list) and bool(scopes)
        repo_prefixes = [str(sr['path']) for sr in spec_repos if sr.get('path')]

        hits: list[str] = []
        matched_by: str | None = None
        if spec_repos:
            if has_repo_targets:
                repo_hit = (
                    any(spec_repos_match(spec_repos, t) for t in target_entries)
                    or any(spec_repos_match(spec_repos, q) for q in target_queries)
                )
                if not repo_hit:
                    continue
                if has_scopes and candidates:
                    hits = _scope_hits(candidates, scopes, repo_prefixes)
                    if hits:
                        matched_by = 'repo+scope'
                else:
                    matched_by = 'repo'
            elif has_scopes and candidates:
                # 未显式指定 --repo 时，仅对落在声明仓库前缀下的变更文件做双口径匹配。
                scoped_candidates = [
                    f for f in candidates
                    if any(p == '.' or f == p or f.startswith(f'{p}/') for p in repo_prefixes)
                ]
                if scoped_candidates:
                    hits = _scope_hits(scoped_candidates, scopes, repo_prefixes)
                    if hits:
                        matched_by = 'scope'
        elif has_scopes:
            if candidates:
                hits = _scope_hits(candidates, scopes, [])
                if hits:
                    matched_by = 'scope'
            elif explicit_repo_mode and target_entries:
                # 兼容未写 frontmatter repo 但 scope 写了子仓路径前缀（如 apps/sitehub/**）的存量规范。
                probes = [f"{entry['path']}/__probe__" for entry in target_entries if entry.get('path')]
                if probes and _scope_hits(probes, scopes, []):
                    matched_by = 'repo_prefix'

        if matched_by is not None:
            if top_dirs is None:
                top_dirs = _top_dirs(cfg.project)
            health = _spec_health_summary(
                cfg, text, meta, body, spec_repos,
                today=today, max_lines=eff_max_lines, max_bytes=eff_max_bytes,
                stale_days=eff_stale_days, top_dirs=top_dirs, repo_top_cache=repo_top_cache,
            )
            item = {
                'path': str(doc),
                'rel': rel,
                'matched_by': matched_by,
                'matched_files': hits,
                'scope': [str(s) for s in scopes] if has_scopes else [],
                'tags': [str(t) for t in meta.get('tags', [])] if isinstance(meta.get('tags'), list) else [],
                'last_verified': meta.get('last_verified'),
                'health': health,
            }
            if spec_repos:
                item['repos'] = spec_repos
            matched.append(item)

    payload = {
        'spec_root': str(cfg.spec),
        'active_spec_count': active_spec_count,
        'files': candidates,
        'matched': matched,
        'fallback_indexes': fallback_indexes,
        'warnings': warnings,
    }
    if has_repo_targets:
        payload['repos'] = target_entries + [{'path': None, 'remote': q} if is_remote_url(q) else {'path': q, 'remote': None} for q in target_queries]
    return payload


def _strip_fences(text: str) -> str:
    kept, fence = [], ''
    for line in text.splitlines(keepends=True):
        fence, fenced = step_fence(line.strip(), fence)
        if not fenced:
            kept.append(line)
    return ''.join(kept)


def _top_dirs(base: Path) -> set[str]:
    if not base.is_dir():
        return set()
    return {
        entry.name for entry in base.iterdir()
        if not entry.name.startswith('.') and entry.is_dir() and not is_link(entry.lstat())
    }


def _scope_spec_prefixes(cfg: Config, scope_name: str) -> list[str]:
    scopes_cfg = cfg.workspace.get('scopes', {}) if isinstance(cfg.workspace, dict) else {}
    if isinstance(scopes_cfg, dict) and scope_name in scopes_cfg:
        raw_specs = scopes_cfg[scope_name].get('spec', [])
        if isinstance(raw_specs, list) and raw_specs:
            return [str(s).strip('/') for s in raw_specs if str(s).strip('/')]
    return [scope_name.strip('/')]


def _find_stale_code_paths(
    cfg: Config,
    body: str,
    spec_repos: list[dict[str, str | None]],
    *,
    top_dirs: set[str],
    repo_top_cache: dict[Path, set[str]],
) -> list[str]:
    """校验规范正文（跳过代码围栏）中引用的代码路径是否仍存在。"""
    local_repo_roots: list[Path] = []
    for sr in spec_repos:
        sr_path = sr.get('path')
        if sr_path:
            cand_root = cfg.project if sr_path == '.' else cfg.project / sr_path
            if cand_root.is_dir():
                local_repo_roots.append(cand_root)

    unfocused = _strip_fences(body)
    missing_refs: list[str] = []
    # 当规范归属唯一本地子仓时，优先按子仓顶层目录校验仓内代码路径，同时兼容工作区相对路径。
    check_bases: list[tuple[Path, set[str]]] = []
    if len(local_repo_roots) == 1:
        base_dir = local_repo_roots[0]
        if base_dir not in repo_top_cache:
            repo_top_cache[base_dir] = _top_dirs(base_dir)
        check_bases.append((base_dir, repo_top_cache[base_dir]))
    check_bases.append((cfg.project, top_dirs))

    for match in _CODE_PATH_RE.finditer(unfocused):
        candidate = match.group(1).rstrip('.,:;)')
        if any(ch in candidate for ch in _WILDCARD_CHARS):
            continue
        first = candidate.split('/', 1)[0]
        applicable = [base for base, dirs in check_bases if first in dirs]
        if not applicable:
            continue
        if not any((base / candidate).exists() for base in applicable):
            missing_refs.append(candidate)
    return sorted(set(missing_refs))


def _spec_health_summary(
    cfg: Config,
    text: str,
    meta: dict[str, object],
    body: str,
    spec_repos: list[dict[str, str | None]],
    *,
    today: date,
    max_lines: int,
    max_bytes: int,
    stale_days: int,
    top_dirs: set[str],
    repo_top_cache: dict[Path, set[str]],
) -> dict[str, object]:
    """生成供 spec match 附带的精简健康信号，仅对已命中的少量文档执行。"""
    size_bytes = len(text.encode('utf-8'))
    line_count = len(text.splitlines())
    missing_refs = _find_stale_code_paths(
        cfg, body, spec_repos, top_dirs=top_dirs, repo_top_cache=repo_top_cache,
    )
    verified = meta.get('last_verified')
    age_days: int | None = None
    if verified is None:
        verified_status = 'missing'
    elif isinstance(verified, str) and _DATE_RE.fullmatch(verified):
        try:
            age_days = (today - date.fromisoformat(verified)).days
            verified_status = 'stale' if age_days > stale_days else 'ok'
        except ValueError:
            verified_status = 'invalid'
    else:
        verified_status = 'invalid'

    summary: dict[str, object] = {
        'size_bytes': size_bytes,
        'line_count': line_count,
        'oversized': line_count > max_lines or size_bytes > max_bytes,
        'stale_paths_count': len(missing_refs),
        'last_verified': verified if isinstance(verified, str) else None,
        'verified_status': verified_status,
        'status': str(meta.get('status', 'active')),
    }
    if age_days is not None:
        summary['age_days'] = age_days
    if missing_refs:
        summary['stale_paths'] = missing_refs[:5]
    return summary


def _detect_template_stub(body: str) -> tuple[list[str], int]:
    """识别空壳模板文档，返回 (命中原因列表, 有效正文字符数)，同时避免误报精炼规范。"""
    stripped_body = _strip_fences(body)
    has_fence = stripped_body != body
    substantive_lines: list[str] = []
    has_code_or_list = has_fence
    for raw_line in stripped_body.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith('#') or re.fullmatch(r'[-*_]{3,}', line):
            continue
        if re.fullmatch(r'<!--.*-->', line):
            continue
        if '`' in line or _LIST_OR_TABLE_LINE_RE.match(raw_line):
            has_code_or_list = True
        substantive_lines.append(line)

    body_chars = sum(len(line) for line in substantive_lines)
    reasons: list[str] = []
    if not substantive_lines:
        reasons.append('empty_sections')
    placeholder_hits = _PLACEHOLDER_RE.findall(body)
    if placeholder_hits and (body_chars < 400 or len(placeholder_hits) >= 2):
        reasons.append('placeholder_markers')
    if substantive_lines and body_chars < 40 and not has_code_or_list:
        reasons.append('very_short_body')
    return reasons, body_chars


def _doc_fingerprint(body: str) -> tuple[str | None, str | None, set[str]]:
    """提取纯标准库轻量文档指纹（去空白哈希、归一化一级标题、3-gram shingle 集合）。"""
    compact = re.sub(r'\s+', '', body)
    exact_hash = hashlib.sha256(compact.encode('utf-8')).hexdigest() if len(compact) >= 40 else None
    h1_match = _H1_RE.search(body)
    norm_h1: str | None = None
    if h1_match:
        tokens = _TOKEN_RE.findall(h1_match.group(1).lower())
        if tokens:
            joined = ' '.join(tokens)
            if len(joined) >= 4:
                norm_h1 = joined
    plain = _strip_fences(body)
    words = [w.lower() for w in _TOKEN_RE.findall(plain)]
    shingles: set[str] = set()
    if len(words) >= 15:
        shingles = {' '.join(words[i:i + 3]) for i in range(len(words) - 2)}
    return exact_hash, norm_h1, shingles


def _find_duplicate_candidates(docs_info: list[dict[str, object]], *, threshold: float = 0.75) -> list[dict[str, object]]:
    """识别跨目录完全重复、高相似度重叠或同标题重叠的活跃 Spec 候选。"""
    candidates: list[dict[str, object]] = []
    exact_groups: dict[str, list[str]] = {}
    for info in docs_info:
        eh = info['exact_hash']
        if isinstance(eh, str):
            exact_groups.setdefault(eh, []).append(str(info['path']))

    exact_pairs: set[tuple[str, str]] = set()
    for paths in exact_groups.values():
        if len(paths) > 1:
            sorted_paths = sorted(paths)
            candidates.append({'paths': sorted_paths, 'reason': 'exact_hash', 'score': 1.0})
            for i in range(len(sorted_paths)):
                for j in range(i + 1, len(sorted_paths)):
                    exact_pairs.add((sorted_paths[i], sorted_paths[j]))

    n = len(docs_info)
    for i in range(n):
        a = docs_info[i]
        pa = str(a['path'])
        sa: set[str] = a['shingles']  # type: ignore[assignment]
        ha = a['h1']
        for j in range(i + 1, n):
            b = docs_info[j]
            pb = str(b['path'])
            pair = (pa, pb) if pa < pb else (pb, pa)
            if pair in exact_pairs:
                continue
            sb: set[str] = b['shingles']  # type: ignore[assignment]
            hb = b['h1']
            score = 0.0
            if sa and sb:
                union = len(sa | sb)
                if union:
                    score = len(sa & sb) / union
            if score >= threshold:
                candidates.append({'paths': list(pair), 'reason': 'high_similarity', 'score': round(score, 3)})
            elif ha is not None and ha == hb and (score >= 0.35 or (not sa and not sb)):
                candidates.append({'paths': list(pair), 'reason': 'title_match', 'score': round(score, 3)})

    candidates.sort(key=lambda item: (-float(item['score']), item['paths']))
    return candidates


def audit_specs(
    cfg: Config,
    *,
    max_per_dir: int | None = None,
    stale_days: int | None = None,
    max_lines: int | None = None,
    max_bytes: int | None = None,
    repo: str | None = None,
    scope: str | None = None,
) -> dict:
    """只读体检 Spec 目录：检查死链、孤儿、失效路径、仓库漂移、单篇膨胀、空壳模板、未核验、重复候选与待归档规范。"""
    eff_max_per_dir = cfg.spec_config['maxPerDir'] if max_per_dir is None else max_per_dir
    eff_stale_days = cfg.spec_config['staleDays'] if stale_days is None else stale_days
    eff_max_lines = cfg.spec_config['maxLines'] if max_lines is None else max_lines
    eff_max_bytes = cfg.spec_config['maxBytes'] if max_bytes is None else max_bytes
    if eff_max_per_dir < 1 or eff_stale_days < 1 or eff_max_lines < 1 or eff_max_bytes < 1:
        raise ValueError('max_per_dir、stale_days、max_lines 和 max_bytes 必须为正整数')
    warnings = list(cfg.warnings)
    all_docs = _safe_walk(cfg.spec, warnings, include_archived=True)
    today = date.today()

    repo_entry, repo_query = _resolve_match_repo(cfg.project, repo) if repo else (None, None)
    scope_prefixes = _scope_spec_prefixes(cfg, scope) if scope else []

    # 顶层真实目录集合，用于过滤示例路径，只校验真实仓库下的路径引用。
    top_dirs = _top_dirs(cfg.project)
    repo_top_cache: dict[Path, set[str]] = {}

    active_docs: list[Path] = []
    index_docs: list[Path] = []
    counts = {'total': 0, 'active': 0, 'archived': 0, 'deprecated': 0, 'superseded': 0}
    total_bytes = 0
    per_dir: dict[str, int] = {}
    invalid_frontmatter = []
    stale_verified = []
    unverified_docs: list[str] = []
    oversized_docs = []
    template_stubs = []
    pending_archive_specs = []
    duplicate_inputs: list[dict[str, object]] = []
    stale_paths = []
    drifted_repos = []
    broken_links = []
    referenced_in_index: set[Path] = set()

    for doc in all_docs:
        rel = doc.relative_to(cfg.spec)
        rel_posix = rel.as_posix()
        in_archive = any(is_archived_dir(part) for part in rel.parts[:-1])
        if scope_prefixes and not any(rel_posix == p or rel_posix.startswith(f'{p}/') for p in scope_prefixes):
            continue
        try:
            raw_bytes = doc.read_bytes()
            text = raw_bytes.decode('utf-8-sig')
        except (OSError, UnicodeError) as exc:
            warnings.append(f'无法读取 {doc}：{exc}')
            continue
        meta, body, errors = parse_frontmatter(text)
        spec_repos = extract_spec_repos(meta)
        if repo and doc.name != 'index.md':
            target = repo_entry if repo_entry is not None else repo_query
            if not spec_repos or not spec_repos_match(spec_repos, target):  # type: ignore[arg-type]
                continue
        status = meta.get('status', 'archived' if in_archive else 'active')
        if in_archive or status == 'archived':
            counts['total'] += 1
            counts['archived'] += 1
            continue

        if doc.name == 'index.md':
            index_docs.append(doc)
            continue

        counts['total'] += 1
        if status in counts:
            counts[status] += 1
        else:
            counts['active'] += 1
        active_docs.append(doc)
        size_bytes = len(raw_bytes)
        line_count = len(text.splitlines())
        total_bytes += size_bytes

        parent_rel = rel.parent.as_posix()
        per_dir[parent_rel] = per_dir.get(parent_rel, 0) + 1

        if errors:
            invalid_frontmatter.append({'path': rel_posix, 'errors': errors})
        if status in ('deprecated', 'superseded'):
            pending_archive_specs.append({
                'path': rel_posix,
                'status': status,
                'superseded_by': meta.get('superseded_by') if isinstance(meta.get('superseded_by'), str) else None,
            })

        verified = meta.get('last_verified')
        if verified is None:
            unverified_docs.append(rel_posix)
        elif isinstance(verified, str) and _DATE_RE.fullmatch(verified):
            try:
                age = (today - date.fromisoformat(verified)).days
                if age > eff_stale_days:
                    stale_verified.append({'path': rel_posix, 'last_verified': verified, 'age_days': age})
            except ValueError:
                pass

        if line_count > eff_max_lines or size_bytes > eff_max_bytes:
            oversized_docs.append({
                'path': rel_posix,
                'size_bytes': size_bytes,
                'line_count': line_count,
                'limits': {'max_lines': eff_max_lines, 'max_bytes': eff_max_bytes},
            })

        stub_reasons, body_chars = _detect_template_stub(body)
        if stub_reasons:
            template_stubs.append({'path': rel_posix, 'reasons': stub_reasons, 'body_chars': body_chars})
        else:
            exact_hash, norm_h1, shingles = _doc_fingerprint(body)
            duplicate_inputs.append({
                'path': rel_posix, 'exact_hash': exact_hash, 'h1': norm_h1, 'shingles': shingles,
            })

        for sr in spec_repos:
            drift = check_repo_drift(cfg.project, sr)
            if drift:
                drifted_repos.append({'path': rel_posix, 'repo': sr, 'reason': drift})

        missing_refs = _find_stale_code_paths(
            cfg, body, spec_repos, top_dirs=top_dirs, repo_top_cache=repo_top_cache,
        )
        if missing_refs:
            stale_paths.append({'path': rel_posix, 'missing_refs': missing_refs})

    for idx_doc in index_docs:
        try:
            text = _strip_fences(idx_doc.read_text(encoding='utf-8-sig'))
        except (OSError, UnicodeError) as exc:
            warnings.append(f'无法读取 {idx_doc}：{exc}')
            continue
        for match in _LINK_RE.finditer(text):
            raw_target = match.group(1)
            if raw_target.startswith(('http://', 'https://', 'mailto:', '#')):
                continue
            target_part = raw_target.split('#', 1)[0].split('?', 1)[0]
            if not target_part:
                continue
            resolved = (idx_doc.parent / target_part).resolve()
            if not resolved.exists():
                broken_links.append({
                    'index': idx_doc.relative_to(cfg.spec).as_posix(),
                    'target': raw_target,
                })
            elif cfg.spec in resolved.parents:
                referenced_in_index.add(resolved)

    orphans = [
        doc.relative_to(cfg.spec).as_posix()
        for doc in active_docs
        if doc.resolve() not in referenced_in_index
    ]
    overcrowded_dirs = [
        {'dir': d, 'count': c, 'limit': eff_max_per_dir}
        for d, c in sorted(per_dir.items())
        if c > eff_max_per_dir
    ]
    duplicate_candidates = _find_duplicate_candidates(duplicate_inputs)
    result: dict[str, object] = {
        'spec_root': str(cfg.spec),
        'summary': counts | {
            'indexes': len(index_docs),
            'directories': len(per_dir),
            'total_bytes': total_bytes,
        },
        'broken_links': broken_links,
        'orphans': orphans,
        'overcrowded_dirs': overcrowded_dirs,
        'oversized_docs': oversized_docs,
        'template_stubs': template_stubs,
        'unverified_docs': unverified_docs,
        'duplicate_candidates': duplicate_candidates,
        'pending_archive_specs': pending_archive_specs,
        'stale_verified': stale_verified,
        'stale_paths': stale_paths,
        'drifted_repos': drifted_repos,
        'invalid_frontmatter': invalid_frontmatter,
        'warnings': warnings,
    }
    try:
        from telemetry import spec_telemetry_hints
        hints = spec_telemetry_hints(cfg, [doc.relative_to(cfg.spec).as_posix() for doc in active_docs])
        if hints is not None:
            result['telemetry_hints'] = hints
    except Exception:
        pass
    return result


def _resolve_spec_target(cfg: Config, target: str) -> Path:
    raw = Path(target)
    if raw.is_absolute() or '..' in raw.parts or not raw.parts:
        raise ValueError(f'规范路径必须是相对路径且不能包含 ..：{target}')
    # 允许传相对于 spec 根的路径，或相对于项目根且落在 spec 内的路径
    spec_rel = cfg.spec.relative_to(cfg.project)
    if raw.parts[:len(spec_rel.parts)] == spec_rel.parts:
        candidate = cfg.project / raw
    else:
        candidate = cfg.spec / raw
    # 逐段检查符号链接
    cur = cfg.project
    for part in candidate.relative_to(cfg.project).parts:
        cur = cur / part
        try:
            info = cur.lstat()
        except FileNotFoundError as exc:
            raise ValueError(f'规范文件不存在：{target}') from exc
        if is_link(info):
            raise ValueError(f'拒绝归档符号链接路径：{cur}')
    resolved = candidate.resolve(strict=True)
    if cfg.spec not in resolved.parents:
        raise ValueError(f'规范文件超出规范目录范围：{target}')
    if not resolved.is_file() or resolved.suffix.lower() != '.md':
        raise ValueError(f'仅支持归档普通 .md 规范文件：{target}')
    if resolved.name == 'index.md':
        raise ValueError('不能直接归档 index.md 索引文件')
    rel = resolved.relative_to(cfg.spec)
    if any(is_archived_dir(part) for part in rel.parts[:-1]):
        raise ValueError(f'规范已位于归档目录：{rel.as_posix()}')
    return resolved


def _plan_index_updates(cfg: Config, targets: set[Path]) -> tuple[list[str], list[dict[str, object]], dict[Path, bytes]]:
    """扫描未归档 index.md，找出指向待归档目标的引用并规划安全的行级摘除。"""
    warnings: list[str] = []
    index_refs: list[str] = []
    index_updates: list[dict[str, object]] = []
    pending_writes: dict[Path, bytes] = {}
    for doc in _safe_walk(cfg.spec, warnings, include_archived=False):
        if doc.name != 'index.md':
            continue
        raw = doc.read_bytes()
        text = raw.decode('utf-8-sig')
        has_bom = raw.startswith(b'\xef\xbb\xbf')
        lines = text.splitlines(keepends=True)
        fence = ''
        removed_lines: list[dict[str, object]] = []
        manual_lines: list[dict[str, object]] = []
        kept_lines: list[str] = []
        referenced = False
        for lineno, line in enumerate(lines, start=1):
            fence, fenced = step_fence(line.strip(), fence)
            if fenced:
                kept_lines.append(line)
                continue
            local_links: list[Path] = []
            hit_target = False
            for m in _LINK_RE.finditer(line):
                raw_t = m.group(1).split('#', 1)[0].split('?', 1)[0]
                if not raw_t or raw_t.startswith(('http://', 'https://', 'mailto:')):
                    continue
                resolved = (doc.parent / raw_t).resolve()
                local_links.append(resolved)
                if resolved in targets:
                    hit_target = True
            if not hit_target:
                kept_lines.append(line)
                continue
            referenced = True
            # 仅对独立列表项或表格行、且行内所有本地链接均属于待归档目标时自动摘除，防止误删其他有效引用。
            all_targeted = bool(local_links) and all(p in targets for p in local_links)
            if _LIST_OR_TABLE_LINE_RE.match(line) and all_targeted:
                removed_lines.append({'line': lineno, 'text': line.rstrip('\r\n')})
            else:
                manual_lines.append({'line': lineno, 'text': line.rstrip('\r\n')})
                kept_lines.append(line)
        if not referenced:
            continue
        rel_idx = doc.relative_to(cfg.spec).as_posix()
        index_refs.append(rel_idx)
        entry: dict[str, object] = {
            'index': rel_idx,
            'removed_lines': removed_lines,
        }
        if manual_lines:
            entry['manual_review_required'] = manual_lines
        index_updates.append(entry)
        if removed_lines:
            new_bytes = ''.join(kept_lines).encode('utf-8')
            if has_bom:
                new_bytes = b'\xef\xbb\xbf' + new_bytes
            pending_writes[doc] = new_bytes
    return index_refs, index_updates, pending_writes


def archive_specs(
    cfg: Config,
    targets: list[str],
    *,
    superseded_by: str | None = None,
    reason: str | None = None,
    apply: bool = False,
    update_index: bool = False,
) -> dict:
    """预览或归档单篇/多篇规范至 spec/_archive/，可选联动安全清理 index.md。"""
    if not targets:
        raise ValueError('至少需要提供一个待归档的规范路径')
    archive_root = cfg.spec / '_archive'
    if archive_root.exists() and (is_link(archive_root.lstat()) or not archive_root.is_dir()):
        raise ValueError(f'归档目录无效或为链接：{archive_root}')

    today_iso = date.today().isoformat()
    sup_clean = superseded_by.strip() if superseded_by else None
    reason_clean = reason.strip() if reason else None

    planned: list[dict[str, object]] = []
    seen_sources: set[Path] = set()
    for target in targets:
        source = _resolve_spec_target(cfg, target)
        if source in seen_sources:
            raise ValueError(f'归档目标重复：{source.relative_to(cfg.spec).as_posix()}')
        seen_sources.add(source)
        rel = source.relative_to(cfg.spec)
        dest = archive_root / rel
        if dest.exists() or dest.is_symlink():
            raise ValueError(f'归档目标已存在，拒绝覆盖：{dest}')
        text = source.read_text(encoding='utf-8-sig')
        meta, body, _ = parse_frontmatter(text)
        meta['status'] = 'archived'
        meta['archived_at'] = today_iso
        if sup_clean:
            meta['superseded_by'] = sup_clean
        if reason_clean:
            meta['archive_reason'] = reason_clean
        updated_text = render_frontmatter(meta, body)
        planned.append({
            'source': source,
            'dest': dest,
            'rel': rel.as_posix(),
            'updated_text': updated_text,
        })

    index_refs, index_updates, pending_writes = _plan_index_updates(cfg, seen_sources)
    status_val = 'archived' if apply else 'preview'

    if apply:
        for item in planned:
            source: Path = item['source']  # type: ignore[assignment]
            dest: Path = item['dest']  # type: ignore[assignment]
            updated_text: str = item['updated_text']  # type: ignore[assignment]
            dest.parent.mkdir(parents=True, exist_ok=True)
            mode = stat.S_IMODE(source.lstat().st_mode)
            atomic_replace(dest, updated_text.encode('utf-8'), mode=mode)
            os.unlink(source)
        if update_index:
            for idx_path, new_bytes in pending_writes.items():
                mode = stat.S_IMODE(idx_path.lstat().st_mode)
                atomic_replace(idx_path, new_bytes, mode=mode)

    if len(planned) == 1:
        item = planned[0]
        payload: dict[str, object] = {
            'status': status_val,
            'source': str(item['source']),
            'destination': str(item['dest']),
            'rel': item['rel'],
            'superseded_by': sup_clean,
            'reason': reason_clean,
            'index_references': index_refs,
        }
        if update_index:
            payload['index_updates'] = index_updates
        return payload

    payload = {
        'status': status_val,
        'batch': True,
        'count': len(planned),
        'superseded_by': sup_clean,
        'reason': reason_clean,
        'items': [
            {
                'source': str(item['source']),
                'destination': str(item['dest']),
                'rel': item['rel'],
            }
            for item in planned
        ],
        'index_references': index_refs,
    }
    if update_index:
        payload['index_updates'] = index_updates
    return payload


def archive_spec(
    cfg: Config,
    target: str,
    *,
    superseded_by: str | None = None,
    reason: str | None = None,
    apply: bool = False,
    update_index: bool = False,
) -> dict:
    """预览或归档单篇规范至 spec/_archive/，并自动维护 frontmatter 状态。"""
    return archive_specs(
        cfg,
        [target],
        superseded_by=superseded_by,
        reason=reason,
        apply=apply,
        update_index=update_index,
    )
