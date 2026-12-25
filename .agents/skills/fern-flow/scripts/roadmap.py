"""FernFlow 路线图（Roadmap / Milestone）与外部 Issue/Milestone 关联协议（Schema v1）。"""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
from datetime import date
from pathlib import Path
from urllib.parse import urlparse

import relations
from catalog import Catalog
from config import Config
from storage import (
    VALID_CHECKPOINTS,
    VALID_PROVIDERS,
    VALID_REF_KINDS,
    atomic_replace,
    check_name,
    format_close_trailer,
    is_link,
    load_strict_json,
    save_tasks,
    validate_external_ref,
)

ROADMAP_SCHEMA_VERSION = 1
VALID_NAMING_MODES = ('version', 'cycle', 'release', 'custom')
VALID_CHECKPOINT_POLICIES = ('task', 'milestone', 'release', 'manual')
VALID_ROADMAP_STATUSES = ('active', 'completed', 'archived')

_NAMING_PATTERNS: dict[str, tuple[re.Pattern[str], re.Pattern[str], str, str]] = {
    'version': (
        re.compile(r'^v\d+(?:-[a-z0-9][a-z0-9-]*)?$'),
        re.compile(r'^v\d+-\d+(?:-[a-z0-9][a-z0-9-]*)?$'),
        'v<major>-<theme>（如 v0-workbench）',
        'v<major>-<minor>-<slug>（如 v0-3-artifacts）',
    ),
    'cycle': (
        re.compile(r'^\d{4}(?:-(?:q[1-4]|h[12]|[a-z0-9-]+))?$'),
        re.compile(r'^(?:m\d+|\d{4}-(?:0[1-9]|1[0-2]))(?:-[a-z0-9][a-z0-9-]*)?$'),
        'YYYY-qN / YYYY-hN（如 2026-q2）',
        'm<N>-<slug> 或 YYYY-MM-<slug>（如 m1-core）',
    ),
    'release': (
        re.compile(r'^v\d+-\d+(?:-[a-z0-9][a-z0-9-]*)?$'),
        re.compile(r'^m\d+(?:-[a-z0-9][a-z0-9-]*)?$'),
        'v<major>-<minor>-<slug>（如 v1-0-launch）',
        'm<N>-<slug>（如 m1-mvp、m2-beta）',
    ),
}

_GITHUB_ISSUE_RE = re.compile(r'^/([^/]+/[^/]+)/issues/(\d+)/?$')
_GITHUB_MILESTONE_RE = re.compile(r'^/([^/]+/[^/]+)/milestone/(\d+)/?$')
_GITLAB_ISSUE_RE = re.compile(r'^/(.+?)/-/issues/(\d+)/?$')
_GITLAB_MILESTONE_RE = re.compile(r'^/(.+?)/-/milestones/(\d+)/?$')
_GITLAB_EPIC_RE = re.compile(r'^/groups/(.+?)/-/epics/(\d+)/?$')
_SHORT_ISSUE_RE = re.compile(r'^([A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+)#(\d+)$')
_SHORT_MILESTONE_RE = re.compile(r'^([A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+)%([^\s]+)$')
_SHORT_EPIC_RE = re.compile(r'^([A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*)&(\d+)$')


