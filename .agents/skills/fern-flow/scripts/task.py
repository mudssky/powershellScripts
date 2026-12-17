#!/usr/bin/env python3
"""FernFlow 的内部命令。相对路径基于调用项目，不依赖技能安装位置。"""

import argparse
import json
import os
import sys
from pathlib import Path

sys.dont_write_bytecode = True

from config import COMMIT_GROUPS, resolve


def parser() -> argparse.ArgumentParser:
    """构造命令解析器；数据源选项位于动作之前。"""
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    cli.add_argument('--project', type=Path, help='显式选择项目根，不向上搜索')
    cli.add_argument('--root', help='数据根，相对于项目')
    cli.add_argument('--trellis', choices=['ask', 'reuse', 'spec-only', 'ignore'])
    commands = cli.add_subparsers(dest='action', required=True)

    def sub(name: str, **kwargs) -> argparse.ArgumentParser:
        return commands.add_parser(name, allow_abbrev=False, **kwargs)

    config = sub('config', help='只读查看配置及来源')
    config.add_argument('query', choices=['current'], nargs='?', default='current')
    commit = sub('commit', help='预览或执行指定任务的本地提交')
    commit.add_argument('kind', choices=COMMIT_GROUPS)
    commit.add_argument('--task', action='append', required=True, help='已验收任务，归档批次可重复')
    commit.add_argument('--file', action='append', default=[], help='工作提交的项目相对文件，可重复')
    commit.add_argument('-m', '--message', required=True)
    override = commit.add_mutually_exclusive_group()
    override.add_argument('--commit', dest='override', action='store_true', default=None)
    override.add_argument('--no-commit', dest='override', action='store_false')
    commit.add_argument('--apply', action='store_true', help='按生效策略执行本地提交')
    listing = sub('list', help='查看任务，不读取正文')
    listing.add_argument('--tree', action='store_true')
    scope = listing.add_mutually_exclusive_group()
    scope.add_argument('--archived', action='store_true')
    scope.add_argument('--pending-archive', action='store_true', help='仅看已正常完成、尚未归档的任务')
    sub('validate', help='验证元数据和引用').add_argument('name', nargs='?')
    context = sub('context', help='按工作阶段加载上下文')
    context.add_argument('name')
    context.add_argument('--level', choices=['brief', 'standard', 'full'], default='standard')
    context.add_argument('--phase', choices=['brainstorm', 'implement', 'review', 'finish'])
    plan = sub('plan', help='按 depends_on 依赖图计算无冲突并行执行批次与调度策略')
    plan.add_argument('--parent', help='按指定父任务的直接子项规划批次')
    plan.add_argument('--task', action='append', default=[], help='显式指定要规划的任务名，可重复')
    plan.add_argument('--include-completed', action='store_true', help='包含已完成任务')
    create = sub('create', help='创建规划任务')
    create.add_argument('title')
    create.add_argument('--slug')
    create.add_argument('--description', '-d', required=True)
    create.add_argument('--priority', choices=['P0', 'P1', 'P2', 'P3'], default='P2')
    create.add_argument('--creator', default='fernflow')
    create.add_argument('--parent')
    create.add_argument('--depends-on', action='append')
    link = sub('link', help='重挂或替换前置依赖')
    link.add_argument('name')
    parent = link.add_mutually_exclusive_group()
    parent.add_argument('--parent')
    parent.add_argument('--detach', action='store_true')
    deps = link.add_mutually_exclusive_group()
    deps.add_argument('--depends-on', action='append')
    deps.add_argument('--clear-deps', action='store_true')
    update = sub('update', help='修改元数据或状态')
    update.add_argument('name')
    update.add_argument('--title')
    update.add_argument('--description', '-d')
    update.add_argument('--priority', choices=['P0', 'P1', 'P2', 'P3'])
    update.add_argument('--status', choices=['planning', 'in_progress', 'completed'])
    update.add_argument('--verified', action='store_true', help='仅在完成实际验收后提供')
    update.add_argument('--waive-verify', help='用户显式授权豁免验证门禁时的原因说明')
    verify = sub('verify', help='运行项目验证命令留证或等待远端 CI 终态结果')
    verify.add_argument('name', nargs='?', help='目标任务名（本地验证必传；--ci 时可选）')
    verify.add_argument('--only', action='append', default=[], help='仅执行指定的验证命令名，可重复')
    verify.add_argument('--all', dest='run_all', action='store_true', help='运行全部已配置命令（含非必跑项）')
    verify.add_argument('--dry-run', action='store_true', help='仅预览将运行的验证命令或 CI 检查，不执行')
    verify.add_argument('--ci', action='store_true', help='等待当前提交或指定 ref 的远端 CI 终态结果')
    verify.add_argument('--ref', help='CI 检查目标 Git ref（默认 HEAD）')
    verify.add_argument('--pr', help='关联 PR 编号（记录到 CI 证据中）')
    archive = sub('archive', help='按月归档任务')
    archive.add_argument('name')
    archive.add_argument('--resolution', choices=['cancelled', 'superseded'])
    archive.add_argument('--reason')
    sub('restore', help='恢复已归档任务到规划阶段').add_argument('name')
    migrate = sub('migrate', help='从 Trellis 迁移到 FernFlow 或从备份恢复')
    migrate_cmds = migrate.add_subparsers(dest='migrate_action', required=True)
    mig_trellis = migrate_cmds.add_parser('trellis', allow_abbrev=False,
                                          help='预览或执行从 Trellis 迁移（默认归档备份）')
    mig_trellis.add_argument('--mode', choices=['archive', 'clean'], default='archive',
                             help='archive 归档到 .trellis/.fernflow-migrated/（默认），clean 精简删除')
    mig_trellis.add_argument('--trellis', dest='trellis_policy', choices=['reuse', 'spec-only'], default='reuse',
                             help='迁移后写入的 Trellis 接入策略，默认 reuse 原地复用')
    mig_trellis.add_argument('--include-modified', action='store_true',
                             help='一并迁出已手工修改的受管脚本或说明（仍受混合配置与保守配置保护）')
    mig_trellis.add_argument('--apply', action='store_true', help='执行迁移落盘（省略时仅预览）')
    mig_restore = migrate_cmds.add_parser('restore', allow_abbrev=False,
                                          help='预览或从归档备份恢复原 Trellis 配置')
    mig_restore.add_argument('--backup', help='备份目录名（仅有一个备份时可省略）')
    mig_restore.add_argument('--apply', action='store_true', help='执行恢复落盘（省略时仅预览）')
    spec = sub('spec', help='Spec 生命周期治理：按范围召回、只读体检与归档')
    spec_cmds = spec.add_subparsers(dest='spec_action', required=True)
    spec_match = spec_cmds.add_parser('match', allow_abbrev=False,
                                      help='按文件路径或当前 git diff 匹配活跃 Spec 的 scope')
    spec_match.add_argument('--file', action='append', default=[], help='相对项目根的文件路径，可重复')
    spec_match.add_argument('--git-diff', action='store_true', help='合并当前 Git 变更文件进行匹配')
    spec_audit = spec_cmds.add_parser('audit', allow_abbrev=False,
                                      help='只读体检 Spec 目录（死链、孤儿、失效路径、陈旧核验）')
    spec_audit.add_argument('--max-per-dir', type=int, default=20, help='单目录规范数阈值，默认 20')
    spec_audit.add_argument('--stale-days', type=int, default=180, help='last_verified 过期天数阈值，默认 180')
    spec_archive = spec_cmds.add_parser('archive', allow_abbrev=False,
                                        help='预览或归档单篇规范至 spec/_archive/')
    spec_archive.add_argument('target', help='规范相对路径（相对 spec 目录或项目根）')
    spec_archive.add_argument('--superseded-by', help='替代该规范的新规范路径')
    spec_archive.add_argument('--reason', help='归档原因说明')
    spec_archive.add_argument('--apply', action='store_true', help='执行归档落盘（省略时仅预览）')
    return cli


