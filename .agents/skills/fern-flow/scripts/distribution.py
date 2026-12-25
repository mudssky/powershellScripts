"""FernFlow 项目副本安装与切换。写操作由调用方独占安装锁。"""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import re
import stat
import tarfile
import tempfile
import zlib
from datetime import datetime
from pathlib import Path

from config import TrellisChoiceRequired, resolve
from storage import (
    RUNTIME_DIR_NAME,
    UPGRADE_BACKUP_DIR_NAME,
    UPGRADE_BACKUP_ENTRY_PREFIX,
    UPGRADE_BACKUP_PREFIX,
    atomic_replace,
    check_name,
    is_link,
    load_strict_json,
)


_RECORD = '.fern-flow.json'
_PREFIX = 'package/skills/fern-flow/'
_MAX_BYTES = 8 * 1024 * 1024
# 旧版没有安装记录，按历史运行文件清单（路径和内容摘要）整体匹配，不能只认 SKILL.md。
_LEGACY = {
    '8c7de4d05949abe07c5d779538b934393691e19278b57c418aa80b6e9531616d',  # 0d8d6137
    '03d9fbd83545fe2ad3320a940c74a77a9c3049f0e64316a239be2eb6389a32c9',  # dc24d5c1
    'eb157d3d332b649a82ec2a157e3edd7fd1b50e2661b2fc2252978fa600c7cd9a',  # d4610c78
    '7e65483dc0acda98a26adad51f88d8353353a2e59a7e8210364f661b75d56f3d',  # 4689d42d
    'dba777817a951043e2ea79f0112fe4f6c1f7e28f650e1a49c07e77b875f649ce',  # 3d7ddf4a
    '6d8fd5c5f9feb99057360dcf8ae384bf9791a3fc9c83b5445463c3b76216bcb8',  # 58323a48
    'd939b37503d2458681aa3a4b0ead703cbec3cedabfde33c85dd06b9b2dd41a74',  # b1a6ad0f
}


def parse_version(value: str) -> tuple[int, ...]:
    """解析 npm 稳定版号，拒绝范围、标签和预发布版本。"""
    if not isinstance(value, str) or not re.fullmatch(r"(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2}", value):
        raise ValueError('只接受 x.y.z 格式的稳定版本')
    return tuple(map(int, value.split('.')))


def _target(target: Path) -> Path:
    target = target.absolute()
    if (target.parts[-3:] != ('.agents', 'skills', 'fern-flow')
            or target.parents[2] == Path.home().resolve()
            or any(part.casefold() in ('..', '.git', 'node_modules') for part in target.parts)):
        raise ValueError(f'仅支持项目内的 FernFlow 安装目录：{target}')
    for path in (*reversed(target.parents), target):
        try:
            info = path.lstat()
        except FileNotFoundError:
            break
        if is_link(info) or not stat.S_ISDIR(info.st_mode):
            raise ValueError(f'安装路径含链接或非目录，请用原包管理器更新：{path}')
    return target.with_name('.fern-flow.backup')


def _read(path: Path) -> bytes:
    info = path.lstat()
    if is_link(info) or not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_BYTES:
        raise ValueError(f'拒绝链接、特殊文件或过大文件：{path}')
    return path.read_bytes()


def _tree(root: Path) -> dict[str, bytes]:
    files = {}
    remaining = _MAX_BYTES
    pending = [root]
    while pending:
        folder = pending.pop()
        info = folder.lstat()
        if is_link(info) or not stat.S_ISDIR(info.st_mode):
            raise ValueError(f'拒绝链接或非目录：{folder}')
        children = list(folder.iterdir())
        if not children:
            raise ValueError(f'副本中存在空目录：{folder}')
        for path in children:
            if stat.S_ISDIR(path.lstat().st_mode):
                pending.append(path)
            else:
                data = _read(path)
                remaining -= len(data)
                if remaining < 0:
                    raise ValueError('副本超出大小限制')
                files[path.relative_to(root).as_posix()] = data
    return files


def _manifest(raw: bytes, files: dict[str, bytes], version: str | None = None) -> dict:
    try:
        meta = load_strict_json(raw.decode('utf-8'))
    except RecursionError as exc:
        raise ValueError('安装清单嵌套过深') from exc
    if (not isinstance(meta, dict) or meta.get('name') != 'fern-flow'
            or (version is not None and meta.get('version') != version)):
        raise ValueError('FernFlow 包名或版本不符')
    parse_version(meta.get('version'))
    for path in files:
        if path != 'SKILL.md' and not path.startswith(('scripts/', 'references/', 'assets/')):
            raise ValueError(f'非运行文件：{path}')
        for name in path.split('/'):
            check_name(name)
    hashes = {path: hashlib.sha256(data).hexdigest() for path, data in files.items()}
    if (not files.get('SKILL.md') or not files.get('scripts/task.py')
            or len({p.casefold() for p in files}) != len(files)
            or hashes != meta.get('fernFlowFiles')):
        raise ValueError('文件缺失、重复或已修改，请核对副本与发布清单')
    return {'name': 'fern-flow', 'version': meta['version'], 'fernFlowFiles': hashes}