def parse_external_ref_input(
    raw: str,
    *,
    default_kind: str = 'issue',
    close_on_merge: bool | None = None,
) -> dict[str, object]:
    """解析 URL 或简写形式的外部 Issue/Milestone/Epic 引用。

    支持格式：
    - GitHub URL: https://github.com/owner/repo/issues/42 或 .../milestone/3
    - GitLab URL: https://gitlab.example.com/group/proj/-/issues/128、/-/milestones/5、/groups/g/-/epics/7
    - Gitea/Forgejo URL: https://gitea.example.com/owner/repo/issues/9 或 .../milestone/2
    - 显式前缀: provider:kind:ref（如 gitlab:issue:group/proj#128）或 provider:ref
    - 短引用: owner/repo#42（默认 github issue）、group&7（默认 gitlab epic）、owner/repo%v1（默认 milestone）
    """
    text = raw.strip()
    if not text:
        raise ValueError('外部引用不能为空')
    if default_kind not in VALID_REF_KINDS:
        raise ValueError(f'不支持的默认引用类型：{default_kind}')

    parsed_ref: dict[str, object]
    if text.startswith(('http://', 'https://')):
        parsed = urlparse(text)
        host = (parsed.hostname or '').lower()
        path = parsed.path or ''
        if not host:
            raise ValueError(f'无法解析外部链接主机名：{text}')
        if m := _GITLAB_ISSUE_RE.match(path):
            parsed_ref = {'provider': 'gitlab', 'kind': 'issue', 'ref': f'{m[1]}#{m[2]}', 'url': text}
        elif m := _GITLAB_MILESTONE_RE.match(path):
            parsed_ref = {'provider': 'gitlab', 'kind': 'milestone', 'ref': f'{m[1]}%{m[2]}', 'url': text}
        elif m := _GITLAB_EPIC_RE.match(path):
            parsed_ref = {'provider': 'gitlab', 'kind': 'epic', 'ref': f'{m[1]}&{m[2]}', 'url': text}
        elif m := _GITHUB_ISSUE_RE.match(path):
            provider = 'github' if 'github' in host else ('gitea' if ('gitea' in host or 'forgejo' in host) else 'generic')
            parsed_ref = {'provider': provider, 'kind': 'issue', 'ref': f'{m[1]}#{m[2]}', 'url': text}
        elif m := _GITHUB_MILESTONE_RE.match(path):
            provider = 'github' if 'github' in host else ('gitea' if ('gitea' in host or 'forgejo' in host) else 'generic')
            parsed_ref = {'provider': provider, 'kind': 'milestone', 'ref': f'{m[1]}%{m[2]}', 'url': text}
        else:
            provider = 'github' if 'github' in host else ('gitlab' if 'gitlab' in host else ('gitea' if ('gitea' in host or 'forgejo' in host) else 'generic'))
            parsed_ref = {'provider': provider, 'kind': default_kind, 'ref': path.strip('/') or host, 'url': text}
    else:
        parts = text.split(':', 2)
        if len(parts) == 3 and parts[0] in VALID_PROVIDERS and parts[1] in VALID_REF_KINDS:
            parsed_ref = {'provider': parts[0], 'kind': parts[1], 'ref': parts[2].strip()}
        elif len(parts) >= 2 and parts[0] in VALID_PROVIDERS:
            rest = text.split(':', 1)[1].strip()
            inferred_kind = default_kind
            if _SHORT_EPIC_RE.match(rest):
                inferred_kind = 'epic'
            elif _SHORT_MILESTONE_RE.match(rest):
                inferred_kind = 'milestone'
            elif _SHORT_ISSUE_RE.match(rest):
                inferred_kind = 'issue'
            parsed_ref = {'provider': parts[0], 'kind': inferred_kind, 'ref': rest}
        elif _SHORT_ISSUE_RE.match(text):
            parsed_ref = {'provider': 'github', 'kind': 'issue', 'ref': text}
        elif _SHORT_EPIC_RE.match(text):
            parsed_ref = {'provider': 'gitlab', 'kind': 'epic', 'ref': text}
        elif _SHORT_MILESTONE_RE.match(text):
            parsed_ref = {'provider': 'github', 'kind': 'milestone', 'ref': text}
        else:
            raise ValueError(
                f'无法识别外部引用格式：{raw!r}；请使用 URL、owner/repo#123 或 provider:kind:ref'
            )

    if close_on_merge is not None:
        parsed_ref['close_on_merge'] = close_on_merge
    return validate_external_ref(parsed_ref)


def roadmaps_root(cfg: Config) -> Path:
    """返回项目下的路线图目录路径（只读，不自动创建）。"""
    return cfg.root / 'roadmaps'


def _lstat_opt(path: Path):
    try:
        return path.lstat()
    except FileNotFoundError:
        return None


def _ensure_safe_dir_chain(path: Path) -> None:
    if '..' in path.parts:
        raise ValueError(f'路线图路径包含上级目录：{path}')
    absolute = path.absolute()
    for part in (*reversed(absolute.parents), absolute):
        info = _lstat_opt(part)
        if info is None:
            continue
        if not stat.S_ISDIR(info.st_mode) or is_link(info):
            raise ValueError(f'路线图路径不允许链接或非目录：{part}')


def _roadmap_json_path(folder: Path) -> Path:
    check_name(folder.name)
    _ensure_safe_dir_chain(folder)
    path = folder / 'roadmap.json'
    info = _lstat_opt(path)
    if info is not None and (not stat.S_ISREG(info.st_mode) or is_link(info)):
        raise ValueError(f'路线图文件不允许链接或非普通文件：{path}')
    return path


