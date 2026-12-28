"""Repository-persisted, fail-closed guard for scheduled publishing."""

from __future__ import annotations

import argparse
import json
import os
import hashlib
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Mapping

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

CONTRACT = "MAHOON_SCHEDULED_PUBLISH_CIRCUIT_BREAKER_V1"
VALID_STATES = {"CLOSED", "OPEN"}
REQUIRED_KEYS = {
    "contract", "state", "reason", "failed_run_id", "failed_job",
    "head_sha", "updated_at",
}
PRETRANSACTION_RECOVERY_KIND = "PRETRANSACTION_TEST_FAILURE_RECOVERY_V1"
PRETRANSACTION_AUDIT_KEYS = {
    "recovery_kind", "incident_run", "fix_sha", "safety_test_run_id", "check_only_run_id",
}
AUTO_TICK_PROMOTION_WIRING_RECOVERY_KIND = "AUTO_TICK_PROMOTION_WIRING_RECOVERY_V1"
AUTO_TICK_PROMOTION_WIRING_AUDIT_KEYS = {
    "recovery_kind", "incident_run", "transaction_id", "candidate_version", "fix_sha",
    "promotion_resume_run_id", "production_pass",
}
A6_RECOVERY_KIND = "A6_VERIFIED_PRODUCTION_RECOVERY_V1"
A6_AUDIT_KEYS = {"recovery_kind", "incident_run", "fix_sha", "safety_test_run_id",
                 "check_only_run_id", "production_run_id", "transaction_id",
                 "candidate_version", "production_proof_sha256", "recovery_evidence_sha256"}
SUPERSEDED_ZERO_RECOVERY_KIND = "SUPERSEDED_ZERO_PERCENT_RECOVERY_V1"
SUPERSEDED_ZERO_AUDIT_KEYS = {
    "recovery_kind", "incident_run", "fix_sha", "transaction_id", "retired_revision",
    "journal_generation", "journal_sha256", "zero_percent_deployment_id",
    "baseline_version_id", "candidate_version_id", "retirement_receipt_sha256",
    "live_evidence_sha256",
}
RELEVANT_JOBS = (
    "build-and-zero-percent",
    "remote-proof",
    "promote-and-validate",
    "persist-state",
)


def _valid_state(value: object) -> bool:
    keys = set(value) if isinstance(value, dict) else set()
    return (
        isinstance(value, dict)
        and keys in (
            REQUIRED_KEYS,
            REQUIRED_KEYS | PRETRANSACTION_AUDIT_KEYS,
            REQUIRED_KEYS | AUTO_TICK_PROMOTION_WIRING_AUDIT_KEYS,
            REQUIRED_KEYS | A6_AUDIT_KEYS,
            REQUIRED_KEYS | SUPERSEDED_ZERO_AUDIT_KEYS,
        )
        and value.get("contract") == CONTRACT
        and value.get("state") in VALID_STATES
        and isinstance(value.get("updated_at"), str)
    )


def load_state(path: Path) -> dict | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    return value if _valid_state(value) else None


def _journal(path: Path) -> dict:
    try:
        from .transaction_journal import validate_journal
    except ImportError:
        from transaction_journal import validate_journal
    value = json.loads(path.read_text(encoding="utf-8"))
    validate_journal(value, "mahoon-art-magazine")
    return value


def preflight(path: Path, journal_path: Path | None = None) -> dict[str, object]:
    state = load_state(path)
    if state is None:
        return {"publish_allowed": False, "breaker_state": "INVALID"}
    allowed = state["state"] == "CLOSED"
    if journal_path is not None:
        try:
            journal = _journal(journal_path)
            allowed = allowed and journal["active"] is None and journal["pending"] is None
        except (OSError, ValueError, RuntimeError):
            allowed = False
    return {"publish_allowed": allowed, "breaker_state": state["state"]}


