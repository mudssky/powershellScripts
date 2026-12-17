"""FernFlow 验证与 CI 门禁：实跑测试留证、防过期校验与远端 CI 等待。"""

from __future__ import annotations

import hashlib
import json
import os
import stat
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path

from catalog import Catalog
from config import Config
from storage import atomic_replace, is_link, load_strict_json

_TAIL_LIMIT = 2000
_WALK_SKIP_DIRS = {'.git', '__pycache__', 'node_modules', '.venv', '.ruff_cache', '.pytest_cache'}


def _tail(text: str | None, limit: int = _TAIL_LIMIT) -> str:
    if not text:
        return ''
    return text if len(text) <= limit else text[-limit:]


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace('+00:00', 'Z')


def _git(project: Path, *args: str, timeout: float = 30) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ['git', '--no-optional-locks', *args],
        cwd=project, capture_output=True, text=True, timeout=timeout,
    )


def _hash_entry(path: Path) -> str:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return 'MISSING'
    if is_link(info):
        return 'LINK:' + os.readlink(path)
    if stat.S_ISDIR(info.st_mode):
        return 'DIR'
    if not stat.S_ISREG(info.st_mode):
        return f'MODE:{stat.S_IFMT(info.st_mode)}'
    digest = hashlib.sha256()
    with path.open('rb') as handle:
        while chunk := handle.read(65536):
            digest.update(chunk)
    return digest.hexdigest()


def _is_under(path: Path, ancestor: Path) -> bool:
    try:
        path.relative_to(ancestor)
        return True
    except ValueError:
        return False


def workspace_fingerprint(cfg: Config) -> dict[str, object]:
    """计算排除任务目录后的业务代码工作树指纹，用于检测验证后是否发生新改动。"""
    project = cfg.project.resolve()
    tasks_dir = cfg.tasks.resolve()
    hasher = hashlib.sha256()

    if (project / '.git').exists():
        head_proc = _git(project, 'rev-parse', 'HEAD')
        head = head_proc.stdout.strip() if head_proc.returncode == 0 else None
        status_proc = _git(project, 'status', '--porcelain=v1', '-z', '--untracked-files=all')
        if status_proc.returncode != 0:
            raise ValueError(f'无法读取 Git 工作树状态：{status_proc.stderr.strip()}')
        hasher.update(f'git\nHEAD:{head or "UNBORN"}\n'.encode('utf-8'))
        dirty: list[tuple[str, str]] = []
        tokens = status_proc.stdout.split('\0')
        i = 0
        while i < len(tokens):
            entry = tokens[i]
            i += 1
            if len(entry) < 4:
                continue
            code = entry[:2]
            rel = entry[3:]
            if 'R' in code or 'C' in code:
                i += 1
            if not rel:
                continue
            abs_path = (project / rel).absolute()
            if _is_under(abs_path, tasks_dir):
                continue
            dirty.append((rel.replace('\\', '/'), code))
        dirty.sort()
        for rel, code in dirty:
            file_hash = _hash_entry(project / rel)
            hasher.update(f'{code}\t{rel}\t{file_hash}\n'.encode('utf-8'))
        return {
            'mode': 'git',
            'head': head,
            'dirty_files': [rel for rel, _ in dirty],
            'fingerprint': hasher.hexdigest(),
        }

    # 非 Git 仓库兜底：哈希排除任务目录与缓存目录后的全部普通文件
    hasher.update(b'fs\n')
    files: list[str] = []
    for root_str, dirnames, filenames in os.walk(project):
        root_path = Path(root_str)
        dirnames[:] = sorted(
            d for d in dirnames
            if d not in _WALK_SKIP_DIRS and not _is_under(root_path / d, tasks_dir)
            and not is_link((root_path / d).lstat())
        )
        for fname in sorted(filenames):
            fpath = root_path / fname
            if _is_under(fpath, tasks_dir):
                continue
            rel = fpath.relative_to(project).as_posix()
            files.append(rel)
            hasher.update(f'{rel}\t{_hash_entry(fpath)}\n'.encode('utf-8'))
    return {
        'mode': 'fs',
        'head': None,
        'dirty_files': files,
        'fingerprint': hasher.hexdigest(),
    }


def _select_commands(cfg: Config, *, only: list[str] | None, run_all: bool) -> tuple[list[str], list[str]]:
    commands: dict[str, dict[str, object]] = cfg.verify['commands']  # type: ignore[assignment]
    required_names = [name for name, spec in commands.items() if spec['required']]
    if not commands:
        if only:
            raise ValueError(f'项目未配置 verify.commands，找不到命令：{", ".join(only)}')
        return [], []
    if only:
        unknown = [name for name in only if name not in commands]
        if unknown:
            raise ValueError(f'未定义的验证命令：{", ".join(unknown)}')
        return list(dict.fromkeys(only)), required_names
    if run_all or not required_names:
        return list(commands.keys()), required_names
    return required_names, required_names


