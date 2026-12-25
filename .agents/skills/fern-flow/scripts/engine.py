"""任务变更：先确定唯一目标并校验关系，只在显式命令中触碰任务数据。"""

import re
import stat
from contextlib import contextmanager
from datetime import date
from pathlib import Path

import archive
import relations
from catalog import Catalog
from config import Config, feedback_hint
from repos import (dedupe_repos, detect_cwd_repo, infer_scope_from_repos,
                   resolve_repo_input, validate_scope_name)
from storage import TASK_DIR_RE, check_name, is_link, new_task, save_tasks
from trellis_guard import guard


@contextmanager
def writing(tasks: Path, *, create: bool):
    """串行化同一任务库内的 FernFlow 写操作，绝不抢占残留锁。"""
    if create:
        tasks.mkdir(parents=True, exist_ok=True)
    marker = tasks / '.fernflow-write.lock'
    try:
        marker.mkdir()
    except FileExistsError as exc:
        raise ValueError(f'写入被锁定，请确认没有其他写入并检查未完成变更：{marker}') from exc
    try:
        yield
    finally:
        marker.rmdir()


def _require_task(folder: Path) -> None:
    # 自定义任务根可能指向源码目录。仅有同名 JSON 不能证明目录归任务引擎管理。
    if not TASK_DIR_RE.fullmatch(folder.name):
        raise ValueError(f'任务目录名必须为 MM-DD-名称：{folder}')
    doc = folder / 'prd.md'
    info = doc.lstat()
    if not stat.S_ISREG(info.st_mode) or is_link(info):
        raise ValueError(f'任务必须包含非链接的普通 prd.md：{folder}')


def _save_links(db: Catalog, args, name: str, *, create: bool):
    current = db.records[name]
    parent = current['parent']
    if args.parent:
        parent = db.select(args.parent)
    elif not create and args.detach:
        parent = None
    required = relations.deps(current)
    if args.depends_on:
        # 前置任务可以已经归档；载入它的完整引用链再校验。
        required = [db.select(d, either=True) for d in args.depends_on]
        if any(d in db.archived for d in required):
            db.load_history()
    elif not create and args.clear_deps:
        required = []
    changes = relations.relink(db.records, db.archived, name, parent=parent, depends_on=required)
    if current['status'] == 'in_progress':
        # 变更前置项不能令已开工任务绕过启动时的依赖检查。
        relations.ready(db.records | changes, name, finishing=False)
    # 新建关联、重挂、解除都可能改写父级，落盘前同时核实新旧父任务。
    for key in changes:
        if key != name:
            _require_task(db.paths[key])
    folder = db.tasks / name
    if create:
        folder.mkdir()
        try:
            with (folder / 'prd.md').open('x', encoding='utf-8') as doc:
                doc.write(f"# {current['title']}\n\n## Goal\n\n{current['description']}\n")
            save_tasks({db.tasks / k: v for k, v in changes.items()})
        except Exception:
            # 只撤销本次创建的文件，不递归删除任何未知资料。
            if not (folder / 'task.json').exists():
                (folder / 'prd.md').unlink(missing_ok=True)
                folder.rmdir()
            raise
    else:
        save_tasks({db.tasks / k: v for k, v in changes.items()})
    db.records.update(changes)


def _validate_scope_against_config(cfg: Config, scope: str) -> str:
    clean = validate_scope_name(scope)
    configured = cfg.workspace.get('scopes', {}) if isinstance(cfg.workspace, dict) else {}
    if configured and clean not in configured:
        choices = ', '.join(sorted(configured))
        raise ValueError(f'未知 scope：{clean}（可用：{choices}）')
    return clean


