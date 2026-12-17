"""FernFlow Spec 生命周期治理：Frontmatter 解析、按范围召回、只读体检与归档。"""

from __future__ import annotations

import os
import re
import stat
import subprocess
from datetime import date
from pathlib import Path

from config import Config
from storage import atomic_replace, is_link, step_fence

SPEC_STATUSES = ('active', 'deprecated', 'superseded', 'archived')
ARCHIVE_DIRS = ('_archive', 'archive')
_LINK_RE = re.compile(r'!?\[[^\]]*\]\(([^)\s]+)(?:\s+"[^"]*")?\)')
_CODE_PATH_RE = re.compile(r'`([A-Za-z0-9._-]+/[A-Za-z0-9._/@-]+)`')
_DATE_RE = re.compile(r'^\d{4}-\d{2}-\d{2}$')
_WILDCARD_CHARS = set('*?<>[]{}$~')


def glob_match(path: str, pattern: str) -> bool:
    """支持 **、*、? 的 POSIX 路径通配符匹配，纯标准库实现。"""
    norm_path = path.strip('/').replace('\\', '/')
    norm_pat = pattern.strip('/').replace('\\', '/')
    if not norm_pat:
        return False
    regex = ['^']
    i, n = 0, len(norm_pat)
    while i < n:
        ch = norm_pat[i]
        if ch == '*':
            if i + 1 < n and norm_pat[i + 1] == '*':
                if i + 2 < n and norm_pat[i + 2] == '/':
                    regex.append('(?:.*/)?')
                    i += 3
                else:
                    regex.append('.*')
                    i += 2
            else:
                regex.append('[^/]*')
                i += 1
        elif ch == '?':
            regex.append('[^/]')
            i += 1
        else:
            regex.append(re.escape(ch))
            i += 1
    regex.append('$')
    return re.match(''.join(regex), norm_path) is not None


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
    for list_key in ('scope', 'tags'):
        if list_key in meta and isinstance(meta[list_key], str):
            meta[list_key] = [meta[list_key]]
    body = ''.join(lines[end + 1:])
    return meta, body, errors


def _format_scalar(value: str) -> str:
    if not value or any(c in value for c in ':#[]{}&*!|>\'"%@`') or value != value.strip():
        escaped = value.replace('\\', '\\\\').replace('"', '\\"')
        return f'"{escaped}"'
    return value


def render_frontmatter(meta: dict[str, object], body: str) -> str:
    """将 frontmatter 字典与正文重组为标准 Markdown 文本。"""
    order = ('status', 'scope', 'last_verified', 'tags', 'superseded_by', 'archived_at', 'archive_reason')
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


def match_specs(cfg: Config, *, files: list[str] | None = None, git_diff: bool = False) -> dict:
    """按文件列表或当前 git diff 匹配活跃 Spec 的 frontmatter scope。"""
    warnings = list(cfg.warnings)
    candidates: list[str] = []
    for raw in files or ():
        norm = raw.strip().replace('\\', '/').lstrip('./')
        if norm:
            candidates.append(norm)
    if git_diff or not candidates:
        for path in git_changed_files(cfg.project):
            if path not in candidates:
                candidates.append(path)

    docs = _safe_walk(cfg.spec, warnings, include_archived=False)
    matched = []
    fallback_indexes = []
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
        meta, _, errors = parse_frontmatter(text)
        if errors:
            warnings.append(f'{rel} frontmatter 异常：{"；".join(errors)}')
        status = meta.get('status', 'active')
        if status != 'active':
            continue
        scopes = meta.get('scope')
        if not isinstance(scopes, list) or not scopes:
            continue
        hits = [f for f in candidates if any(glob_match(f, str(pat)) for pat in scopes)]
        if hits:
            matched.append({
                'path': str(doc),
                'rel': rel,
                'matched_files': hits,
                'scope': [str(s) for s in scopes],
                'tags': [str(t) for t in meta.get('tags', [])] if isinstance(meta.get('tags'), list) else [],
                'last_verified': meta.get('last_verified'),
            })
    return {
        'spec_root': str(cfg.spec),
        'files': candidates,
        'matched': matched,
        'fallback_indexes': fallback_indexes,
        'warnings': warnings,
    }


def _strip_fences(text: str) -> str:
    kept, fence = [], ''
    for line in text.splitlines(keepends=True):
        fence, fenced = step_fence(line.strip(), fence)
        if not fenced:
            kept.append(line)
    return ''.join(kept)