def a6_failure(results: Mapping[str, dict], journal_path: Path) -> str | None:
    # Job success alone cannot prove APPLIED, a passing seal, or durable completion.
    for name, result in results.items():
        if result.get("result") in {"failure", "cancelled"}:
            return name
    completed_publication = results.get("final-persistence", {}).get("result") == "success"
    for stage in ("pre-promotion-proof", "production-proof"):
        item = results.get(stage, {})
        outputs = item.get("outputs")
        if (completed_publication and item.get("result") != "success") or (
            item.get("result") == "success"
            and (not isinstance(outputs, dict) or outputs.get("proof_state") != "PASS")
        ):
            return stage
    for stage, recovered in (("upload-result-write", "upload-create-recovered-result"),
                             ("zero-percent-result-write", "zero-create-recovered-result"),
                             ("promote-result-write", "promote-create-recovered-result")):
        item = results.get(stage, {})
        if (item.get("result") == "success" and item.get("outputs", {}).get("result_state") != "APPLIED"
                and results.get(recovered, {}).get("outputs", {}).get("recovered") != "true"):
            return stage
    try:
        journal = _journal(journal_path)
    except (OSError, ValueError, RuntimeError):
        return "journal-invalid"
    if journal["active"] is not None or journal["pending"] is not None:
        return "journal-incomplete"
    from publisher.superseded_build import verified_retirement
    if results.get("build-validate", {}).get("outputs", {}).get("superseded") == "true":
        return None if verified_retirement(results, journal) else "superseded-retirement-unproven"
    if (results.get("admission", {}).get("outputs", {}).get("decision") in {"ADMITTED", "COALESCED"}
            and results.get("final-persistence", {}).get("result") != "success"):
        return "final-persistence"
    return None


def _verified_resume(tx, proof, persistence, references):
    # RESUME_ADMITTED reuses the original admission. Bind both runs to journaled receipts.
    if len(tx['execution_attempts']) != 1:
        return False
    source = tx['execution_attempts'][0]['run_id']
    producer = proof['producer']
    results = proof['payload']['operation_result_sha256s']
    if (persistence['producer']['workflow_run_id'] != producer['workflow_run_id']
            or persistence['payload']['operation_result_sha256s'] != results
            or results.get('rollback') or tx['build_bundle_sha256'] != proof['payload']['build_bundle_sha256']):
        return False
    for name in ('upload_version', 'deploy_zero_percent', 'promote'):
        op = tx['operations'][name]
        if len(op['attempts']) != 1 or op['result_state'] != 'APPLIED':
            return False
        attempt = op['attempts'][0]
        digest = results[name]
        if (attempt['evidence']['type'] != 'mutation_result_artifact'
                or attempt['evidence']['reference'] != digest):
            return False
        result = references[digest]
        payload = result['payload']
        expected = producer['workflow_run_id'] if name == 'promote' else source
        if (result['artifact_type'] != 'mutation_result' or result['transaction'] != proof['transaction']
                or result['producer']['workflow_run_id'] != expected
                or result['producer']['source_sha'] != producer['source_sha']
                or payload['operation_id'] != op['operation_id'] or payload['result_state'] != 'APPLIED'
                or payload['attempt_id'] != attempt['attempt_id']
                or payload['intent_artifact_sha256'] != attempt['intent_artifact_sha256']):
            return False
    return True