def _validate_milestone(raw: object, *, seen_ids: set[str], seen_tasks: set[str]) -> dict[str, object]:
    if not isinstance(raw, dict):
        raise ValueError('milestones 中的每一项必须是 JSON 对象')
    mid = check_name(raw.get('id'))
    if mid in seen_ids:
        raise ValueError(f'路线图包含重复的里程碑 ID：{mid}')
    seen_ids.add(mid)
    title = raw.get('title')
    if not isinstance(title, str) or not title.strip():
        raise ValueError(f'里程碑 {mid} 的 title 必须为非空字符串')
    target_version = raw.get('target_version')
    if target_version is not None:
        if not isinstance(target_version, str) or not target_version.strip():
            raise ValueError(f'里程碑 {mid} 的 target_version 必须为非空字符串或 null')
        target_version = target_version.strip()
    acceptance = raw.get('acceptance', '')
    if not isinstance(acceptance, str):
        raise ValueError(f'里程碑 {mid} 的 acceptance 必须为字符串')
    checkpoint = raw.get('checkpoint')
    if checkpoint is not None and checkpoint not in VALID_CHECKPOINTS:
        raise ValueError(f'里程碑 {mid} 的 checkpoint 必须为 {", ".join(VALID_CHECKPOINTS)} 或 null')
    tasks = raw.get('tasks', [])
    if not isinstance(tasks, list):
        raise ValueError(f'里程碑 {mid} 的 tasks 必须是任务目录名数组')
    clean_tasks: list[str] = []
    for item in tasks:
        tname = check_name(item)
        if tname in seen_tasks:
            raise ValueError(f'任务 {tname} 在同一路线图中重复出现')
        seen_tasks.add(tname)
        clean_tasks.append(tname)
    ext = raw.get('external_ref')
    clean_ext = validate_external_ref(ext, label=f'milestones[{mid}].external_ref') if ext is not None else None
    return {
        'id': mid,
        'title': title.strip(),
        'target_version': target_version,
        'acceptance': acceptance.strip(),
        'checkpoint': checkpoint,
        'external_ref': clean_ext,
        'tasks': clean_tasks,
    }


def validate_roadmap_record(record: object) -> dict[str, object]:
    """严格校验并规范化单条路线图记录（Schema v1）。"""
    if not isinstance(record, dict) or not record:
        raise ValueError('路线图记录必须为非空 JSON 对象')
    schema_ver = record.get('schema', ROADMAP_SCHEMA_VERSION)
    if type(schema_ver) is not int or schema_ver != ROADMAP_SCHEMA_VERSION:
        raise ValueError(f'不支持的 roadmap schema 版本：{schema_ver!r}（当前支持 {ROADMAP_SCHEMA_VERSION}）')
    rid = check_name(record.get('id'))
    title = record.get('title')
    if not isinstance(title, str) or not title.strip():
        raise ValueError('roadmap.title 必须为非空字符串')
    description = record.get('description', '')
    if not isinstance(description, str):
        raise ValueError('roadmap.description 必须为字符串')
    status = record.get('status', 'active')
    if status not in VALID_ROADMAP_STATUSES:
        raise ValueError(f'未知路线图状态 status：{status!r}')
    scope = record.get('scope')
    if scope is not None:
        if not isinstance(scope, str) or not scope.strip():
            raise ValueError('roadmap.scope 必须为非空字符串或 null')
        scope = scope.strip()
    naming = record.get('naming', 'version')
    if naming not in VALID_NAMING_MODES:
        raise ValueError(f'roadmap.naming 必须为 {", ".join(VALID_NAMING_MODES)} 之一')
    policy = record.get('checkpoint_policy', 'milestone')
    if policy not in VALID_CHECKPOINT_POLICIES:
        raise ValueError(f'checkpoint_policy 必须为 {", ".join(VALID_CHECKPOINT_POLICIES)} 之一')
    created_at = record.get('createdAt', date.today().isoformat())
    if not isinstance(created_at, str) or not created_at.strip():
        raise ValueError('roadmap.createdAt 必须为非空字符串')
    raw_milestones = record.get('milestones', [])
    if not isinstance(raw_milestones, list):
        raise ValueError('roadmap.milestones 必须是数组')
    seen_ids: set[str] = set()
    seen_tasks: set[str] = set()
    milestones = [
        _validate_milestone(item, seen_ids=seen_ids, seen_tasks=seen_tasks)
        for item in raw_milestones
    ]
    ext = record.get('external_ref')
    clean_ext = validate_external_ref(ext, label='roadmap.external_ref') if ext is not None else None
    data = dict(record)
    data.update({
        'schema': ROADMAP_SCHEMA_VERSION,
        'id': rid,
        'title': title.strip(),
        'description': description.strip(),
        'status': status,
        'scope': scope,
        'naming': naming,
        'checkpoint_policy': policy,
        'createdAt': created_at.strip(),
        'external_ref': clean_ext,
        'milestones': milestones,
    })
    return data


