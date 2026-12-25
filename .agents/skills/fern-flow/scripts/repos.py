"""FernFlow 多仓 Git 仓库定位、远端脱敏、规范化匹配与漂移检测。"""

from __future__ import annotations

import os
import re
import stat
import subprocess
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from storage import is_link

SCOPE_NAME_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_.-]*$')
_SCP_REMOTE_RE = re.compile(r'^(?P<user>[^/\s:@]+)@(?P<host>[A-Za-z0-9._-]+):(?P<path>[^\s]+)$')
_HOST_PATH_RE = re.compile(r'^(?P<host>[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+)/(?P<path>[^\s]+)$')
_SCHEME_RE = re.compile(r'^(?:https?|ssh|git)://', re.I)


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


def validate_scope_name(value: object, *, field: str = 'scope') -> str:
    """校验任务或配置中的 scope 名称，拒绝保留字 unscoped 与非法字符。"""
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f'{field} 必须是非空字符串')
    name = value.strip()
    if name.casefold() == 'unscoped':
        raise ValueError(f'{field} 不能使用保留字 unscoped')
    if not SCOPE_NAME_RE.fullmatch(name):
        raise ValueError(f'无效的 {field} 名称：{name!r}（仅允许字母、数字及 ._ -，且须以字母或数字开头）')
    return name


def validate_repo_relpath(raw: object, *, allow_dot: bool = False) -> str:
    """校验并标准化项目内仓库相对路径为 POSIX 格式，拒绝越界与 .git 内部路径。"""
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError('仓库路径必须是非空字符串')
    text = raw.strip().replace('\\', '/')
    if text == '.':
        if allow_dot:
            return '.'
        raise ValueError('仓库路径不能为当前目录 .')
    while text.startswith('./'):
        text = text[2:]
    text = text.rstrip('/')
    if not text:
        if allow_dot:
            return '.'
        raise ValueError('仓库路径不能为空')
    path = Path(text)
    if path.is_absolute() or path.anchor or '..' in path.parts:
        raise ValueError(f'仓库路径必须是项目内的安全相对路径：{raw}')
    if any(part.casefold() == '.git' for part in path.parts):
        raise ValueError(f'仓库路径不能指向 .git 内部：{raw}')
    return '/'.join(path.parts)


def is_remote_url(raw: str) -> bool:
    """判断输入是否为常见 Git 远端地址（HTTP/HTTPS/SSH/Git 或 SCP 风格）。"""
    text = raw.strip()
    if not text or any(ch.isspace() for ch in text):
        return False
    if _SCHEME_RE.match(text):
        return True
    return _SCP_REMOTE_RE.fullmatch(text) is not None


def sanitize_remote(url: str) -> str:
    """清理 Git 远端地址中的空白与 URL 内嵌凭据，防止密码或令牌写入元数据。"""
    text = url.strip()
    if not text:
        raise ValueError('Git 远端地址不能为空')
    if _SCHEME_RE.match(text):
        parsed = urlsplit(text)
        host = parsed.hostname or ''
        if not host:
            raise ValueError(f'无效的 Git 远端地址：{url}')
        netloc = f'[{host}]' if ':' in host else host
        if parsed.port is not None:
            netloc = f'{netloc}:{parsed.port}'
        # 仅对 ssh:// 保留纯用户名（去掉密码），http/https 一律剥离 userinfo。
        if parsed.scheme.lower() == 'ssh' and parsed.username:
            netloc = f'{parsed.username}@{netloc}'
        return urlunsplit((parsed.scheme, netloc, parsed.path, '', ''))
    return text