def a6_closed_state(state: dict, evidence: dict, repository: Path, *, authorized: bool) -> dict:
    """Close only against completed canonical A6 state and independently collected receipts."""
    if not _valid_state(state) or state["state"] != "OPEN" or not authorized:
        raise ValueError("A6 recovery requires authorized OPEN state")
    if (evidence.get("contract") != A6_RECOVERY_KIND
            or evidence.get("incident_run") != state["failed_run_id"]
            or evidence.get("failed_job") != state["failed_job"]):
        raise ValueError("A6 recovery incident mismatch")
    fix = evidence.get("fix_sha", "")
    if not re.fullmatch(r"[0-9a-f]{40}", fix):
        raise ValueError("A6 corrective source is invalid")
    for label in ("safety_test", "open_auto_tick"):
        run = evidence[label]
        if (run.get("head_sha") != fix
                or not str(run.get("id", "")).isdigit()):
            raise ValueError("A6 hosted recovery run is incomplete or has wrong source")
    tick = evidence["open_auto_tick"]
    unchanged = tick.get("decision") == "UNCHANGED" and tick.get("conclusion") == "success"
    changed_read_only = (tick.get("decision") == "CHANGED" and tick.get("conclusion") == "failure"
                         and tick.get("check_only_outcome") == "CHANGED_REVISION_DETECTED_CHECK_ONLY"
                         and tick.get("failed_jobs") == ["check-only"])
    if (evidence["safety_test"].get("conclusion") != "success"
            or tick.get("mode") != "AUTO_TICK" or not (unchanged or changed_read_only)
            or tick.get("mutation_jobs_executed") != []
            or tick.get("journal_unchanged") is not True
            or evidence.get("incident_media_regression") != "PASS"):
        raise ValueError("A6 OPEN idle path or media regression not proven")
    journal = _journal(repository / "publisher-state/production-transaction-journal.json")
    if journal["active"] is not None or journal["pending"] is not None:
        raise ValueError("A6 recovery has unfinished transactions")
    accepted = json.loads((repository / "publisher-state/published-static-state.json").read_text(encoding="utf-8"))
    published = json.loads((repository / "publisher-state/production-content-fingerprint.json").read_text(encoding="utf-8"))
    tx = next((x for x in reversed(journal["history"]) if x["state"] == "completed"), None)
    proof, persisted = evidence["production_proof"], evidence["persistence"]
    try:
        from . import artifact_contract as contracts
    except ImportError:
        import artifact_contract as contracts
    artifacts = evidence["sealed_artifacts"]
    references = {item["artifact_sha256"]: item for item in artifacts}
    for item in artifacts:
        contracts.validate_artifact(item, referenced_artifacts=references)
    if changed_read_only:
        revision = references[tick["revision_artifact_sha256"]]
        if (revision["artifact_type"] != "revision_resolution"
                or revision["producer"]["source_sha"] != fix
                or revision["producer"]["workflow_run_id"] != str(tick["id"])
                or revision["payload"]["decision"] != "CHANGED"
                or revision["payload"]["published_revision"] != published["published_content_revision"]
                or revision["payload"]["revision"] <= published["published_content_revision"]):
            raise ValueError("A6 changed CHECK_ONLY revision evidence mismatch")
    sealed_proof = references[proof["artifact_sha256"]]
    sealed_persistence = references[persisted["artifact_sha256"]]
    if (sealed_proof["artifact_type"] != "proof_evidence"
            or sealed_persistence["artifact_type"] != "final_persistence_payload"
            or sealed_persistence["transaction"] != sealed_proof["transaction"]
            or sealed_proof["payload"]["proof_state"] != proof["proof_state"]
            or sealed_proof["payload"]["candidate_identity"]["candidate_version_id"] != proof["candidate_version"]
            or sealed_proof["producer"]["workflow_run_id"] != str(proof["run_id"])
            or any(sealed_persistence["payload"][key] != persisted[key]
                   for key in ("state_commit_sha", "proof_evidence_sha256", "state_files"))):
        raise ValueError("A6 recovery sealed artifact mismatch")
    try:
        from .proof_recovery_runner import validate_proof
    except ImportError:
        from proof_recovery_runner import validate_proof
    validate_proof(sealed_proof, references[sealed_proof["payload"]["build_bundle_sha256"]],
                   {name: references[digest] for name, digest in sealed_proof["payload"]["operation_result_sha256s"].items() if digest},
                   referenced_artifacts=references)
    if (not tx or tx["content_revision"] != published["published_content_revision"]
            or tx["logical_transaction_id"] != evidence["transaction_id"]
            or tx["proof_evidence_sha256"] != proof["artifact_sha256"]
            or tx["state_commit_sha"] != persisted["state_commit_sha"]
            or persisted["proof_evidence_sha256"] != proof["artifact_sha256"]
            or proof["proof_state"] != "PASS" or persisted["status"] != "PERSISTED"
            or (str(proof["run_id"]) not in {x["run_id"] for x in tx["execution_attempts"]}
                and not _verified_resume(tx, sealed_proof, sealed_persistence, references))
            or evidence.get("artifact_lineage_verified") is not True):
        raise ValueError("A6 canonical production/proof/persistence lineage mismatch")
    for row in persisted["state_files"]:
        if row["path"] not in contracts.STATE_FILE_PATHS:
            raise ValueError("A6 recovery state path is not allowed")
        raw = (repository / row["path"]).read_bytes()
        if len(raw) != row["size_bytes"] or hashlib.sha256(raw).hexdigest() != row["sha256"]:
            raise ValueError("A6 persisted state differs from proof receipt")
    if len({row["path"] for row in persisted["state_files"]}) != 6:
        raise ValueError("A6 recovery requires exactly six persisted state files")
    live = evidence["live_website"]
    versions = live["versions"]
    if (not isinstance(versions, list) or not versions
            or any(not isinstance(v.get("version_id"), str) or not v["version_id"]
                   or type(v.get("percentage")) is not int or not 0 <= v["percentage"] <= 100 for v in versions)
            or len({v["version_id"] for v in versions}) != len(versions)):
        raise ValueError("A6 recovery live allocation is malformed")
    if (live["deployment_id"] != accepted["deployment_id"]
            or proof["candidate_version"] != accepted["current_version"]
            or {v["version_id"]: v["percentage"] for v in versions}.get(accepted["current_version"]) != 100
            or sum(v["percentage"] for v in versions) != 100):
        raise ValueError("A6 recovery live baseline drift")
    if journal["generation"] != evidence["journal_generation"]:
        raise ValueError("A6 recovery journal changed")
    return {"contract": CONTRACT, "state": "CLOSED",
            "reason": f"{A6_RECOVERY_KIND}: incident {state['failed_run_id']} regression resolved; completed sealed production, persistence and scheduled path verified",
            "failed_run_id": None, "failed_job": None, "head_sha": fix,
            "updated_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            "recovery_kind": A6_RECOVERY_KIND, "incident_run": state["failed_run_id"], "fix_sha": fix,
            "safety_test_run_id": str(evidence["safety_test"]["id"]),
            "check_only_run_id": str(evidence["open_auto_tick"]["id"]),
            "production_run_id": str(proof["run_id"]), "transaction_id": tx["logical_transaction_id"],
            "candidate_version": accepted["current_version"], "production_proof_sha256": proof["artifact_sha256"],
            "recovery_evidence_sha256": hashlib.sha256(json.dumps(evidence, sort_keys=True, separators=(",", ":")).encode()).hexdigest()}