def run_verify(cfg: Config, db: Catalog, name: str, *, only: list[str] | None = None,
               run_all: bool = False, dry_run: bool = False) -> dict[str, object]:
    """执行项目配置的验证命令并将结果与业务代码指纹写入任务目录的 verify.json。"""
    task_dir = db.select(name)
    folder = db.paths[task_dir]
    commands: dict[str, dict[str, object]] = cfg.verify['commands']  # type: ignore[assignment]
    selected, required_names = _select_commands(cfg, only=only, run_all=run_all)

    if not selected:
        return {
            'task': task_dir,
            'status': 'unconfigured',
            'passed': True,
            'gate': bool(cfg.verify['gate']),
            'commands': [],
            'results': [],
        }

    plan = [
        {
            'name': cmd_name,
            'cmd': commands[cmd_name]['cmd'],
            'cwd': commands[cmd_name]['cwd'] or '.',
            'timeout': commands[cmd_name]['timeout'],
            'required': commands[cmd_name]['required'],
        }
        for cmd_name in selected
    ]
    if dry_run:
        return {
            'task': task_dir,
            'status': 'dry_run',
            'gate': bool(cfg.verify['gate']),
            'planned': plan,
        }

    results = []
    all_passed = True
    any_timeout = False
    for item in plan:
        cmd_cwd = cfg.project if item['cwd'] == '.' else (cfg.project / str(item['cwd'])).resolve()
        started = time.monotonic()
        timed_out = False
        try:
            proc = subprocess.run(
                str(item['cmd']),
                shell=True,
                cwd=cmd_cwd,
                capture_output=True,
                text=True,
                timeout=float(item['timeout']),
            )
            exit_code: int | None = proc.returncode
            stdout_tail = _tail(proc.stdout)
            stderr_tail = _tail(proc.stderr)
            passed = proc.returncode == 0
        except subprocess.TimeoutExpired as exc:
            timed_out = True
            any_timeout = True
            exit_code = None
            out = exc.stdout.decode('utf-8', 'replace') if isinstance(exc.stdout, bytes) else (exc.stdout or '')
            err = exc.stderr.decode('utf-8', 'replace') if isinstance(exc.stderr, bytes) else (exc.stderr or '')
            stdout_tail = _tail(out)
            stderr_tail = _tail(err)
            passed = False
        duration_ms = int((time.monotonic() - started) * 1000)
        if not passed:
            all_passed = False
        results.append({
            'name': item['name'],
            'cmd': item['cmd'],
            'cwd': item['cwd'],
            'required': item['required'],
            'passed': passed,
            'timed_out': timed_out,
            'exit_code': exit_code,
            'duration_ms': duration_ms,
            'stdout_tail': stdout_tail,
            'stderr_tail': stderr_tail,
        })

    snap = workspace_fingerprint(cfg)
    passed_names = {r['name'] for r in results if r['passed']}
    required_covered = all(req in passed_names for req in required_names)
    status = 'passed' if all_passed else ('timeout' if any_timeout else 'failed')
    evidence: dict[str, object] = {
        'version': 1,
        'task': task_dir,
        'status': status,
        'passed': all_passed,
        'required_covered': required_covered,
        'timestamp': _now_iso(),
        'head': snap['head'],
        'fingerprint': snap['fingerprint'],
        'dirty_files': snap['dirty_files'],
        'results': results,
    }
    evidence_path = folder / 'verify.json'
    if evidence_path.exists() and is_link(evidence_path.lstat()):
        raise ValueError(f'拒绝写入符号链接：{evidence_path}')
    atomic_replace(
        evidence_path,
        (json.dumps(evidence, ensure_ascii=False, indent=2) + '\n').encode('utf-8'),
    )
    return dict(evidence, evidence_path=str(evidence_path))


def _resolve_ci_provider(cfg: Config, ci: dict[str, object]) -> str:
    provider = str(ci['provider'])
    if provider in ('github', 'command'):
        return provider
    proc = _git(cfg.project, 'remote', 'get-url', 'origin')
    remote_url = proc.stdout.strip().lower() if proc.returncode == 0 else ''
    if 'github.com' in remote_url:
        return 'github'
    if ci.get('command'):
        return 'command'
    raise ValueError('无法自动识别 CI 平台（origin 非 GitHub 且未配置 verify.ci.command）')


def _gh_failed_log(project: Path, run_id: object) -> str:
    proc = subprocess.run(
        ['gh', 'run', 'view', str(run_id), '--log-failed'],
        cwd=project, capture_output=True, text=True, timeout=30,
    )
    return _tail(proc.stdout or proc.stderr)