def _read_roadmap(folder: Path) -> dict[str, object]:
    path = _roadmap_json_path(folder)
    try:
        raw = path.read_bytes()
        parsed = load_strict_json(raw.decode('utf-8'))
        json.dumps(parsed, allow_nan=False, ensure_ascii=False).encode('utf-8')
        record = validate_roadmap_record(parsed)
    except (ValueError, RecursionError) as exc:
        raise ValueError(f'{path} 路线图数据无效：{exc}') from exc
    if record['id'] != folder.name:
        raise ValueError(f'{path} 路线图 id（{record["id"]}）与目录名（{folder.name}）不一致')
    return record


def _save_roadmap(folder: Path, record: dict[str, object]) -> None:
    clean = validate_roadmap_record(record)
    path = _roadmap_json_path(folder)
    mode = None
    info = _lstat_opt(path)
    if info is not None:
        mode = stat.S_IMODE(info.st_mode)
    payload = (json.dumps(clean, ensure_ascii=False, allow_nan=False, indent=2) + '\n').encode('utf-8')
    atomic_replace(path, payload, mode)


def _scan_roadmaps(cfg: Config) -> dict[str, tuple[Path, dict[str, object]]]:
    root = roadmaps_root(cfg)
    info = _lstat_opt(root)
    if info is None:
        return {}
    if is_link(info) or not stat.S_ISDIR(info.st_mode):
        raise ValueError(f'拒绝非目录或链接路线图根：{root}')
    found: dict[str, tuple[Path, dict[str, object]]] = {}
    for entry in sorted(root.iterdir()):
        if entry.name.startswith('.'):
            continue
        einfo = _lstat_opt(entry)
        if einfo is None:
            continue
        if is_link(einfo):
            raise ValueError(f'拒绝路线图目录链接：{entry}')
        if not stat.S_ISDIR(einfo.st_mode):
            continue
        if _lstat_opt(entry / 'roadmap.json') is None:
            continue
        rid = check_name(entry.name)
        found[rid] = (entry, _read_roadmap(entry))
    return found


def load_roadmap(cfg: Config, query: str) -> tuple[Path, dict[str, object]]:
    """按目录名/ID 加载单个路线图。"""
    rid = check_name(query)
    items = _scan_roadmaps(cfg)
    if rid not in items:
        raise ValueError(f'找不到路线图：{query}')
    return items[rid]


def _task_state_for_roadmap(db: Catalog, task_dir: str) -> dict[str, object]:
    if task_dir not in db.records:
        return {
            'dir': task_dir,
            'missing': True,
            'title': None,
            'status': 'missing',
            'archived': False,
            'delivered': False,
            'checkpoint': None,
            'external_ref': None,
            'close_trailer': None,
        }
    rec = db.records[task_dir]
    ff = rec.get('meta', {}).get('fernflow', {})
    ext = ff.get('external_ref')
    is_delivered = relations.delivered(rec)
    return {
        'dir': task_dir,
        'missing': False,
        'title': rec['title'],
        'status': rec['status'],
        'priority': rec.get('priority', 'P2'),
        'archived': task_dir in db.archived,
        'delivered': is_delivered,
        'resolution': ff.get('resolution'),
        'depends_on': relations.deps(rec),
        'checkpoint': ff.get('checkpoint'),
        'external_ref': dict(ext) if isinstance(ext, dict) else None,
        'close_trailer': format_close_trailer(ext),
    }


def _derive_milestone_view(db: Catalog, milestone: dict[str, object], *, detailed: bool) -> dict[str, object]:
    task_dirs: list[str] = list(milestone['tasks'])  # type: ignore[arg-type]
    task_views = [_task_state_for_roadmap(db, t) for t in task_dirs]
    total = len(task_views)
    done = sum(1 for item in task_views if item['delivered'])
    archived_cnt = sum(1 for item in task_views if item['archived'])
    missing_cnt = sum(1 for item in task_views if item['missing'])
    in_progress_cnt = sum(
        1 for item in task_views if not item['missing'] and item['status'] == 'in_progress'
    )
    if total == 0:
        derived_status = 'empty'
    elif done == total:
        derived_status = 'completed'
    elif done > 0 or in_progress_cnt > 0:
        derived_status = 'in_progress'
    else:
        derived_status = 'planning'

    return {
        'id': milestone['id'],
        'title': milestone['title'],
        'target_version': milestone.get('target_version'),
        'status': derived_status,
        'acceptance': milestone.get('acceptance', ''),
        'checkpoint': milestone.get('checkpoint'),
        'external_ref': milestone.get('external_ref'),
        'progress': [done, total],
        'archived_count': archived_cnt,
        'missing_count': missing_cnt,
        'tasks': task_views if detailed else task_dirs,
    }


