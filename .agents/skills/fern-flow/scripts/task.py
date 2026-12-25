#!/usr/bin/env python3
"""FernFlow 的内部命令。相对路径基于调用项目，不依赖技能安装位置。"""

import argparse
import io
import json
import os
import sys
import time
from pathlib import Path

sys.dont_write_bytecode = True

from config import COMMIT_GROUPS, resolve


def parser() -> argparse.ArgumentParser:
    """构造命令解析器；数据源选项位于动作之前。"""
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    cli.add_argument('--project', type=Path, help='显式选择项目根，不向上搜索')
    cli.add_argument('--root', help='数据根，相对于项目')
    cli.add_argument('--trellis', choices=['ask', 'reuse', 'spec-only', 'ignore'])
    cli.add_argument('--no-telemetry', action='store_true', help='本次执行禁用跨工具 CLI 遥测写入')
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
    push = sub('push', help='按分支推送策略评估并安全推送当前分支（命中受保护分支或关闭策略时仅返回指引）')
    push.add_argument('--repo', help='多仓场景下显式指定要推送的子仓路径（默认当前项目根）')
    push.add_argument('--remote', help='单次覆盖目标远端名称（默认读取 push.remote）')
    push.add_argument('--dry-run', action='store_true', help='仅预览判定结果与推送命令，不执行推送')
    push_override = push.add_mutually_exclusive_group()
    push_override.add_argument('--push', dest='push_override', action='store_true', default=None,
                               help='用户本次显式授权推送，允许覆盖 off 或受保护分支限制（仍禁止强推）')
    push_override.add_argument('--no-push', dest='push_override', action='store_false',
                               help='单次关闭推送，仅返回 disabled')
    listing = sub('list', help='查看任务，不读取正文')
    listing.add_argument('--tree', action='store_true')
    listing.add_argument('--scope', help='按任务 scope 筛选（支持 unscoped 查看未归类任务）')
    listing.add_argument('--roadmap', help='按所属路线图 ID 筛选')
    listing.add_argument('--month', help='配合 --archived 按归档月份筛选（YYYY-MM）')
    list_cap = listing.add_mutually_exclusive_group()
    list_cap.add_argument('--limit', type=int, default=None,
                          help='最多返回条数（0 表示不限；--archived 默认 50）')
    list_cap.add_argument('--all', dest='run_all', action='store_true',
                          help='返回全部匹配任务（取消 --archived 默认 50 条上限）')
    repo_filter = listing.add_mutually_exclusive_group()
    repo_filter.add_argument('--repo', help='按具体 Git 仓库筛选（相对路径、仓名或远端地址）')
    repo_filter.add_argument('--here', action='store_true', help='按当前工作目录所在的嵌套子仓筛选')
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
    plan.add_argument('--roadmap', help='按指定路线图的里程碑顺序与检查点策略规划批次')
    plan.add_argument('--milestone', help='配合 --roadmap 仅规划指定里程碑内的任务')
    plan.add_argument('--task', action='append', default=[], help='显式指定要规划的任务名，可重复')
    plan.add_argument('--include-completed', action='store_true', help='包含已完成任务')
    create = sub('create', help='创建规划任务')
    create.add_argument('title', nargs='?', help='任务标题（使用 --from-issue 时可省略，默认拉取远端标题）')
    create.add_argument('--slug')
    create.add_argument('--description', '-d', help='任务目标描述（使用 --from-issue 时可省略）')
    create.add_argument('--priority', choices=['P0', 'P1', 'P2', 'P3'], default='P2')
    create.add_argument('--creator', default='fernflow')
    create.add_argument('--scope', help='可选的项目或仓库集合标识')
    create.add_argument('--repo', action='append', default=[], help='关联的具体 Git 仓库（子仓路径或远端地址，可重复）')
    create.add_argument('--parent')
    create.add_argument('--depends-on', action='append')
    create.add_argument('--external-ref', help='静态绑定外部 Issue/Epic/Milestone（支持 URL、owner/repo#N 或 provider:kind:ref）')
    create.add_argument('--from-issue', help='通过本机 gh/glab CLI 单向拉取外部 Issue 标题与摘要起草任务')
    create.add_argument('--no-close-on-merge', action='store_true', help='外部 Issue 关联仅用 Refs 而非 Closes')
    create.add_argument('--checkpoint', choices=['review', 'none'], help='覆盖任务级验收检查点行为')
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
    update_scope = update.add_mutually_exclusive_group()
    update_scope.add_argument('--scope', help='设置任务所属项目或仓库集合标识')
    update_scope.add_argument('--clear-scope', action='store_true', help='清除任务 scope')
    update_repos = update.add_mutually_exclusive_group()
    update_repos.add_argument('--repo', action='append', default=[], help='替换任务关联的具体 Git 仓库列表，可重复')
    update_repos.add_argument('--clear-repos', action='store_true', help='清除任务关联的仓库列表')
    update_ext = update.add_mutually_exclusive_group()
    update_ext.add_argument('--external-ref', help='绑定或更新外部 Issue/Epic/Milestone 引用')
    update_ext.add_argument('--clear-external-ref', action='store_true', help='清除任务的外部引用')
    update.add_argument('--no-close-on-merge', action='store_true', help='配合 --external-ref 使用 Refs 而非 Closes')
    update_cp = update.add_mutually_exclusive_group()
    update_cp.add_argument('--checkpoint', choices=['review', 'none'], help='设置任务级验收检查点覆盖')
    update_cp.add_argument('--clear-checkpoint', action='store_true', help='清除任务级检查点覆盖')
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
    mig_import = migrate_cmds.add_parser('import', allow_abbrev=False,
                                         help='预览或执行将多个历史 Trellis/FernFlow 父仓任务合并导入当前工作区')
    mig_import.add_argument('--from', dest='sources', action='append', required=True,
                            help='待导入源路径，可重复；支持 <path> 或 <path>=<scope> 形式')
    mig_import.add_argument('--scope', help='默认目标 scope（当 --from 未通过 <path>=<scope> 单独指定时生效）')
    mig_import.add_argument('--active-only', action='store_true', help='仅导入活跃任务，跳过 archive/YYYY-MM/ 历史归档')
    mig_import.add_argument('--repo-map', type=Path,
                            help='可选 JSON 仓库别名映射文件（如 {"old-alias": "apps/new-repo"}），与工作区自动扫描结果合并')
    mig_import.add_argument('--skip-dir', action='append', default=[],
                            help='额外跳过的模板或空壳目录名，可重复（默认跳过 00-bootstrap-guidelines）')
    mig_import.add_argument('--on-collision', choices=['abort', 'skip'], default='abort',
                            help='同批次跨源同名碰撞策略：abort 默认阻断落盘，skip 保留先出现源并跳过后续碰撞项')
    mig_import.add_argument('--apply', action='store_true', help='执行导入落盘（省略时仅只读预演）')
    spec = sub('spec', help='Spec 生命周期治理：按范围召回、只读体检与归档')
    spec_cmds = spec.add_subparsers(dest='spec_action', required=True)
    spec_match = spec_cmds.add_parser('match', allow_abbrev=False,
                                      help='按文件路径、子仓/任务或 git diff 匹配活跃 Spec')
    spec_match.add_argument('--file', action='append', default=[], help='相对项目根或子仓的文件路径，可重复')
    spec_match.add_argument('--git-diff', action='store_true', help='合并当前 Git 变更文件进行匹配')
    spec_match.add_argument('--repo', action='append', default=[], help='按具体 Git 仓库筛选并扫描子仓 diff，可重复')
    spec_match.add_argument('--task', help='按指定任务关联的仓库列表筛选并扫描子仓 diff')
    spec_match.add_argument('--max-lines', type=int, default=None, help='单篇行数超限阈值（默认读 spec.maxLines）')
    spec_match.add_argument('--max-bytes', type=int, default=None, help='单篇字节超限阈值（默认读 spec.maxBytes）')
    spec_match.add_argument('--stale-days', type=int, default=None, help='last_verified 过期天数阈值（默认读 spec.staleDays）')
    spec_audit = spec_cmds.add_parser('audit', allow_abbrev=False,
                                      help='只读体检 Spec 目录（死链、孤儿、失效路径、仓库漂移、膨胀、模板、重复、陈旧核验）')
    spec_audit.add_argument('--max-per-dir', type=int, default=None, help='单目录规范数阈值（默认读 spec.maxPerDir，内置 20）')
    spec_audit.add_argument('--stale-days', type=int, default=None, help='last_verified 过期天数阈值（默认读 spec.staleDays，内置 180）')
    spec_audit.add_argument('--max-lines', type=int, default=None, help='单篇行数阈值（默认读 spec.maxLines，内置 400）')
    spec_audit.add_argument('--max-bytes', type=int, default=None, help='单篇字节阈值（默认读 spec.maxBytes，内置 20480）')
    spec_audit.add_argument('--repo', help='仅体检归属指定 Git 仓库的规范')
    spec_audit.add_argument('--scope', help='仅体检指定 scope 目录下的规范')
    spec_archive = spec_cmds.add_parser('archive', allow_abbrev=False,
                                        help='预览或归档单篇/多篇规范至 spec/_archive/')
    spec_archive.add_argument('target', nargs='+', help='规范相对路径（相对 spec 目录或项目根，可传多个）')
    spec_archive.add_argument('--superseded-by', help='替代该规范的新规范路径')
    spec_archive.add_argument('--reason', help='归档原因说明')
    spec_archive.add_argument('--update-index', action='store_true', help='联动预览/清理 index.md 中对应的列表或表格链接行')
    spec_archive.add_argument('--apply', action='store_true', help='执行归档落盘（省略时仅预览）')
    roadmap = sub('roadmap', help='管理路线图（Roadmap / Milestone）与外部 Milestone/Epic 关联')
    roadmap_cmds = roadmap.add_subparsers(dest='roadmap_action', required=True)
    rm_create = roadmap_cmds.add_parser('create', allow_abbrev=False, help='创建路线图目录（roadmap.json + roadmap.md）')
    rm_create.add_argument('title', help='路线图标题')
    rm_create.add_argument('--slug', help='路线图目录名（默认按标题生成）')
    rm_create.add_argument('--description', '-d', default='', help='路线图目标与范围说明')
    rm_create.add_argument('--scope', help='可选的项目或仓库集合标识')
    rm_create.add_argument('--naming', choices=['version', 'cycle', 'release', 'custom'],
                           default='version', help='内置命名规范：version（默认）、cycle、release 或 custom')
    rm_create.add_argument('--checkpoint-policy', choices=['task', 'milestone', 'release', 'manual'],
                           default='milestone', help='默认批量执行验收检查点策略，默认 milestone')
    rm_create.add_argument('--external-ref', help='可选绑定外部 Milestone/Epic/Project 引用')
    rm_list = roadmap_cmds.add_parser('list', allow_abbrev=False, help='列出所有路线图及派生进度')
    rm_list.add_argument('--status', choices=['active', 'completed', 'archived'], help='按状态筛选')
    rm_show = roadmap_cmds.add_parser('show', allow_abbrev=False, help='查看路线图详情及各里程碑任务状态')
    rm_show.add_argument('name', help='路线图 ID')
    rm_update = roadmap_cmds.add_parser('update', allow_abbrev=False, help='更新路线图元数据')
    rm_update.add_argument('name', help='路线图 ID')
    rm_update.add_argument('--title')
    rm_update.add_argument('--description', '-d')
    rm_update.add_argument('--status', choices=['active', 'completed', 'archived'])
    rm_update_scope = rm_update.add_mutually_exclusive_group()
    rm_update_scope.add_argument('--scope')
    rm_update_scope.add_argument('--clear-scope', action='store_true')
    rm_update.add_argument('--naming', choices=['version', 'cycle', 'release', 'custom'])
    rm_update.add_argument('--checkpoint-policy', choices=['task', 'milestone', 'release', 'manual'])
    rm_update_ext = rm_update.add_mutually_exclusive_group()
    rm_update_ext.add_argument('--external-ref')
    rm_update_ext.add_argument('--clear-external-ref', action='store_true')
    rm_add_ms = roadmap_cmds.add_parser('add-milestone', allow_abbrev=False, help='在路线图中新增里程碑（可挂历史归档任务）')
    rm_add_ms.add_argument('roadmap', help='路线图 ID')
    rm_add_ms.add_argument('milestone_id', help='里程碑 ID（如 v0-2-baseline、v0-3-artifacts）')
    rm_add_ms.add_argument('title', help='里程碑标题')
    rm_add_ms.add_argument('--target-version', help='可选目标版本号（如 v0.3.0）')
    rm_add_ms.add_argument('--acceptance', default='', help='阶段验收标准摘要')
    rm_add_ms.add_argument('--checkpoint', choices=['review', 'none'], help='里程碑级检查点覆盖')
    rm_add_ms.add_argument('--external-ref', help='可选绑定外部 Milestone/Epic 引用')
    rm_add_ms.add_argument('--task', action='append', default=[], help='初始挂载的任务目录名或 slug（支持活跃与归档任务），可重复')
    rm_add_task = roadmap_cmds.add_parser('add-task', allow_abbrev=False, help='向里程碑追加一个或多个任务（支持活跃与归档任务）')
    rm_add_task.add_argument('roadmap', help='路线图 ID')
    rm_add_task.add_argument('milestone_id', help='目标里程碑 ID')
    rm_add_task.add_argument('tasks', nargs='+', help='任务目录名或唯一 slug')
    rm_move_task = roadmap_cmds.add_parser('move-task', allow_abbrev=False, help='将任务跨里程碑移动（例如需求顺延至下个中版本）')
    rm_move_task.add_argument('roadmap', help='路线图 ID')
    rm_move_task.add_argument('task', help='任务目录名或唯一 slug')
    rm_move_task.add_argument('--to', required=True, dest='target_milestone', help='目标里程碑 ID')
    rm_rm_task = roadmap_cmds.add_parser('remove-task', allow_abbrev=False, help='从路线图中移除任务引用')
    rm_rm_task.add_argument('roadmap', help='路线图 ID')
    rm_rm_task.add_argument('task', help='任务目录名或唯一 slug')
    rm_val = roadmap_cmds.add_parser('validate', allow_abbrev=False, help='校验路线图结构与任务引用一致性')
    rm_val.add_argument('name', nargs='?', help='可选指定路线图 ID')
    stats = sub('stats', help='查看运行期全量调用统计报表、原始脱敏事件或清理过期日志')
    stats.add_argument('--days', type=int, default=None, help='统计或清理时间窗口天数（默认统计 90 天，0 表示全部历史）')
    stats.add_argument('--scope', help='按任务/命令 scope 筛选')
    stats.add_argument('--repo', help='按关联仓库路径、仓名或远端地址筛选')
    stats.add_argument('--host', help='按运行宿主筛选（如 claude/codex/omp/cli）')
    stats.add_argument('--format', choices=['json', 'text', 'md'], default='json', help='输出格式，默认 json')
    stats.add_argument('--events', action='store_true', help='列出最近的原始脱敏事件记录')
    stats.add_argument('--action', dest='filter_action', help='配合 --events 按动作名筛选（如 context 或 "spec match"）')
    stats.add_argument('--limit', type=int, default=50, help='配合 --events 限制返回条数，默认 50')
    stats.add_argument('--prune', action='store_true', help='预览或清理超出保留天数的旧月份事件日志')
    stats.add_argument('--apply', action='store_true', help='配合 --prune 执行删除（省略时仅预览）')
    feedback = sub('feedback', help='记录或查看 Agent 使用 FernFlow 的体验反馈（单一真源落盘 .runtime 事件日志）')
    fb_cmds = feedback.add_subparsers(dest='feedback_action', required=True)
    fb_add = fb_cmds.add_parser('add', allow_abbrev=False, help='记录一条脱敏的 FernFlow 使用摩擦或改进建议')
    fb_add.add_argument('--category', choices=['cli', 'doc', 'workflow', 'bug', 'idea'], required=True,
                        help='反馈分类：cli / doc / workflow / bug / idea')
    fb_add.add_argument('--severity', choices=['low', 'medium', 'high'], default='medium',
                        help='摩擦严重度，默认 medium')
    fb_add.add_argument('--summary', required=True, help='具体摩擦点简述（≤300 字符，不含敏感信息）')
    fb_add.add_argument('--cmd', help='相关子命令（如 update / context / roadmap）')
    fb_add.add_argument('--suggestion', help='可选改进建议（≤300 字符，不含敏感信息）')
    fb_add.add_argument('--task', help='可选关联任务 ID')
    fb_list = fb_cmds.add_parser('list', allow_abbrev=False, help='查看当前项目运行期日志中的 Agent 反馈')
    fb_list.add_argument('--days', type=int, default=None, help='时间窗口天数（默认 90，0 表示全部历史）')
    fb_list.add_argument('--category', choices=['cli', 'doc', 'workflow', 'bug', 'idea'], help='按分类筛选')
    fb_list.add_argument('--severity', choices=['low', 'medium', 'high'], help='按严重度筛选')
    fb_list.add_argument('--host', help='按运行宿主筛选（如 claude/codex/omp/cli）')
    fb_list.add_argument('--limit', type=int, default=50, help='最多返回条数，默认 50')
    fb_list.add_argument('--format', choices=['json', 'text', 'md'], default='json', help='输出格式，默认 json')
    return cli


