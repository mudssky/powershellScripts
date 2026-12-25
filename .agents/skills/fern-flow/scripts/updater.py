"""项目级 npm 安装入口和更新策略。自动检查只用于已接管的项目副本。"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import subprocess
import sys
from contextlib import ExitStack, contextmanager
from datetime import date
from http.client import HTTPException
from pathlib import Path
from urllib.request import HTTPRedirectHandler, build_opener

from config import resolve
from distribution import inspect_install, install, parse_version, recover, replace_from_tarball
from storage import atomic_replace, load_strict_json

_REGISTRY = 'https://registry.npmjs.org/fern-flow'
_SOURCE = Path(__file__).resolve().parents[1]
_ERRORS = (OSError, ValueError, HTTPException, RecursionError)


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _fetch(url: str, limit: int) -> bytes:
    with build_opener(_NoRedirect).open(url, timeout=2) as response:
        data = response.read(limit + 1)
    if len(data) > limit:
        raise ValueError('npm 响应过大')
    return data


def _metadata(ref: str) -> dict:
    if ref != 'latest':
        parse_version(ref)
    data = load_strict_json(_fetch(f'{_REGISTRY}/{ref}', 512 * 1024).decode())
    if not isinstance(data, dict) or data.get('name') != 'fern-flow':
        raise ValueError('npm 包名不匹配')
    parse_version(data.get('version'))
    if ref != 'latest' and data['version'] != ref:
        raise ValueError('npm 版本不匹配')
    return data


def _status(current: str, latest: str) -> str:
    old, new = parse_version(current), parse_version(latest)
    if old >= new:
        return 'current' if old == new else 'ahead'
    width = 1 if old[0] else 2
    return 'available' if old[:width] == new[:width] else 'incompatible'


def _download(meta: dict) -> bytes:
    dist = meta.get('dist')
    url = f"{_REGISTRY}/-/fern-flow-{meta['version']}.tgz"
    if not isinstance(dist, dict) or dist.get('tarball') != url:
        raise ValueError('npm 下载地址不匹配')
    data = _fetch(url, 8 * 1024 * 1024)
    digest = base64.b64encode(hashlib.sha512(data).digest()).decode()
    if dist.get('integrity') != f'sha512-{digest}':
        raise ValueError('npm 包完整性校验失败')
    return data


def _state(target: Path) -> Path:
    # 路径绑定到真实安装位置，与任务库、调用目录和仓库提交的配置无关。
    key = hashlib.sha256(os.fsencode(os.path.normcase(target))).hexdigest()
    home = Path.home()
    if os.name == 'nt':
        base = Path(os.environ.get('LOCALAPPDATA') or home / 'AppData/Local')
    else:
        base = Path(os.environ.get('XDG_STATE_HOME') or home / '.local/state')
    if not base.is_absolute():
        raise ValueError('用户状态目录必须使用绝对路径')
    return base / 'fern-flow' / key


@contextmanager
def _lock(path: Path, *, shared: bool = False):
    """进程退出时由系统释放锁，更新争用时延后，避免替换正在使用的副本。"""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with path.open('a+b') as handle:
        if os.name == 'nt':
            import msvcrt
            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK if shared else msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            mode = fcntl.LOCK_SH if shared else fcntl.LOCK_EX | fcntl.LOCK_NB
            fcntl.flock(handle, mode)
        yield


def _daily(state: Path) -> str | None:
    today = date.today().isoformat()
    cache = state / 'check.json'
    with _lock(state / 'check.lock'):
        try:
            saved = load_strict_json(cache.read_text(encoding='utf-8'))
        except (FileNotFoundError, ValueError):
            saved = None
        if isinstance(saved, dict) and saved.get('day') == today:
            return saved.get('latest')
        # 失败也记住当天的尝试，离线时不必每条命令都等待网络。
        record = {'day': today}
        try:
            record['latest'] = _metadata('latest')['version']
        finally:
            atomic_replace(cache, json.dumps(record).encode())
        return record['latest']


def _warn(message: str) -> None:
    print(f'FernFlow: {message}', file=sys.stderr)


def _automatic(target: Path, state: Path, current: str, latest: str, args: argparse.Namespace) -> None:
    with _lock(state / 'install.lock'):
        if not (state / 'auto').is_file() or inspect_install(target) != current:
            return
        # 借用别处安装的脚本管理任务时，不把该副本备份到另一个项目。
        cfg = resolve(Path.cwd(), project=args.project, root=args.root, trellis=args.trellis, write=True)
        if cfg.project != target.parents[2]:
            _warn('任务与安装不在同一项目，跳过自动更新，请在安装项目手动更新')
            return
        data = _download(_metadata(latest))
        recover(target)
        backup = replace_from_tarball(target, data, latest, root=args.root, trellis=args.trellis)
        _warn(f'已更新到 {latest}，下次调用生效。旧版备份：{backup}')


def run_managed(target: Path, args: argparse.Namespace, run) -> int:
    """保留任务命令的退出码和标准输出，仅在写命令成功退出后尝试更新。"""
    with ExitStack() as stack:
        try:
            state = _state(target)
            stack.enter_context(_lock(state / 'install.lock', shared=True))
            current = inspect_install(target)
            latest = _daily(state)
            status = _status(current, latest) if latest else None
            allowed = (status == 'available' and (state / 'auto').is_file()
                       and args.action in ('create', 'update', 'link', 'archive', 'restore'))
            if not allowed and status in ('available', 'incompatible'):
                _warn(f'发现新版 {latest}（当前 {current}），可用 fern-flow update 手动升级')
        except _ERRORS as exc:
            _warn(f'跳过更新检查：{exc}')
            allowed = False
        if not allowed:
            return run(args)
        # 仅在确实准备换版时启动独立任务进程，等待其彻底退出再申请独占锁。
        code = 'import sys; sys.path.insert(0, sys.argv.pop(1)); import task; sys.exit(task.main())'
        # -c 默认把工作目录放进模块搜索路径，不能让项目文件遮蔽标准库。
        cmd = [sys.executable, '-I', '-B', '-c', code, str(target / 'scripts'), *sys.argv[1:]]
        try:
            result = subprocess.run(cmd).returncode
        except OSError:
            return run(args)
    if result == 0:
        try:
            _automatic(target, state, current, latest, args)
        except _ERRORS as exc:
            _warn(f'更新未完成：{exc}')
    return result


def _command(args: argparse.Namespace) -> dict:
    root = args.project.resolve(strict=True)
    if not root.is_dir():
        raise ValueError('项目根必须是目录')
    target = root / '.agents/skills/fern-flow'
    state = _state(target)
    result = {'target': str(target)}
    _warn(f'目标目录 {target}')
    with _lock(state / 'install.lock', shared=args.command == 'check'):
        if args.command in ('install', 'update'):
            recover(target)
        if args.command == 'install':
            pkg = load_strict_json((_SOURCE.parents[1] / 'package.json').read_text(encoding='utf-8'))
            if not isinstance(pkg, dict) or pkg.get('name') != 'fern-flow':
                raise ValueError('请使用 npm 包安装')
            backup = install(target, _SOURCE, pkg.get('version'), adopt=args.adopt,
                             root=args.root, trellis=args.trellis)
            if backup:
                result['backup'] = str(backup)
            return dict(result, version=inspect_install(target))
        if args.command == 'auto-update':
            flag = state / 'auto'
            if args.mode == 'on':
                inspect_install(target)
                atomic_replace(flag, b'on\n')
            else:
                flag.unlink(missing_ok=True)
            return dict(result, autoUpdate=args.mode)
        current = inspect_install(target, allow_legacy=True)
        selected = getattr(args, 'version', None)
        if selected is not None:
            parse_version(selected)
        meta = _metadata(selected or 'latest')
        latest = meta['version']
        status = 'legacy' if current == 'legacy' else _status(current, latest)
        if args.command == 'check' or current == latest or (not selected and status == 'ahead'):
            return dict(result, current=current, latest=latest, status=status)
        backup = replace_from_tarball(target, _download(meta), latest, allow_legacy=current == 'legacy',
                                      root=args.root, trellis=args.trellis)
        if backup:
            result['backup'] = str(backup)
        if status == 'ahead' and selected:
            # 回退后保持指定版本，避免下次写入又自动升级。
            (state / 'auto').unlink(missing_ok=True)
        return dict(result, previous=current, version=latest)


def main() -> int:
    """npm 包的项目安装、检查和更新命令。"""
    cli = argparse.ArgumentParser(prog='fern-flow', allow_abbrev=False)
    commands = cli.add_subparsers(dest='command', required=True)
    for name in ('install', 'check', 'update', 'auto-update'):
        command = commands.add_parser(name, allow_abbrev=False)
        command.add_argument('--project', type=Path, default=Path.cwd())
        if name in ('install', 'update'):
            command.add_argument('--root', help='本次使用的数据根，相对于项目')
            command.add_argument('--trellis', choices=('ask', 'reuse', 'spec-only', 'ignore'))
        if name == 'install':
            command.add_argument('--adopt', action='store_true')
        elif name == 'update':
            command.add_argument('--version')
        elif name == 'auto-update':
            command.add_argument('mode', choices=('on', 'off'))
    try:
        print(json.dumps(_command(cli.parse_args()), ensure_ascii=False))
        return 0
    except _ERRORS as exc:
        _warn(str(exc))
        return 1


if __name__ == '__main__':
    sys.exit(main())
