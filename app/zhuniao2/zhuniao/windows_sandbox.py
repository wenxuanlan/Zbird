"""DSH 0.2.1-rc.2 runner argv adapter, NOT an enabled sandbox backend.

Deployment must independently package Node, dsh-sandbox-windows-acl and its locked
native dependencies outside Low-labelled workspaces. workspace-write materializes
standing ACL/Low grants; actual activation needs explicit deployment authorization
and Windows escape tests. No subprocess or ACL operations occur in this module.
"""
from pathlib import PureWindowsPath
from dataclasses import dataclass
import subprocess

from . import work_grants


@dataclass(frozen=True)
class RunnerConfig:
    node: str
    runner: str
    temp: str


_CONFIG = None
_VERIFIED = None
_EVIDENCE = ''


def configure(*, node: str, runner: str, temp: str, actor: str) -> RunnerConfig:
    """Trusted deployment only. Configuration never enables execution."""
    runner_argv(node, runner, workspace=work_grants.snapshot().workspace, temp=temp,
                mode='workspace-write', command=['validation-only'])
    global _CONFIG, _VERIFIED, _EVIDENCE
    with work_grants._LOCK:
        work_grants.select(work_grants.snapshot().mode, actor=actor)
        _CONFIG = RunnerConfig(node, runner, temp)
        _VERIFIED = None
        _EVIDENCE = ''
        return _CONFIG


def attest_verified(config: RunnerConfig, *, actor: str, evidence: str) -> None:
    """Trusted deployment after independent Windows acceptance, never model/API args.

    evidence identifies external acceptance evidence; this function does not test OS
    enforcement. A path existing or a fake test is not verification.
    """
    if not isinstance(evidence, str) or not evidence.strip():
        raise ValueError('Windows acceptance evidence required')
    global _VERIFIED, _EVIDENCE
    with work_grants._LOCK:
        if config is not _CONFIG or config is None:
            raise ValueError('configuration changed')
        work_grants.select(work_grants.snapshot().mode, actor=actor)
        _VERIFIED = config
        _EVIDENCE = evidence


def backend_status() -> dict:
    with work_grants._LOCK:
        ready = _CONFIG is not None and _VERIFIED is _CONFIG
        return {'restricted_commands_available': ready, 'verification_source': 'trusted-deployment-attestation' if ready else 'none',
                'restricted_backend_state': 'verified' if ready else 'configured-unverified' if _CONFIG else 'not-configured'}


def command_line(selection, command: list[str]) -> str:
    """Called inside the policy admission lock; never falls back to full access."""
    work_grants.require(selection, command=True)
    if selection.mode == 'danger-full-access':
        return subprocess.list2cmdline(command)
    config = _CONFIG
    return subprocess.list2cmdline(runner_argv(config.node, config.runner,
        workspace=selection.workspace, temp=config.temp, mode=selection.mode, command=command))


def runner_argv(node: str, runner: str, *, workspace: str, temp: str,
                mode: str, command: list[str]) -> list[str]:
    if mode not in ('read-only', 'workspace-write'):
        raise ValueError('restricted mode required')
    for value in (node, runner, workspace, temp):
        if not isinstance(value, str) or not PureWindowsPath(value).is_absolute() or '\x00' in value:
            raise ValueError('absolute Windows paths required')
        if any(part.lower().endswith('.asar') for part in PureWindowsPath(value).parts):
            raise ValueError('runner must be independently packaged outside ASAR')
    root, temporary = PureWindowsPath(workspace), PureWindowsPath(temp)
    if mode == 'workspace-write' and (root == temporary or root in temporary.parents or temporary in root.parents):
        raise ValueError('workspace and private temp root must not overlap')
    if not isinstance(command, list) or not command or any(not isinstance(v, str) or '\x00' in v for v in command) or not command[0]:
        raise ValueError('nonempty command argv required')
    return [node, runner, '--workspace', workspace, '--temp', temp, '--mode', mode, '--', *command]