def canonical_remote(url: str) -> str | None:
    """将不同协议的 Git 远端归一化为小写 host/path（去 .git 后缀），用于等价匹配与漂移核对。"""
    text = url.strip()
    if not text:
        return None
    host = ''
    path = ''
    if _SCHEME_RE.match(text):
        parsed = urlsplit(text)
        host = (parsed.hostname or '').lower()
        path = parsed.path
    else:
        scp = _SCP_REMOTE_RE.fullmatch(text)
        if scp:
            host = scp.group('host').lower()
            path = scp.group('path')
        else:
            bare = _HOST_PATH_RE.fullmatch(text)
            if bare:
                host = bare.group('host').lower()
                path = bare.group('path')
            else:
                return None
    norm_path = path.strip('/').removesuffix('.git').strip('/')
    if not host or not norm_path:
        return None
    return f'{host}/{norm_path}'.casefold()


def normalize_repo_entry(raw: object) -> dict[str, str | None]:
    """校验并归一化任务元数据中的单条 Git 仓库记录。"""
    if not isinstance(raw, dict):
        raise ValueError('meta.fernflow.repos 条目必须是 JSON 对象')
    allowed = {'path', 'remote'}
    if raw.keys() - allowed:
        raise ValueError(f"meta.fernflow.repos 条目仅支持 {', '.join(sorted(allowed))}")
    path = raw.get('path')
    remote = raw.get('remote')
    norm_path = None if path is None else validate_repo_relpath(path, allow_dot=True)
    if remote is None:
        norm_remote = None
    elif isinstance(remote, str) and remote.strip():
        norm_remote = sanitize_remote(remote)
    else:
        raise ValueError('meta.fernflow.repos.remote 必须是非空字符串或 null')
    if norm_path is None and norm_remote is None:
        raise ValueError('meta.fernflow.repos 条目必须至少包含 path 或 remote')
    return {'path': norm_path, 'remote': norm_remote}


def dedupe_repos(entries: list[dict[str, str | None]]) -> list[dict[str, str | None]]:
    """按路径与规范化远端去重仓库列表，合并同仓库缺失的 path 或 remote。"""
    result: list[dict[str, str | None]] = []
    for raw in entries:
        item = normalize_repo_entry(raw)
        canon = canonical_remote(item['remote']) if item['remote'] else None
        merged = False
        for existing in result:
            ex_canon = canonical_remote(existing['remote']) if existing['remote'] else None
            same_path = item['path'] is not None and existing['path'] == item['path']
            same_remote = canon is not None and ex_canon == canon and (
                item['path'] is None or existing['path'] is None or existing['path'] == item['path']
            )
            if same_path or same_remote:
                if existing['path'] is None and item['path'] is not None:
                    existing['path'] = item['path']
                if existing['remote'] is None and item['remote'] is not None:
                    existing['remote'] = item['remote']
                merged = True
                break
        if not merged:
            result.append(item)
    return result


def _has_git_marker(directory: Path) -> bool:
    marker = directory / '.git'
    try:
        info = marker.lstat()
    except FileNotFoundError:
        return False
    if is_link(info):
        return False
    return stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)


def _check_no_symlink_under(project: Path, target: Path) -> Path:
    """确认 target 位于 project 内且沿途无符号链接。"""
    rel = target.relative_to(project)
    cur = project
    for part in rel.parts:
        cur = cur / part
        info = cur.lstat()
        if is_link(info):
            raise ValueError(f'拒绝通过符号链接访问仓库路径：{cur}')
    resolved = target.resolve(strict=True)
    if resolved != project and project not in resolved.parents:
        raise ValueError(f'仓库路径超出项目范围：{target}')
    return resolved


def find_git_root_within(project: Path, target: Path, *, allow_project_root: bool = False) -> Path | None:
    """从 project 内的 target 向上定位具体 Git 仓库根；默认不退化到父仓 project 本身。"""
    project_res = project.resolve()
    try:
        resolved = _check_no_symlink_under(project_res, target)
    except (ValueError, OSError):
        return None
    cur = resolved if resolved.is_dir() else resolved.parent
    while True:
        if cur == project_res:
            if allow_project_root and _has_git_marker(cur):
                return cur
            return None
        if _has_git_marker(cur):
            return cur
        if project_res not in cur.parents:
            return None
        cur = cur.parent


