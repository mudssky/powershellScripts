"""只在调用方提供的任务快照上校验关系、计算变更，不接触文件系统。"""

from copy import deepcopy
from graphlib import CycleError, TopologicalSorter


def deps(task: dict) -> list[str]:
    """返回任务的前置目录名，旧任务没有扩展字段时返回空列表。"""
    return list(task.get('meta', {}).get('fernflow', {}).get('depends_on', []))


def delivered(task: dict) -> bool:
    """正常完成才算交付；取消或被替代的归档不能满足依赖。"""
    resolution = task.get('meta', {}).get('fernflow', {}).get('resolution')
    return task.get('status') == 'completed' and resolution not in ('cancelled', 'superseded')


def _get(records: dict[str, dict], name: str) -> dict:
    if not isinstance(name, str) or name not in records:
        raise ValueError(f'找不到引用的任务：{name!r}')
    return records[name]


def validate(records: dict[str, dict], name: str) -> None:
    """检查目标所在任务树及其前置链的完整性和可完成性。"""
    pending = [name]
    graph = {}
    while pending:
        current = pending.pop()
        if current in graph:
            continue
        task = _get(records, current)
        parent = task.get('parent')
        if parent is not None:
            if current not in _get(records, parent)['children']:
                raise ValueError(f'父任务 {parent} 未关联子任务 {current}')
            pending.append(parent)
        for child in task['children']:
            if _get(records, child).get('parent') != current:
                raise ValueError(f'子任务 {child} 未指向父任务 {current}')
        # 父项等待子项交付，任务等待前置项交付。合并两类边才能发现依赖祖先的死锁。
        graph[current] = task['children'] + deps(task)
        pending.extend(graph[current])

    # 单向断链可能只能从另一端看到；不校验无关树，也不沿反向依赖遍历历史。
    for other, task in records.items():
        if other in graph:
            continue
        if task.get('parent') in graph or any(child in graph for child in task['children']):
            raise ValueError(f'任务 {other} 与目标任务树的父子引用不一致')
    try:
        TopologicalSorter(graph).prepare()
    except CycleError as exc:
        raise ValueError('父子关系或前置依赖出现循环：' + ' → '.join(exc.args[1])) from exc


def relink(records: dict[str, dict], archived: set[str], name: str, *,
           parent: str | None, depends_on: list[str]) -> dict[str, dict]:
    """替换父级和全部依赖，返回需持久化的完整记录，始终包含当前任务。"""
    def editable(key: str) -> dict:
        task = _get(records, key)
        if key in archived or task['status'] == 'completed':
            raise ValueError(f'不能修改已归档或已完成的任务：{key}')
        return deepcopy(task)

    if not isinstance(depends_on, list) or not all(isinstance(d, str) for d in depends_on):
        raise ValueError('前置依赖必须是任务目录名数组')
    if len(set(depends_on)) != len(depends_on):
        raise ValueError('前置依赖含重复引用')
    validate(records, name)
    target = editable(name)
    changes = {name: target}
    old = target.get('parent')
    if parent != old:
        if parent == name:
            raise ValueError('不能将自己设为父任务')
        if old is not None:
            changes[old] = editable(old)
            changes[old]['children'].remove(name)
        if parent is not None:
            changes[parent] = editable(parent)
            changes[parent]['children'].append(name)
        target['parent'] = parent
    if depends_on or deps(target):
        target.setdefault('meta', {}).setdefault('fernflow', {})['depends_on'] = depends_on.copy()
    validate(records | changes, name)
    return changes


def ready(records: dict[str, dict], name: str, *, finishing: bool) -> None:
    """开始前检查前置交付；正常收尾时还需逐层核实所有后代的交付。"""
    validate(records, name)
    pending = [name]
    while pending:
        task = records[pending.pop()]
        for dependency in deps(task):
            if not delivered(records[dependency]):
                raise ValueError(f'前置任务尚未交付：{dependency}')
        if finishing:
            for child in task['children']:
                if not delivered(records[child]):
                    raise ValueError(f'子任务尚未交付：{child}')
                pending.append(child)