def audit_specs(cfg: Config, *, max_per_dir: int = 20, stale_days: int = 180) -> dict:
    """只读体检 Spec 目录：检查死链、孤儿文档、失效代码路径、目录膨胀与陈旧核验日期。"""
    if max_per_dir < 1 or stale_days < 1:
        raise ValueError('max_per_dir 和 stale_days 必须为正整数')
    warnings = list(cfg.warnings)
    all_docs = _safe_walk(cfg.spec, warnings, include_archived=True)
    today = date.today()

    # 顶层真实目录集合，用于过滤示例路径，只校验真实仓库下的路径引用。
    top_dirs = {
        entry.name for entry in cfg.project.iterdir()
        if not entry.name.startswith('.') and entry.is_dir() and not is_link(entry.lstat())
    } if cfg.project.is_dir() else set()

    active_docs: list[Path] = []
    index_docs: list[Path] = []
    counts = {'total': 0, 'active': 0, 'archived': 0, 'deprecated': 0, 'superseded': 0}
    per_dir: dict[str, int] = {}
    invalid_frontmatter = []
    stale_verified = []
    stale_paths = []
    broken_links = []
    referenced_in_index: set[Path] = set()

    for doc in all_docs:
        rel = doc.relative_to(cfg.spec)
        in_archive = any(is_archived_dir(part) for part in rel.parts[:-1])
        try:
            text = doc.read_text(encoding='utf-8-sig')
        except (OSError, UnicodeError) as exc:
            warnings.append(f'无法读取 {doc}：{exc}')
            continue
        meta, body, errors = parse_frontmatter(text)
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

        parent_rel = rel.parent.as_posix()
        per_dir[parent_rel] = per_dir.get(parent_rel, 0) + 1

        if errors:
            invalid_frontmatter.append({'path': rel.as_posix(), 'errors': errors})
        verified = meta.get('last_verified')
        if isinstance(verified, str) and _DATE_RE.fullmatch(verified):
            try:
                age = (today - date.fromisoformat(verified)).days
                if age > stale_days:
                    stale_verified.append({'path': rel.as_posix(), 'last_verified': verified, 'age_days': age})
            except ValueError:
                pass

        unfocused = _strip_fences(body)
        missing_refs = []
        for match in _CODE_PATH_RE.finditer(unfocused):
            candidate = match.group(1).rstrip('.,:;)')
            if any(ch in candidate for ch in _WILDCARD_CHARS):
                continue
            first = candidate.split('/', 1)[0]
            if first not in top_dirs:
                continue
            target = cfg.project / candidate
            if not target.exists():
                missing_refs.append(candidate)
        if missing_refs:
            stale_paths.append({'path': rel.as_posix(), 'missing_refs': sorted(set(missing_refs))})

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
        {'dir': d, 'count': c, 'limit': max_per_dir}
        for d, c in sorted(per_dir.items())
        if c > max_per_dir
    ]
    return {
        'spec_root': str(cfg.spec),
        'summary': counts | {'indexes': len(index_docs), 'directories': len(per_dir)},
        'broken_links': broken_links,
        'orphans': orphans,
        'overcrowded_dirs': overcrowded_dirs,
        'stale_verified': stale_verified,
        'stale_paths': stale_paths,
        'invalid_frontmatter': invalid_frontmatter,
        'warnings': warnings,
    }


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


def archive_spec(cfg: Config, target: str, *, superseded_by: str | None = None,
                 reason: str | None = None, apply: bool = False) -> dict:
    """预览或归档单篇规范至 spec/_archive/，并自动维护 frontmatter 状态。"""
    source = _resolve_spec_target(cfg, target)
    rel = source.relative_to(cfg.spec)
    archive_root = cfg.spec / '_archive'
    if archive_root.exists() and (is_link(archive_root.lstat()) or not archive_root.is_dir()):
        raise ValueError(f'归档目录无效或为链接：{archive_root}')
    dest = archive_root / rel
    if dest.exists() or dest.is_symlink():
        raise ValueError(f'归档目标已存在，拒绝覆盖：{dest}')

    text = source.read_text(encoding='utf-8-sig')
    meta, body, _ = parse_frontmatter(text)
    meta['status'] = 'archived'
    meta['archived_at'] = date.today().isoformat()
    if superseded_by:
        meta['superseded_by'] = superseded_by.strip()
    if reason:
        meta['archive_reason'] = reason.strip()
    updated_text = render_frontmatter(meta, body)

    # 找出引用了该规范的 index.md，提示同步更新索引
    warnings: list[str] = []
    index_refs = []
    for doc in _safe_walk(cfg.spec, warnings, include_archived=False):
        if doc.name != 'index.md':
            continue
        idx_text = _strip_fences(doc.read_text(encoding='utf-8-sig'))
        for m in _LINK_RE.finditer(idx_text):
            raw_t = m.group(1).split('#', 1)[0].split('?', 1)[0]
            if not raw_t or raw_t.startswith(('http://', 'https://', 'mailto:')):
                continue
            if (doc.parent / raw_t).resolve() == source:
                index_refs.append(doc.relative_to(cfg.spec).as_posix())
                break

    payload = {
        'status': 'archived' if apply else 'preview',
        'source': str(source),
        'destination': str(dest),
        'rel': rel.as_posix(),
        'superseded_by': superseded_by.strip() if superseded_by else None,
        'reason': reason.strip() if reason else None,
        'index_references': index_refs,
    }
    if not apply:
        return payload

    dest.parent.mkdir(parents=True, exist_ok=True)
    mode = stat.S_IMODE(source.lstat().st_mode)
    atomic_replace(dest, updated_text.encode('utf-8'), mode=mode)
    os.unlink(source)
    return payload
