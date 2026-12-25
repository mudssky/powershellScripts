"""FernFlow 审查包组装、阶段挂钩计算与多任务并行批次规划（纯确定性计算）。"""

from __future__ import annotations

from pathlib import Path

import relations
from catalog import Catalog
from config import Config
from spec_ops import git_changed_files, glob_match, match_specs

WRITE_BOUNDARY_NOTE = (
    '子代理仅在各自互斥代码边界内实施或只读审查；'
    '所有任务元数据写入（.trellis/tasks/ 或 .fernflow/tasks/）与 task commit 统一由主代理串行收口。'
)


def _business_changed_files(cfg: Config) -> list[str]:
    """获取当前工作区变更文件，排除任务目录避免任务文档干扰代码路径匹配。"""
    tasks_rel = None
    try:
        tasks_rel = cfg.tasks.resolve().relative_to(cfg.project.resolve()).as_posix().rstrip('/')
    except ValueError:
        tasks_rel = None
    files = []
    for rel in git_changed_files(cfg.project):
        if tasks_rel and (rel == tasks_rel or rel.startswith(tasks_rel + '/')):
            continue
        files.append(rel)
    return files


def evaluate_hooks(cfg: Config, stage: str, changed_files: list[str]) -> list[dict[str, object]]:
    """按阶段与变更文件路径计算命中的 stageHooks 列表。"""
    entries = cfg.stage_hooks.get(stage, [])
    matched: list[dict[str, object]] = []
    for item in entries:
        patterns: list[str] = list(item.get('when', []))  # type: ignore[arg-type]
        if not patterns:
            hits: list[str] = []
        else:
            hits = [f for f in changed_files if any(glob_match(f, pat) for pat in patterns)]
            if not hits:
                continue
        result: dict[str, object] = {
            'required': bool(item.get('required', False)),
            'matched_files': hits,
        }
        if 'skill' in item:
            result['skill'] = item['skill']
        if 'checklist' in item:
            result['checklist'] = list(item['checklist'])  # type: ignore[arg-type]
        if 'note' in item:
            result['note'] = item['note']
        matched.append(result)
    return matched


def build_review_bundle(cfg: Config, *, changed_files: list[str] | None = None) -> dict[str, object]:
    """组装 --phase review 的结构化审查包，计算 dispatch、fallback、命中规范与挂钩。"""
    files = list(changed_files) if changed_files is not None else _business_changed_files(cfg)
    review_cfg = cfg.review
    mode = str(review_cfg['mode'])
    min_files = review_cfg['minChangedFiles']
    trigger_paths: list[str] = list(review_cfg['paths'])  # type: ignore[arg-type]
    subagent_pref = str(cfg.execution['subagent'])

    trigger_reasons: list[str] = []
    if mode != 'off':
        if min_files is None and not trigger_paths:
            trigger_reasons.append(f'review.mode={mode}')
        else:
            if isinstance(min_files, int) and len(files) >= min_files:
                trigger_reasons.append(f'changed_files({len(files)}) >= minChangedFiles({min_files})')
            if trigger_paths:
                hit_paths = [f for f in files if any(glob_match(f, pat) for pat in trigger_paths)]
                if hit_paths:
                    trigger_reasons.append(f'matched review.paths ({len(hit_paths)} files)')
    triggered = bool(trigger_reasons)

    if mode == 'self' or subagent_pref == 'off':
        dispatch = 'inline'
        fallback: str | None = None
    elif subagent_pref == 'required':
        dispatch = 'subagent'
        fallback = 'block_and_report'
    else:
        dispatch = 'subagent'
        fallback = 'inline_checklist'

    spec_matches = match_specs(cfg, files=files, git_diff=False)['matched'] if files else []
    hooks = evaluate_hooks(cfg, 'review', files)
    recommended_skills = list(dict.fromkeys(
        str(h['skill']) for h in hooks if 'skill' in h
    ))
    return {
        'mode': mode,
        'triggered': triggered,
        'trigger_reasons': trigger_reasons,
        'dispatch': dispatch,
        'fallback': fallback,
        'readonly': True,
        'severity_levels': ['Blocker', 'Major', 'Minor'],
        'changed_files': files,
        'matched_specs': spec_matches,
        'recommended_skills': recommended_skills,
        'hooks': hooks,
        'write_boundary': WRITE_BOUNDARY_NOTE,
    }