def run_verify_ci(cfg: Config, *, folder: Path | None = None, task_name: str | None = None,
                  ref: str | None = None, pr: str | None = None, dry_run: bool = False) -> dict[str, object]:
    """在推送/PR/Tag 后等待精确提交 SHA 的远端 CI 结果并按需落盘 verify-ci.json。"""
    ci: dict[str, object] = cfg.verify['ci']  # type: ignore[assignment]
    if not (cfg.project / '.git').exists():
        raise ValueError('CI 验证仅支持 Git 仓库')
    target_ref = ref or 'HEAD'
    rev = _git(cfg.project, 'rev-parse', target_ref)
    if rev.returncode != 0:
        raise ValueError(f'无法解析提交引用 {target_ref}：{rev.stderr.strip()}')
    commit = rev.stdout.strip()
    provider = _resolve_ci_provider(cfg, ci)
    timeout_sec = float(ci['timeoutSeconds'])
    grace_sec = float(ci['startupGraceSeconds'])

    if dry_run:
        return {
            'task': task_name,
            'status': 'dry_run',
            'provider': provider,
            'commit': commit,
            'ref': ref,
            'pr': pr,
            'mode': ci['mode'],
            'timeoutSeconds': timeout_sec,
            'startupGraceSeconds': grace_sec,
            'onFailure': ci['onFailure'],
            'maxFixRounds': ci['maxFixRounds'],
            'command': ci['command'] if provider == 'command' else None,
        }

    started = time.monotonic()
    evidence: dict[str, object]
    if provider == 'command':
        cmd = str(ci['command'])
        env = dict(os.environ, FERNFLOW_CI_SHA=commit, FERNFLOW_CI_REF=ref or '', FERNFLOW_CI_PR=pr or '')
        try:
            proc = subprocess.run(
                cmd, shell=True, cwd=cfg.project, env=env,
                capture_output=True, text=True, timeout=timeout_sec,
            )
            passed = proc.returncode == 0
            evidence = {
                'version': 1,
                'task': task_name,
                'provider': 'command',
                'commit': commit,
                'ref': ref,
                'pr': pr,
                'status': 'passed' if passed else 'failed',
                'passed': passed,
                'exit_code': proc.returncode,
                'duration_ms': int((time.monotonic() - started) * 1000),
                'timestamp': _now_iso(),
                'stdout_tail': _tail(proc.stdout),
                'stderr_tail': _tail(proc.stderr),
                'onFailure': ci['onFailure'],
                'maxFixRounds': ci['maxFixRounds'],
            }
        except subprocess.TimeoutExpired as exc:
            out = exc.stdout.decode('utf-8', 'replace') if isinstance(exc.stdout, bytes) else (exc.stdout or '')
            err = exc.stderr.decode('utf-8', 'replace') if isinstance(exc.stderr, bytes) else (exc.stderr or '')
            evidence = {
                'version': 1,
                'task': task_name,
                'provider': 'command',
                'commit': commit,
                'ref': ref,
                'pr': pr,
                'status': 'timeout',
                'passed': False,
                'exit_code': None,
                'duration_ms': int((time.monotonic() - started) * 1000),
                'timestamp': _now_iso(),
                'stdout_tail': _tail(out),
                'stderr_tail': _tail(err),
                'onFailure': ci['onFailure'],
                'maxFixRounds': ci['maxFixRounds'],
            }
    else:
        poll_interval = float(os.environ.get('FERNFLOW_CI_POLL_INTERVAL', '5'))
        poll_interval = max(0.05, poll_interval)
        runs: list[dict[str, object]] = []
        status = 'timeout'
        passed = False
        warning: str | None = None
        while True:
            elapsed = time.monotonic() - started
            list_cmd = [
                'gh', 'run', 'list', '--commit', commit, '--limit', '20',
                '--json', 'databaseId,name,status,conclusion,url,workflowName',
            ]
            proc = subprocess.run(list_cmd, cwd=cfg.project, capture_output=True, text=True, timeout=30)
            if proc.returncode != 0:
                raise ValueError(f'查询 GitHub Actions 状态失败：{proc.stderr.strip() or proc.stdout.strip()}')
            try:
                runs = json.loads(proc.stdout or '[]')
            except ValueError as exc:
                raise ValueError(f'无法解析 gh run list 输出：{exc}') from exc

            if not runs:
                if elapsed >= grace_sec:
                    status = 'no_runs'
                    passed = True
                    warning = f'宽限期 {grace_sec}s 内未发现 commit {commit[:8]} 触发的 GitHub Actions 运行'
                    break
            else:
                if any(r.get('status') == 'waiting' for r in runs):
                    status = 'waiting_approval'
                    passed = False
                    warning = '存在等待人工审批（waiting）的 workflow，已停止轮询'
                    break
                if all(r.get('status') == 'completed' for r in runs):
                    ok_conclusions = {'success', 'neutral', 'skipped'}
                    failed_runs = [r for r in runs if r.get('conclusion') not in ok_conclusions]
                    if not failed_runs:
                        status = 'passed'
                        passed = True
                    else:
                        status = 'failed'
                        passed = False
                        for item in failed_runs:
                            item['failed_log_tail'] = _gh_failed_log(cfg.project, item.get('databaseId'))
                    break
            if elapsed >= timeout_sec:
                status = 'timeout'
                passed = False
                warning = f'等待 CI 超过 {timeout_sec}s 超时'
                break
            time.sleep(min(poll_interval, max(0.05, timeout_sec - elapsed)))

        evidence = {
            'version': 1,
            'task': task_name,
            'provider': 'github',
            'commit': commit,
            'ref': ref,
            'pr': pr,
            'status': status,
            'passed': passed,
            'runs': runs,
            'warning': warning,
            'duration_ms': int((time.monotonic() - started) * 1000),
            'timestamp': _now_iso(),
            'onFailure': ci['onFailure'],
            'maxFixRounds': ci['maxFixRounds'],
        }

    if folder is not None:
        evidence_path = folder / 'verify-ci.json'
        if evidence_path.exists() and is_link(evidence_path.lstat()):
            raise ValueError(f'拒绝写入符号链接：{evidence_path}')
        atomic_replace(
            evidence_path,
            (json.dumps(evidence, ensure_ascii=False, indent=2) + '\n').encode('utf-8'),
        )
        evidence['evidence_path'] = str(evidence_path)
    return evidence