def read_git_remote(repo_root: Path) -> str | None:
    """读取 Git 仓库的 origin 远端（无 origin 时取首个 remote）并脱敏；无远端返回 None。"""
    for args in (['remote', 'get-url', 'origin'],):
        proc = subprocess.run(
            ['git', '--no-optional-locks', *args],
            cwd=repo_root, capture_output=True, stdin=subprocess.DEVNULL,
        )
        if proc.returncode == 0:
            raw = os.fsdecode(proc.stdout).strip()
            if raw:
                return sanitize_remote(raw)
    listing = subprocess.run(
        ['git', '--no-optional-locks', 'remote'],
        cwd=repo_root, capture_output=True, stdin=subprocess.DEVNULL,
    )
    if listing.returncode != 0:
        return None
    remotes = [line.strip() for line in os.fsdecode(listing.stdout).splitlines() if line.strip()]
    if not remotes:
        return None
    proc = subprocess.run(
        ['git', '--no-optional-locks', 'remote', 'get-url', remotes[0]],
        cwd=repo_root, capture_output=True, stdin=subprocess.DEVNULL,
    )
    if proc.returncode != 0:
        return None
    raw = os.fsdecode(proc.stdout).strip()
    return sanitize_remote(raw) if raw else None


def resolve_repo_input(project: Path, raw: str) -> dict[str, str | None]:
    """将 CLI 传入的本地子仓路径或 Git 远端地址解析为具体 Git 仓库记录。"""
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError('仓库参数不能为空')
    text = raw.strip()
    if is_remote_url(text):
        return {'path': None, 'remote': sanitize_remote(text)}
    rel = validate_repo_relpath(text, allow_dot=True)
    project_res = project.resolve()
    target = project_res if rel == '.' else project_res / rel
    try:
        resolved = _check_no_symlink_under(project_res, target)
    except FileNotFoundError as exc:
        raise ValueError(f'仓库路径不存在：{raw}') from exc
    if not resolved.is_dir():
        raise ValueError(f'仓库路径必须是目录：{raw}')
    git_root = find_git_root_within(project_res, resolved, allow_project_root=(rel == '.'))
    if git_root is None:
        raise ValueError(f'路径不是独立的 Git 仓库，请传入具体子仓路径或 Git 远端地址：{raw}')
    rel_root = '.' if git_root == project_res else git_root.relative_to(project_res).as_posix()
    return {'path': rel_root, 'remote': read_git_remote(git_root)}


def detect_cwd_repo(project: Path, cwd: Path) -> dict[str, str | None] | None:
    """若当前工作目录位于 project 下的嵌套 Git 子仓内，自动识别该子仓记录。"""
    project_res = project.resolve()
    try:
        cwd_res = cwd.resolve()
    except OSError:
        return None
    if cwd_res == project_res or project_res not in cwd_res.parents:
        return None
    git_root = find_git_root_within(project_res, cwd_res, allow_project_root=False)
    if git_root is None:
        return None
    return {
        'path': git_root.relative_to(project_res).as_posix(),
        'remote': read_git_remote(git_root),
    }


def match_repo_query(entry: dict[str, str | None], query: str) -> bool:
    """按相对路径、目录仓名或跨协议规范化 remote 判断仓库记录是否命中查询。"""
    q = query.strip()
    if not q:
        return False
    norm_q = q.replace('\\', '/')
    while norm_q.startswith('./'):
        norm_q = norm_q[2:]
    norm_q = norm_q.rstrip('/')
    path = entry.get('path')
    if path is not None:
        if path == norm_q:
            return True
        if '/' not in norm_q and Path(path).name == norm_q:
            return True
    remote = entry.get('remote')
    if remote:
        if sanitize_remote(q) == remote if is_remote_url(q) else False:
            return True
        entry_canon = canonical_remote(remote)
        query_canon = canonical_remote(q)
        if entry_canon and query_canon and entry_canon == query_canon:
            return True
    return False


