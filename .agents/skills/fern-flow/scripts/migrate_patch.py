"""混合配置的结构化摘除与 FernFlow 共享配置规划（只读，不修改磁盘）。"""

from __future__ import annotations

import json
import re
from copy import deepcopy
from pathlib import Path

from config import SHARED_CONFIGS, TRELLIS_CONFIG
from storage import load_strict_json

HOOK_JSON_FILES = ('.claude/settings.json', '.codex/hooks.json',
                   '.qoder/settings.json', '.zcode/config.json')
PI_SETTINGS_FILE = '.pi/settings.json'
MANAGED_MD_FILES = ('AGENTS.md', 'CLAUDE.md')
MIXED_FILES = (*HOOK_JSON_FILES, PI_SETTINGS_FILE, *MANAGED_MD_FILES)

_TRELLIS_HOOK_CMD_RE = re.compile(
    r'(?:^|[\s"\'/\\])(?:\.[a-z0-9_-]+/hooks/'
    r'(?:session-start|inject-workflow-state|inject-subagent-context|'
    r'inject-shell-session-context|ralph-loop)\.(?:py|js|mjs|sh)|\.trellis/scripts/)',
    re.I,
)
_TRELLIS_START_MARKER = '<!-- TRELLIS:START -->'
_TRELLIS_END_MARKER = '<!-- TRELLIS:END -->'


def _strip_hook_events(events: dict) -> tuple[dict, int]:
    removed = 0
    cleaned = {}
    for event_name, groups in events.items():
        if not isinstance(groups, list):
            cleaned[event_name] = groups
            continue
        kept_groups = []
        for group in groups:
            if not isinstance(group, dict) or not isinstance(group.get('hooks'), list):
                kept_groups.append(group)
                continue
            kept_hooks = []
            for hook in group['hooks']:
                cmd = hook.get('command') if isinstance(hook, dict) else None
                if isinstance(cmd, str) and _TRELLIS_HOOK_CMD_RE.search(cmd):
                    removed += 1
                else:
                    kept_hooks.append(hook)
            if kept_hooks:
                kept_groups.append(dict(group, hooks=kept_hooks))
        if kept_groups:
            cleaned[event_name] = kept_groups
    return cleaned, removed


def patch_hook_json(rel: str, raw: bytes) -> tuple[str, bytes | None, str]:
    """剥离平台 hook JSON 中的 Trellis 条目；返回 (action, new_bytes, summary)。"""
    data = load_strict_json(raw.decode('utf-8-sig'))
    if not isinstance(data, dict):
        raise ValueError(f'{rel} 必须是 JSON 对象')
    updated = deepcopy(data)
    hooks = updated.get('hooks')
    if not isinstance(hooks, dict):
        return 'noop', None, ''
    removed = 0
    if isinstance(hooks.get('events'), dict):
        cleaned_events, removed = _strip_hook_events(hooks['events'])
        if removed:
            if cleaned_events:
                hooks['events'] = cleaned_events
            else:
                hooks.pop('events', None)
                if set(hooks.keys()) <= {'enabled'}:
                    updated.pop('hooks', None)
    else:
        cleaned_hooks, removed = _strip_hook_events(hooks)
        if removed:
            if cleaned_hooks:
                updated['hooks'] = cleaned_hooks
            else:
                updated.pop('hooks', None)
    if not removed:
        return 'noop', None, ''
    if not updated:
        return 'whole', None, f'移除全部 {removed} 条 Trellis hook（文件已空，整文件移出）'
    new_bytes = (json.dumps(updated, ensure_ascii=False, indent=2) + '\n').encode('utf-8')
    return 'patch', new_bytes, f'摘除 {removed} 条 Trellis hook，保留其余配置'