def _derive_roadmap_view(
    folder: Path,
    record: dict[str, object],
    db: Catalog,
    *,
    detailed: bool,
) -> dict[str, object]:
    db.load_history()
    milestones = [
        _derive_milestone_view(db, m, detailed=detailed)
        for m in record['milestones']  # type: ignore[union-attr]
    ]
    done = sum(int(m['progress'][0]) for m in milestones)  # type: ignore[index]
    total = sum(int(m['progress'][1]) for m in milestones)  # type: ignore[index]
    archived_cnt = sum(int(m['archived_count']) for m in milestones)
    missing_cnt = sum(int(m['missing_count']) for m in milestones)
    return {
        'schema': record['schema'],
        'id': record['id'],
        'title': record['title'],
        'description': record['description'],
        'status': record['status'],
        'scope': record.get('scope'),
        'naming': record.get('naming', 'version'),
        'checkpoint_policy': record['checkpoint_policy'],
        'createdAt': record['createdAt'],
        'external_ref': record['external_ref'],
        'progress': [done, total],
        'archived_count': archived_cnt,
        'missing_count': missing_cnt,
        'milestone_count': len(milestones),
        'milestones': milestones,
        'path': str(folder),
    }


def list_roadmaps(cfg: Config, db: Catalog, *, status: str | None = None) -> list[dict[str, object]]:
    """列出所有路线图及派生进度摘要。"""
    items = _scan_roadmaps(cfg)
    result = []
    for rid in sorted(items):
        folder, record = items[rid]
        if status and record['status'] != status:
            continue
        result.append(_derive_roadmap_view(folder, record, db, detailed=False))
    return result


def show_roadmap(cfg: Config, db: Catalog, query: str) -> dict[str, object]:
    """查看单个路线图详情，包含每个里程碑下所有任务的派生状态。"""
    folder, record = load_roadmap(cfg, query)
    return _derive_roadmap_view(folder, record, db, detailed=True)


def _slugify(text: str) -> str:
    slug = re.sub(r'[^\w-]+', '-', text.lower()).strip('-')
    return check_name(slug)


def _render_roadmap_md(record: dict[str, object]) -> str:
    lines = [
        f"# {record['title']}",
        '',
        '## 目标与范围',
        '',
        str(record['description'] or '待补充路线图目标与分期边界。'),
        '',
        f"- Schema 版本：`v{record['schema']}`",
        f"- 命名模式：`{record['naming']}`",
        f"- 检查点策略：`{record['checkpoint_policy']}`",
    ]
    if record.get('scope'):
        lines.append(f"- 作用域：`{record['scope']}`")
    ext = record.get('external_ref')
    if isinstance(ext, dict):
        url_part = f" ({ext['url']})" if ext.get('url') else ''
        lines.append(f"- 外部关联：`{ext['provider']}:{ext['kind']}:{ext['ref']}`{url_part}")
    lines.extend([
        '',
        '## 暂缓与非目标',
        '',
        '<!-- 记录本路线图明确不做或延后评估的方向；具体里程碑说明请按 `## <milestone_id>` 小节维护，单任务细节放在各自任务的 prd.md -->',
        '',
    ])
    return '\n'.join(lines)


def create_roadmap(
    cfg: Config,
    db: Catalog,
    *,
    title: str,
    slug: str | None = None,
    description: str = '',
    scope: str | None = None,
    naming: str = 'version',
    checkpoint_policy: str = 'milestone',
    external_ref: dict[str, object] | None = None,
    milestones: list[dict[str, object]] | None = None,
) -> dict[str, object]:
    """创建新的路线图目录（roadmap.json + roadmap.md）。"""
    rid = check_name(slug) if slug is not None else _slugify(title)
    root = roadmaps_root(cfg)
    _ensure_safe_dir_chain(root)
    folder = root / rid
    if _lstat_opt(folder) is not None:
        raise ValueError(f'路线图已存在：{rid}')
    record = validate_roadmap_record({
        'schema': ROADMAP_SCHEMA_VERSION,
        'id': rid,
        'title': title,
        'description': description,
        'status': 'active',
        'scope': scope,
        'naming': naming,
        'checkpoint_policy': checkpoint_policy,
        'createdAt': date.today().isoformat(),
        'external_ref': external_ref,
        'milestones': milestones or [],
    })
    root.mkdir(parents=True, exist_ok=True)
    folder.mkdir()
    try:
        with (folder / 'roadmap.md').open('x', encoding='utf-8') as doc:
            doc.write(_render_roadmap_md(record))
        _save_roadmap(folder, record)
    except Exception:
        if not (folder / 'roadmap.json').exists():
            (folder / 'roadmap.md').unlink(missing_ok=True)
            folder.rmdir()
        raise
    return _derive_roadmap_view(folder, record, db, detailed=True)


