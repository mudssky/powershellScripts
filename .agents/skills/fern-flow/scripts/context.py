"""按需导航任务材料。文档和索引均为数据，不执行其中的命令或链接。"""

import re
import stat
from pathlib import Path

from catalog import Catalog
from config import Config, feedback_hint
from repos import glob_match, matched_scopes_for_repos
from spec_ops import (
    _safe_walk,
    extract_spec_repos,
    is_archived_dir,
    parse_frontmatter,
    read_spec_status,
    spec_repos_match,
)
from storage import is_link, step_fence


_PHASE = {'planning': 'brainstorm', 'in_progress': 'implement', 'completed': 'finish'}
_VALID_PHASES = ('brainstorm', 'implement', 'review', 'finish')
_CORE = ('prd.md', 'design.md', 'implement.md')
_ACCEPTANCE = r'验收|acceptance|definition of done'
_IMPORTANT = r'约束|限制|边界|阻塞|constraints?|limitations?|boundar|blocker'
_COMMON = r'目标|需求|范围|行为|场景|goal|purpose|objective|requirement|scope|scenario'
_TOPICS = {
    'brainstorm': r'背景|决策|问题|待定|方案|background|decision|question|proposal|context',
    'implement': r'设计|方案|接口|契约|依赖|实施|计划|清单|进度|下一步|执行|验证|决策|'
                 r'design|approach|api|contract|depend|implement|plan|tasks?|checklist|progress|next|verif|decision',
    'review': r'约束|边界|契约|接口|验证|测试|风险|回归|审查|清单|交付|'
              r'constraint|boundar|contract|api|verif|test|risk|regress|review|checklist|deliver',
    'finish': r'交付|完成|验证|测试|结果|证据|遗留|偏差|收尾|取消|原因|清单|'
              r'deliver|complet|validat|verif|test|result|evidence|outcome|resolution|reason|checklist',
    'parent': r'共享|全局|共用|整体目标|契约|shared|global|contract|goals?',
    'dependency': r'交付|接口|契约|兼容|输出|完成记录|deliver|interface|api|contract|compatib|output|outcome',
}


def _sections(text: str, topic: str):
    """按 ATX 标题切分，子标题继承上级主题，忽略围栏代码中的伪标题。"""
    wanted = _TOPICS[topic]
    if topic in _VALID_PHASES:
        wanted += '|' + _COMMON
    stack = []
    lines = text.splitlines(keepends=True)
    start, rank, fence = 0, 0, ''
    for i, line in enumerate(lines):
        stripped = line.strip()
        fence, fenced = step_fence(stripped, fence)
        if fenced:
            continue
        match = re.match(r'^ {0,3}(#{1,6})[ \t]+(.+)', line)
        if not match:
            continue
        if i > start:
            yield rank, start + 1, ''.join(lines[start:i]).strip()
        start = i
        depth, title = len(match[1]), match[2]
        while stack and stack[-1][0] >= depth:
            stack.pop()
        rank = stack[-1][1] if stack else 0
        # 子项先继承父级共用规则，旧 PRD 可能把约束内联在「需求」里。
        if topic == 'parent' and re.search(r'共享约束|全局约束|shared constraints?|global constraints?', title, re.I):
            rank = 5
        elif topic == 'parent' and re.match(r'(?:需求|requirements?)(?:\s|$|[：:])', title, re.I):
            rank = max(rank, 4)
        elif re.search(_ACCEPTANCE, title, re.I):
            rank = max(rank, 3)
        elif re.search(_IMPORTANT, title, re.I):
            rank = max(rank, 2)
        elif re.search(wanted, title, re.I):
            rank = max(rank, 1)
        # 文档标题常含“需求”等字样，不能让正文所有章节都因此命中。
        stack.append((depth, rank if depth > 1 else 0))
    yield rank, start + 1, ''.join(lines[start:]).strip()


