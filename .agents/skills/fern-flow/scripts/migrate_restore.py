"""从 .trellis/.fernflow-migrated/ 备份清单校验冲突并原子恢复原 Trellis 文件。"""

from __future__ import annotations

import stat
from pathlib import Path

from config import Config
from migrate_plan import BACKUP_ROOT, lstat_safe, safe_rel, sha256
from storage import atomic_replace, is_link, load_strict_json


def _select_backup(project: Path, backup_id: str | None) -> tuple[str, Path]:
    root = safe_rel(project, BACKUP_ROOT)
    info = lstat_safe(root)
    if info is None or not stat.S_ISDIR(info.st_mode):
        raise ValueError(f'未发现迁移备份目录：{root}')
    if backup_id is not None:
        if '/' in backup_id or '\\' in backup_id or backup_id in ('', '.', '..'):
            raise ValueError(f'无效的备份编号：{backup_id}')
        target = safe_rel(project, f'{BACKUP_ROOT}/{backup_id}')
        t_info = lstat_safe(target)
        if t_info is None or not stat.S_ISDIR(t_info.st_mode):
            raise ValueError(f'找不到指定迁移备份：{backup_id}')
        return backup_id, target
    entries = sorted(
        e.name for e in root.iterdir()
        if not e.name.startswith('.') and (ei := lstat_safe(e)) is not None
        and not is_link(ei) and stat.S_ISDIR(ei.st_mode) and lstat_safe(e / 'manifest.json') is not None
    )
    if not entries:
        raise ValueError(f'迁移备份目录为空：{root}')
    if len(entries) > 1:
        raise ValueError(f'存在多个迁移备份，请用 --backup 指定：{entries}')
    return entries[0], root / entries[0]


def _load_manifest(backup_dir: Path) -> dict:
    path = backup_dir / 'manifest.json'
    info = lstat_safe(path)
    if info is None or is_link(info) or not stat.S_ISREG(info.st_mode):
        raise ValueError(f'备份清单缺失或非法：{path}')
    data = load_strict_json(path.read_text(encoding='utf-8-sig'))
    if not isinstance(data, dict) or data.get('version') != 1 or not isinstance(data.get('actions'), list):
        raise ValueError(f'不支持或损坏的备份清单：{path}')
    return data


def _plan_restore(project: Path, backup_dir: Path, manifest: dict) -> tuple[list[dict], list[str]]:
    conflicts, verified = [], []
    for item in manifest['actions']:
        if not isinstance(item, dict) or not isinstance(item.get('path'), str):
            conflicts.append('备份清单含非法条目')
            continue
        rel, action = item['path'], item.get('action')
        try:
            target = safe_rel(project, rel)
        except ValueError as exc:
            conflicts.append(str(exc))
            continue
        if action == 'moved':
            if lstat_safe(target) is not None:
                conflicts.append(f'目标已存在，拒绝覆盖：{rel}')
                continue
        elif action in ('patched', 'patched_config', 'created_config'):
            t_info = lstat_safe(target)
            if t_info is None or not stat.S_ISREG(t_info.st_mode):
                conflicts.append(f'目标文件已缺失或非普通文件：{rel}')
                continue
            if sha256(target.read_bytes()) != item.get('after_sha256'):
                conflicts.append(f'文件在迁移后已被修改，拒绝覆盖：{rel}')
                continue
        else:
            conflicts.append(f'未知的清单动作：{action}')
            continue

        backup_bytes = None
        if action != 'created_config':
            backup_rel = item.get('backup_relpath')
            if not isinstance(backup_rel, str):
                conflicts.append(f'备份清单缺少 backup_relpath：{rel}')
                continue
            try:
                backup_path = safe_rel(backup_dir, backup_rel)
            except ValueError as exc:
                conflicts.append(f'备份路径非法（{backup_rel}）：{exc}')
                continue
            b_info = lstat_safe(backup_path)
            if b_info is None or is_link(b_info) or not stat.S_ISREG(b_info.st_mode):
                conflicts.append(f'备份原件缺失或非法：{backup_rel}')
                continue
            backup_bytes = backup_path.read_bytes()
            if sha256(backup_bytes) != item.get('before_sha256'):
                conflicts.append(f'备份原件校验和不匹配：{backup_rel}')
                continue
        verified.append(dict(item, _bytes=backup_bytes))
    return verified, conflicts


def _remove_tree_safe(folder: Path) -> None:
    for entry in sorted(folder.iterdir(), reverse=True):
        info = entry.lstat()
        if is_link(info):
            raise ValueError(f'备份目录含符号链接，拒绝清理：{entry}')
        if stat.S_ISDIR(info.st_mode):
            _remove_tree_safe(entry)
        else:
            entry.unlink()
    folder.rmdir()


def restore_trellis(cfg: Config, args, *, lock_fn, rollback_fn, prune_fn) -> dict:
    """预览或按备份清单恢复已归档的 Trellis 文件与配置。"""
    project = cfg.project
    backup_id, backup_dir = _select_backup(project, args.backup)
    actions, conflicts = _plan_restore(project, backup_dir, _load_manifest(backup_dir))
    remove_configs = [a['path'] for a in actions if a['action'] == 'created_config']
    result = {
        'action': 'restore', 'project': str(project),
        'backup_id': backup_id, 'backup_path': str(backup_dir),
        'restore_files': [a['path'] for a in actions if a['action'] == 'moved'],
        'restore_patches': [a['path'] for a in actions if a['action'] in ('patched', 'patched_config')],
        'remove_config': remove_configs[0] if len(remove_configs) == 1 else remove_configs or None,
        'conflicts': conflicts,
    }
    if conflicts:
        if args.apply:
            raise ValueError('恢复被冲突阻止：' + '；'.join(conflicts))
        return dict(result, status='blocked')
    if not args.apply:
        return dict(result, status='preview')

    with lock_fn(project):
        actions, conflicts = _plan_restore(project, backup_dir, _load_manifest(backup_dir))
        if conflicts:
            raise ValueError('恢复被冲突阻止：' + '；'.join(conflicts))
        before_state: dict[str, tuple[bytes | None, int | None]] = {}
        applied: list[str] = []
        try:
            for item in actions:
                rel = item['path']
                target = safe_rel(project, rel)
                t_info = lstat_safe(target)
                before_state[rel] = ((target.read_bytes(), stat.S_IMODE(t_info.st_mode))
                                     if t_info is not None else (None, None))
                if item['action'] == 'created_config':
                    target.unlink()
                else:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    atomic_replace(target, item['_bytes'], item.get('mode'))
                applied.append(rel)
        except Exception as exc:
            rollback_fn(project, applied, before_state, '恢复', exc)
            raise
        prune_fn(project, remove_configs)
        _remove_tree_safe(backup_dir)
        backup_root = project / BACKUP_ROOT
        if lstat_safe(backup_root) is not None and not any(backup_root.iterdir()):
            backup_root.rmdir()
    return dict(result, status='restored')