def superseded_zero_percent_closed_state(
    state: dict,
    journal: Mapping[str, object],
    published: Mapping[str, object],
    receipt: Mapping[str, object],
    live_evidence: Mapping[str, object],
    *,
    transaction_id: str,
    expected_revision: int,
    incident_run: str,
    failed_job: str,
    fix_sha: str,
    authorized: bool,
    updated_at: str | None = None,
) -> dict:
    """Close OPEN only for the exact retired zero-percent candidate and fresh baseline readback."""
    if not _valid_state(state) or state.get("state") != "OPEN" or not authorized:
        raise ValueError("superseded zero-percent recovery requires authorized OPEN state")
    if (not isinstance(incident_run, str) or not incident_run.strip()
            or state.get("failed_run_id") != incident_run
            or not isinstance(failed_job, str) or not failed_job.strip()
            or state.get("failed_job") != failed_job):
        raise ValueError("superseded zero-percent recovery incident mismatch")
    if not isinstance(fix_sha, str) or not re.fullmatch(r"[0-9a-f]{40}", fix_sha):
        raise ValueError("superseded zero-percent corrective source is invalid")
    if not isinstance(transaction_id, str) or not re.fullmatch(r"[0-9a-f]{64}", transaction_id):
        raise ValueError("superseded zero-percent transaction identity is invalid")
    if type(expected_revision) is not int or expected_revision < 1:
        raise ValueError("superseded zero-percent revision is invalid")

    receipt_keys = {
        "status", "generation", "journal_sha256", "remote_head",
        "retired_transaction_id", "retired_revision", "observed_public_revision",
        "observed_changed_at", "build_bundle_sha256", "zero_percent_deployment_id",
        "baseline_version_id", "candidate_version_id",
    }
    if not isinstance(receipt, Mapping) or set(receipt) != receipt_keys:
        raise ValueError("superseded zero-percent retirement receipt is malformed")
    if (receipt["status"] != "RETIRED_BLOCKED"
            or receipt["retired_transaction_id"] != transaction_id
            or receipt["retired_revision"] != expected_revision
            or type(receipt["generation"]) is not int or receipt["generation"] < 1
            or not isinstance(receipt["journal_sha256"], str)
            or not re.fullmatch(r"[0-9a-f]{64}", receipt["journal_sha256"])
            or not isinstance(receipt["remote_head"], str)
            or not re.fullmatch(r"[0-9a-f]{40}", receipt["remote_head"])
            or type(receipt["observed_public_revision"]) is not int
            or receipt["observed_public_revision"] <= expected_revision
            or not isinstance(receipt["observed_changed_at"], str)
            or not receipt["observed_changed_at"].strip()
            or not isinstance(receipt["build_bundle_sha256"], str)
            or not re.fullmatch(r"[0-9a-f]{64}", receipt["build_bundle_sha256"])):
        raise ValueError("superseded zero-percent retirement receipt mismatch")
    for label in ("zero_percent_deployment_id", "baseline_version_id", "candidate_version_id"):
        if (not isinstance(receipt[label], str) or not receipt[label].strip()
                or receipt[label] != receipt[label].strip()):
            raise ValueError("superseded zero-percent retirement receipt identity is invalid")
    if receipt["baseline_version_id"] == receipt["candidate_version_id"]:
        raise ValueError("superseded zero-percent retirement baseline/candidate collide")

    try:
        from .transaction_journal import canonical_result_digest, journal_digest, validate_journal
    except ImportError:
        from transaction_journal import canonical_result_digest, journal_digest, validate_journal
    if not isinstance(journal, Mapping):
        raise ValueError("superseded zero-percent journal is malformed")
    validate_journal(dict(journal), "mahoon-art-magazine")
    if (journal["active"] is not None or journal["pending"] is not None
            or journal["generation"] != receipt["generation"]
            or journal_digest(dict(journal)) != receipt["journal_sha256"]
            or not journal["history"]):
        raise ValueError("superseded zero-percent journal is not idle at the retirement receipt")
    tx = journal["history"][-1]
    if (not isinstance(tx, Mapping)
            or tx["logical_transaction_id"] != transaction_id
            or tx["content_revision"] != expected_revision
            or tx["worker"] != "mahoon-art-magazine"
            or tx["state"] != "blocked"
            or tx["build_bundle_sha256"] != receipt["build_bundle_sha256"]
            or tx["proof_evidence_sha256"] is not None
            or tx["state_commit_sha"] is not None
            or tx["recovery_status"] != "NONE"):
        raise ValueError("superseded zero-percent journal history does not match the retired candidate")
    for name in ("upload_version", "deploy_zero_percent"):
        operation = tx["operations"].get(name, {})
        attempts = operation.get("attempts")
        if (operation.get("intent_state") != "RECORDED"
                or operation.get("result_state") != "APPLIED"
                or not isinstance(attempts, list) or len(attempts) != 1):
            raise ValueError("superseded zero-percent applied mutation evidence is incomplete")
        attempt = attempts[0]
        evidence = attempt.get("evidence")
        if (attempt.get("attempt_number") != 1
                or attempt.get("intent_state") != "RECORDED"
                or attempt.get("intent_artifact_sha256") is None
                or not isinstance(attempt.get("intent_artifact_sha256"), str)
                or not re.fullmatch(r"[0-9a-f]{64}", attempt["intent_artifact_sha256"])
                or attempt.get("result_state") != "APPLIED"
                or not isinstance(evidence, Mapping)
                or evidence.get("type") != "mutation_result_artifact"
                or not isinstance(evidence.get("reference"), str)
                or not re.fullmatch(r"[0-9a-f]{64}", evidence["reference"])
                or not isinstance(evidence.get("sha256"), str)
                or not re.fullmatch(r"[0-9a-f]{64}", evidence["sha256"])
                or attempt.get("result_digest") != canonical_result_digest("APPLIED", dict(evidence))):
            raise ValueError("superseded zero-percent mutation receipt lineage mismatch")
    for name in ("promote", "rollback"):
        operation = tx["operations"].get(name, {})
        if (operation.get("intent_state") != "NOT_STARTED"
                or operation.get("result_state") != "NOT_REPORTED"
                or operation.get("attempts") != []):
            raise ValueError("superseded zero-percent candidate has downstream mutation progress")

    if (not isinstance(published, Mapping)
            or published.get("current_version_type") != "STATIC"
            or published.get("current_version") != receipt["baseline_version_id"]):
        raise ValueError("published baseline does not match the stored production version")

    live_keys = {"worker", "public_revision", "changed_at", "live_deployment"}
    if not isinstance(live_evidence, Mapping) or set(live_evidence) != live_keys:
        raise ValueError("superseded zero-percent live evidence is malformed")
    if (live_evidence["worker"] != "mahoon-art-magazine"
            or live_evidence["public_revision"] != receipt["observed_public_revision"]
            or live_evidence["changed_at"] != receipt["observed_changed_at"]):
        raise ValueError("superseded zero-percent live evidence differs from retirement receipt")
    deployment = live_evidence["live_deployment"]
    if not isinstance(deployment, Mapping) or deployment.get("id") != receipt["zero_percent_deployment_id"]:
        raise ValueError("live deployment does not match the retired zero-percent candidate")
    versions = deployment.get("versions")
    if not isinstance(versions, list) or not versions:
        raise ValueError("live deployment allocation is malformed")
    observed: dict[str, int] = {}
    for item in versions:
        if not isinstance(item, Mapping):
            raise ValueError("live deployment allocation is malformed")
        version_id, percentage = item.get("version_id"), item.get("percentage")
        if (not isinstance(version_id, str) or not version_id
                or version_id != version_id.strip() or version_id in observed
                or type(percentage) is not int or not 0 <= percentage <= 100):
            raise ValueError("live deployment allocation is malformed")
        observed[version_id] = percentage
    if observed != {receipt["baseline_version_id"]: 100, receipt["candidate_version_id"]: 0}:
        raise ValueError("live deployment is not the exact unchanged 100/0 baseline/candidate split")

    def _sha(value: Mapping[str, object]) -> str:
        return hashlib.sha256(
            json.dumps(dict(value), sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()

    return {
        "contract": CONTRACT,
        "state": "CLOSED",
        "reason": (f"{SUPERSEDED_ZERO_RECOVERY_KIND}: incident {incident_run} zero-percent "
                   "candidate retired; fresh baseline allocation and newer public revision verified"),
        "failed_run_id": None,
        "failed_job": None,
        "head_sha": fix_sha,
        "updated_at": updated_at or datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "recovery_kind": SUPERSEDED_ZERO_RECOVERY_KIND,
        "incident_run": incident_run,
        "fix_sha": fix_sha,
        "transaction_id": transaction_id,
        "retired_revision": expected_revision,
        "journal_generation": receipt["generation"],
        "journal_sha256": receipt["journal_sha256"],
        "zero_percent_deployment_id": receipt["zero_percent_deployment_id"],
        "baseline_version_id": receipt["baseline_version_id"],
        "candidate_version_id": receipt["candidate_version_id"],
        "retirement_receipt_sha256": _sha(receipt),
        "live_evidence_sha256": _sha(live_evidence),
    }


def failed_job(job_results: Mapping[str, str]) -> str | None:
    for job in RELEVANT_JOBS:
        if job_results.get(job) in {"failure", "cancelled"}:
            return job
    return None


def should_open_breaker(breaker_state: str, job_results: Mapping[str, str]) -> bool:
    return breaker_state == "CLOSED" and failed_job(job_results) is not None


def opened_state(state: dict, *, run_id: str, failed_stage: str, head_sha: str,
                 reason: str, updated_at: str | None = None) -> dict:
    if not _valid_state(state):
        raise ValueError("invalid circuit breaker state")
    if state["state"] == "OPEN":
        return state
    return {
        **state,
        "state": "OPEN",
        "reason": reason,
        "failed_run_id": str(run_id),
        "failed_job": failed_stage,
        "head_sha": head_sha,
        "updated_at": updated_at or datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
    }



def closed_state(state: dict, *, recovery_run_id: str, transaction_id: str,
                 candidate_version: str, production_run_id: str, head_sha: str,
                 reason: str, updated_at: str | None = None) -> dict:
    if not _valid_state(state):
        raise ValueError("invalid circuit breaker state")
    required = (recovery_run_id, transaction_id, candidate_version, production_run_id, head_sha)
    if state["state"] != "OPEN" or any(not str(value).strip() for value in required):
        raise ValueError("recovery close requires OPEN breaker and complete proof identity")
    return {
        **state,
        "state": "CLOSED",
        "reason": reason,
        "failed_run_id": None,
        "failed_job": None,
        "head_sha": head_sha,
        "updated_at": updated_at or datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
    }


def pretransaction_closed_state(
    state: dict,
    *,
    incident_run: str,
    failed_job: str,
    transaction_created: str,
    candidate_created: str,
    upload_performed: str,
    promotion_performed: str,
    production_mutation: str,
    fix_sha: str,
    safety_test_run_id: str,
    check_only_run_id: str,
    live_state_parity: str,
    authorized: bool,
    updated_at: str | None = None,
) -> dict:
    if not _valid_state(state) or state["state"] != "OPEN":
        raise ValueError("pretransaction recovery requires OPEN breaker")
    if state["failed_run_id"] != str(incident_run) or state["failed_job"] != failed_job:
        raise ValueError("pretransaction recovery incident identity mismatch")
    if any(value != "NO" for value in (
        transaction_created, candidate_created, upload_performed,
        promotion_performed, production_mutation,
    )):
        raise ValueError("pretransaction recovery requires proof of no mutation")
    if live_state_parity != "PASS" or not authorized:
        raise ValueError("pretransaction recovery authorization or parity missing")
    required = (fix_sha, safety_test_run_id, check_only_run_id)
    if not all(str(value).strip() for value in required):
        raise ValueError("pretransaction recovery evidence incomplete")
    return {
        **state,
        "state": "CLOSED",
        "reason": f"{PRETRANSACTION_RECOVERY_KIND} incident {incident_run} recovered before transaction creation",
        "failed_run_id": None,
        "failed_job": None,
        "head_sha": fix_sha,
        "updated_at": updated_at or datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "recovery_kind": PRETRANSACTION_RECOVERY_KIND,
        "incident_run": str(incident_run),
        "fix_sha": fix_sha,
        "safety_test_run_id": str(safety_test_run_id),
        "check_only_run_id": str(check_only_run_id),
    }
def _write_output(values: Mapping[str, object]) -> None:
    output = os.environ.get("GITHUB_OUTPUT")
    if output:
        with open(output, "a", encoding="utf-8") as handle:
            for key, value in values.items():
                rendered = str(value).lower() if isinstance(value, bool) else value
                handle.write(f"{key}={rendered}\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    preflight_parser = sub.add_parser("preflight")
    preflight_parser.add_argument("--path", type=Path, required=True)
    preflight_parser.add_argument("--journal", type=Path)
    observe = sub.add_parser("observe-a6")
    observe.add_argument("--path", type=Path, required=True)
    observe.add_argument("--journal", type=Path, required=True)
    observe.add_argument("--run-id", required=True)
    observe.add_argument("--head-sha", required=True)
    a6 = sub.add_parser("recover-a6")
    a6.add_argument("--path", type=Path, required=True)
    a6.add_argument("--evidence", type=Path, required=True)
    a6.add_argument("--repository", type=Path, required=True)
    a6.add_argument("--authorized", action="store_true")
    open_parser = sub.add_parser("open")
    open_parser.add_argument("--path", type=Path, required=True)
    open_parser.add_argument("--run-id", required=True)
    open_parser.add_argument("--failed-job", required=True)
    open_parser.add_argument("--head-sha", required=True)
    open_parser.add_argument("--reason", required=True)
    close_parser = sub.add_parser("close")
    close_parser.add_argument("--path", type=Path, required=True)
    close_parser.add_argument("--recovery-run-id", required=True)
    close_parser.add_argument("--transaction-id", required=True)
    close_parser.add_argument("--candidate-version", required=True)
    close_parser.add_argument("--production-run-id", required=True)
    close_parser.add_argument("--head-sha", required=True)
    close_parser.add_argument("--reason", required=True)
    recovery_parser = sub.add_parser("recover-pretransaction")
    recovery_parser.add_argument("--path", type=Path, required=True)
    recovery_parser.add_argument("--incident-run", required=True)
    recovery_parser.add_argument("--failed-job", required=True)
    for name in ("transaction-created", "candidate-created", "upload-performed", "promotion-performed", "production-mutation"):
        recovery_parser.add_argument(f"--{name}", choices=("YES", "NO"), required=True)
    recovery_parser.add_argument("--fix-sha", required=True)
    recovery_parser.add_argument("--safety-test-run-id", required=True)
    recovery_parser.add_argument("--check-only-run-id", required=True)
    recovery_parser.add_argument("--live-state-parity", choices=("PASS", "FAIL"), required=True)
    recovery_parser.add_argument("--authorized", action="store_true")
    superseded_parser = sub.add_parser("recover-superseded-zero-percent")
    superseded_parser.add_argument("--path", type=Path, required=True)
    superseded_parser.add_argument("--journal", type=Path, required=True)
    superseded_parser.add_argument("--published-state", type=Path, required=True)
    superseded_parser.add_argument("--receipt", type=Path, required=True)
    superseded_parser.add_argument("--live-evidence", type=Path, required=True)
    superseded_parser.add_argument("--transaction-id", required=True)
    superseded_parser.add_argument("--expected-revision", type=int, required=True)
    superseded_parser.add_argument("--incident-run", required=True)
    superseded_parser.add_argument("--failed-job", required=True)
    superseded_parser.add_argument("--fix-sha", required=True)
    superseded_parser.add_argument("--authorized", action="store_true")
    args = parser.parse_args(argv)
    if args.command == "preflight":
        result = preflight(args.path, args.journal)
        _write_output(result)
        print(json.dumps(result, sort_keys=True))
        return 0
    state = load_state(args.path)
    if state is None:
        raise SystemExit("CIRCUIT_BREAKER_STATE_INVALID")
    if args.command == "observe-a6":
        results = json.loads(os.environ["A6_RESULTS"])
        failed = a6_failure(results, args.journal)
        if state["state"] == "CLOSED" and failed:
            result = opened_state(state, run_id=args.run_id, failed_stage=failed,
                                  head_sha=args.head_sha, reason=f"scheduled A6 run {args.run_id}: {failed}; inspect evidence before recovery")
        else:
            print(json.dumps({"state": state["state"], "failure": failed, "changed": False}, sort_keys=True))
            return 0
    elif args.command == "recover-a6":
        result = a6_closed_state(state, json.loads(args.evidence.read_text(encoding="utf-8")), args.repository, authorized=args.authorized)
    elif args.command == "close":
        result = closed_state(
            state,
            recovery_run_id=args.recovery_run_id,
            transaction_id=args.transaction_id,
            candidate_version=args.candidate_version,
            production_run_id=args.production_run_id,
            head_sha=args.head_sha,
            reason=args.reason,
        )
    elif args.command == "recover-superseded-zero-percent":
        result = superseded_zero_percent_closed_state(
            state,
            json.loads(args.journal.read_text(encoding="utf-8")),
            json.loads(args.published_state.read_text(encoding="utf-8")),
            json.loads(args.receipt.read_text(encoding="utf-8")),
            json.loads(args.live_evidence.read_text(encoding="utf-8")),
            transaction_id=args.transaction_id,
            expected_revision=args.expected_revision,
            incident_run=args.incident_run,
            failed_job=args.failed_job,
            fix_sha=args.fix_sha,
            authorized=args.authorized,
        )
    elif args.command == "recover-pretransaction":
        result = pretransaction_closed_state(
            state,
            incident_run=args.incident_run,
            failed_job=args.failed_job,
            transaction_created=args.transaction_created,
            candidate_created=args.candidate_created,
            upload_performed=args.upload_performed,
            promotion_performed=args.promotion_performed,
            production_mutation=args.production_mutation,
            fix_sha=args.fix_sha,
            safety_test_run_id=args.safety_test_run_id,
            check_only_run_id=args.check_only_run_id,
            live_state_parity=args.live_state_parity,
            authorized=args.authorized,
        )
    else:
        result = opened_state(state, run_id=args.run_id, failed_stage=args.failed_job,
                              head_sha=args.head_sha, reason=args.reason)
    args.path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    output = {"state": result["state"], "failed_job": result["failed_job"]}
    if args.command == "observe-a6":
        output["failure"] = failed
    print(json.dumps(output, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