def _installed(root: Path, *, allow_legacy: bool = False) -> dict:
    files = _tree(root)
    if _RECORD not in files:
        if allow_legacy:
            hashes = {name: hashlib.sha256(data).hexdigest() for name, data in files.items()}
            digest = hashlib.sha256(json.dumps(hashes, sort_keys=True).encode()).hexdigest()
            if digest in _LEGACY:
                return {'version': 'legacy', 'fernFlowFiles': hashes}
        raise ValueError('未识别的 FernFlow 副本，请核对本地改动。同版原件可用 install --adopt 接管')
    raw = files.pop(_RECORD)
    meta = _manifest(raw, files)
    if raw != _record_bytes(meta):
        raise ValueError('安装记录已修改')
    return meta


def inspect_install(target: Path, *, allow_legacy: bool = False) -> str:
    """核验完整副本，手动升级可识别没有版本记录的历史快照。"""
    _target(target)
    return _installed(target, allow_legacy=allow_legacy)['version']


def recover(target: Path) -> None:
    """切换中断且安装目录缺失时恢复旧版，绝不覆盖冲突目录。"""
    backup = _target(target)
    if backup.exists() or backup.is_symlink():
        _installed(backup, allow_legacy=True)
        if target.exists():
            raise ValueError(f'发现未清理的备份，请核对后移出：{backup}')
        backup.rename(target)


def ensure_gitignore_rules(root: Path, rules: tuple[bytes, ...]) -> None:
    """幂等确保数据根 .gitignore 包含指定忽略规则，保留既有行尾与权限。"""
    ignore = root / '.gitignore'
    try:
        data = _read(ignore)
    except FileNotFoundError:
        data, mode = b'', None
    else:
        if b'\0' in data:
            raise ValueError(f'无法安全追加 Git 忽略规则：{ignore}')
        mode = stat.S_IMODE(ignore.lstat().st_mode)
    existing = set(data.splitlines())
    missing = [rule for rule in rules if rule not in existing]
    if not missing:
        return
    newline = b'\r\n' if b'\r\n' in data else b'\n'
    if data and not data.endswith(b'\n'):
        data += newline
    addition = newline.join(missing) + newline
    atomic_replace(ignore, data + addition, mode)


def _prepare_backups(target: Path, root_arg: str | None, trellis: str | None, *, replacing: bool) -> Path | None:
    """按安装项目的生效数据根准备备份，不从可单独覆盖的 tasks/spec 路径反推。"""
    project = target.absolute().parents[2]
    try:
        cfg = resolve(project, project=project, root=root_arg, trellis=trellis, write=True)
    except TrellisChoiceRequired:
        # 未决定迁移策略时仍可先安装技能来执行迁移，但实际换版不能猜备份位置。
        if replacing:
            raise
        return None
    root = cfg.root
    if root.is_relative_to(target.absolute().parent):
        raise ValueError(f'备份目录不能位于技能安装目录中：{root}')
    root.mkdir(parents=True, exist_ok=True)
    info = root.lstat()
    if is_link(info) or not stat.S_ISDIR(info.st_mode):
        raise ValueError(f'备份目录不能是链接或非目录：{root}')

    ensure_gitignore_rules(
        root,
        (
            f'/{UPGRADE_BACKUP_DIR_NAME}/'.encode(),
            f'/{UPGRADE_BACKUP_PREFIX}*/'.encode(),
            f'/{RUNTIME_DIR_NAME}/'.encode(),
        ),
    )
    if not replacing:
        return root
    backup_dir = root / UPGRADE_BACKUP_DIR_NAME
    try:
        binfo = backup_dir.lstat()
    except FileNotFoundError:
        backup_dir.mkdir()
        binfo = backup_dir.lstat()
    if is_link(binfo) or not stat.S_ISDIR(binfo.st_mode):
        raise ValueError(f'备份目录不能是链接或非目录：{backup_dir}')
    ensure_gitignore_rules(backup_dir, (b'*',))
    return backup_dir


