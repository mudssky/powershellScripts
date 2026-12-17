"""从 Trellis 迁移到 FernFlow 的执行引擎：加锁、备份归档/清理与原子回滚。"""

from __future__ import annotations

import json
import stat
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from config import Config
from migrate_plan import (
    BACKUP_ROOT,
    PRESERVED_TRELLIS_DIRS,
    build_plan,
    lstat_safe,
    safe_rel,
    sha256,
)
from migrate_restore import restore_trellis as _restore_trellis
from storage import atomic_replace, is_link


def _remove_pycache_if_only_cache(folder: Path) -> None:
    entries = list(folder.iterdir())
    if not entries:
        return
    for entry in entries:
        info = lstat_safe(entry)
        if info is None or is_link(info) or not stat.S_ISDIR(info.st_mode) or entry.name != '__pycache__':
            return
        for child in entry.iterdir():
            c_info = lstat_safe(child)
            if (c_info is None or is_link(c_info) or not stat.S_ISREG(c_info.st_mode)
                    or child.suffix not in ('.pyc', '.pyo')):
                return
    for entry in entries:
        for child in entry.iterdir():
            child.unlink()
        entry.rmdir()


def _prune_empty_dirs(project: Path, touched_files: list[str]) -> None:
    """只清理本次移出/删除文件后变空的祖先目录，不触碰保留数据区与项目根。"""
    protected = {
        project, project / '.trellis', project / BACKUP_ROOT,
        *(project / '.trellis' / name for name in PRESERVED_TRELLIS_DIRS),
    }
    protected_trees = {p for p in protected if p not in (project, project / '.trellis')}
    candidates = sorted(
        {parent for rel in touched_files for parent in (project / rel).parents if project in parent.parents},
        key=lambda p: len(p.parts),
        reverse=True,
    )
    for folder in candidates:
        if folder in protected or any(folder.is_relative_to(p) for p in protected_trees):
            continue
        info = lstat_safe(folder)
        if info is None or is_link(info) or not stat.S_ISDIR(info.st_mode):
            continue
        try:
            _remove_pycache_if_only_cache(folder)
            if not any(folder.iterdir()):
                folder.rmdir()
        except OSError:
            pass


@contextmanager
def _migrate_lock(project: Path):
    marker = project / '.trellis/.fernflow-migrate.lock'
    try:
        marker.mkdir()
    except FileExistsError as exc:
        raise ValueError(f'迁移被锁定，请确认没有其他迁移操作并检查未完成变更：{marker}') from exc
    try:
        yield
    finally:
        marker.rmdir()


def _new_backup_dir(project: Path) -> tuple[str, Path]:
    root = safe_rel(project, BACKUP_ROOT)
    root.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime('%Y%m%d-%H%M%S')
    backup_id, suffix = stamp, 1
    while lstat_safe(root / backup_id) is not None:
        backup_id = f'{stamp}-{suffix}'
        suffix += 1
    target = root / backup_id
    target.mkdir()
    (target / 'files').mkdir()
    return backup_id, target