def _dispatch(cfg, args: argparse.Namespace):
    """按解析后的配置执行单一子命令并返回原始结果对象。"""
    write = args.action in ('create', 'update', 'link', 'archive', 'restore')
    if args.action == 'config':
        return cfg.as_dict()
    if args.action == 'stats':
        from telemetry import run_stats
        return run_stats(cfg, args)
    if args.action == 'feedback':
        from telemetry import run_feedback
        return run_feedback(cfg, args)
    if args.action == 'migrate':
        if args.migrate_action == 'import':
            from migrate_import import import_tasks
            return import_tasks(cfg, args)
        from migrate import migrate_trellis, restore_trellis
        if args.migrate_action == 'trellis':
            return migrate_trellis(cfg, args)
        return restore_trellis(cfg, args)
    if args.action == 'spec':
        from spec_ops import archive_specs, audit_specs, match_specs
        if args.spec_action == 'match':
            return match_specs(cfg, files=args.file, git_diff=args.git_diff,
                               repos=args.repo, task_name=args.task,
                               max_lines=args.max_lines, max_bytes=args.max_bytes,
                               stale_days=args.stale_days)
        if args.spec_action == 'audit':
            return audit_specs(cfg, max_per_dir=args.max_per_dir, stale_days=args.stale_days,
                               max_lines=args.max_lines, max_bytes=args.max_bytes,
                               repo=args.repo, scope=args.scope)
        return archive_specs(cfg, args.target, superseded_by=args.superseded_by,
                             reason=args.reason, apply=args.apply,
                             update_index=args.update_index)
    if args.action != 'context':
        for warning in cfg.warnings:
            print(f'FernFlow: {warning}', file=sys.stderr)
    if args.action == 'commit':
        from commits import commit
        return commit(cfg, args)
    if args.action == 'push':
        from push_ops import run_push
        return run_push(cfg, repo=args.repo, remote=args.remote,
                        dry_run=args.dry_run, override=args.push_override)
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
    if args.action == 'roadmap':
        from catalog import Catalog
        from engine import writing
        from roadmap import (
            add_milestone,
            add_tasks_to_milestone,
            create_roadmap,
            list_roadmaps,
            move_task_between_milestones,
            parse_external_ref_input,
            remove_task_from_roadmap,
            show_roadmap,
            update_roadmap,
            validate_roadmaps,
        )
        from trellis_guard import guard

        rm_act = args.roadmap_action
        if rm_act in ('list', 'show', 'validate'):
            db = Catalog(cfg.tasks, inspect_only=rm_act in ('list', 'show'))
            if rm_act == 'list':
                return list_roadmaps(cfg, db, status=args.status)
            if rm_act == 'show':
                return show_roadmap(cfg, db, args.name)
            return validate_roadmaps(cfg, db, roadmap_id=args.name)

        guard(cfg, '', 'check')
        with writing(cfg.tasks, create=True):
            db = Catalog(cfg.tasks)
            if rm_act == 'create':
                ext = (
                    parse_external_ref_input(args.external_ref, default_kind='milestone')
                    if args.external_ref else None
                )
                return create_roadmap(
                    cfg, db, title=args.title, slug=args.slug,
                    description=args.description, scope=args.scope,
                    naming=args.naming, checkpoint_policy=args.checkpoint_policy, external_ref=ext,
                )
            if rm_act == 'update':
                ext = (
                    parse_external_ref_input(args.external_ref, default_kind='milestone')
                    if args.external_ref else None
                )
                return update_roadmap(
                    cfg, db, args.name, title=args.title, description=args.description,
                    status=args.status, scope=args.scope, clear_scope=args.clear_scope,
                    naming=args.naming, checkpoint_policy=args.checkpoint_policy, external_ref=ext,
                    clear_external_ref=args.clear_external_ref,
                )
            if rm_act == 'add-milestone':
                ext = (
                    parse_external_ref_input(args.external_ref, default_kind='milestone')
                    if args.external_ref else None
                )
                return add_milestone(
                    cfg, db, args.roadmap, milestone_id=args.milestone_id,
                    title=args.title, target_version=args.target_version,
                    acceptance=args.acceptance, checkpoint=args.checkpoint,
                    external_ref=ext, task_queries=args.task,
                )
            if rm_act == 'add-task':
                return add_tasks_to_milestone(cfg, db, args.roadmap, args.milestone_id, args.tasks)
            if rm_act == 'move-task':
                return move_task_between_milestones(cfg, db, args.roadmap, args.task, args.target_milestone)
            return remove_task_from_roadmap(cfg, db, args.roadmap, args.task)
    if write:
        from engine import mutate
        return mutate(cfg, args)
    from catalog import Catalog, DEFAULT_ARCHIVED_LIST_LIMIT
    db = Catalog(cfg.tasks, inspect_only=args.action in ('list', 'context'))
    if args.action == 'list':
        repo_query = args.repo
        if args.here:
            from repos import detect_cwd_repo
            detected = detect_cwd_repo(cfg.project, Path.cwd())
            if detected is None:
                raise ValueError('当前目录不在父仓下的嵌套 Git 子仓内，无法使用 --here')
            repo_query = detected['path'] or detected['remote']
        if args.run_all:
            effective_limit = 0
        elif args.limit is not None:
            effective_limit = args.limit
        elif args.archived and not args.month:
            effective_limit = DEFAULT_ARCHIVED_LIST_LIMIT
        else:
            effective_limit = None
        rows = db.listing(args.archived, args.tree, args.pending_archive,
                          scope=args.scope, repo=repo_query, roadmap=args.roadmap,
                          month=args.month, limit=effective_limit)
        if db.last_listing_truncated:
            hint = '最新 ' if args.archived and not args.tree else ''
            print(
                f'FernFlow: 共匹配 {db.last_listing_total} 条任务，已返回{hint}{len(rows)} 条；'
                f'如需全量请加 --all，或用 --limit N / --month YYYY-MM 调整',
                file=sys.stderr,
            )
        for error in db.errors.values():
            print(f'FernFlow: 列表不完整，{error}', file=sys.stderr)
        return rows
    if args.action == 'validate':
        res = db.verify(args.name, cfg=cfg)
        if args.name is None:
            from roadmap import roadmaps_root, validate_roadmaps
            if roadmaps_root(cfg).exists():
                rm_res = validate_roadmaps(cfg, db)
                res['roadmaps_checked'] = rm_res['checked']
                res['warnings'].extend(rm_res['warnings'])
        return res
    if args.action == 'plan':
        from review_plan import compute_parallel_batches, compute_roadmap_plan
        if args.milestone and not args.roadmap:
            raise ValueError('--milestone 必须与 --roadmap 一同使用')
        if args.roadmap:
            if args.parent or args.task:
                raise ValueError('--roadmap 不能与 --parent 或 --task 同时指定')
            return compute_roadmap_plan(cfg, db, args.roadmap,
                                        milestone_id=args.milestone,
                                        include_completed=args.include_completed)
        return compute_parallel_batches(cfg, db, parent=args.parent,
                                        targets=args.task or None,
                                        include_completed=args.include_completed)
    from context import build_context
    return build_context(cfg, db, db.select(args.name), phase=args.phase, level=args.level,
                         extra_warnings=list(db.errors.values()))