def compute_parallel_batches(cfg: Config, db: Catalog, *, parent: str | None = None,
                             targets: list[str] | None = None,
                             include_completed: bool = False) -> dict[str, object]:
    """基于 depends_on DAG 确定性计算无冲突并行执行批次；存在环时拒绝。"""
    db.load_history()
    if targets:
        scope_names = list(dict.fromkeys(db.select(t) for t in targets))
    elif parent:
        parent_dir = db.select(parent)
        scope_names = list(db.records[parent_dir]['children'])
    else:
        scope_names = sorted(name for name in db.records if name not in db.archived)

    # 先校验范围内任务的图完整性（拒绝环、孤儿或坏引用）
    for name in scope_names:
        if name in db.records:
            relations.validate(db.records, name)

    active_scope: list[str] = []
    skipped_completed: list[str] = []
    for name in scope_names:
        if name in db.archived:
            skipped_completed.append(name)
            continue
        rec = db.records[name]
        if not include_completed and relations.delivered(rec):
            skipped_completed.append(name)
            continue
        active_scope.append(name)

    scope_set = set(active_scope)
    in_degree: dict[str, int] = {name: 0 for name in active_scope}
    dependents: dict[str, list[str]] = {name: [] for name in active_scope}
    blocked: list[dict[str, object]] = []
    schedulable: set[str] = set()

    for name in active_scope:
        deps = relations.deps(db.records[name])
        unmet_external = [
            dep for dep in deps
            if dep not in scope_set and not (dep in db.records and relations.delivered(db.records[dep]))
        ]
        if unmet_external:
            blocked.append({'dir': name, 'title': db.records[name]['title'], 'waiting_on': unmet_external})
            continue
        schedulable.add(name)

    # 若依赖某个被外部阻塞的任务，也视为阻塞
    changed = True
    while changed:
        changed = False
        for name in list(schedulable):
            deps = [d for d in relations.deps(db.records[name]) if d in scope_set]
            blocked_deps = [d for d in deps if d not in schedulable]
            if blocked_deps:
                schedulable.remove(name)
                blocked.append({'dir': name, 'title': db.records[name]['title'], 'waiting_on': blocked_deps})
                changed = True

    in_degree = {name: 0 for name in schedulable}
    dependents = {name: [] for name in schedulable}
    for name in sorted(schedulable):
        for dep in relations.deps(db.records[name]):
            if dep in schedulable:
                in_degree[name] += 1
                dependents[dep].append(name)

    batches: list[list[dict[str, object]]] = []
    remaining = set(schedulable)
    while remaining:
        ready = sorted(name for name in remaining if in_degree[name] == 0)
        if not ready:
            raise ValueError(f'任务依赖存在循环，无法计算并行批次：{sorted(remaining)}')
        batches.append([
            {
                'dir': name,
                'title': db.records[name]['title'],
                'status': db.records[name]['status'],
                'depends_on': relations.deps(db.records[name]),
            }
            for name in ready
        ])
        for name in ready:
            remaining.remove(name)
            for nxt in dependents[name]:
                in_degree[nxt] -= 1

    subagent_pref = str(cfg.execution['subagent'])
    if subagent_pref == 'off':
        dispatch, fallback = 'inline', None
    elif subagent_pref == 'required':
        dispatch, fallback = 'subagent', 'block_and_report'
    else:
        dispatch, fallback = 'subagent', 'sequential_inline'

    return {
        'parent': parent,
        'dispatch': dispatch,
        'fallback': fallback,
        'parallel_batches': batches,
        'blocked': sorted(blocked, key=lambda item: str(item['dir'])),
        'skipped_completed': skipped_completed,
        'write_boundary': WRITE_BOUNDARY_NOTE,
    }


