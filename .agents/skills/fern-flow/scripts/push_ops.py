"""FernFlow 分支推送策略判定与安全一键推送（绝不执行强推、推标签或删远端分支）。"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

from config import Config
from repos import glob_match, resolve_repo_input


def _git_raw(root: Path, *args: str) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        ['git', '--no-optional-locks', *args],
        cwd=root, capture_output=True, stdin=subprocess.DEVNULL,
    )


def _git_stdout(root: Path, *args: str) -> str | None:
    proc = _git_raw(root, *args)
    if proc.returncode != 0:
        return None
    return os.fsdecode(proc.stdout).strip()


def _detect_default_branch(repo_root: Path, remote: str) -> str | None:
    """读取 refs/remotes/<remote>/HEAD 识别远端默认分支名。"""
    ref = _git_stdout(repo_root, 'symbolic-ref', '--quiet', '--short', f'refs/remotes/{remote}/HEAD')
    if not ref:
        return None
    prefix = f'{remote}/'
    return ref[len(prefix):] if ref.startswith(prefix) else ref


def _match_protection(branch: str, patterns: list[str], default_branch: str | None) -> str | None:
    """检查当前分支是否命中受保护规则或远端默认分支；返回命中规则名。"""
    for pat in patterns:
        if branch == pat or glob_match(branch, pat):
            return pat
    if default_branch and branch == default_branch:
        return f'default_branch:{default_branch}'
    return None


def _resolve_target_repo(cfg: Config, repo_arg: str | None) -> tuple[Path, str]:
    if repo_arg is None:
        return cfg.project, '.'
    entry = resolve_repo_input(cfg.project, repo_arg)
    rel = entry.get('path')
    if not rel:
        raise ValueError(f'无法推送纯远端地址，请指定本地仓库路径：{repo_arg}')
    target = cfg.project if rel == '.' else (cfg.project / rel).resolve()
    return target, rel


def run_push(cfg: Config, *, repo: str | None = None, remote: str | None = None,
             dry_run: bool = False, override: bool | None = None) -> dict:
    """按 push 配置判定当前分支是否允许自动推送：允许则直接安全推送，否则返回明确指引。"""
    if any(key in os.environ for key in ('GIT_DIR', 'GIT_WORK_TREE', 'GIT_INDEX_FILE')):
        raise ValueError('Git 目录或索引被覆盖，无法确认推送边界')

    push_cfg = cfg.push
    mode = str(push_cfg.get('mode', 'feature-only'))
    protected_patterns = [str(p) for p in push_cfg.get('protectedBranches', ['main', 'master'])]  # type: ignore[union-attr]
    set_upstream = bool(push_cfg.get('setUpstream', True))
    target_remote = (remote.strip() if isinstance(remote, str) and remote.strip()
                     else str(push_cfg.get('remote', 'origin')))
    if any(ch.isspace() for ch in target_remote) or target_remote.startswith('-'):
        raise ValueError(f'无效的远端名称：{target_remote}')

    repo_root, repo_rel = _resolve_target_repo(cfg, repo)
    toplevel = _git_stdout(repo_root, 'rev-parse', '--show-toplevel')
    if not toplevel or Path(toplevel).resolve() != repo_root.resolve():
        raise ValueError(f'目标路径不是 Git 仓库根：{repo_root}')

    head_sha = _git_stdout(repo_root, 'rev-parse', '--verify', 'HEAD')
    if not head_sha:
        raise ValueError('当前仓库尚无提交记录，无法推送')

    branch = _git_stdout(repo_root, 'symbolic-ref', '--quiet', '--short', 'HEAD')
    source = 'override' if override is not None else cfg.sources.get('push.mode', 'default')
    base_payload: dict[str, object] = {
        'repo': repo_rel,
        'repo_root': str(repo_root),
        'remote': target_remote,
        'branch': branch,
        'commit': head_sha,
        'mode': mode,
        'source': source,
    }

    if override is False:
        return dict(
            base_payload,
            status='disabled',
            reason='override_no_push',
            next_action='keep_local',
            message='已通过 --no-push 关闭本次推送，保持本地提交。',
        )

    if override is None and mode == 'off':
        return dict(
            base_payload,
            status='disabled',
            reason='policy_off',
            next_action='keep_local_or_ask_user',
            message='当前配置 push.mode=off 已关闭自动推送；请保持本地交付或在用户明确授权后使用 --push 推送。',
        )

    if not branch:
        return dict(
            base_payload,
            status='blocked',
            reason='detached_head',
            protected_by='detached_head',
            next_action='checkout_branch',
            message='当前处于 detached HEAD 状态，未执行推送；请先切到具体分支再推送。',
        )

    remote_url = _git_stdout(repo_root, 'remote', 'get-url', target_remote)
    if not remote_url:
        return dict(
            base_payload,
            status='blocked',
            reason='no_remote',
            protected_by=None,
            next_action='configure_remote_or_keep_local',
            message=f'当前仓库未配置远端 {target_remote}，未执行推送；请配置远端或保持本地交付。',
        )

    default_branch = _detect_default_branch(repo_root, target_remote)
    protected_by = _match_protection(branch, protected_patterns, default_branch)
    if override is None and mode == 'feature-only' and protected_by is not None:
        return dict(
            base_payload,
            status='blocked',
            reason='protected_branch',
            protected_by=protected_by,
            next_action='keep_local_or_ask_user',
            message=(
                f'当前分支 {branch} 受保护（命中规则 {protected_by}），未自动推送；'
                '请保持本地交付、切到需求分支，或在用户明确授权后使用 --push 推送。'
            ),
        )

    upstream = _git_stdout(repo_root, 'rev-parse', '--abbrev-ref', '--symbolic-full-name', '@{u}')
    need_upstream = set_upstream and upstream != f'{target_remote}/{branch}'
    cmd = ['git', '--no-optional-locks', 'push']
    if need_upstream:
        cmd.append('-u')
    cmd.extend([target_remote, f'HEAD:refs/heads/{branch}'])

    if dry_run:
        return dict(
            base_payload,
            status='preview',
            upstream_set=need_upstream,
            command=cmd,
            next_action='run_without_dry_run',
            message=f'策略允许推送分支 {branch} 到 {target_remote}（dry-run 未执行实际推送）。',
        )

    proc = subprocess.run(cmd, cwd=repo_root, capture_output=True, stdin=subprocess.DEVNULL)
    output = (os.fsdecode(proc.stderr) + '\n' + os.fsdecode(proc.stdout)).strip()
    if proc.returncode != 0:
        if any(token in output.lower() for token in ('non-fast-forward', 'fetch first', '[rejected]')):
            raise ValueError(
                f'普通推送被远端拒绝（非 fast-forward，禁止自动强推），请先核对远端提交：{output}'
            )
        raise ValueError(f'git push 失败（{proc.returncode}）：{output}')

    up_to_date = 'everything up-to-date' in output.lower() and not need_upstream
    if up_to_date:
        return dict(
            base_payload,
            status='up_to_date',
            upstream_set=False,
            next_action='none',
            message=f'分支 {branch} 与远端 {target_remote}/{branch} 已同步，无需重复推送。',
        )

    return dict(
        base_payload,
        status='pushed',
        upstream_set=need_upstream,
        next_action='none',
        message=f'已将分支 {branch}（{head_sha[:7]}）安全推送到 {target_remote}。',
    )