def update_roadmap(
    cfg: Config,
    db: Catalog,
    query: str,
    *,
    title: str | None = None,
    description: str | None = None,
    status: str | None = None,
    scope: str | None = None,
    clear_scope: bool = False,
    naming: str | None = None,
    checkpoint_policy: str | None = None,
    external_ref: dict[str, object] | None = None,
    clear_external_ref: bool = False,
) -> dict[str, object]:
    """更新路线图元数据。"""
    if not any([
        title is not None,
        description is not None,
        status is not None,
        scope is not None,
        clear_scope,
        naming is not None,
        checkpoint_policy is not None,
        external_ref is not None,
        clear_external_ref,
    ]):
        raise ValueError('没有需要更新的路线图字段')
    folder, record = load_roadmap(cfg, query)
    if title is not None:
        record['title'] = title
    if description is not None:
        record['description'] = description
    if status is not None:
        record['status'] = status
    if clear_scope:
        record['scope'] = None
    elif scope is not None:
        record['scope'] = scope
    if naming is not None:
        record['naming'] = naming
    if checkpoint_policy is not None:
        record['checkpoint_policy'] = checkpoint_policy
    if clear_external_ref:
        record['external_ref'] = None
    elif external_ref is not None:
        record['external_ref'] = external_ref
    _save_roadmap(folder, record)
    return _derive_roadmap_view(folder, record, db, detailed=False)


def _sync_active_task_roadmap(
    db: Catalog,
    task_dirs: list[str],
    *,
    roadmap_id: str | None,
    milestone_id: str | None,
) -> None:
    """将路线图/里程碑归属同步写回活跃任务（不触碰已归档任务以保持归档不可变）。"""
    changes: dict[Path, dict] = {}
    for tdir in task_dirs:
        if tdir in db.archived or tdir not in db.records:
            continue
        rec = db.records[tdir]
        ff = rec.setdefault('meta', {}).setdefault('fernflow', {})
        if roadmap_id is None:
            ff.pop('roadmap', None)
            ff.pop('milestone', None)
            if not ff:
                rec.get('meta', {}).pop('fernflow', None)
        else:
            ff['roadmap'] = roadmap_id
            ff['milestone'] = milestone_id
        changes[db.paths[tdir]] = rec
    if changes:
        save_tasks(changes)


def add_milestone(
    cfg: Config,
    db: Catalog,
    roadmap_id: str,
    *,
    milestone_id: str,
    title: str,
    target_version: str | None = None,
    acceptance: str = '',
    checkpoint: str | None = None,
    external_ref: dict[str, object] | None = None,
    task_queries: list[str] | None = None,
) -> dict[str, object]:
    """在路线图中新增一个里程碑，并可选同时挂载活跃或已归档任务。"""
    folder, record = load_roadmap(cfg, roadmap_id)
    db.load_history()
    resolved_tasks = [db.select(q, either=True) for q in (task_queries or [])]
    milestones = list(record['milestones'])  # type: ignore[arg-type]
    milestones.append({
        'id': milestone_id,
        'title': title,
        'target_version': target_version,
        'acceptance': acceptance,
        'checkpoint': checkpoint,
        'external_ref': external_ref,
        'tasks': resolved_tasks,
    })
    record['milestones'] = milestones
    _save_roadmap(folder, record)
    _sync_active_task_roadmap(db, resolved_tasks, roadmap_id=str(record['id']), milestone_id=milestone_id)
    return _derive_roadmap_view(folder, record, db, detailed=False)