def _compute_milestone_batches(
    db: Catalog,
    task_dirs: list[str],
    *,
    prior_planned: set[str],
    include_completed: bool,
) -> tuple[list[list[dict[str, object]]], list[dict[str, object]], list[str], set[str]]:
    """计算单个里程碑内的无冲突并行批次，自动承认前置里程碑中已排期的依赖。"""
    for name in task_dirs:
        if name not in db.records:
            raise ValueError(f'路线图引用了不存在的任务：{name}')
        relations.validate(db.records, name)

    active_scope: list[str] = []
    skipped_completed: list[str] = []
    for name in task_dirs:
        if name in db.archived:
            skipped_completed.append(name)
            continue
        rec = db.records[name]
        if not include_completed and relations.delivered(rec):
            skipped_completed.append(name)
            continue
        active_scope.append(name)

    scope_set = set(active_scope)
    blocked: list[dict[str, object]] = []
    schedulable: set[str] = set()

    for name in active_scope:
        deps = relations.deps(db.records[name])
        unmet = [
            dep for dep in deps
            if dep not in scope_set
            and dep not in prior_planned
            and not (dep in db.records and relations.delivered(db.records[dep]))
        ]
        if unmet:
            blocked.append({'dir': name, 'title': db.records[name]['title'], 'waiting_on': unmet})
            continue
        schedulable.add(name)

    changed = True
    while changed:
        changed = False
        for name in list(schedulable):
            deps = [d for d in relations.deps(db.records[name]) if d in scope_set]
            blocked_deps = [d for d in deps if d not in schedulable]
            if blocked_deps:
                schedulable.remove(name)
                blocked.append({'dir': name, 'title': db.records[name]['title'], 'waiting_on': blocked_deps})
                changed = True

    in_degree: dict[str, int] = {name: 0 for name in schedulable}
    dependents: dict[str, list[str]] = {name: [] for name in schedulable}
    for name in sorted(schedulable):
        for dep in relations.deps(db.records[name]):
            if dep in schedulable:
                in_degree[name] += 1
                dependents[dep].append(name)

    batches: list[list[dict[str, object]]] = []
    remaining = set(schedulable)
    while remaining:
        ready = sorted(name for name in remaining if in_degree[name] == 0)
        if not ready:
            raise ValueError(f'任务依赖存在循环，无法计算并行批次：{sorted(remaining)}')
        batches.append([
            {
                'dir': name,
                'title': db.records[name]['title'],
                'status': db.records[name]['status'],
                'depends_on': relations.deps(db.records[name]),
                'checkpoint': db.records[name].get('meta', {}).get('fernflow', {}).get('checkpoint'),
            }
            for name in ready
        ])
        for name in ready:
            remaining.remove(name)
            for nxt in dependents[name]:
                in_degree[nxt] -= 1

    return batches, sorted(blocked, key=lambda item: str(item['dir'])), skipped_completed, schedulable