def _create(cfg: Config, db: Catalog, args) -> str:
    from_issue = getattr(args, 'from_issue', None)
    raw_ext_ref = getattr(args, 'external_ref', None)
    no_close = bool(getattr(args, 'no_close_on_merge', False))
    checkpoint = getattr(args, 'checkpoint', None)
    if from_issue and raw_ext_ref:
        raise ValueError('--from-issue 与 --external-ref 不能同时指定')

    title = args.title
    description = args.description
    external_ref = None
    if from_issue:
        from roadmap import fetch_external_issue
        fetched = fetch_external_issue(
            from_issue,
            cwd=cfg.project,
            close_on_merge=False if no_close else None,
        )
        title = title or str(fetched['title'])
        description = description or str(fetched['description'])
        external_ref = fetched['external_ref']
    elif raw_ext_ref:
        from roadmap import parse_external_ref_input
        external_ref = parse_external_ref_input(
            raw_ext_ref,
            default_kind='issue',
            close_on_merge=False if no_close else None,
        )

    if not title or not str(title).strip():
        raise ValueError('创建任务需要提供 title（或使用 --from-issue 自动拉取）')
    if not description or not str(description).strip():
        raise ValueError('创建任务需要提供 --description/-d（或使用 --from-issue 自动拉取）')

    slug = args.slug if args.slug is not None else re.sub(r'[^\w-]+', '-', title.lower()).strip('-')
    check_name(slug)
    name = check_name(date.today().strftime('%m-%d-') + slug)
    if name in db.records or name in db.history or (db.tasks / name).exists():
        raise ValueError(f'任务名已占用：{name}')

    raw_repos = getattr(args, 'repo', None) or []
    repo_entries = dedupe_repos([resolve_repo_input(cfg.project, item) for item in raw_repos])
    if not repo_entries:
        detected = detect_cwd_repo(cfg.project, Path.cwd())
        if detected is not None:
            repo_entries = [detected]

    raw_scope = getattr(args, 'scope', None)
    if raw_scope is not None:
        scope = _validate_scope_against_config(cfg, raw_scope)
    else:
        scope = infer_scope_from_repos(cfg.workspace, repo_entries)
    if scope is None and cfg.workspace.get('requireScope'):
        configured = cfg.workspace.get('scopes', {}) if isinstance(cfg.workspace, dict) else {}
        hint = f"（可选：{', '.join(sorted(configured))}）" if configured else ''
        raise ValueError(f'当前工作区已开启 workspace.requireScope，创建任务必须指定 --scope{hint}')

    db.records[name] = new_task(title, slug, description, priority=args.priority,
                                creator=args.creator, scope=scope, repos=repo_entries or None,
                                external_ref=external_ref, checkpoint=checkpoint)
    _save_links(db, args, name, create=True)
    db.paths[name] = db.tasks / name
    return name


def _update(cfg: Config, db: Catalog, args, name: str):
    record = db.records[name]
    raw_scope = getattr(args, 'scope', None)
    clear_scope = bool(getattr(args, 'clear_scope', False))
    raw_repos = getattr(args, 'repo', None) or []
    clear_repos = bool(getattr(args, 'clear_repos', False))
    raw_ext_ref = getattr(args, 'external_ref', None)
    clear_ext_ref = bool(getattr(args, 'clear_external_ref', False))
    no_close = bool(getattr(args, 'no_close_on_merge', False))
    checkpoint = getattr(args, 'checkpoint', None)
    clear_checkpoint = bool(getattr(args, 'clear_checkpoint', False))
    if not any([args.status, args.title, args.description, args.priority,
                raw_scope is not None, clear_scope, raw_repos, clear_repos,
                raw_ext_ref is not None, clear_ext_ref,
                checkpoint is not None, clear_checkpoint]):
        raise ValueError('没有需要更新的字段')
    if getattr(args, 'waive_verify', None) is not None and (args.status != 'completed' or not args.verified):
        raise ValueError('--waive-verify 仅可与 --status completed --verified 一同使用')
    if record['status'] == 'completed':
        raise ValueError('已完成的任务不可直接修改；请先归档并恢复，或创建后续任务')
    for key in ('title', 'description', 'priority'):
        value = getattr(args, key)
        if value is not None:
            if not value.strip():
                raise ValueError(f'{key} 不能为空')
            record[key] = value.strip()
    if clear_scope:
        if cfg.workspace.get('requireScope'):
            raise ValueError('当前工作区已开启 workspace.requireScope，不能清除 scope')
        record['scope'] = None
    elif raw_scope is not None:
        record['scope'] = _validate_scope_against_config(cfg, raw_scope)
    if clear_repos:
        ff_meta = record.get('meta', {}).get('fernflow', {})
        if isinstance(ff_meta, dict):
            ff_meta.pop('repos', None)
            if not ff_meta and isinstance(record.get('meta'), dict):
                record['meta'].pop('fernflow', None)
    elif raw_repos:
        resolved_repos = dedupe_repos([resolve_repo_input(cfg.project, item) for item in raw_repos])
        record.setdefault('meta', {}).setdefault('fernflow', {})['repos'] = resolved_repos
        if record.get('scope') is None and not clear_scope and raw_scope is None:
            inferred = infer_scope_from_repos(cfg.workspace, resolved_repos)
            if inferred is not None:
                record['scope'] = inferred
    if clear_ext_ref:
        ff_meta = record.get('meta', {}).get('fernflow', {})
        if isinstance(ff_meta, dict):
            ff_meta.pop('external_ref', None)
            if not ff_meta and isinstance(record.get('meta'), dict):
                record['meta'].pop('fernflow', None)
    elif raw_ext_ref is not None:
        from roadmap import parse_external_ref_input
        parsed_ref = parse_external_ref_input(
            raw_ext_ref,
            default_kind='issue',
            close_on_merge=False if no_close else None,
        )
        record.setdefault('meta', {}).setdefault('fernflow', {})['external_ref'] = parsed_ref
    if clear_checkpoint:
        ff_meta = record.get('meta', {}).get('fernflow', {})
        if isinstance(ff_meta, dict):
            ff_meta.pop('checkpoint', None)
            if not ff_meta and isinstance(record.get('meta'), dict):
                record['meta'].pop('fernflow', None)
    elif checkpoint is not None:
        record.setdefault('meta', {}).setdefault('fernflow', {})['checkpoint'] = checkpoint
    if args.status == 'completed':
        if record['status'] != 'in_progress':
            raise ValueError(
                f"任务当前状态为 {record['status']}，完成任务需要先进入实施态："
                f"task update {name} --status in_progress"
            )
        if not args.verified:
            raise ValueError(
                f"完成任务须先完成实际验收并显式提供 --verified："
                f"task update {name} --status completed --verified"
            )
        relations.ready(db.records, name, finishing=True)
        archive.check_complete(db.paths[name])
        from verify import check_verify_gate
        waiver = check_verify_gate(cfg, db.paths[name], waive_reason=getattr(args, 'waive_verify', None))
        if waiver:
            record.setdefault('meta', {}).setdefault('fernflow', {})['verify_waiver'] = waiver
        record['completedAt'] = date.today().isoformat()
    elif args.status == 'in_progress':
        relations.ready(db.records, name, finishing=False)
    if args.status:
        record['status'] = args.status
    save_tasks({db.paths[name]: record})