def execute(args: argparse.Namespace):
    """解析本次调用的数据源、执行单一操作并 best-effort 记录运行期事件。"""
    start = time.monotonic()
    write = args.action in ('create', 'update', 'link', 'archive', 'restore')
    roadmap_write = args.action == 'roadmap' and getattr(args, 'roadmap_action', None) in (
        'create', 'update', 'add-milestone', 'add-task', 'move-task', 'remove-task'
    )
    verify_write = args.action == 'verify' and not args.dry_run and bool(args.name)
    cfg = None
    from_status = None
    try:
        cfg = resolve(Path.cwd(), project=args.project, root=args.root, trellis=args.trellis,
                      write=write or roadmap_write or args.action == 'commit' or verify_write)
        if args.action in ('update', 'archive', 'restore'):
            from telemetry import peek_task_status
            from_status = peek_task_status(cfg, args.name, history=args.action == 'restore')
        result = _dispatch(cfg, args)
    except (ValueError, OSError) as exc:
        if cfg is not None:
            from telemetry import record_invocation
            record_invocation(cfg, args, duration_ms=(time.monotonic() - start) * 1000.0,
                              ok=False, exc=exc, from_status=from_status)
        raise
    from telemetry import record_invocation
    record_invocation(cfg, args, duration_ms=(time.monotonic() - start) * 1000.0,
                      ok=True, result=result, from_status=from_status)
    return result