def matched_scopes_for_repos(workspace: dict[str, object],
                             repo_entries: list[dict[str, str | None]]) -> list[str]:
    """根据 workspace.scopes.<name>.repos 规则返回与仓库集合匹配的全部 scope 列表。"""
    scopes_cfg = workspace.get('scopes')
    if not isinstance(scopes_cfg, dict) or not scopes_cfg or not repo_entries:
        return []
    matched: set[str] = set()
    for scope_name, spec in scopes_cfg.items():
        if not isinstance(spec, dict):
            continue
        patterns = spec.get('repos', [])
        if not isinstance(patterns, list) or not patterns:
            continue
        for entry in repo_entries:
            path = entry.get('path')
            for pat in patterns:
                pat_str = str(pat)
                if path and (path == pat_str or glob_match(path, pat_str)):
                    matched.add(str(scope_name))
                elif is_remote_url(pat_str) and match_repo_query(entry, pat_str):
                    matched.add(str(scope_name))
    return sorted(matched)


def infer_scope_from_repos(workspace: dict[str, object],
                           repo_entries: list[dict[str, str | None]]) -> str | None:
    """仅当仓库集合唯一命中一个已配置 scope 时返回该 scope，歧义时不猜测。"""
    hits = matched_scopes_for_repos(workspace, repo_entries)
    return hits[0] if len(hits) == 1 else None


def check_repo_drift(project: Path, entry: dict[str, str | None]) -> str | None:
    """检测任务或 Spec 记录的 Git 仓库是否路径缺失、失效或远端发生漂移。"""
    path = entry.get('path')
    remote = entry.get('remote')
    if path is None:
        return None
    project_res = project.resolve()
    target = project_res if path == '.' else project_res / path
    try:
        resolved = _check_no_symlink_under(project_res, target)
    except FileNotFoundError:
        suffix = f'（remote: {remote}）' if remote else ''
        return f'仓库路径不存在：{path}{suffix}'
    except ValueError as exc:
        return str(exc)
    if not resolved.is_dir() or not _has_git_marker(resolved):
        suffix = f'（remote: {remote}）' if remote else ''
        return f'路径不是有效的 Git 仓库根：{path}{suffix}'
    if remote:
        live = read_git_remote(resolved)
        rec_canon = canonical_remote(remote)
        live_canon = canonical_remote(live) if live else None
        if live and rec_canon and live_canon and rec_canon != live_canon:
            return f'仓库远端发生漂移：{path}（记录为 {remote}，当前为 {live}）'
    return None


_DISCOVER_SKIP_DIRS = frozenset({
    '.git', '.fernflow', '.trellis', 'node_modules', 'dist', 'build',
    '__pycache__', '.venv', 'venv', '.tox', '.mypy_cache', '.pytest_cache',
})


def discover_workspace_repos(project: Path, *, max_depth: int = 4) -> list[dict[str, str | None]]:
    """只读扫描工作区内的嵌套 Git 子仓（拒绝跟随符号链接），返回去重后的 {path, remote} 列表。"""
    project_res = project.resolve()
    discovered: list[dict[str, str | None]] = []

    def _walk(directory: Path, depth: int) -> None:
        if depth > max_depth:
            return
        try:
            entries = sorted(directory.iterdir(), key=lambda p: p.name)
        except OSError:
            return
        for entry in entries:
            if entry.name in _DISCOVER_SKIP_DIRS or entry.name.startswith('.'):
                continue
            try:
                info = entry.lstat()
            except OSError:
                continue
            if is_link(info) or not stat.S_ISDIR(info.st_mode):
                continue
            if _has_git_marker(entry):
                rel = entry.relative_to(project_res).as_posix()
                discovered.append({'path': rel, 'remote': read_git_remote(entry)})
                continue
            _walk(entry, depth + 1)

    _walk(project_res, 1)
    return dedupe_repos(discovered)