def _move(db: Catalog, args, name: str):
    record = db.records[name]
    restore = args.action == 'restore'
    relations.validate(db.records, name)
    if restore:
        parent = record['parent']
        if parent and (parent in db.archived or db.records[parent]['status'] == 'completed'):
            raise ValueError(f'请先恢复父任务：{parent}')
        for key, other in db.records.items():
            if name in relations.deps(other) and (other['status'] == 'in_progress' or relations.delivered(other)):
                raise ValueError(f'实施中或已交付的任务 {key} 依赖此项，建议另建后续任务')
        record.update(status='planning', completedAt=None)
        meta = record.get('meta', {}).get('fernflow', {})
        if meta.get('resolution') in ('cancelled', 'superseded'):
            meta['previous_resolution'] = {k: meta.pop(k) for k in ('resolution', 'reason') if k in meta}
    elif args.resolution:
        if not args.reason or not args.reason.strip() or record['status'] == 'completed':
            raise ValueError('非交付归档仅适用于未完成任务，必须提供 --reason')
        if any(c not in db.archived for c in record['children']):
            raise ValueError('请先处理未归档的子任务')
        record.setdefault('meta', {}).setdefault('fernflow', {}).update(
            resolution=args.resolution, reason=args.reason.strip())
        record.update(status='completed', completedAt=date.today().isoformat())
    else:
        if not relations.delivered(record) or args.reason:
            raise ValueError('请先验收并完成任务；取消或替代须指定 --resolution 和 --reason')
        relations.ready(db.records, name, finishing=True)
        archive.check_complete(db.paths[name])
    db.paths[name] = archive.relocate(db.tasks, db.paths[name], record, restore=restore)
    if restore:
        db.archived.remove(name)
    else:
        db.archived.add(name)


def mutate(cfg: Config, args) -> dict:
    """在同一写入锁内重新取快照、校验和落盘；返回任务摘要及真实目录。"""
    create = args.action == 'create'
    guard(cfg, '', 'check')
    with writing(cfg.tasks, create=create):
        db = Catalog(cfg.tasks)
        if create:
            name = _create(cfg, db, args)
        else:
            restoring = args.action == 'restore'
            if restoring:
                db.load_history()
            name = db.select(args.name, history=restoring)
            _require_task(db.paths[name])
            if args.action == 'link':
                if not (args.parent or args.detach or args.depends_on or args.clear_deps):
                    raise ValueError('请选择父级或前置关系变更')
                _save_links(db, args, name, create=False)
            elif args.action == 'update':
                if args.status == 'in_progress':
                    guard(cfg, name, 'start')
                _update(cfg, db, args, name)
            else:
                guard(cfg, name, args.action, db.records[name])
                _move(db, args, name)
        res = dict(db.summary(name), path=str(db.paths[name]))
        if args.action == 'update' and args.status == 'completed':
            hint = feedback_hint(cfg)
            if hint:
                res['feedback_hint'] = hint
        return res