_FERN_FLOW_DASHBOARD_MANIFEST = {
    'schema': 1,
    'app': 'fern-flow',
    'title': 'FernFlow Workflow CLI Telemetry',
    'description': 'Cross-project FernFlow CLI invocations, context token volume, and command hotspots.',
    'cards': [
        {
            'id': 'avg_item_count',
            'title': '平均返回条目数',
            'extra_key': 'item_count',
            'aggregation': 'avg',
        },
        {
            'id': 'p95_item_count',
            'title': 'P95 条目数',
            'extra_key': 'item_count',
            'aggregation': 'p95',
        },
        {
            'id': 'top_context_level',
            'title': '常用上下文级别',
            'extra_key': 'level',
            'aggregation': 'top_value',
        },
    ],
    'charts': [
        {
            'id': 'context_phase_dist',
            'title': '工作阶段分布',
            'type': 'bar',
            'extra_key': 'phase',
            'metric': 'count',
            'limit': 6,
        },
    ],
    'filters': [
        {
            'id': 'context_full',
            'label': '仅看 full 上下文',
            'extra_key': 'level',
            'value': 'full',
        },
    ],
    'event_columns': [
        {'key': 'item_count', 'label': '条目数', 'format': 'number'},
        {'key': 'phase', 'label': '阶段', 'format': 'text'},
    ],
}