def _excerpt(text: str, path: Path, topic: str, warnings: list[str], remaining: int, *, level: str = 'standard') -> str:
    sections = [s for s in _sections(text, topic) if s[2]]
    current = topic in _VALID_PHASES
    if len(sections) > 1 and re.fullmatch(r'#\s+[^\n]+', sections[0][2]):
        sections.pop(0)  # 纯文档标题不算遗漏章节，也不能掩盖非标准正文。
    selected = [s for s in sections if s[0]]
    if not selected:
        warnings.append(f'{path}：未识别相关章节，请按需补读原文')
        if not current:
            return ''
        selected = sections
    # 先为验收、共享约束等保留空间，再按原始顺序展示，重复标题也不丢失。
    # full 模式下关联项不再使用 900/600 小预算，放宽至与主文档同档，避免误报截断。
    if current:
        doc_cap, sec_cap = 4500, 3000
    elif level == 'full':
        doc_cap, sec_cap = 4500, 3000
    else:
        doc_cap, sec_cap = 1200, 800
    budget = min(remaining, doc_cap)
    # 仅小文档（<= 3000 字）免章节筛选直接返全文；更长文档按阶段挑章节，但放宽至 4500 字预算减少截断。
    full_passthrough_cap = min(budget, 4500 if level == 'full' else 3000)
    if (current or level == 'full') and selected:
        full_text = text.strip()
        if len(full_text) <= full_passthrough_cap:
            return full_text
    parts = []
    truncated = []
    for _, line, body in sorted(selected, key=lambda s: -s[0]):
        separator = 2 if parts else 0
        limit = min(max(0, budget - separator), sec_cap)
        if len(body) > limit:
            truncated.append(line)
        if limit:
            parts.append((line, body[:limit]))
            budget -= separator + min(limit, len(body))
    prefix = '' if current else '关联任务 '
    if truncated:
        warnings.append(f'{prefix}{path}:{min(truncated)} 起有章节截断或未加载，请补读原文')
    if len(selected) < len(sections):
        omitted = next(line for rank, line, _ in sections if not rank)
        warnings.append(f'{prefix}{path}:{omitted} 起有未选章节，按需补读')
    return '\n\n'.join(body for _, body in sorted(parts))


def _kind(path: Path, warnings: list[str]) -> int:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return 0
    except OSError as exc:
        warnings.append(f'无法访问 {path}：{exc}')
        return 0
    if is_link(info):
        warnings.append(f'跳过链接：{path}')
        return 0
    return info.st_mode


def _references(folder: Path, warnings: list[str], *, indexes: bool, limit: int | None) -> list[str]:
    """只枚举文件名；规范按目录优先列索引，调研目录列出资料路径。"""
    result = []
    pending = [folder]
    while pending:
        directory = pending.pop()
        if not stat.S_ISDIR(_kind(directory, warnings)):
            continue
        try:
            entries = sorted(directory.iterdir())
        except OSError as exc:
            warnings.append(f'无法列出 {directory}：{exc}')
            continue
        files = []
        for path in entries:
            if path.name.startswith('.'):
                continue
            mode = _kind(path, warnings)
            if stat.S_ISDIR(mode):
                if indexes and is_archived_dir(path.name):
                    continue
                pending.append(path)
            elif stat.S_ISREG(mode) and (not indexes or path.suffix.lower() == '.md'):
                files.append(path)
        index = directory / 'index.md'
        for path in ([index] if indexes and index in files else files):
            if indexes and path.name != 'index.md' and read_spec_status(path) == 'archived':
                continue
            if limit is not None and len(result) >= limit:
                warnings.append(f'{folder}：引用列表截断至 {limit} 条，按需补读目录')
                return result
            result.append(str(path))
    return result


def _scoped_spec_references(cfg: Config, task: dict, warnings: list[str], *, limit: int | None) -> list[str]:
    """按任务 scope 与具体 Git 仓库精准召回相关 Spec 索引；未标注时回退全仓扫描。"""
    task_scope = task.get('scope')
    task_repo_list = task.get('repos') or []
    if not task_scope and not task_repo_list:
        return _references(cfg.spec, warnings, indexes=True, limit=limit)

    ws = cfg.workspace if isinstance(cfg.workspace, dict) else {}
    shared_dirs = ws.get('sharedSpec', []) if isinstance(ws.get('sharedSpec'), list) else []
    scopes_cfg = ws.get('scopes', {}) if isinstance(ws.get('scopes'), dict) else {}
    has_ws_routing = bool(shared_dirs or scopes_cfg)

    selected: list[str] = []
    seen_dirs: set[Path] = set()

    def scan_dir(rel: str) -> None:
        target = cfg.spec / rel
        if target in seen_dirs:
            return
        seen_dirs.add(target)
        if stat.S_ISDIR(_kind(target, warnings)):
            selected.extend(_references(target, warnings, indexes=True, limit=None))

    for rel in shared_dirs:
        scan_dir(str(rel))

    scope_names: set[str] = set()
    if isinstance(task_scope, str) and task_scope.strip():
        scope_names.add(task_scope.strip())
    scope_names.update(matched_scopes_for_repos(ws, task_repo_list))

    for sname in sorted(scope_names):
        if sname in scopes_cfg and isinstance(scopes_cfg[sname], dict):
            for rel in scopes_cfg[sname].get('spec', []):
                scan_dir(str(rel))
        elif stat.S_ISDIR(_kind(cfg.spec / sname, warnings)):
            scan_dir(sname)

    if task_repo_list and stat.S_ISDIR(_kind(cfg.spec, warnings)):
        probes = [f"{entry['path']}/__probe__" for entry in task_repo_list if entry.get('path')]
        for doc in _safe_walk(cfg.spec, warnings, include_archived=False):
            if doc.name == 'index.md':
                continue
            try:
                text = doc.read_text(encoding='utf-8-sig')
            except (OSError, UnicodeError):
                continue
            meta, _, _ = parse_frontmatter(text)
            if meta.get('status', 'active') != 'active':
                continue
            spec_repos = extract_spec_repos(meta)
            if spec_repos:
                if any(spec_repos_match(spec_repos, entry) for entry in task_repo_list):
                    selected.append(str(doc))
            else:
                globs = meta.get('scope')
                if isinstance(globs, list) and globs and probes:
                    if any(glob_match(probe, str(pat)) for probe in probes for pat in globs):
                        selected.append(str(doc))

    deduped = list(dict.fromkeys(selected))
    if deduped or has_ws_routing:
        return deduped
    return _references(cfg.spec, warnings, indexes=True, limit=limit)