def compute_roadmap_plan(
    cfg: Config,
    db: Catalog,
    roadmap_id: str,
    *,
    milestone_id: str | None = None,
    include_completed: bool = False,
) -> dict[str, object]:
    """按路线图里程碑顺序与 depends_on DAG 规划分批执行序列与验收检查点（gates）。"""
    from roadmap import load_roadmap

    db.load_history()
    _, record = load_roadmap(cfg, roadmap_id)
    all_milestones: list[dict[str, object]] = list(record['milestones'])  # type: ignore[arg-type]
    if milestone_id is not None:
        selected = [m for m in all_milestones if m['id'] == milestone_id]
        if not selected:
            raise ValueError(f'路线图 {roadmap_id} 中找不到里程碑：{milestone_id}')
    else:
        selected = all_milestones

    policy = str(record['checkpoint_policy'])
    subagent_pref = str(cfg.execution['subagent'])
    if subagent_pref == 'off':
        dispatch, fallback = 'inline', None
    elif subagent_pref == 'required':
        dispatch, fallback = 'subagent', 'block_and_report'
    else:
        dispatch, fallback = 'subagent', 'sequential_inline'

    prior_planned: set[str] = set()
    # 若只规划指定里程碑，仍把前面里程碑里已交付的任务视为已满足（未交付的前置里程碑任务会正常报 blocked）
    if milestone_id is not None:
        for m in all_milestones:
            if m['id'] == milestone_id:
                break
            for tdir in m['tasks']:  # type: ignore[union-attr]
                if tdir in db.records and relations.delivered(db.records[tdir]):
                    prior_planned.add(tdir)

    milestone_plans: list[dict[str, object]] = []
    execution_steps: list[dict[str, object]] = []
    flat_batches: list[list[dict[str, object]]] = []
    all_blocked: list[dict[str, object]] = []
    all_skipped: list[str] = []

    for m in selected:
        mid = str(m['id'])
        mtitle = str(m['title'])
        task_dirs: list[str] = list(m['tasks'])  # type: ignore[arg-type]
        batches, blocked, skipped, schedulable = _compute_milestone_batches(
            db,
            task_dirs,
            prior_planned=prior_planned,
            include_completed=include_completed,
        )
        prior_planned.update(schedulable)
        all_blocked.extend(blocked)
        all_skipped.extend(skipped)

        m_gates: list[dict[str, object]] = []
        for idx, batch in enumerate(batches, start=1):
            flat_batches.append(batch)
            execution_steps.append({
                'kind': 'batch',
                'milestone': mid,
                'batch_index': idx,
                'tasks': batch,
            })
            gate_tasks = [
                str(item['dir'])
                for item in batch
                if item.get('checkpoint') == 'review'
                or (policy == 'task' and item.get('checkpoint') != 'none')
            ]
            if gate_tasks:
                gate = {
                    'gate_kind': 'after_task',
                    'milestone': mid,
                    'tasks': gate_tasks,
                    'reason': '任务级验收检查点：请核对交付后再继续下一批',
                }
                m_gates.append(gate)
                execution_steps.append({'kind': 'checkpoint', **gate})

        m_cp = m.get('checkpoint')
        milestone_triggers_gate = bool(batches) and (
            m_cp == 'review' or (policy == 'milestone' and m_cp != 'none')
        )
        if milestone_triggers_gate:
            gate = {
                'gate_kind': 'after_milestone',
                'milestone': mid,
                'title': mtitle,
                'target_version': m.get('target_version'),
                'acceptance': m.get('acceptance', ''),
                'reason': f'里程碑 {mtitle} 阶段收口验收',
            }
            m_gates.append(gate)
            execution_steps.append({'kind': 'checkpoint', **gate})

        milestone_plans.append({
            'id': mid,
            'title': mtitle,
            'target_version': m.get('target_version'),
            'checkpoint': m_cp,
            'parallel_batches': batches,
            'gates': m_gates,
            'blocked': blocked,
            'skipped_completed': skipped,
        })

    if policy == 'release' and flat_batches and milestone_id is None:
        release_gate = {
            'gate_kind': 'after_release',
            'roadmap': str(record['id']),
            'title': str(record['title']),
            'reason': f'路线图 {record["title"]} 大版本收口全量验收',
        }
        execution_steps.append({'kind': 'checkpoint', **release_gate})

    next_stop = next((step for step in execution_steps if step['kind'] == 'checkpoint'), None)

    return {
        'roadmap': str(record['id']),
        'title': str(record['title']),
        'milestone_filter': milestone_id,
        'checkpoint_policy': policy,
        'dispatch': dispatch,
        'fallback': fallback,
        'milestones': milestone_plans,
        'parallel_batches': flat_batches,
        'execution_steps': execution_steps,
        'next_stop': next_stop,
        'blocked': sorted(all_blocked, key=lambda item: str(item['dir'])),
        'skipped_completed': all_skipped,
        'write_boundary': WRITE_BOUNDARY_NOTE,
    }
