"""任务索引：只读元数据，按引用载入已归档任务，不解析业务正文。"""

import stat
from pathlib import Path

from relations import delivered, deps, validate
from storage import ARCHIVE_MONTH_RE, TASK_DIR_RE, check_name, is_link, read_task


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

    def load_history(self):
        """仅在显式列出历史或恢复时加载全部归档元数据。"""
        for key in self.history.keys() - self.archived:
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
        return {'dir': name, 'title': record['title'], 'status': record['status'],
                'parent': record['parent'], 'children': children, 'depends_on': deps(record),
                'progress': [done, len(children)], 'archived': name in self.archived,
                'pending_archive': name not in self.archived and delivered(record),
                'resolution': record.get('meta', {}).get('fernflow', {}).get('resolution')}

    def listing(self, history: bool, tree: bool, pending_archive: bool = False) -> list[dict]:
        """可按树形顺序附带深度，异常关系不会造成无限遍历或隐藏孤儿。"""
        if history:
            self.load_history()
        keys = self.archived & self.records.keys() if history else self.records.keys() - self.archived
        if pending_archive:
            keys = {k for k in keys if k not in self.archived and delivered(self.records[k])}
        if not tree:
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
        return result

    def verify(self, query: str | None) -> dict:
        """验证指定任务或全部活跃任务的关系，不声明业务验收结果。"""
        keys = [self.select(query)] if query else sorted(self.records.keys() - self.archived)
        for name in keys:
            validate(self.records, name)
        return {'valid': True, 'checked': keys}