def _cli_cmd_name(parsed: argparse.Namespace) -> str:
    action = str(getattr(parsed, 'action', '') or 'root')
    for attr in ('spec_action', 'migrate_action', 'roadmap_action', 'feedback_action'):
        sub = getattr(parsed, attr, None)
        if sub:
            return f'{action} {sub}'
    return action


def _cli_flag_names(parsed: argparse.Namespace) -> list[str]:
    names: list[str] = []
    skip = {'action', 'spec_action', 'migrate_action', 'roadmap_action', 'feedback_action',
            'name', 'target', 'kind', 'query', 'message'}
    for k, v in vars(parsed).items():
        if k in skip or v is None or v is False or v == [] or v == '':
            continue
        names.append(k.replace('_', '-'))
    return names


def _resolve_app_version() -> str:
    """轻量读取当前 FernFlow 版本号（优先安装清单，其次源仓 package.json）。"""
    here = Path(__file__).resolve()
    candidates = [here.parents[1] / '.fern-flow.json']
    if len(here.parents) > 3:
        candidates.append(here.parents[3] / 'package.json')
    for path in candidates:
        try:
            if not path.is_file():
                continue
            data = json.loads(path.read_text(encoding='utf-8'))
            if isinstance(data, dict) and data.get('name') == 'fern-flow':
                ver = data.get('version')
                if isinstance(ver, str) and ver.strip():
                    return ver.strip()
        except Exception:
            continue
    return ''