def execute(args: argparse.Namespace):
    """解析本次调用的数据源并执行单一操作。"""
    write = args.action in ('create', 'update', 'link', 'archive', 'restore')
    verify_write = args.action == 'verify' and not args.dry_run and bool(args.name)
    cfg = resolve(Path.cwd(), project=args.project, root=args.root, trellis=args.trellis,
                  write=write or args.action == 'commit' or verify_write)
    if args.action == 'config':
        return cfg.as_dict()
    if args.action == 'migrate':
        from migrate import migrate_trellis, restore_trellis
        if args.migrate_action == 'trellis':
            return migrate_trellis(cfg, args)
        return restore_trellis(cfg, args)
    if args.action == 'spec':
        from spec_ops import archive_spec, audit_specs, match_specs
        if args.spec_action == 'match':
            return match_specs(cfg, files=args.file, git_diff=args.git_diff)
        if args.spec_action == 'audit':
            return audit_specs(cfg, max_per_dir=args.max_per_dir, stale_days=args.stale_days)
        return archive_spec(cfg, args.target, superseded_by=args.superseded_by,
                            reason=args.reason, apply=args.apply)
    if args.action != 'context':
        for warning in cfg.warnings:
            print(f'FernFlow: {warning}', file=sys.stderr)
    if args.action == 'commit':
        from commits import commit
        return commit(cfg, args)
    if args.action == 'verify':
        from verify import run_verify, run_verify_ci
        if args.ci:
            folder, task_name = None, None
            if args.name:
                from catalog import Catalog
                db = Catalog(cfg.tasks)
                task_name = db.select(args.name)
                folder = db.paths[task_name]
            return run_verify_ci(cfg, folder=folder, task_name=task_name,
                                 ref=args.ref, pr=args.pr, dry_run=args.dry_run)
        if not args.name:
            raise ValueError('本地验证需要提供任务名，或使用 --ci 检查远端 CI')
        from catalog import Catalog
        db = Catalog(cfg.tasks)
        return run_verify(cfg, db, args.name, only=args.only or None,
                          run_all=args.run_all, dry_run=args.dry_run)
    if write:
        from engine import mutate
        return mutate(cfg, args)
    from catalog import Catalog
    db = Catalog(cfg.tasks, inspect_only=args.action in ('list', 'context'))
    if args.action == 'list':
        rows = db.listing(args.archived, args.tree, args.pending_archive)
        for error in db.errors.values():
            print(f'FernFlow: 列表不完整，{error}', file=sys.stderr)
        return rows
    if args.action == 'validate':
        return db.verify(args.name)
    if args.action == 'plan':
        from review_plan import compute_parallel_batches
        return compute_parallel_batches(cfg, db, parent=args.parent,
                                        targets=args.task or None,
                                        include_completed=args.include_completed)
    from context import build_context
    return build_context(cfg, db, db.select(args.name), phase=args.phase, level=args.level,
                         extra_warnings=list(db.errors.values()))


def main(args: argparse.Namespace | None = None) -> int:
    """成功输出 JSON 并返回 0；操作失败返回 1，参数错误返回 2。"""
    try:
        result = execute(args or parser().parse_args())
        print(json.dumps(result, ensure_ascii=False, default=str))
        return 0
    except (ValueError, OSError) as exc:
        print(f'FernFlow: {exc}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    # 子仓可用 ../ 调父仓脚本，但不能通过链接更新别处的副本。
    target = Path(os.path.abspath(__file__)).parents[1]
    if (target / '.fern-flow.json').is_file() and target == Path(__file__).resolve().parents[1]:
        from updater import run_managed
        sys.exit(run_managed(target, parser().parse_args(), main))
    sys.exit(main())