def add_tasks_to_milestone(
    cfg: Config,
    db: Catalog,
    roadmap_id: str,
    milestone_id: str,
    task_queries: list[str],
) -> dict[str, object]:
    """向指定里程碑追加一个或多个任务（支持活跃任务与已归档历史任务）。"""
    if not task_queries:
        raise ValueError('请至少指定一个任务')
    folder, record = load_roadmap(cfg, roadmap_id)
    db.load_history()
    target = next((m for m in record['milestones'] if m['id'] == milestone_id), None)  # type: ignore[union-attr]
    if target is None:
        raise ValueError(f'路线图 {roadmap_id} 中找不到里程碑：{milestone_id}')
    resolved = [db.select(q, either=True) for q in task_queries]
    existing_in_target = set(target['tasks'])
    added = [t for t in resolved if t not in existing_in_target]
    target['tasks'] = [*target['tasks'], *added]
    _save_roadmap(folder, record)
    _sync_active_task_roadmap(db, added, roadmap_id=str(record['id']), milestone_id=milestone_id)
    return _derive_roadmap_view(folder, record, db, detailed=False)


def move_task_between_milestones(
    cfg: Config,
    db: Catalog,
    roadmap_id: str,
    task_query: str,
    target_milestone_id: str,
) -> dict[str, object]:
    """将路线图内已有任务平滑移动到另一个里程碑（例如需求顺延至下个中版本）。"""
    folder, record = load_roadmap(cfg, roadmap_id)
    db.load_history()
    resolved = db.select(task_query, either=True)
    target = next((m for m in record['milestones'] if m['id'] == target_milestone_id), None)  # type: ignore[union-attr]
    if target is None:
        raise ValueError(f'路线图 {roadmap_id} 中找不到目标里程碑：{target_milestone_id}')
    found = False
    for m in record['milestones']:  # type: ignore[union-attr]
        if resolved in m['tasks']:
            m['tasks'] = [t for t in m['tasks'] if t != resolved]
            found = True
    if not found:
        raise ValueError(f'路线图 {roadmap_id} 中未包含任务：{resolved}')
    target['tasks'] = [*target['tasks'], resolved]
    _save_roadmap(folder, record)
    _sync_active_task_roadmap(db, [resolved], roadmap_id=str(record['id']), milestone_id=target_milestone_id)
    return _derive_roadmap_view(folder, record, db, detailed=False)


def remove_task_from_roadmap(
    cfg: Config,
    db: Catalog,
    roadmap_id: str,
    task_query: str,
) -> dict[str, object]:
    """从路线图中移除指定任务引用，并清理活跃任务上的反向归属字段。"""
    folder, record = load_roadmap(cfg, roadmap_id)
    db.load_history()
    try:
        resolved = db.select(task_query, either=True)
    except ValueError:
        resolved = check_name(task_query)
    removed = False
    for m in record['milestones']:  # type: ignore[union-attr]
        if resolved in m['tasks']:
            m['tasks'] = [t for t in m['tasks'] if t != resolved]
            removed = True
    if not removed:
        raise ValueError(f'路线图 {roadmap_id} 中未包含任务：{resolved}')
    _save_roadmap(folder, record)
    _sync_active_task_roadmap(db, [resolved], roadmap_id=None, milestone_id=None)
    return _derive_roadmap_view(folder, record, db, detailed=False)


def validate_roadmaps(
    cfg: Config,
    db: Catalog,
    roadmap_id: str | None = None,
) -> dict[str, object]:
    """校验路线图结构、任务引用完整性（兼容已归档任务）与活跃任务反向指针一致性。"""
    db.load_history()
    items = _scan_roadmaps(cfg)
    if roadmap_id is not None:
        rid = check_name(roadmap_id)
        if rid not in items:
            raise ValueError(f'找不到路线图：{roadmap_id}')
        targets = {rid: items[rid]}
    else:
        targets = items

    warnings: list[str] = []
    checked: list[str] = []

    for rid in sorted(targets):
        _, record = targets[rid]
        checked.append(rid)
        naming = str(record.get('naming', 'version'))
        if naming in _NAMING_PATTERNS:
            rm_pat, ms_pat, rm_hint, ms_hint = _NAMING_PATTERNS[naming]
            if not rm_pat.fullmatch(rid):
                warnings.append(
                    f'路线图 {rid} 不符合命名模式 {naming}（建议格式：{rm_hint}）'
                )
            for m in record['milestones']:  # type: ignore[union-attr]
                mid = str(m['id'])
                if not ms_pat.fullmatch(mid):
                    warnings.append(
                        f'路线图 {rid} 的里程碑 {mid} 不符合命名模式 {naming}（建议格式：{ms_hint}）'
                    )
        for m in record['milestones']:  # type: ignore[union-attr]
            mid = str(m['id'])
            for tdir in m['tasks']:
                if tdir not in db.records:
                    raise ValueError(f'路线图 {rid} / 里程碑 {mid} 引用了不存在的任务：{tdir}')

    if roadmap_id is None:
        all_maps = {
            rid: {t: str(m['id']) for m in rec['milestones'] for t in m['tasks']}  # type: ignore[union-attr]
            for rid, (_, rec) in items.items()
        }
        for tdir, rec in sorted(db.records.items()):
            if tdir in db.archived:
                continue
            ff = rec.get('meta', {}).get('fernflow', {})
            ref_rm = ff.get('roadmap')
            ref_ms = ff.get('milestone')
            if ref_rm is None and ref_ms is None:
                continue
            if ref_rm not in all_maps:
                raise ValueError(f'任务 {tdir} 引用了不存在的路线图：{ref_rm}')
            actual_ms = all_maps[ref_rm].get(tdir)
            if actual_ms is None:
                warnings.append(f'任务 {tdir} 声明归属路线图 {ref_rm}，但未被任何里程碑收录')
            elif ref_ms and ref_ms != actual_ms:
                warnings.append(
                    f'任务 {tdir} 声明里程碑为 {ref_ms}，实际在路线图 {ref_rm} 的 {actual_ms} 中'
                )

    return {'valid': True, 'checked': checked, 'warnings': warnings}