def _rollback(project: Path, applied: list[str], originals: dict[str, tuple[bytes | None, int | None]],
              verb: str, cause: Exception) -> None:
    failures = []
    for rel in reversed(applied):
        old_bytes, old_mode = originals[rel]
        target = project / rel
        try:
            if old_bytes is None:
                target.unlink(missing_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                atomic_replace(target, old_bytes, old_mode)
        except Exception as err:
            failures.append(f'{rel}: {err}')
    if failures:
        raise OSError(f'{verb}失败：{cause}；回滚失败：' + '；'.join(failures)) from cause


def _apply_migration(project: Path, plan: dict) -> tuple[str | None, Path | None]:
    mode, whole_files, patches, cfg_plan = (
        plan['mode'], plan['whole_files'], plan['patches'], plan['config_plan'],
    )
    backup_id, backup_dir = (_new_backup_dir(project) if mode == 'archive' else (None, None))
    files_root = (backup_dir / 'files') if backup_dir is not None else None
    manifest_actions: list[dict] = []
    originals: dict[str, tuple[bytes | None, int | None]] = {}

    def record_snapshot(rel: str, action: str, after_bytes: bytes | None, summary: str | None = None) -> None:
        path = safe_rel(project, rel)
        raw = path.read_bytes()
        fmode = stat.S_IMODE(path.lstat().st_mode)
        originals[rel] = (raw, fmode)
        if files_root is not None:
            dest = files_root / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(raw)
            entry = {
                'path': rel, 'action': action, 'backup_relpath': f'files/{rel}',
                'before_sha256': sha256(raw),
                'after_sha256': sha256(after_bytes) if after_bytes is not None else None,
                'mode': fmode,
            }
            if summary:
                entry['summary'] = summary
            manifest_actions.append(entry)

    for rel in whole_files:
        record_snapshot(rel, 'moved', None)
    for rel, (new_bytes, summary) in sorted(patches.items()):
        record_snapshot(rel, 'patched', new_bytes, summary)

    cfg_rel, cfg_action = cfg_plan['path'], cfg_plan['action']
    if cfg_action == 'update':
        record_snapshot(cfg_rel, 'patched_config', cfg_plan['content'])
    elif cfg_action == 'create':
        originals[cfg_rel] = (None, None)
        if files_root is not None:
            manifest_actions.append({
                'path': cfg_rel, 'action': 'created_config', 'backup_relpath': None,
                'before_sha256': None, 'after_sha256': sha256(cfg_plan['content']), 'mode': None,
            })

    if backup_dir is not None:
        ver_path = project / '.trellis/.version'
        trellis_ver = (ver_path.read_text(encoding='utf-8').strip()
                       if lstat_safe(ver_path) is not None and ver_path.is_file() else None)
        manifest = {
            'version': 1, 'created_at': datetime.now().isoformat(timespec='seconds'),
            'mode': mode, 'trellis_version': trellis_ver, 'trellis_policy': plan['trellis_policy'],
            'actions': manifest_actions,
        }
        atomic_replace(backup_dir / 'manifest.json',
                       (json.dumps(manifest, ensure_ascii=False, indent=2) + '\n').encode('utf-8'))

    applied: list[str] = []
    try:
        for rel, (new_bytes, _) in sorted(patches.items()):
            atomic_replace(safe_rel(project, rel), new_bytes, originals[rel][1])
            applied.append(rel)
        if cfg_action in ('create', 'update'):
            cfg_path = safe_rel(project, cfg_rel)
            cfg_path.parent.mkdir(parents=True, exist_ok=True)
            atomic_replace(cfg_path, cfg_plan['content'], originals[cfg_rel][1])
            applied.append(cfg_rel)
        for rel in whole_files:
            safe_rel(project, rel).unlink()
            applied.append(rel)
    except Exception as exc:
        _rollback(project, applied, originals, '迁移执行', exc)
        raise

    _prune_empty_dirs(project, whole_files)
    return backup_id, backup_dir


def migrate_trellis(cfg: Config, args) -> dict:
    """预览或执行从 Trellis 到 FernFlow 的迁移。"""
    project = cfg.project
    plan = build_plan(project, mode=args.mode, trellis_policy=args.trellis_policy,
                      include_modified=args.include_modified)
    result = {
        'action': 'migrate', 'mode': plan['mode'], 'trellis_policy': plan['trellis_policy'],
        'source': plan['source'], 'project': str(project), 'preserved': plan['preserved'],
        'move': plan['whole_files'] if plan['mode'] == 'archive' else [],
        'delete': plan['whole_files'] if plan['mode'] == 'clean' else [],
        'patch': [{'path': rel, 'summary': info[1]} for rel, info in sorted(plan['patches'].items())],
        'config': {'path': plan['config_plan']['path'], 'action': plan['config_plan']['action']},
        'manual': plan['manual'], 'blockers': plan['blockers'], 'warnings': plan['warnings'],
    }
    if plan['blockers']:
        if args.apply:
            raise ValueError('迁移被阻塞：' + '；'.join(plan['blockers']))
        return dict(result, status='blocked')
    if not plan['whole_files'] and not plan['patches'] and plan['config_plan']['action'] == 'keep':
        return dict(result, status='noop')
    if not args.apply:
        return dict(result, status='preview')

    with _migrate_lock(project):
        fresh = build_plan(project, mode=args.mode, trellis_policy=args.trellis_policy,
                           include_modified=args.include_modified)
        if fresh['blockers']:
            raise ValueError('迁移被阻塞：' + '；'.join(fresh['blockers']))
        backup_id, backup_dir = _apply_migration(project, fresh)
    out = dict(result, status='applied')
    if backup_id is not None and backup_dir is not None:
        out.update(backup_id=backup_id, backup_path=str(backup_dir))
    return out


def restore_trellis(cfg: Config, args) -> dict:
    """委托 restore 模块按迁移锁与原子回滚协议恢复备份。"""
    return _restore_trellis(cfg, args, lock_fn=_migrate_lock,
                            rollback_fn=_rollback, prune_fn=_prune_empty_dirs)