def build_context(cfg: Config, db: Catalog, name: str, *, phase: str | None, level: str,
                  extra_warnings: list[str] | None = None) -> dict:
    """按完整目录名、阶段及级别返回只读上下文；未指定阶段时使用任务状态。"""
    task = db.summary(name)
    if phase is None:
        phase = _PHASE[task['status']]
    if phase not in _VALID_PHASES or level not in ('brief', 'standard', 'full'):
        raise ValueError('无效的上下文阶段或级别')
    warnings = [*cfg.warnings, *(extra_warnings or ())]
    references = []
    folder = db.paths[name]
    # 按字符而非模型 token 计量。三份当前文档最多占 9000，剩余留给关联项。
    remaining = 10000

    def documents(directory: Path, topic: str) -> dict[str, str]:
        nonlocal remaining
        result = {}
        for filename in _CORE:
            path = directory / filename
            mode = _kind(path, warnings)
            if not stat.S_ISREG(mode):
                if mode or filename == 'prd.md':
                    warnings.append(f'{path} 缺失或不是普通文件，请核实')
                continue
            references.append(str(path))
            if level == 'brief':
                continue
            if level == 'standard' and not remaining:
                prefix = '' if topic in _VALID_PHASES else '关联任务 '
                warnings.append(f'{prefix}{path}：正文总预算已用尽，未加载，请按需补读原文')
                continue
            try:
                text = path.read_text(encoding='utf-8-sig')
            except (OSError, UnicodeError) as exc:
                warnings.append(f'无法读取 {path}，请核实后补读：{exc}')
                continue
            if not text.strip():
                warnings.append(f'{path} 为空，需核实内容')
                continue
            if level != 'full' or topic != phase:
                text = _excerpt(text, path, topic, warnings, remaining, level=level)
            if level == 'standard':
                remaining -= len(text)
            if text:
                result[filename] = text
        return result

    def related(key: str, topic: str) -> dict:
        if key not in db.records:
            warnings.append(f'缺失关联任务 {key}，请核实引用及归档')
            return {'dir': key, 'status': 'missing'}
        item = db.summary(key)
        directory = db.paths[key]
        return {k: item[k] for k in ('dir', 'title', 'status', 'archived', 'resolution')} | {
            'path': str(directory), 'documents': {} if level == 'brief' else documents(directory, topic)}

    body = documents(folder, phase)
    parents, seen = [], {name}
    key = task['parent']
    while key:
        if key in seen:
            warnings.append(f'父任务循环：{key}')
            break
        seen.add(key)
        parents.append(related(key, 'parent'))
        key = db.records.get(key, {}).get('parent')
    dependencies = [related(key, 'dependency') for key in task['depends_on']]
    if level != 'brief':
        for filename in ('implement.jsonl', 'check.jsonl'):
            path = folder / filename
            if stat.S_ISREG(_kind(path, warnings)):
                references.append(str(path))
        limit = 10 if level == 'standard' else None
        references.extend(_references(folder / 'research', warnings, indexes=False, limit=limit))
        references.extend(_scoped_spec_references(cfg, task, warnings, limit=limit))
    payload = {'task': task, 'phase': phase, 'level': level, 'path': str(folder),
               'documents': body, 'parents': parents, 'dependencies': dependencies,
               'references': sorted(set(references)), 'warnings': warnings}
    if phase == 'review':
        from review_plan import build_review_bundle
        payload['review'] = build_review_bundle(cfg)
    elif level != 'brief' and cfg.stage_hooks.get(phase):
        from review_plan import _business_changed_files, evaluate_hooks
        needs_files = any(item.get('when') for item in cfg.stage_hooks[phase])
        changed = _business_changed_files(cfg) if needs_files else []
        hooks = evaluate_hooks(cfg, phase, changed)
        if hooks:
            payload['stage_hooks'] = hooks
    if phase == 'finish' and level != 'brief':
        hint = feedback_hint(cfg)
        if hint:
            payload['feedback_hint'] = hint
    return payload