def _run_cli_json(argv: list[str], *, cwd: Path) -> object:
    exe = argv[0]
    if shutil.which(exe) is None:
        raise ValueError(f'未检测到 {exe} CLI；单向拉取需先安装并登录 {exe}，或改用 --external-ref 静态绑定')
    proc = subprocess.run(
        argv,
        cwd=cwd,
        capture_output=True,
        stdin=subprocess.DEVNULL,
        timeout=30,
    )
    if proc.returncode != 0:
        detail = os.fsdecode(proc.stderr or proc.stdout).strip()
        raise ValueError(f'{exe} 执行失败（{proc.returncode}）：{detail}')
    raw = os.fsdecode(proc.stdout).strip()
    if not raw:
        raise ValueError(f'{exe} 返回空内容')
    return json.loads(raw)


def fetch_external_issue(
    raw_ref: str,
    *,
    cwd: Path,
    close_on_merge: bool | None = None,
    runner=None,
) -> dict[str, object]:
    """通过本机 gh / glab CLI 单向拉取外部 Issue 标题与摘要，用于起草本地任务。"""
    run = runner or _run_cli_json
    ext = parse_external_ref_input(raw_ref, default_kind='issue', close_on_merge=close_on_merge)
    if ext['kind'] != 'issue':
        raise ValueError(f'--from-issue 仅支持 Issue 引用，当前识别为：{ext["kind"]}')
    provider = str(ext['provider'])
    ref = str(ext['ref'])
    if '#' not in ref:
        raise ValueError(f'无法从引用提取仓库与 Issue 编号：{ref}')
    repo_part, number = ref.rsplit('#', 1)

    if provider == 'github':
        data = run(
            ['gh', 'issue', 'view', number, '-R', repo_part, '--json', 'title,body,url,milestone'],
            cwd=cwd,
        )
        if not isinstance(data, dict):
            raise ValueError('gh 返回了非对象 JSON')
        title = str(data.get('title') or '').strip()
        body = str(data.get('body') or '').strip()
        url = str(data.get('url') or '').strip()
        if url:
            ext['url'] = url
        ms = data.get('milestone')
        ms_title = str(ms.get('title')).strip() if isinstance(ms, dict) and ms.get('title') else None
    elif provider == 'gitlab':
        data = run(
            ['glab', 'issue', 'view', number, '-R', repo_part, '--output', 'json'],
            cwd=cwd,
        )
        if not isinstance(data, dict):
            raise ValueError('glab 返回了非对象 JSON')
        title = str(data.get('title') or '').strip()
        body = str(data.get('description') or '').strip()
        url = str(data.get('web_url') or '').strip()
        if url:
            ext['url'] = url
        ms = data.get('milestone')
        ms_title = str(ms.get('title')).strip() if isinstance(ms, dict) and ms.get('title') else None
    else:
        raise ValueError(
            f'单向拉取暂仅内置支持 github (gh) 与 gitlab (glab)，当前为 {provider}；请使用 --external-ref 静态绑定'
        )

    if not title:
        raise ValueError(f'拉取到的 Issue {ref} 缺少标题')
    summary_line = next((line.strip() for line in body.splitlines() if line.strip()), '')
    description = summary_line[:240] if summary_line else f'关联外部 Issue {ref}：{title}'
    return {
        'title': title,
        'description': description,
        'body': body,
        'milestone_title': ms_title,
        'external_ref': validate_external_ref(ext),
    }