def _workspace_hint(parsed: argparse.Namespace) -> str:
    if getattr(parsed, 'project', None):
        return str(parsed.project)
    env_proj = os.environ.get('FERNFLOW_PROJECT', '').strip()
    if env_proj:
        return env_proj
    return os.getcwd()


def _populate_cli_extra(sess, parsed: argparse.Namespace, result: object) -> None:
    if isinstance(result, list):
        sess.record_extra('item_count', len(result))
    elif isinstance(result, dict):
        if 'checked' in result and isinstance(result['checked'], list):
            sess.record_extra('item_count', len(result['checked']))
        elif 'batches' in result and isinstance(result['batches'], list):
            sess.record_extra('item_count', len(result['batches']))
        elif 'specs' in result and isinstance(result['specs'], list):
            sess.record_extra('item_count', len(result['specs']))
    if getattr(parsed, 'action', None) == 'context':
        if getattr(parsed, 'level', None):
            sess.record_extra('level', str(parsed.level))
        if getattr(parsed, 'phase', None):
            sess.record_extra('phase', str(parsed.phase))
    if getattr(parsed, 'action', None) == 'feedback' and getattr(parsed, 'feedback_action', None) == 'add':
        if isinstance(result, dict):
            if result.get('category'):
                sess.record_extra('category', str(result['category']))
            if result.get('severity'):
                sess.record_extra('severity', str(result['severity']))
    sess.workspace_path = _workspace_hint(parsed)