def check_verify_gate(cfg: Config, folder: Path, *, waive_reason: str | None = None) -> dict[str, object] | None:
    """验收完成门禁：校验 verify.json（及 required CI）是否存在、通过且未因后续代码改动过期。"""
    gate_enabled = bool(cfg.verify['gate'])
    ci_required = cfg.verify['ci']['mode'] == 'required'  # type: ignore[index]
    if not gate_enabled and not ci_required:
        return None
    if waive_reason is not None:
        reason = waive_reason.strip()
        if not reason:
            raise ValueError('--waive-verify 必须提供非空豁免原因')
        return {'waived': True, 'reason': reason, 'timestamp': _now_iso()}

    if gate_enabled:
        path = folder / 'verify.json'
        if not path.exists():
            raise ValueError('项目已启用验证门禁，请先运行 task verify 通过后再标为 completed（获准豁免可用 --waive-verify）')
        info = path.lstat()
        if is_link(info) or not stat.S_ISREG(info.st_mode):
            raise ValueError(f'验证证据文件无效：{path}')
        try:
            data = load_strict_json(path.read_text(encoding='utf-8'))
        except ValueError as exc:
            raise ValueError(f'验证证据解析失败：{exc}') from exc
        if not isinstance(data, dict) or not data.get('passed'):
            raise ValueError('最近一次 task verify 未通过，请修复后重跑 task verify')
        required_names = [k for k, spec in cfg.verify['commands'].items() if spec['required']]  # type: ignore[union-attr]
        passed_names = {
            r.get('name') for r in data.get('results', [])
            if isinstance(r, dict) and r.get('passed') is True
        }
        missing = [req for req in required_names if req not in passed_names]
        if missing:
            raise ValueError(f'验证证据缺少必跑命令：{", ".join(missing)}，请运行 task verify')
        current = workspace_fingerprint(cfg)
        if data.get('fingerprint') != current['fingerprint']:
            raise ValueError('验证证据已过期：自上次 task verify 通过后业务代码已发生改动，请重新运行 task verify')

    if ci_required:
        ci_path = folder / 'verify-ci.json'
        if not ci_path.exists():
            raise ValueError('项目已启用 verify.ci.mode=required，请先运行 task verify --ci 通过后再标为 completed')
        info = ci_path.lstat()
        if is_link(info) or not stat.S_ISREG(info.st_mode):
            raise ValueError(f'CI 验证证据文件无效：{ci_path}')
        data = load_strict_json(ci_path.read_text(encoding='utf-8'))
        if not isinstance(data, dict) or not data.get('passed'):
            raise ValueError('最近一次 task verify --ci 未通过，不能标记为 completed')
        if (cfg.project / '.git').exists():
            head_proc = _git(cfg.project, 'rev-parse', 'HEAD')
            head = head_proc.stdout.strip() if head_proc.returncode == 0 else None
            if head and data.get('commit') != head:
                raise ValueError('CI 验证证据已过期：当前 HEAD 与已验证 commit 不一致，请推送后重跑 task verify --ci')
    return None
