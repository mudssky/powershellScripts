"""任务索引：只读元数据，按引用载入已归档任务，不解析业务正文。"""

import stat
from pathlib import Path

from relations import delivered, deps, validate
from repos import check_repo_drift, match_repo_query
from storage import (
    ARCHIVE_MONTH_RE,
    TASK_DIR_RE,
    check_name,
    format_close_trailer,
    is_link,
    read_task,
)


DEFAULT_ARCHIVED_LIST_LIMIT = 50


def task_repos(record: dict) -> list[dict[str, str | None]]:
    """返回任务元数据中的具体 Git 仓库列表（无记录时为空列表）。"""
    raw = record.get('meta', {}).get('fernflow', {}).get('repos', [])
    return [dict(item) for item in raw] if isinstance(raw, list) else []


def _slug(name: str) -> str | None:
    match = TASK_DIR_RE.fullmatch(name)
    return match[1] if match else None


def _lstat_opt(path: Path):
    try:
        return path.lstat()
    except FileNotFoundError:
        return None


class Catalog:
    """一次调用的目录快照。以完整目录名标识任务，禁止按扫描顺序消歧。"""

    def __init__(self, tasks: Path, *, inspect_only: bool = False):
        self.tasks = tasks
        self.inspect_only = inspect_only
        self.errors: dict[str, str] = {}
        self.records: dict[str, dict] = {}
        self.paths: dict[str, Path] = {}
        self.archived: set[str] = set()
        self.history: dict[str, Path] = {}
        self.last_listing_total: int = 0
        self.last_listing_truncated: bool = False
        self._scan(tasks, self.paths)
        for name in self.paths:
            self._read(name)

        archive = tasks / 'archive'
        archive_info = _lstat_opt(archive)
        if archive_info is not None:
            if is_link(archive_info):
                raise ValueError(f'拒绝归档目录链接：{archive}')
            if stat.S_ISDIR(archive_info.st_mode):
                for month in sorted(archive.iterdir()):
                    if ARCHIVE_MONTH_RE.fullmatch(month.name):
                        self._scan(month, self.history)
        # 归档任务仍可能是活跃任务的前置项或已完成子项。只载入可达元数据。
        pending = list(self.records.values())
        while pending:
            task = pending.pop()
            for key in [task['parent'], *task['children'], *deps(task)]:
                if key in self.history and key not in self.paths:
                    self._load_archive(key)
                    if key in self.records:
                        pending.append(self.records[key])

    def _read(self, key: str):
        try:
            self.records[key] = read_task(self.paths[key])
        except (ValueError, OSError) as exc:
            if not self.inspect_only:
                raise
            self.errors[key] = str(exc)

    def _scan(self, directory: Path, index: dict[str, Path]):
        dir_info = _lstat_opt(directory)
        if dir_info is None:
            return
        if is_link(dir_info):
            raise ValueError(f'拒绝目录链接：{directory}')
        if not stat.S_ISDIR(dir_info.st_mode):
            return
        for path in sorted(directory.iterdir()):
            if path.name.startswith('.') or path.name == 'archive':
                continue
            info = _lstat_opt(path)
            if info is None:
                continue
            if is_link(info):
                raise ValueError(f'拒绝任务链接：{path}')
            if not stat.S_ISDIR(info.st_mode):
                continue
            if _lstat_opt(path / 'task.json') is None:
                continue
            key = check_name(path.name)
            if key in index or key in self.paths:
                raise ValueError(f'任务目录名在活跃区或归档区重复：{key}')
            index[key] = path

    def _load_archive(self, key: str):
        self.paths[key] = self.history[key]
        self._read(key)
        self.archived.add(key)

    def load_history(self, *, month: str | None = None):
        """仅在显式列出历史或恢复时加载全部或指定月份的归档元数据。"""
        for key in self.history.keys() - self.archived:
            if month is not None and self.history[key].parent.name != month:
                continue
            self._load_archive(key)

    def select(self, query: str, *, history: bool = False, either: bool = False) -> str:
        """按完整目录名或唯一 slug 查找，返回规范目录名。"""
        check_name(query)
        pool = set(self.paths) - self.archived
        if history or either:
            pool = pool | self.history.keys() if either else self.history.keys()
        found = [query] if query in pool else sorted(k for k in pool if _slug(k) == query)
        if not found:
            raise ValueError(f'找不到任务：{query}')
        if len(found) != 1:
            raise ValueError(f'任务不唯一，请指定完整目录名：{found}')
        name = found[0]
        if name not in self.paths:
            self._load_archive(name)
        if name in self.errors:
            raise ValueError(self.errors[name])
        return name

    def summary(self, name: str) -> dict:
        """返回关系和直接子任务交付数，缺失项不算完成。"""
        record = self.records[name]
        children = record['children']
        done = sum(k in self.records and delivered(self.records[k]) for k in children)
        ff = record.get('meta', {}).get('fernflow', {})
        ext_ref = ff.get('external_ref')
        return {'dir': name, 'title': record['title'], 'status': record['status'],
                'scope': record.get('scope'), 'repos': task_repos(record),
                'parent': record['parent'], 'children': children, 'depends_on': deps(record),
                'progress': [done, len(children)], 'archived': name in self.archived,
                'pending_archive': name not in self.archived and delivered(record),
                'resolution': ff.get('resolution'),
                'roadmap': ff.get('roadmap'),
                'milestone': ff.get('milestone'),
                'checkpoint': ff.get('checkpoint'),
                'external_ref': dict(ext_ref) if isinstance(ext_ref, dict) else None,
                'close_trailer': format_close_trailer(ext_ref)}

    def listing(self, history: bool, tree: bool, pending_archive: bool = False,
                *, scope: str | None = None, repo: str | None = None,
                roadmap: str | None = None, month: str | None = None,
                limit: int | None = None) -> list[dict]:
        """可按树形顺序附带深度，支持按 scope、具体 Git 仓库、路线图、归档月份筛选与条数上限。"""
        if month is not None:
            if not history:
                raise ValueError('--month 仅可与 --archived 一同使用')
            if not ARCHIVE_MONTH_RE.fullmatch(month):
                raise ValueError(f'--month 格式必须为 YYYY-MM：{month}')
        if limit is not None and (isinstance(limit, bool) or limit < 0):
            raise ValueError('--limit 必须是非负整数（0 表示不限）')
        if history:
            self.load_history(month=month)
        keys = self.archived & self.records.keys() if history else self.records.keys() - self.archived
        if month is not None:
            keys = {k for k in keys if self.paths[k].parent.name == month}
        if pending_archive:
            keys = {k for k in keys if k not in self.archived and delivered(self.records[k])}
        if scope is not None:
            want = scope.strip()
            if want.casefold() == 'unscoped':
                keys = {k for k in keys if not self.records[k].get('scope')}
            else:
                keys = {k for k in keys if self.records[k].get('scope') == want}
        if repo is not None:
            keys = {
                k for k in keys
                if any(match_repo_query(entry, repo) for entry in task_repos(self.records[k]))
            }
        if roadmap is not None:
            want_rm = check_name(roadmap)
            keys = {
                k for k in keys
                if self.records[k].get('meta', {}).get('fernflow', {}).get('roadmap') == want_rm
            }
        if not tree:
            self.last_listing_total = len(keys)
            if limit is not None and limit > 0 and len(keys) > limit:
                self.last_listing_truncated = True
                if history:
                    ordered = sorted(keys, key=lambda k: (self.paths[k].parent.name, k), reverse=True)[:limit]
                else:
                    ordered = sorted(keys)[:limit]
                return [self.summary(k) for k in ordered]
            self.last_listing_truncated = False
            return [self.summary(k) for k in sorted(keys)]
        roots = sorted(k for k in keys if self.records[k]['parent'] not in keys)
        pending = [(k, 0) for k in reversed(roots + sorted(keys))]
        result, seen = [], set()
        while pending:
            name, depth = pending.pop()
            if name in seen or name not in keys:
                continue
            seen.add(name)
            result.append(dict(self.summary(name), depth=depth))
            pending.extend((k, depth + 1) for k in reversed(self.records[name]['children']))
        self.last_listing_total = len(result)
        if limit is not None and limit > 0 and len(result) > limit:
            self.last_listing_truncated = True
            return result[:limit]
        self.last_listing_truncated = False
        return result

    def verify(self, query: str | None, *, cfg=None) -> dict:
        """验证指定任务或全部活跃任务的关系、作用域白名单及仓库漂移情况。"""
        keys = [self.select(query)] if query else sorted(self.records.keys() - self.archived)
        warnings: list[str] = []
        ws = cfg.workspace if cfg is not None else {}
        configured_scopes = ws.get('scopes', {}) if isinstance(ws, dict) else {}
        require_scope = bool(ws.get('requireScope', False)) if isinstance(ws, dict) else False
        for name in keys:
            validate(self.records, name)
            record = self.records[name]
            task_scope = record.get('scope')
            if task_scope and configured_scopes and task_scope not in configured_scopes:
                raise ValueError(f'任务 {name} 的 scope 未在 workspace.scopes 中定义：{task_scope}')
            if not task_scope and require_scope:
                warnings.append(f'任务 {name} 未设置 scope（workspace.requireScope 已开启）')
            if cfg is not None:
                for entry in task_repos(record):
                    drift = check_repo_drift(cfg.project, entry)
                    if drift:
                        warnings.append(f'任务 {name}：{drift}')
        return {'valid': True, 'checked': keys, 'warnings': warnings}
