"""只处理显式选定的本地提交；任务状态和目录移动由独立命令管理。"""

import os
import stat
import subprocess
from pathlib import Path

from archive import check_complete
from catalog import Catalog
from config import Config
from relations import delivered, ready
from storage import format_close_trailer, is_link
from trellis_guard import guard


def _git(root: Path, *args: str) -> str:
    result = subprocess.run(['git', '--literal-pathspecs', '--no-optional-locks', *args],
                            cwd=root, capture_output=True, stdin=subprocess.DEVNULL)
    if result.returncode:
        detail = os.fsdecode(result.stderr or result.stdout).strip()
        raise ValueError(f'git {args[0]} 失败（{result.returncode}）：{detail}')
    return os.fsdecode(result.stdout)


def _file(root: Path, path: Path) -> str:
    """只允许仓库内的单个文件或已删除文件，不跨链接、目录或子仓。"""
    if (path.anchor or not path.parts or '..' in path.parts
            or any(part.casefold() == '.git' for part in path.parts)):
        raise ValueError(f'需要仓内相对文件路径：{path}')
    target = root / path
    try:
        info = target.lstat()
    except FileNotFoundError:
        info = None
    if info is not None and (is_link(info) or not stat.S_ISREG(info.st_mode)):
        raise ValueError(f'拒绝目录、链接或特殊文件：{path}')
    for parent in path.parents:
        if not parent.parts:
            continue
        parent_path = root / parent
        try:
            parent_info = parent_path.lstat()
        except FileNotFoundError:
            parent_info = None
        if parent_info is not None and is_link(parent_info):
            raise ValueError(f'拒绝目录链接：{path}')
        if (parent_path / '.git').exists():
            raise ValueError(f'请在子仓单独处理：{path}')
    return path.as_posix()


def _closed_without_delivery(record: dict) -> bool:
    """判断归档任务是否为合法的取消或替代结局。"""
    meta = record.get('meta', {}).get('fernflow', {})
    reason = meta.get('reason')
    return (record.get('status') == 'completed'
            and meta.get('resolution') in ('cancelled', 'superseded')
            and isinstance(reason, str) and bool(reason.strip()))


def _scope(cfg: Config, args) -> list[str]:
    guard(cfg, '', 'check')
    db = Catalog(cfg.tasks)
    if args.kind == 'archive':
        if args.file:
            raise ValueError('归档提交仅允许按任务选择，不能附加文件')
        paths = []
        for query in args.task:
            name = db.select(query, history=True)
            if name != query:
                raise ValueError(f'请使用完整的归档目录名：{name}')
            record = db.records[name]
            old = cfg.tasks / name
            try:
                old.lstat()
            except FileNotFoundError:
                pass
            else:
                raise ValueError(f'任务目录仍在活跃区，不是唯一归档：{name}')
            if delivered(record):
                check_complete(db.paths[name])
            elif not _closed_without_delivery(record):
                raise ValueError(f'不是合法的正常交付或取消/替代归档：{name}')
            # 旧目录可能从未入库；仅按 Git 实际差异提交，不能盲加不存在的路径。
            paths.extend(p.relative_to(cfg.project).as_posix() for p in (old, db.paths[name]))
        return paths
    if len(args.task) != 1 or not args.file:
        raise ValueError('每次工作提交需要一个已验收任务和明确的 --file 清单')
    name = db.select(args.task[0])
    if not delivered(db.records[name]):
        raise ValueError(f'任务尚未通过验收：{name}')
    ready(db.records, name, finishing=True)
    check_complete(db.paths[name])
    paths = [_file(cfg.project, Path(value)) for value in args.file]
    if any((cfg.project / path).is_relative_to(cfg.tasks) for path in paths):
        raise ValueError('工作提交不能夹带任务目录')
    return paths


def _changes(root: Path, scope: list[str], archive: bool) -> dict[str, str]:
    # 固定机器可读格式；关闭重命名检测，避免路径成对出现或越过已审查的范围。
    raw = _git(root, 'status', '--porcelain=v1', '-z', '--no-renames', '--ignored',
               '--untracked-files=all', '--', *scope)
    changes = {}
    for row in raw.split('\0'):
        if not row:
            continue
        code, path = row[:2], row[3:]
        if code == '!!':
            raise ValueError(f'目标被 Git 忽略，未提交：{path}')
        if code not in ('??', ' M', ' D', ' A'):
            raise ValueError(f'目标已有暂存、冲突或类型变化，请先核对：{path}')
        if not archive and path not in scope:
            raise ValueError(f'文件范围不明确：{path}')
        changes[_file(root, Path(path))] = code
    # 子模块被移除后磁盘上已无 .git，仍须检查索引中的 gitlink 类型。
    if any(code == ' D' for code in changes.values()):
        entries = _git(root, 'ls-files', '--stage', '-z', '--', *scope)
        if any(row.startswith('160000 ') for row in entries.split('\0')):
            raise ValueError('不得在任务交付中顺带删除子仓指针')
    for path in scope:
        if not archive and path not in changes and not (root / path).is_file():
            raise ValueError(f'文件不存在且未跟踪：{path}')
    return changes


def commit(cfg: Config, args) -> dict:
    """按模式和单次覆盖预览或提交；不推送，不恢复索引，不隐式更改任务。"""
    enabled = cfg.commits[args.kind] if args.override is None else args.override
    source = cfg.sources[f'{args.kind}.commit'] if args.override is None else 'override'
    result = {'kind': args.kind, 'source': source, 'paths': []}
    if args.kind != 'archive' and len(args.task) == 1:
        try:
            _db = Catalog(cfg.tasks)
            _tname = _db.select(args.task[0])
            _trailer = format_close_trailer(
                _db.records[_tname].get('meta', {}).get('fernflow', {}).get('external_ref')
            )
            if _trailer:
                result['suggested_trailers'] = [_trailer]
        except ValueError:
            pass
    if not enabled:
        return dict(result, status='disabled')
    if not args.message.strip():
        raise ValueError('提交说明不能为空')
    if any(key in os.environ for key in ('GIT_DIR', 'GIT_WORK_TREE', 'GIT_INDEX_FILE')):
        raise ValueError('Git 目录或索引被覆盖，无法确认提交边界')
    root = cfg.project
    if Path(_git(root, 'rev-parse', '--show-toplevel').rstrip('\n')).resolve() != root:
        raise ValueError('项目不是 Git 仓库根，请核对 --project')
    changes = _changes(root, _scope(cfg, args), args.kind == 'archive')
    if not changes:
        return dict(result, status='unchanged')
    result['paths'] = sorted(changes)
    if not args.apply:
        return dict(result, status='preview')
    # --only 排除他人的暂存。新文件只登记意向；钩子拒绝后保留意向，复核后可重试。
    new = [path for path, code in changes.items() if code == '??']
    if new:
        _git(root, 'add', '--intent-to-add', '--', *new)
    _git(root, 'commit', '--only', '-m', args.message, '--', *result['paths'])
    return dict(result, status='committed', commit=_git(root, 'rev-parse', 'HEAD').strip())