def _ensure_cli_dashboard_manifest(*, flag_disable: bool = False) -> None:
    try:
        import cli_telemetry
        if cli_telemetry.resolve_mode('fern-flow', flag_disable=flag_disable) != 'enabled':
            return
        target_dir, _ = cli_telemetry.resolve_app_dir('fern-flow')
        if not (target_dir / 'dashboard.json').exists():
            cli_telemetry.write_dashboard_manifest(target_dir, _FERN_FLOW_DASHBOARD_MANIFEST)
    except Exception:
        pass


def main(args: argparse.Namespace | None = None) -> int:
    """成功输出 JSON（或已格式化的 text/md）并返回 0；操作失败返回 1，参数错误返回 2。"""
    parsed = args or parser().parse_args()
    import cli_telemetry
    no_tel = bool(getattr(parsed, 'no_telemetry', False))
    is_feedback_list = (
        getattr(parsed, 'action', None) == 'feedback'
        and getattr(parsed, 'feedback_action', None) == 'list'
    )

    with cli_telemetry.track_command(
        'fern-flow',
        _cli_cmd_name(parsed),
        app_version=_resolve_app_version(),
        flags=_cli_flag_names(parsed),
        flag_disable=no_tel or is_feedback_list,
    ) as sess:
        try:
            result = execute(parsed)
            _populate_cli_extra(sess, parsed, result)
            from telemetry import RawOutput
            if isinstance(result, RawOutput):
                print(str(result))
            else:
                print(json.dumps(result, ensure_ascii=False, default=str))
            if getattr(parsed, 'action', None) != 'stats' and not is_feedback_list:
                _ensure_cli_dashboard_manifest(flag_disable=no_tel)
            return 0
        except BrokenPipeError:
            # 下游管道主动关闭（如 `| head`）不是命令失败；静默退出且不记错误。
            sess.exit_code = 0
            sess.error_kind = ''
            sess.workspace_path = _workspace_hint(parsed)
            try:
                devnull = os.open(os.devnull, os.O_WRONLY)
                try:
                    os.dup2(devnull, sys.stdout.fileno())
                finally:
                    os.close(devnull)
            except (AttributeError, OSError, io.UnsupportedOperation):
                pass
            return 0
        except (ValueError, OSError) as exc:
            from telemetry import _classify_error
            sess.exit_code = 1
            sess.error_kind = _classify_error(exc)
            sess.workspace_path = _workspace_hint(parsed)
            print(f'FernFlow: {exc}', file=sys.stderr)
            return 1


if __name__ == '__main__':
    # 子仓可用 ../ 调父仓脚本，但不能通过链接更新别处的副本。
    target = Path(os.path.abspath(__file__)).parents[1]
    if (target / '.fern-flow.json').is_file() and target == Path(__file__).resolve().parents[1]:
        from updater import run_managed
        sys.exit(run_managed(target, parser().parse_args(), main))
    sys.exit(main())