def _stage(target: Path, files: dict[str, bytes], meta: dict, old: dict | None,
           root: str | None, trellis: str | None) -> Path | None:
    backup = _target(target)
    if backup.exists() or backup.is_symlink():
        raise ValueError(f'已存在备份，请先恢复：{backup}')
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent, prefix='.fern-flow-') as tmp:
        staged = Path(tmp) / 'new'
        for name, data in files.items():
            path = staged / name
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open('xb') as out:
                out.write(data)
        (staged / _RECORD).write_bytes(_record_bytes(meta))
        if _installed(staged) != meta:
            raise ValueError('暂存目录复核失败')
        _target(target)
        backup_root = _prepare_backups(target, root, trellis, replacing=old is not None)
        if old is None:
            if target.exists():
                raise ValueError('安装目标已被占用')
            staged.rename(target)
            return
        if _installed(target, allow_legacy=True) != old:
            raise ValueError('安装副本已变化')
        # 备份放在 skills 扫描范围外的 .backup/ 目录。切换完成前保留固定中转路径，供中断恢复。
        assert backup_root is not None
        stamp = datetime.now().strftime('%Y-%m-%dT%H-%M-%S-%f')
        saved = backup_root / f'{UPGRADE_BACKUP_ENTRY_PREFIX}{old["version"]}-{stamp}'
        if saved.exists() or saved.is_symlink():
            raise ValueError(f'备份路径已被占用：{saved}')
        target.rename(backup)
        try:
            if _installed(backup, allow_legacy=True) != old:
                raise ValueError('切换期间原副本已变化')
            staged.rename(target)
            try:
                return backup.rename(saved)
            except BaseException:
                # 持久备份失败也要回退，不能把已被外部改写的目录当作暂存文件删除。
                if _installed(target) == meta:
                    target.rename(staged)
                raise
        except BaseException:
            if not target.exists() and not target.is_symlink():
                backup.rename(target)
            raise


def _record_bytes(meta: dict) -> bytes:
    return (json.dumps(meta, sort_keys=True, indent=2) + '\n').encode()


def install(target: Path, source: Path, version: str, *, adopt: bool = False,
            root: str | None = None, trellis: str | None = None) -> Path | None:
    """从 npm 包安装或升级到较新版，替换时返回旧副本的备份路径。"""
    _target(target)
    files = _tree(source)
    meta = _manifest(_read(source.parent.parent / 'package.json'), files, version)
    if target.exists():
        if adopt and _tree(target) == files:
            _prepare_backups(target, root, trellis, replacing=False)
            record = target / _RECORD
            out = record.open('xb')
            try:
                with out:
                    out.write(_record_bytes(meta))
            except BaseException:
                record.unlink(missing_ok=True)
                raise
            return
        old = _installed(target, allow_legacy=not adopt)
        if old == meta:
            _prepare_backups(target, root, trellis, replacing=False)
            return
        if old['version'] != 'legacy' and parse_version(version) <= parse_version(old['version']):
            raise ValueError('拒绝同版异包或降级，回退请使用 update --version')
        return _stage(target, files, meta, old, root, trellis)
    _stage(target, files, meta, None, root, trellis)


def replace_from_tarball(target: Path, data: bytes, version: str, *, allow_legacy: bool = False,
                         root: str | None = None, trellis: str | None = None) -> Path | None:
    """从调用方已校验 registry 完整性摘要的 npm 包更新或回退，返回旧版备份路径。"""
    _target(target)
    old = _installed(target, allow_legacy=allow_legacy)
    # 限制解压总量（含扩展头），不使用 tar 的路径或权限执行提取。
    try:
        with gzip.GzipFile(fileobj=io.BytesIO(data)) as stream:
            raw = stream.read(2 * _MAX_BYTES + 1)
        if len(raw) > 2 * _MAX_BYTES:
            raise ValueError('npm 包超出解压限制')
        files = {}
        manifest = None
        with tarfile.open(fileobj=io.BytesIO(raw), mode='r:') as archive:
            for member in archive:
                if not member.isreg() or member.issparse() or member.size < 0:
                    raise ValueError('npm 包含链接或特殊文件')
                if member.name.startswith(_PREFIX):
                    name = member.name[len(_PREFIX):]
                    if name in files:
                        raise ValueError('npm 包含重复文件')
                    files[name] = archive.extractfile(member).read()
                elif member.name == 'package/package.json' and manifest is None:
                    manifest = archive.extractfile(member).read()
                elif member.name not in ('package/LICENSE', 'package/README.md', 'package/dist/fern-flow.mjs'):
                    raise ValueError(f'npm 包含非预期文件：{member.name}')
    except (EOFError, gzip.BadGzipFile, tarfile.TarError, zlib.error) as exc:
        raise ValueError('npm 包损坏') from exc
    if manifest is None:
        raise ValueError('缺少 package.json')
    meta = _manifest(manifest, files, version)
    if meta != old:
        return _stage(target, files, meta, old, root, trellis)
