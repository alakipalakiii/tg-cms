"""Controlled reconciliation for same-version deployment identity drift.

Only updates publisher-state/published-static-state.json deployment_id after
fresh read-only Cloudflare evidence confirms the persisted STATIC version is
still the sole 100-percent live deployment version under a new deployment ID.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

CONTRACT = "MAHOON_SAME_VERSION_BASELINE_EVIDENCE_V1"
STATE_PATH = "publisher-state/published-static-state.json"
DEFAULT_WORKER = "mahoon-art-magazine"
API_ROOT = "https://api.cloudflare.com/client/v4"
EVIDENCE_KEYS = frozenset({
    "contract", "worker", "persisted_state_sha256", "persisted_deployment_id",
    "persisted_current_version", "live_deployment_id", "live_version_allocation",
    "worker_identity_status", "domain_mapping_status", "active_deployment_status",
})


class RecoveryBlocked(Exception):
    """Fail-closed recovery error with a stable, non-secret message."""


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _valid_sha256(value: object) -> bool:
    return isinstance(value, str) and len(value) == 64 and all(c in "0123456789abcdef" for c in value)


def _opaque(value: object, label: str) -> str:
    if (not isinstance(value, str) or not value
            or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in value)):
        raise RecoveryBlocked(f"{label}_INVALID")
    return value


def _validate_state(raw: bytes) -> dict:
    try:
        state = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RecoveryBlocked("PERSISTED_STATE_INVALID") from exc
    if (not isinstance(state, dict) or state.get("current_version_type") != "STATIC"
            or not isinstance(state.get("current_version"), str) or not state["current_version"]
            or not isinstance(state.get("deployment_id"), str) or not state["deployment_id"]):
        raise RecoveryBlocked("PERSISTED_STATE_INVALID")
    return state


def _strict_allocation(value: object, expected_version: str) -> dict:
    if not isinstance(value, dict) or not value:
        raise RecoveryBlocked("LIVE_ALLOCATION_INVALID")
    allocation = {}
    for version, percentage in value.items():
        if (not isinstance(version, str) or not version or version in allocation
                or not isinstance(percentage, int) or isinstance(percentage, bool)
                or not 0 <= percentage <= 100):
            raise RecoveryBlocked("LIVE_ALLOCATION_INVALID")
        allocation[version] = percentage
    if (allocation.get(expected_version) != 100 or sum(allocation.values()) != 100
            or sum(1 for p in allocation.values() if p > 0) != 1):
        raise RecoveryBlocked("LIVE_VERSION_ALLOCATION_DRIFT")
    return allocation


def _deployment_allocation(deployment: object, expected_version: str) -> dict:
    if not isinstance(deployment, dict):
        raise RecoveryBlocked("ACTIVE_DEPLOYMENT_INVALID")
    versions = deployment.get("versions")
    if not isinstance(versions, list) or not versions:
        raise RecoveryBlocked("LIVE_ALLOCATION_INVALID")
    allocation = {}
    for row in versions:
        if (not isinstance(row, dict) or not isinstance(row.get("version_id"), str)
                or not row["version_id"] or row["version_id"] in allocation
                or not isinstance(row.get("percentage"), int) or isinstance(row["percentage"], bool)
                or not 0 <= row["percentage"] <= 100):
            raise RecoveryBlocked("LIVE_ALLOCATION_INVALID")
        allocation[row["version_id"]] = row["percentage"]
    return _strict_allocation(allocation, expected_version)


def _default_get_json(token: str):
    def get(url: str):
        request = Request(url, headers={"Authorization": "Bearer " + token}, method="GET")
        try:
            with urlopen(request, timeout=30) as response:
                value = json.load(response)
        except (HTTPError, URLError, TimeoutError, OSError, ValueError):
            raise RecoveryBlocked("CLOUDFLARE_READ_FAILED") from None
        if not isinstance(value, dict) or value.get("success") is not True:
            raise RecoveryBlocked("CLOUDFLARE_RESPONSE_INVALID")
        return value
    return get


def _cf_result(get_json, path: str):
    response = get_json(API_ROOT + path)
    if not isinstance(response, dict) or response.get("success") is not True:
        raise RecoveryBlocked("CLOUDFLARE_RESPONSE_INVALID")
    return response.get("result")


def read_evidence(repository: str | Path, worker: str, hostname: str, account: str,
                  token: str = "", *, get_json=None) -> dict:
    if not worker or not hostname or not re.fullmatch(r"[0-9a-fA-F]{32}", account or ""):
        raise RecoveryBlocked("CLOUDFLARE_CONFIGURATION_MISSING")
    if get_json is None:
        if not token:
            raise RecoveryBlocked("READ_TOKEN_MISSING")
        get_json = _default_get_json(token)
    raw = (Path(repository).resolve() / STATE_PATH).read_bytes()
    state = _validate_state(raw)
    scripts = _cf_result(get_json, f"/accounts/{account}/workers/scripts")
    if not isinstance(scripts, list) or not any(
            isinstance(row, dict) and row.get("id") == worker for row in scripts):
        raise RecoveryBlocked("WORKER_IDENTITY_MISMATCH")
    domains = _cf_result(
        get_json,
        f"/accounts/{account}/workers/domains?{urlencode({'hostname': hostname, 'environment': 'production'})}",
    )
    if not isinstance(domains, list) or not any(
            isinstance(row, dict) and row.get("hostname") == hostname
            and row.get("service") == worker and row.get("environment") == "production"
            for row in domains):
        raise RecoveryBlocked("DOMAIN_MAPPING_MISMATCH")
    deployments = _cf_result(
        get_json,
        f"/accounts/{account}/workers/scripts/{worker}/deployments?per_page=1",
    )
    rows = deployments.get("deployments") if isinstance(deployments, dict) else None
    if not isinstance(rows, list) or not rows or not isinstance(rows[0], dict):
        raise RecoveryBlocked("ACTIVE_DEPLOYMENT_UNAVAILABLE")
    live = rows[0]
    live_id = _opaque(live.get("id"), "LIVE_DEPLOYMENT_ID")
    allocation = _deployment_allocation(live, state["current_version"])
    if live_id == state["deployment_id"]:
        raise RecoveryBlocked("BASELINE_NOT_DRIFTED")
    return {
        "contract": CONTRACT,
        "worker": worker,
        "persisted_state_sha256": _sha256(raw),
        "persisted_deployment_id": state["deployment_id"],
        "persisted_current_version": state["current_version"],
        "live_deployment_id": live_id,
        "live_version_allocation": allocation,
        "worker_identity_status": "PASS",
        "domain_mapping_status": "PASS",
        "active_deployment_status": "PASS",
    }


def validate_evidence(evidence: object, worker: str, expected_old: str,
                      expected_live: str, expected_version: str) -> dict:
    if not isinstance(evidence, dict) or set(evidence) != EVIDENCE_KEYS:
        raise RecoveryBlocked("EVIDENCE_MALFORMED")
    if (evidence.get("contract") != CONTRACT or evidence.get("worker") != worker
            or not _valid_sha256(evidence.get("persisted_state_sha256"))
            or evidence.get("worker_identity_status") != "PASS"
            or evidence.get("domain_mapping_status") != "PASS"
            or evidence.get("active_deployment_status") != "PASS"):
        raise RecoveryBlocked("EVIDENCE_MALFORMED")
    old = _opaque(expected_old, "EXPECTED_OLD_DEPLOYMENT_ID")
    live = _opaque(expected_live, "EXPECTED_LIVE_DEPLOYMENT_ID")
    version = _opaque(expected_version, "EXPECTED_CURRENT_VERSION")
    if (evidence.get("persisted_deployment_id") != old
            or evidence.get("live_deployment_id") != live
            or evidence.get("persisted_current_version") != version
            or old == live):
        raise RecoveryBlocked("EVIDENCE_IDENTITY_MISMATCH")
    allocation = _strict_allocation(evidence.get("live_version_allocation"), version)
    if allocation != evidence["live_version_allocation"]:
        raise RecoveryBlocked("EVIDENCE_MALFORMED")
    return allocation


def _git_bytes(root: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    result = subprocess.run(["git", *args], cwd=root, check=False, capture_output=True)
    if check and result.returncode:
        raise RecoveryBlocked("GIT_OPERATION_FAILED")
    return result


def _git_text(root: Path, *args: str, check: bool = True) -> str:
    result = _git_bytes(root, *args, check=check)
    if check:
        return result.stdout.decode("utf-8", errors="strict").strip()
    return result.stdout.decode("utf-8", errors="replace").strip()


def _remote_head(root: Path, remote: str, branch: str) -> str:
    rows = [line.split() for line in _git_text(root, "ls-remote", "--heads", remote,
                                               f"refs/heads/{branch}").splitlines() if line.strip()]
    if len(rows) != 1 or len(rows[0]) != 2 or rows[0][1] != f"refs/heads/{branch}":
        raise RecoveryBlocked("REMOTE_HEAD_INVALID")
    return rows[0][0]


def apply_reconciliation(repository: str | Path, evidence: dict, worker: str,
                         expected_old: str, expected_live: str, expected_version: str,
                         remote: str = "origin", branch: str = "main") -> dict:
    validate_evidence(evidence, worker, expected_old, expected_live, expected_version)
    root = Path(repository).resolve()
    if Path(_git_text(root, "rev-parse", "--show-toplevel")).resolve() != root:
        raise RecoveryBlocked("REPOSITORY_ROOT_MISMATCH")
    if _git_text(root, "branch", "--show-current") != branch:
        raise RecoveryBlocked("BRANCH_MISMATCH")
    if _git_text(root, "diff", "--cached", "--name-only"):
        raise RecoveryBlocked("STAGED_CHANGES_PRESENT")
    head = _git_text(root, "rev-parse", "HEAD")
    if _remote_head(root, remote, branch) != head:
        raise RecoveryBlocked("REMOTE_HEAD_MOVED")
    raw = (root / STATE_PATH).read_bytes()
    if _sha256(raw) != evidence["persisted_state_sha256"]:
        raise RecoveryBlocked("PERSISTED_STATE_BYTES_CHANGED")
    state = _validate_state(raw)
    if (state["deployment_id"] != expected_old
            or state["current_version"] != expected_version):
        raise RecoveryBlocked("PERSISTED_STATE_IDENTITY_MISMATCH")
    if _git_bytes(root, "show", f"HEAD:{STATE_PATH}").stdout != raw:
        raise RecoveryBlocked("WORKTREE_STATE_DIFFERS_FROM_HEAD")
    old_token = f'"deployment_id": "{expected_old}"'.encode("utf-8")
    new_token = f'"deployment_id": "{expected_live}"'.encode("utf-8")
    if raw.count(old_token) != 1:
        raise RecoveryBlocked("DEPLOYMENT_ID_FIELD_NOT_UNIQUE")
    updated = raw.replace(old_token, new_token, 1)
    expected_state = dict(state)
    expected_state["deployment_id"] = expected_live
    if _validate_state(updated) != expected_state:
        raise RecoveryBlocked("STATE_TRANSFORMATION_INVALID")
    path = root / STATE_PATH
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".mahoon-baseline-", delete=False) as staged_file:
        temp = Path(staged_file.name)
        staged_file.write(updated)
        staged_file.flush()
        os.fsync(staged_file.fileno())
    os.replace(temp, path)
    _git_bytes(root, "add", "--", STATE_PATH)
    staged = {line.strip() for line in _git_text(root, "diff", "--cached", "--name-only").splitlines() if line.strip()}
    if staged != {STATE_PATH}:
        raise RecoveryBlocked("STAGED_PATH_SCOPE_MISMATCH")
    _git_bytes(root, "diff", "--cached", "--check")
    _git_bytes(root, "-c", "user.name=github-actions[bot]", "-c",
               "user.email=41898282+github-actions[bot]@users.noreply.github.com",
               "commit", "-m", "chore: reconcile verified MAHOON same-version deployment baseline")
    commit = _git_text(root, "rev-parse", "HEAD")
    parent = _git_text(root, "rev-list", "--parents", "-n", "1", commit).split()
    changed = {line.strip() for line in _git_text(root, "diff-tree", "--no-commit-id",
                                                   "--name-only", "-r", commit).splitlines() if line.strip()}
    if parent != [commit, head] or changed != {STATE_PATH}:
        raise RecoveryBlocked("COMMIT_SCOPE_MISMATCH")
    if _git_bytes(root, "show", f"{commit}:{STATE_PATH}").stdout != updated:
        raise RecoveryBlocked("COMMITTED_STATE_BYTES_MISMATCH")
    push = _git_bytes(root, "push", remote, f"{commit}:refs/heads/{branch}", check=False)
    _git_bytes(root, "fetch", "--no-tags", "--quiet", remote, f"refs/heads/{branch}")
    remote_after = _git_text(root, "rev-parse", "FETCH_HEAD")
    if remote_after != commit:
        raise RecoveryBlocked("REMOTE_READBACK_MISMATCH")
    if _remote_head(root, remote, branch) != commit:
        raise RecoveryBlocked("REMOTE_HEAD_READBACK_MISMATCH")
    return {
        "status": "RECONCILED",
        "worker": worker,
        "old_deployment_id": expected_old,
        "new_deployment_id": expected_live,
        "current_version": expected_version,
        "state_sha256_before": _sha256(raw),
        "state_sha256_after": _sha256(updated),
        "changed_files": [STATE_PATH],
        "commit": commit,
        "remote_head": remote_after,
        "push_returncode": push.returncode,
    }


def _write_output(value: object, output: str | None) -> None:
    text = json.dumps(value, sort_keys=True, indent=2) + "\n"
    if output:
        Path(output).write_text(text, encoding="utf-8")
    sys.stdout.write(text)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    read = commands.add_parser("read-evidence")
    read.add_argument("--repository", required=True)
    read.add_argument("--worker", default=DEFAULT_WORKER)
    read.add_argument("--hostname", required=True)
    read.add_argument("--account", required=True)
    read.add_argument("--output")
    apply = commands.add_parser("apply")
    apply.add_argument("--repository", required=True)
    apply.add_argument("--worker", default=DEFAULT_WORKER)
    apply.add_argument("--evidence", required=True)
    apply.add_argument("--expected-old-deployment-id", required=True)
    apply.add_argument("--expected-live-deployment-id", required=True)
    apply.add_argument("--expected-current-version", required=True)
    apply.add_argument("--remote", default="origin")
    apply.add_argument("--branch", default="main")
    apply.add_argument("--output")
    args = parser.parse_args(argv)
    try:
        if args.command == "read-evidence":
            output = read_evidence(args.repository, args.worker, args.hostname, args.account,
                                   os.environ.get("CLOUDFLARE_API_TOKEN", ""))
        else:
            try:
                evidence = json.loads(Path(args.evidence).read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise RecoveryBlocked("EVIDENCE_UNREADABLE") from exc
            output = apply_reconciliation(
                args.repository, evidence, args.worker,
                args.expected_old_deployment_id, args.expected_live_deployment_id,
                args.expected_current_version, args.remote, args.branch,
            )
        _write_output(output, args.output)
        return 0
    except RecoveryBlocked as exc:
        sys.stderr.write(str(exc) + "\n")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
