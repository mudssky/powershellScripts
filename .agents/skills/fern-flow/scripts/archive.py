"""FernFlow 的清单检查和同文件系统任务移动。授权、状态和关联由调用方检查。"""

from __future__ import annotations

import re
import stat
from datetime import date
from pathlib import Path

import storage


_ITEM = re.compile(r'(?:[-+*]|\d+[.)])\s+\[([ \t~xX-]?)\](?=\s|$)')
_PLACEHOLDER = re.compile(r'(?:(?:[-+*]|\d+[.)])\s+)?(?:\[[xX]\]\s*)?(?:\*\*)?TBD\b', re.I)


def _mode(path: Path) -> int:
    info = path.lstat()
    if storage.is_link(info):
        raise ValueError(f'任务路径不允许链接：{path}')
    return info.st_mode


def _check_document(path: Path, *, optional: bool = False) -> None:
    try:
        mode = _mode(path)
    except FileNotFoundError:
        if optional:
            return
        raise
    if not stat.S_ISREG(mode):
        raise ValueError(f'任务文档不是普通文件：{path}')
    text = path.read_text(encoding='utf-8-sig')
    if not optional and not text.strip():
        raise ValueError(f'{path}:1：需求文档为空')

    fence = ''
    unchecked: list[tuple[int, str]] = []
    placeholders: list[int] = []
    for number, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        fence, fenced = storage.step_fence(line, fence)
        if fenced:
            continue
        item = _ITEM.match(line)
        if item and item[1].lower() != 'x':
            unchecked.append((number, line[:80]))
            continue
        if _PLACEHOLDER.match(line):
            placeholders.append(number)
    if unchecked:
        first_num, first_text = unchecked[0]
        if len(unchecked) == 1:
            raise ValueError(f'{path}:{first_num}：存在未完成的清单项（{first_text}）')
        shown = ', '.join(str(num) for num, _ in unchecked[:5])
        suffix = '…' if len(unchecked) > 5 else ''
        raise ValueError(
            f'{path}:{first_num}：存在 {len(unchecked)} 项未完成的清单项'
            f'（行号：{shown}{suffix}；首项：{first_text}）'
        )
    if placeholders:
        first_num = placeholders[0]
        if len(placeholders) == 1:
            raise ValueError(f'{path}:{first_num}：存在 TBD 占位内容')
        shown = ', '.join(str(num) for num in placeholders[:5])
        suffix = '…' if len(placeholders) > 5 else ''
        raise ValueError(f'{path}:{first_num}：存在 {len(placeholders)} 处 TBD 占位内容（行号：{shown}{suffix}）')


def check_complete(folder: Path) -> None:
    """检查需求和可选实施清单，报告首个阻塞行；无清单时仍需上层确认验收。"""
    if '..' in folder.parts:
        raise ValueError(f'任务路径包含上级目录：{folder}')
    for part in (*reversed(folder.parents), folder):
        _mode(part)
    _check_document(folder / 'prd.md')
    _check_document(folder / 'implement.md', optional=True)


def _check_contents(folder: Path) -> None:
    # 目录移动会改变相对链接的指向，因此附件内也不能夹带链接。
    for path in folder.iterdir():
        mode = _mode(path)
        if stat.S_ISDIR(mode):
            _check_contents(path)
        elif not stat.S_ISREG(mode):
            raise ValueError(f'任务目录中含特殊文件：{path}')


def _move(source: Path, target: Path) -> None:
    # 外层持有写互斥；不能让 POSIX rename 覆盖已有空目录或悬空链接。
    try:
        target.lstat()
    except FileNotFoundError:
        source.rename(target)
    else:
        raise FileExistsError(f'目标已存在：{target}')


def relocate(tasks: Path, source: Path, record: dict, *, restore: bool = False) -> Path:
    """原子移动任务目录并写入目标元数据；写入失败时将原目录移回。"""
    tasks, source = tasks.absolute(), source.absolute()
    archive = tasks / 'archive'
    if restore:
        if source.parent.parent != archive or not storage.ARCHIVE_MONTH_RE.fullmatch(source.parent.name):
            raise ValueError(f'不是按月归档的任务目录：{source}')
        target = tasks / source.name
    else:
        if source.parent != tasks:
            raise ValueError(f'不是活跃任务目录：{source}')
        target = archive / date.today().strftime('%Y-%m') / source.name

    # 读取已有记录也会拒绝越界片段、上级目录链接、无元数据或损坏的任务。
    original = storage.read_task(source)
    if not isinstance(record, dict) or original['id'] != record.get('id'):
        raise ValueError(f'任务 ID 与源目录记录不符：{source}')
    _check_contents(source)
    if not restore:
        for folder in (archive, target.parent):
            folder.mkdir(exist_ok=True)
            if not stat.S_ISDIR(_mode(folder)):
                raise ValueError(f'归档目标不是目录：{folder}')

    _move(source, target)
    try:
        storage.save_tasks({target: record})
    except Exception as exc:
        try:
            _move(target, source)
        except OSError as rollback_error:
            raise OSError(f'元数据写入失败：{exc}；回滚失败 {target} → {source}：{rollback_error}') from exc
        raise
    return target