def patch_pi_settings(raw: bytes, template_match: bool) -> tuple[str, bytes | None, str]:
    """移除 .pi/settings.json 中的 Trellis 扩展，保留其他自定义扩展和配置。"""
    data = load_strict_json(raw.decode('utf-8-sig'))
    if not isinstance(data, dict):
        raise ValueError('.pi/settings.json 必须是 JSON 对象')
    extensions = data.get('extensions')
    if not isinstance(extensions, list):
        return 'noop', None, ''
    kept = [
        item for item in extensions
        if not (isinstance(item, str) and re.search(r'(?:^|[/\\])extensions[/\\]trellis(?:[/\\]|$)', item))
    ]
    removed = len(extensions) - len(kept)
    if not removed:
        return 'noop', None, ''
    if template_match:
        return 'whole', None, f'移除 Trellis 扩展模板文件（含 {removed} 条扩展）'
    updated = deepcopy(data)
    if kept:
        updated['extensions'] = kept
    else:
        updated.pop('extensions', None)
    if not updated:
        return 'whole', None, f'移除 {removed} 条 Trellis 扩展（文件已空，整文件移出）'
    new_bytes = (json.dumps(updated, ensure_ascii=False, indent=2) + '\n').encode('utf-8')
    return 'patch', new_bytes, f'摘除 {removed} 条 Trellis 扩展，保留其余配置'


def patch_managed_markdown(rel: str, raw: bytes) -> tuple[str, bytes | None, str]:
    """按 <!-- TRELLIS:START --> / <!-- TRELLIS:END --> 精确摘除受管块，保留自定义规则。"""
    text = raw.decode('utf-8-sig')
    starts = [m.start() for m in re.finditer(re.escape(_TRELLIS_START_MARKER), text)]
    ends = [m.start() for m in re.finditer(re.escape(_TRELLIS_END_MARKER), text)]
    if not starts and not ends:
        return 'noop', None, ''
    if len(starts) != len(ends) or any(s >= e for s, e in zip(starts, ends)):
        raise ValueError(f'{rel} 中的 TRELLIS 受管标记不配对，请人工处理')
    if any(prev_end >= next_start for prev_end, next_start in zip(ends, starts[1:])):
        raise ValueError(f'{rel} 中的 TRELLIS 受管标记存在嵌套，请人工处理')

    pieces = []
    cursor = 0
    for start, end in zip(starts, ends):
        end_pos = end + len(_TRELLIS_END_MARKER)
        if text[end_pos:end_pos + 2] == '\r\n':
            end_pos += 2
        elif text[end_pos:end_pos + 1] == '\n':
            end_pos += 1
        pieces.append(text[cursor:start])
        cursor = end_pos
    pieces.append(text[cursor:])
    remaining = re.sub(r'\n{3,}', '\n\n', ''.join(pieces)).strip()
    if not remaining:
        return 'whole', None, f'移除全部 {len(starts)} 段 Trellis 受管块（文件已空，整文件移出）'
    return 'patch', (remaining + '\n').encode('utf-8'), f'摘除 {len(starts)} 段 Trellis 受管块，保留自定义规则'


def plan_fernflow_config(project: Path, trellis_policy: str, blockers: list[str],
                         safe_rel, lstat_safe) -> dict:
    """原位更新已有共享配置，新配置随任务库放置。"""
    existing = [k for k in SHARED_CONFIGS if lstat_safe(project / k) is not None]
    if existing:
        rel = existing[0]
        target = safe_rel(project, rel)
        try:
            data = load_strict_json(target.read_bytes().decode('utf-8-sig'))
        except (ValueError, RecursionError) as exc:
            blockers.append(f'已有 FernFlow 共享配置无法解析（{rel}）：{exc}')
            return {'path': rel, 'action': 'blocked', 'content': None}
        if not isinstance(data, dict):
            blockers.append(f'已有 FernFlow 共享配置不是 JSON 对象：{rel}')
            return {'path': rel, 'action': 'blocked', 'content': None}
        if data.get('trellis') == trellis_policy:
            return {'path': rel, 'action': 'keep', 'content': None}
        updated = deepcopy(data)
        updated.setdefault('version', 1)
        updated['trellis'] = trellis_policy
        content = (json.dumps(updated, ensure_ascii=False, indent=2) + '\n').encode('utf-8')
        return {'path': rel, 'action': 'update', 'content': content}
    rel = TRELLIS_CONFIG if trellis_policy == 'reuse' else '.fernflow/config.json'
    safe_rel(project, rel)
    content = (json.dumps({'version': 1, 'trellis': trellis_policy}, ensure_ascii=False, indent=2) + '\n').encode('utf-8')
    return {'path': rel, 'action': 'create', 'content': content}
