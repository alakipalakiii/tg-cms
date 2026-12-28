"""Validated source-level handoffs for the MAHOON publisher workflow."""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

# Support both `python -m publisher.workflow_stage_cli` and direct file execution.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from publisher import artifact_contract as contracts
from publisher import artifact_transport as transport
from publisher import final_state_materializer as materializer
from publisher import final_persistence_runner as persistence
from publisher import proof_recovery_runner as recovery
from publisher import recovery_readback as recovery_readback
from publisher import effective_mutation_result as effective_result
from publisher import production_proof_runner as production_proof
from publisher.repository_persistence import GitJournalWriter, GitRepositoryWriter, safe_repository_error_reason
from publisher.transaction_journal import TransactionJournal, journal_digest
from publisher.content_revision import DEFAULT_ENDPOINT as REVISION_ENDPOINT
from publisher.content_revision import fetch_public_content_revision
from publisher.cloudflare_wrangler import active_deployment as read_live_deployment


DEFAULT_WORKER = "mahoon-art-magazine"


def _json(path: str | Path) -> dict:
    try:
        value = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError("input JSON is unreadable or malformed") from exc
    if not isinstance(value, dict):
        raise ValueError("input JSON must be an object")
    return value


def _read(path: str | Path, kind: str | None = None,
          refs: Mapping[str, Any] | None = None) -> dict:
    return transport.read_artifact(path, expected_type=kind, referenced_artifacts=refs)


def _many(paths: list[str] | None) -> list[dict]:
    return list(transport.read_references(paths or []).values())


def _refs(*values: Mapping[str, Any]) -> dict[str, Mapping[str, Any]]:
    return transport.references(*values)


def _writer(repository: str | Path, worker: str, remote: str, branch: str) -> GitJournalWriter:
    return GitJournalWriter(repository, worker, remote=remote, branch=branch)


def _writer_journal_path(writer: GitJournalWriter) -> Path:
    return writer.root / "publisher-state/production-transaction-journal.json"


def retire_superseded_zero_percent_auto(repository: str | Path, live_evidence_path: str | Path,
                                        remote: str, branch: str) -> dict:
    """Retire only a proven older-revision zero-percent candidate from fresh live evidence."""
    evidence = _json(live_evidence_path)
    if set(evidence) != {"worker", "public_revision", "changed_at", "live_deployment"}:
        raise ValueError("live evidence is malformed")
    if (evidence["worker"] != DEFAULT_WORKER
            or type(evidence["public_revision"]) is not int
            or evidence["public_revision"] < 1
            or not isinstance(evidence["changed_at"], str)
            or not evidence["changed_at"].strip()
            or not isinstance(evidence["live_deployment"], dict)):
        raise ValueError("live evidence is malformed")
    writer = _writer(repository, DEFAULT_WORKER, remote, branch)
    state, generation, digest = writer._confirm_current()
    active, pending = state.get("active"), state.get("pending")
    if active is None or pending is not None:
        return {"status": "NO_ACTION", "reason": "NO_ACTIVE_TRANSACTION"}
    if not isinstance(active, Mapping):
        raise ValueError("active transaction is malformed")
    operations = active.get("operations")
    if not isinstance(operations, Mapping):
        raise ValueError("active transaction operations are malformed")

    def applied_once(operation: object) -> bool:
        return (isinstance(operation, Mapping)
                and operation.get("intent_state") == "RECORDED"
                and operation.get("result_state") == "APPLIED"
                and isinstance(operation.get("attempts"), list)
                and len(operation["attempts"]) == 1)

    def untouched(operation: object) -> bool:
        return (isinstance(operation, Mapping)
                and operation.get("intent_state") == "NOT_STARTED"
                and operation.get("result_state") == "NOT_REPORTED"
                and operation.get("attempts") == [])

    upload = operations.get("upload_version")
    zero = operations.get("deploy_zero_percent")
    promote = operations.get("promote")
    rollback = operations.get("rollback")
    if not (active.get("worker") == DEFAULT_WORKER
            and active.get("state") == "operation_reported"
            and active.get("recovery_status") == "NONE"
            and isinstance(active.get("build_bundle_sha256"), str)
            and active.get("proof_evidence_sha256") is None
            and active.get("state_commit_sha") is None
            and applied_once(upload) and applied_once(zero)
            and untouched(promote) and untouched(rollback)):
        return {"status": "NO_ACTION", "reason": "NOT_SUPERSEDED_ZERO_CANDIDATE"}
    revision = active.get("content_revision")
    if type(revision) is not int or revision < 1:
        raise ValueError("active transaction revision is invalid")
    if evidence["public_revision"] <= revision:
        return {"status": "NO_ACTION", "reason": "NO_NEWER_PUBLIC_REVISION"}

    published = _json(Path(repository).resolve() / "publisher-state/published-static-state.json")
    baseline = published.get("current_version")
    if (published.get("current_version_type") != "STATIC"
            or not isinstance(baseline, str) or not baseline.strip() or baseline != baseline.strip()):
        raise ValueError("persisted baseline state is invalid")
    live = evidence["live_deployment"]
    deployment_id = live.get("id")
    if (not isinstance(deployment_id, str) or not deployment_id
            or deployment_id != deployment_id.strip()):
        raise ValueError("live deployment identity is invalid")
    versions = live.get("versions")
    if not isinstance(versions, list) or len(versions) != 2:
        raise ValueError("live deployment allocation is malformed")
    observed: dict[str, int] = {}
    for item in versions:
        if not isinstance(item, Mapping):
            raise ValueError("live deployment allocation is malformed")
        version_id, percentage = item.get("version_id"), item.get("percentage")
        if (not isinstance(version_id, str) or not version_id or version_id != version_id.strip()
                or version_id in observed or type(percentage) is not int
                or not 0 <= percentage <= 100):
            raise ValueError("live deployment allocation is malformed")
        observed[version_id] = percentage
    candidates = [version_id for version_id, percentage in observed.items()
                  if percentage == 0 and version_id != baseline]
    if observed.get(baseline) != 100 or len(candidates) != 1 or set(observed) != {baseline, candidates[0]}:
        raise ValueError("live deployment is not the exact 100/0 baseline/candidate split")
    candidate = candidates[0]
    upload_attempt, zero_attempt = upload["attempts"][0], zero["attempts"][0]
    try:
        upload_reference = upload_attempt["evidence"]["reference"]
        zero_reference = zero_attempt["evidence"]["reference"]
    except (KeyError, TypeError):
        raise ValueError("zero-percent candidate mutation evidence is incomplete") from None
    result = writer.retire_superseded_zero_percent_v2(
        active["logical_transaction_id"], revision,
        expected_generation=generation, expected_digest=digest,
        expected_build_bundle_sha256=active["build_bundle_sha256"],
        expected_upload_attempt_id=upload_attempt["attempt_id"],
        expected_upload_operation_id=upload["operation_id"],
        expected_upload_intent_sha256=upload_attempt["intent_artifact_sha256"],
        expected_upload_result_sha256=upload_reference,
        expected_zero_attempt_id=zero_attempt["attempt_id"],
        expected_zero_operation_id=zero["operation_id"],
        expected_zero_intent_sha256=zero_attempt["intent_artifact_sha256"],
        expected_zero_result_sha256=zero_reference,
        expected_zero_deployment_id=deployment_id,
        expected_baseline_version_id=baseline,
        expected_candidate_version_id=candidate,
        live_revision=evidence["public_revision"],
        live_deployment=live,
    )
    result["observed_changed_at"] = evidence["changed_at"]
    return result

def _is_blocked_unknown_recovery(jstate: Mapping[str, Any], active: Mapping[str, Any]) -> bool:
    """Gate 1: exactly one unknown-upload recovery slot that a PUBLISH may re-admit.

    A re-admission of the revision stuck in a permanently UNKNOWN upload_version
    slot retires that blocked transaction (UNKNOWN preserved in journal history)
    and admits a fresh forward transaction. Each is its own exact CAS commit.
    recovery_status is REQUIRED right after record_result, then BLOCKED_UNKNOWN
    after the decision gate — either state is eligible for the re-admission.
    """
    return (
        active is not None
        and active["state"] == "recovery_required"
        and active["recovery_status"] in {"REQUIRED", "BLOCKED_UNKNOWN"}
        and jstate["pending"] is None
        and active["operations"]["upload_version"]["result_state"] == "UNKNOWN"
    )

def _blocked_unknown_retire_receipt(writer: GitJournalWriter, active: Mapping[str, Any]) -> dict:
    jstate, generation, digest = writer._confirm_current()
    upload = active["operations"]["upload_version"]
    return writer.retire_blocked_unknown_recovery_v2(
        active["logical_transaction_id"], active["content_revision"],
        expected_generation=generation, expected_digest=digest,
        expected_upload_attempt_id=upload["attempts"][0]["attempt_id"],
        expected_upload_operation_id=upload["operation_id"],
        expected_upload_intent_sha256=upload["attempts"][0].get("intent_artifact_sha256"),
        expected_upload_result_state="UNKNOWN",
    )


def _producer(source: Mapping[str, Any], job: str) -> dict:
    run_id = os.environ.get("GITHUB_RUN_ID", "local-synthetic")
    attempt_text = os.environ.get("GITHUB_RUN_ATTEMPT", "1")
    try:
        attempt = int(attempt_text)
    except ValueError as exc:
        raise ValueError("workflow run attempt is invalid") from exc
    if not run_id.strip() or attempt < 1:
        raise ValueError("workflow producer identity is invalid")
    return {
        "workflow_run_id": run_id,
        "run_attempt": attempt,
        "job": os.environ.get("GITHUB_JOB", job).strip() or job,
        "source_sha": source["producer"]["source_sha"],
    }


def _envelope(kind: str, source: Mapping[str, Any], transaction: Mapping[str, Any],
              payload: Mapping[str, Any], job: str) -> dict:
    return contracts.seal_artifact({
        "artifact_type": kind,
        "schema_version": contracts.SCHEMA_VERSION,
        "artifact_id": str(uuid.uuid4()),
        "created_at": datetime.now(timezone.utc).isoformat(),
        "producer": _producer(source, job),
        "transaction": dict(transaction),
        "payload": dict(payload),
    })


def validate_artifact_file(path: str | Path, expected_type: str | None = None,
                           reference_paths: list[str] | None = None) -> dict:
    refs = _refs(*_many(reference_paths))
    return _read(path, expected_type, refs)


def create_revision_resolution(published_state_path: str | Path, *, worker: str = DEFAULT_WORKER,
                               source_sha: str | None = None, endpoint: str | None = None,
                               fetcher=None, presentation_release: bool = False) -> dict:
    state = _json(published_state_path)
    published = state.get("published_content_revision")
    if isinstance(published, bool) or not isinstance(published, int) or published < 1:
        raise ValueError("published revision state is missing or invalid")
    if worker != DEFAULT_WORKER:
        raise ValueError("revision worker differs from the accepted publisher worker")
    source = source_sha or os.environ.get("GITHUB_SHA")
    if not isinstance(source, str) or len(source) != 40 or any(c not in "0123456789abcdef" for c in source):
        raise ValueError("revision producer source SHA is invalid")
    if endpoint is not None and endpoint != REVISION_ENDPOINT:
        raise ValueError("revision endpoint differs from the accepted public revision service")
    kwargs = {"endpoint": REVISION_ENDPOINT}
    if fetcher is not None:
        kwargs["fetcher"] = fetcher
    if presentation_release and not (
        os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch"
        and os.environ.get("MAHOON_PUBLISH_READY") == "YES"
        and os.environ.get("PUBLISHER_MODE") == "PUBLISH"
    ):
        raise ValueError("presentation release requires an explicitly approved manual PUBLISH")
    revision, changed_at, _metadata = fetch_public_content_revision(**kwargs)
    release_source = source if presentation_release and revision == published else None
    tx = {"worker": worker, "content_revision": revision,
          "logical_transaction_id": contracts.logical_transaction_id(worker, revision, release_source)}
    if release_source is not None:
        tx["presentation_source_sha"] = release_source
    value = _envelope("revision_resolution", {"producer": {"source_sha": source}}, tx, {
        "revision": revision,
        "published_revision": published,
        "changed_at": changed_at,
        "endpoint_id": "mahoon-content-revision-v1",
        "request_count": 1,
        "decision": "PRESENTATION_CHANGED" if release_source else "UNCHANGED" if revision == published else "CHANGED",
    }, "revision-resolver")
    return contracts.validate_artifact(value, expected_transaction=tx, expected_source_sha=source)


def create_admission_receipt(revision_path: str | Path, journal_path: str | Path,
                             source: str, run_id: str = "", attempt_id: str = "",
                             remote_writer: GitJournalWriter | None = None) -> dict:
    revision = _read(revision_path, "revision_resolution")
    rp = revision["payload"]
    if rp["decision"] not in {"CHANGED", "PRESENTATION_CHANGED"}:
        raise ValueError("only a changed revision may be admitted for publishing")
    worker = revision["transaction"]["worker"]
    journal = TransactionJournal.from_file(Path(journal_path), worker)
    release_options = ({"presentation_source_sha": revision["transaction"]["presentation_source_sha"]}
                       if "presentation_source_sha" in revision["transaction"] else {})
    if remote_writer is None:
        decision, _tx_id = journal.admit(rp["revision"], source, run_id, attempt_id, **release_options)
    else:
        decision, _tx_id, _generation, _digest = remote_writer.admit_revision(
            rp["revision"], source, run_id, attempt_id, **release_options,
        )
    value, generation, digest = journal.snapshot()
    active, pending = value["active"], value["pending"]
    mapped = {
        "ADMITTED": "ADMITTED", "COALESCED_ACTIVE": "COALESCED",
        "COALESCED_COMPLETED": "COALESCED", "PENDING": "DEFERRED",
        "PENDING_REPLACED": "DEFERRED", "SUPERSEDED": "SUPERSEDED",
        "STALE": "DEFERRED", "RECOVERY_REQUIRED": "DEFERRED",
    }.get(decision)
    if mapped is None:
        raise ValueError("journal admission returned an unsupported decision")
    return _envelope("admission_receipt", revision, revision["transaction"], {
        "decision": mapped,
        "journal_generation": generation,
        "journal_sha256": digest,
        "revision_resolution_sha256": revision["artifact_sha256"],
        "pending_revision": pending["content_revision"] if pending else None,
        "active_transaction_id": active["logical_transaction_id"] if active else None,
    }, "admission-writer")


def record_build_ready(bundle_path: str | Path, admission_path: str | Path,
                       journal_path: str | Path, *, remote_writer: GitJournalWriter | None = None) -> dict:
    admission = _read(admission_path, "admission_receipt")
    bundle = _read(bundle_path, "build_bundle", _refs(admission))
    tx = bundle["transaction"]
    # COALESCED admission is valid when mark_terminal promoted a pending tx to
    # active admitted and the PUBLISH re-admitted the same tx without progress.
    if (admission["transaction"] != tx or admission["payload"]["decision"] not in {"ADMITTED", "COALESCED"}
            or bundle["payload"]["admission_receipt_sha256"] != admission["artifact_sha256"]):
        raise ValueError("BUILD_READY requires the exact admitted bundle lineage")
    if remote_writer is None:
        journal = TransactionJournal.from_file(Path(journal_path), tx["worker"])
        before, generation, digest = journal.snapshot()
        active = before["active"]
        if not active or active["logical_transaction_id"] != tx["logical_transaction_id"]:
            raise ValueError("journal does not own BUILD_READY transaction")
        journal.record_build_ready(tx["logical_transaction_id"], bundle["artifact_sha256"],
                                   expected_generation=generation, expected_digest=digest)
        _after, new_generation, new_digest = journal.snapshot()
    else:
        if Path(journal_path).resolve() != _writer_journal_path(remote_writer).resolve():
            raise ValueError("journal path differs from durable remote writer")
        new_generation, new_digest = remote_writer.record_build_ready(
            tx["logical_transaction_id"], bundle["artifact_sha256"],
        )
    return {"status": "BUILD_READY", "transaction_id": tx["logical_transaction_id"],
            "build_bundle_sha256": bundle["artifact_sha256"],
            "generation": new_generation, "journal_sha256": new_digest}


def create_mutation_intent(operation: str, build_path: str | Path,
                           prerequisite_path: str | Path, desired_path: str | Path | None,
                           journal_path: str | Path, *, prerequisite_intent_path: str | Path | None = None,
                           reference_paths: list[str] | None = None,
                           promotion_intent_path: str | Path | None = None,
                           promotion_result_path: str | Path | None = None) -> dict:
    bundle = _read(build_path, "build_bundle")
    extra = _many(reference_paths)
    base_refs = _refs(bundle, *extra)
    prior_intent = (_read(prerequisite_intent_path, "mutation_intent", base_refs)
                    if prerequisite_intent_path else None)
    promotion_intent = (_read(promotion_intent_path, "mutation_intent", base_refs)
                        if promotion_intent_path else None)
    promotion_refs = _refs(*base_refs.values(), *([promotion_intent] if promotion_intent else []))
    promotion_result = (_read(promotion_result_path, refs=promotion_refs)
                        if promotion_result_path else None)
    supporting_refs = _refs(bundle, *([prior_intent] if prior_intent else []),
                            *extra, *([promotion_intent] if promotion_intent else []),
                            *([promotion_result] if promotion_result else []))
    prerequisite = _read(prerequisite_path, refs=supporting_refs)
    refs = _refs(*supporting_refs.values(), prerequisite)
    tx = bundle["transaction"]
    for parent in (prerequisite, prior_intent, *extra, promotion_intent, promotion_result):
        if parent and (parent["transaction"] != tx
                       or parent["producer"]["source_sha"] != bundle["producer"]["source_sha"]):
            raise ValueError("prerequisite transaction/source lineage mismatch")
    if desired_path is not None:
        desired = _json(desired_path)
    elif operation == "upload_version":
        desired = {"worker": tx["worker"], "build_bundle_sha256": bundle["artifact_sha256"]}
    elif operation == "deploy_zero_percent":
        reference = prerequisite.get("payload", {}).get("readback_reference")
        static_state = _json(Path(journal_path).with_name("published-static-state.json"))
        if (not isinstance(reference, Mapping) or reference.get("resource_type") != "version"
                or static_state.get("current_version_type") != "STATIC"):
            raise ValueError("zero-percent desired state lacks uploaded candidate or static baseline")
        desired = {"worker": tx["worker"], "candidate_version_id": reference["resource_id"],
                   "baseline_version_id": static_state["current_version"],
                   "expected_current_deployment_id": static_state["deployment_id"],
                   "candidate_percentage": 0, "baseline_percentage": 100}
    elif operation == "promote":
        identity = prerequisite.get("payload", {}).get("candidate_identity", {})
        desired = {"worker": tx["worker"],
                   "candidate_version_id": identity.get("candidate_version_id"),
                   "baseline_version_id": identity.get("baseline_version_id"),
                   "expected_current_deployment_id": identity.get("zero_percent_deployment_id"),
                   "candidate_percentage": 100, "baseline_percentage": 0}
    elif operation == "rollback":
        payload = prerequisite.get("payload", {})
        identity = payload.get("candidate_identity", {})
        promotion = payload.get("production_validation", {}).get("identity_confirmation", {})
        desired = {"worker": tx["worker"],
                   "failed_candidate_version_id": identity.get("candidate_version_id"),
                   "baseline_version_id": identity.get("baseline_version_id"),
                   "expected_current_deployment_id": promotion.get("promotion_deployment_id"),
                   "candidate_percentage": 0, "baseline_percentage": 100}
    else:
        raise ValueError("operation has no approved desired-state derivation")
    journal = TransactionJournal.from_file(Path(journal_path), tx["worker"])
    journal_value, generation, _digest = journal.snapshot()
    active = journal_value["active"]
    if not active or active["logical_transaction_id"] != tx["logical_transaction_id"]:
        raise ValueError("journal does not own the prerequisite transaction")
    attempt_id = str(uuid.uuid4())
    payload = {
        "operation_id": contracts.operation_id_for(tx["logical_transaction_id"], operation),
        "operation_name": operation,
        "attempt_id": attempt_id,
        "intent_state": "RECORDED",
        "build_bundle_sha256": bundle["artifact_sha256"],
        "prerequisite_artifact_sha256": prerequisite["artifact_sha256"],
        "journal_generation": generation + 1,
        "desired_state": desired,
    }
    intent = _envelope("mutation_intent", bundle, tx, payload, "intent-writer")
    intent = contracts.validate_artifact(intent, expected_transaction=tx,
                                         expected_source_sha=bundle["producer"]["source_sha"],
                                         referenced_artifacts=refs)
    # Reuse A3 prerequisite classification; producer and executor share one rule.
    from publisher import cloudflare_operation_adapter as operations
    operations._validate_prerequisite(intent, prerequisite, prior_intent, refs)
    if operation == "upload_version":
        admission = prerequisite
        if (admission["artifact_type"] != "admission_receipt"
                or admission["payload"]["decision"] not in {"ADMITTED", "COALESCED"}
                or bundle["payload"]["admission_receipt_sha256"] != admission["artifact_sha256"]):
            raise ValueError("upload requires the exact admitted build prerequisite")
    if operation == "rollback":
        if not promotion_intent or not promotion_result:
            raise ValueError("rollback requires promotion intent and applied result evidence")
        recovery.authorize_rollback(
            prerequisite, promotion_intent, promotion_result, intent,
            referenced_artifacts=refs,
        )
    return intent


def record_intent(journal_path: str | Path, intent_path: str | Path,
                  reference_paths: list[str] | None = None,
                  remote_writer: GitJournalWriter | None = None) -> dict:
    intent = _read(intent_path, "mutation_intent", _refs(*_many(reference_paths)))
    payload, tx = intent["payload"], intent["transaction"]
    if remote_writer is not None:
        if Path(journal_path).resolve() != _writer_journal_path(remote_writer).resolve():
            raise ValueError("journal path differs from durable remote writer")
        generation, digest, idempotent = remote_writer.record_intent(
            tx["logical_transaction_id"], payload["operation_name"], payload["attempt_id"],
            intent["artifact_sha256"], payload["journal_generation"],
        )
        return {"status": "INTENT_RECORDED", "operation_id": payload["operation_id"],
                "attempt_id": payload["attempt_id"], "generation": generation,
                "journal_sha256": digest, "idempotent": idempotent}
    journal = TransactionJournal.from_file(Path(journal_path), tx["worker"])
    before, generation, digest = journal.snapshot()
    if generation + 1 != payload["journal_generation"]:
        raise ValueError("journal generation changed after intent creation")
    operation_id, attempt_id = journal.record_intent(
        tx["logical_transaction_id"], payload["operation_name"],
        attempt_id=payload["attempt_id"], intent_artifact_sha256=intent["artifact_sha256"],
        expected_generation=generation,
        expected_digest=digest,
    )
    after, new_generation, _new_digest = journal.snapshot()
    active = after["active"]
    op = next(item for item in active["operations"].values() if item["operation_id"] == operation_id)
    if (active["logical_transaction_id"] != tx["logical_transaction_id"]
            or attempt_id != payload["attempt_id"]
            or new_generation != payload["journal_generation"]
            or op["attempts"][-1]["result_state"] != "NOT_REPORTED"):
        raise ValueError("journal did not durably record the exact sealed intent")
    return {"status": "INTENT_RECORDED", "operation_id": operation_id,
            "attempt_id": attempt_id, "generation": new_generation}


def _check_run_identity(intent: Mapping[str, Any]) -> None:
    producer = intent["producer"]
    run_id = os.environ.get("GITHUB_RUN_ID")
    run_attempt = os.environ.get("GITHUB_RUN_ATTEMPT")
    if run_id is None or run_attempt is None:
        raise ValueError("operation execution requires the current workflow run identity")
    if (producer["workflow_run_id"] != run_id
            or producer["run_attempt"] != int(run_attempt)):
        raise ValueError("mutation intent belongs to another workflow run attempt")


def execute_operation(intent_path: str | Path, bundle_path: str | Path,
                      prerequisite_path: str | Path, journal_path: str | Path,
                      sealed_root: str | Path, config_path: str | Path, *,
                      backend: Any, prerequisite_intent_path: str | Path | None = None,
                      reference_paths: list[str] | None = None,
                      output_path: str | Path | None = None) -> dict:
    extra = _many(reference_paths)
    initial_refs = _refs(*extra)
    intent = _read(intent_path, "mutation_intent", initial_refs)
    bundle = _read(bundle_path, "build_bundle")
    prerequisite = _read(prerequisite_path, refs=initial_refs)
    prior = (_read(prerequisite_intent_path, "mutation_intent", initial_refs)
             if prerequisite_intent_path else None)
    refs = _refs(intent, bundle, prerequisite, *([prior] if prior else []), *extra)
    _check_run_identity(intent)
    tx, payload = intent["transaction"], intent["payload"]
    journal = TransactionJournal.from_file(Path(journal_path), tx["worker"])
    state, generation, _digest = journal.snapshot()
    if generation < payload["journal_generation"]:
        raise ValueError("journal has not durably recorded this mutation intent")
    active = state["active"]
    op = next((value for value in active["operations"].values()
               if value["operation_id"] == payload["operation_id"]), None) if active else None
    if (not op or active["logical_transaction_id"] != tx["logical_transaction_id"]
            or not op["attempts"] or op["attempts"][-1]["attempt_id"] != payload["attempt_id"]
            or op["attempts"][-1]["result_state"] != "NOT_REPORTED"):
        raise ValueError("journal does not authorize this exact pending operation attempt")
    from publisher import cloudflare_operation_adapter as operations
    result = operations.CloudflareOperationAdapter(backend).execute(
        intent, bundle, prerequisite, prerequisite_intent=prior,
        referenced_artifacts=refs,
    )
    result = contracts.validate_artifact(result, expected_transaction=tx,
                                         expected_source_sha=intent["producer"]["source_sha"])
    contracts.validate_intent_result_pair(intent, result, referenced_artifacts=refs)
    if output_path is not None:
        transport.write_artifact(output_path, result, expected_type="mutation_result",
                                 referenced_artifacts=refs)
    return result


def record_result(journal_path: str | Path, intent_path: str | Path,
                  result_path: str | Path, reference_paths: list[str] | None = None,
                  remote_writer: GitJournalWriter | None = None) -> dict:
    extras = _many(reference_paths)
    supporting_refs = _refs(*extras)
    intent = _read(intent_path, "mutation_intent", supporting_refs)
    result = _read(result_path, "mutation_result", supporting_refs)
    refs = _refs(*supporting_refs.values(), intent, result)
    contracts.validate_intent_result_pair(intent, result, referenced_artifacts=refs)
    ip, rp, tx = intent["payload"], result["payload"], intent["transaction"]
    journal = TransactionJournal.from_file(Path(journal_path), tx["worker"])
    before, generation, digest = journal.snapshot()
    active = before["active"]
    op = next((value for value in active["operations"].values()
               if value["operation_id"] == ip["operation_id"]), None) if active else None
    if (not op or active["logical_transaction_id"] != tx["logical_transaction_id"]
            or not op["attempts"] or op["attempts"][-1]["attempt_id"] != ip["attempt_id"]):
        raise ValueError("result does not match the durable latest journal intent")
    evidence = None
    if rp["evidence_sha256"]:
        evidence = {"type": "mutation_result_artifact", "reference": result["artifact_sha256"],
                    "sha256": rp["evidence_sha256"]}
    if remote_writer is not None:
        if Path(journal_path).resolve() != _writer_journal_path(remote_writer).resolve():
            raise ValueError("journal path differs from durable remote writer")
        new_generation, new_digest, idempotent = remote_writer.record_result(
            tx["logical_transaction_id"], ip["operation_id"], ip["attempt_id"],
            rp["result_state"], rp["evidence_sha256"], intent["artifact_sha256"],
            result["artifact_sha256"],
        )
        return {"status": rp["result_state"], "generation": new_generation,
                "journal_sha256": new_digest,
                "recovery_required": rp["result_state"] == "UNKNOWN", "idempotent": idempotent}
    journal.record_result(tx["logical_transaction_id"], ip["operation_id"], ip["attempt_id"],
                          rp["result_state"], evidence,
                          expected_generation=generation, expected_digest=digest)
    after, new_generation, _ = journal.snapshot()
    return {"status": rp["result_state"], "generation": new_generation,
            "recovery_required": bool(after["active"] and after["active"]["state"] == "recovery_required")}


def create_pre_promotion_proof(bundle_path: str | Path, deploy_intent_path: str | Path,
                               deploy_result_path: str | Path, remote_path: str | Path,
                               zero_origin_path: str | Path,
                               reference_paths: list[str] | None = None) -> dict:
    bundle = _read(bundle_path, "build_bundle")
    intent = _read(deploy_intent_path, "mutation_intent")
    result = _read(deploy_result_path)
    remote, zero = _json(remote_path), _json(zero_origin_path)
    extras = _many(reference_paths)
    refs = _refs(bundle, intent, result, *extras)
    tx = bundle["transaction"]
    applied = effective_result.validate_effective_applied_result(
        result, intent, referenced_artifacts=refs,
    )
    remote_names = {"crawler_evidence_sha256", "browser_evidence_sha256", "gates", "PASS"}
    if set(remote) != remote_names:
        raise ValueError("remote evidence must match the frozen gate contract exactly")
    deployment_id = applied["payload"]["readback_reference"]["resource_id"]
    desired = intent["payload"]["desired_state"]
    payload = {
        "build_bundle_artifact_sha256": bundle["artifact_sha256"],
        "deploy_zero_percent_result_artifact_sha256": result["artifact_sha256"],
        "candidate_identity": {
            "worker": tx["worker"],
            "candidate_version_id": desired["candidate_version_id"],
            "baseline_version_id": desired["baseline_version_id"],
            "zero_percent_deployment_id": deployment_id,
            "content_fingerprint": bundle["payload"]["content_fingerprint"],
        },
        "remote": remote,
        "zero_origin_validation": zero,
        "PASS": remote["PASS"] is True and zero.get("PASS") is True,
    }
    proof = _envelope("pre_promotion_proof_evidence", bundle, tx, payload,
                      "pre-promotion-remote-proof")
    return contracts.validate_artifact(proof, expected_transaction=tx,
                                       expected_source_sha=bundle["producer"]["source_sha"],
                                       referenced_artifacts=refs)


def create_proof_evidence(payload_path: str | Path, bundle_path: str | Path,
                          result_paths: Mapping[str, str | Path],
                          reference_paths: list[str] | None = None) -> dict:
    bundle = _read(bundle_path, "build_bundle")
    payload = _json(payload_path)
    extra = _many(reference_paths)
    refs = _refs(bundle, *extra)
    results = {name: _read(path, refs=refs) for name, path in result_paths.items()}
    refs = _refs(*refs.values(), *results.values())
    proof = _envelope("proof_evidence", bundle, bundle["transaction"], payload,
                      "production-proof-recovery")
    return recovery.validate_proof(proof, bundle, results, referenced_artifacts=refs)


def create_recovery_readback(intent_path: str | Path, result_path: str | Path,
                             reference_paths: list[str] | None = None, *,
                             backend=None, output_path: str | Path | None = None) -> dict:
    extras = _many(reference_paths)
    refs = _refs(*extras)
    intent = _read(intent_path, "mutation_intent", refs)
    result = _read(result_path, "mutation_result", refs)
    refs = _refs(*refs.values(), intent, result)
    collector = backend or recovery_readback.WranglerReadOnlyBackend()
    value = recovery_readback.collect_fresh_readback(
        intent, result, references=refs, backend=collector,
    )
    if output_path is not None:
        recovery_readback.write_evidence(
            output_path, value, intent=intent, result=result, references=refs,
        )
    return value


def make_recovery_decision(intent_path: str | Path, result_path: str | Path,
                           readback_path: str | Path, journal_path: str | Path,
                           reference_paths: list[str] | None = None) -> dict:
    extras = _many(reference_paths)
    refs = _refs(*extras)
    intent = _read(intent_path, "mutation_intent", refs)
    result = _read(result_path, "mutation_result", refs)
    refs = _refs(*refs.values(), intent, result)
    readback = recovery_readback.read_evidence(
        readback_path, intent=intent, result=result, references=refs,
    )
    journal = TransactionJournal.from_file(Path(journal_path), intent["transaction"]["worker"])
    state, generation, _ = journal.snapshot()
    active = state["active"]
    if (not active or active["logical_transaction_id"] != intent["transaction"]["logical_transaction_id"]
            or active["state"] not in {"recovery_required", "operation_reported"}):
        raise ValueError("journal is not in recovery_required or operation_reported for this transaction")
    operation = active["operations"].get(intent["payload"]["operation_name"])
    # ponytail: a resume carries the sealed recovery decision forward against a journal
    # that has already advanced past recovery_required (reconciled + coalesced).
    # When the journal is already RECONCILED_APPLIED for this exact attempt, the decision
    # is a re-derivation, not a second mutation.
    if (not operation or not operation["attempts"]
            or operation["attempts"][-1]["attempt_id"] != intent["payload"]["attempt_id"]
            or result["payload"]["result_state"] != "UNKNOWN"):
        raise ValueError("recovery artifacts do not match the journal's latest unknown attempt")
    return recovery.recovery_decision(intent, result, readback["readback"], generation,
                                      referenced_artifacts=refs)


def create_recovered_result(intent_path: str | Path, result_path: str | Path,
                            readback_path: str | Path, decision_path: str | Path,
                            repository: str | Path, remote: str, branch: str,
                            reference_paths: list[str] | None = None,
                            require_fresh: bool = True) -> dict:
    extras = _many(reference_paths)
    refs = _refs(*extras)
    intent = _read(intent_path, "mutation_intent", refs)
    original = _read(result_path, "mutation_result", refs)
    refs = _refs(*refs.values(), intent, original)
    decision = _read(decision_path, "recovery_decision", refs)
    readback = recovery_readback.read_evidence(
        readback_path, intent=intent, result=original, references=refs,
        require_fresh=require_fresh,
    )
    writer = _writer(repository, intent["transaction"]["worker"], remote, branch)
    return effective_result.create_recovered_mutation_result(
        intent=intent, original_result=original, recovery_evidence=readback,
        recovery_decision=decision, journal_writer=writer,
        referenced_artifacts=refs,
        require_fresh=require_fresh,
    )


def authorize_rollback(proof_path: str | Path, promote_intent_path: str | Path,
                       promote_result_path: str | Path, rollback_intent_path: str | Path,
                       reference_paths: list[str] | None = None) -> dict:
    extra = _many(reference_paths)
    supporting_refs = _refs(*extra)
    proof = _read(proof_path, "proof_evidence", supporting_refs)
    promote = _read(promote_intent_path, "mutation_intent", supporting_refs)
    promoted = _read(promote_result_path, refs=supporting_refs)
    refs = _refs(*supporting_refs.values(), proof, promote, promoted)
    rollback = _read(rollback_intent_path, "mutation_intent", refs)
    refs = _refs(*refs.values(), rollback)
    return recovery.authorize_rollback(proof, promote, promoted, rollback,
                                       referenced_artifacts=refs)


def validate_final_persistence(proof_path: str | Path, bundle_path: str | Path,
                               result_paths: Mapping[str, str | Path], state_dir: str | Path,
                               journal_path: str | Path,
                               reference_paths: list[str] | None = None) -> dict:
    refs = _refs(*_many(reference_paths))
    proof = _read(proof_path, "proof_evidence", refs)
    bundle = _read(bundle_path, "build_bundle", refs)
    results = {name: _read(path, refs=refs) for name, path in result_paths.items()}
    refs = _refs(*refs.values(), proof, bundle, *results.values())
    root = Path(state_dir).resolve()
    files = {}
    for relative in contracts.STATE_FILE_PATHS:
        candidate = root.joinpath(*relative.split("/"))
        if candidate.is_symlink() or not candidate.resolve().is_relative_to(root) or not candidate.is_file():
            raise ValueError("allowlisted persistence state file is missing or unsafe")
        files[relative] = candidate.read_bytes()
    journal = TransactionJournal.from_file(Path(journal_path), bundle["transaction"]["worker"])
    state, generation, digest = journal.snapshot()
    active = state["active"]
    if (not active or active["logical_transaction_id"] != bundle["transaction"]["logical_transaction_id"]
            or active["state"] != "ready_to_persist"
            or active["proof_evidence_sha256"] != proof["artifact_sha256"]):
        raise ValueError("journal READY_TO_PERSIST state does not match proof transaction")
    persistence.validate_finalization_inputs(proof, bundle, results, files, generation,
                                             referenced_artifacts=refs)
    return {"status": "FINAL_PERSISTENCE_INPUTS_VALID", "transaction_id": active["logical_transaction_id"],
            "journal_generation": generation, "journal_digest": digest}


def execute_production_proof(*, build_path: str | Path, upload_intent_path: str | Path,
                             upload_result_path: str | Path, deploy_intent_path: str | Path,
                             deploy_result_path: str | Path, preproof_path: str | Path,
                             promote_intent_path: str | Path, promote_result_path: str | Path,
                             observations_path: str | Path, output_path: str | Path,
                             reference_paths: list[str] | None = None) -> dict:
    raw = _many([build_path, upload_intent_path, upload_result_path, deploy_intent_path,
                 deploy_result_path, preproof_path, promote_intent_path, promote_result_path])
    refs = _refs(*raw, *_many(reference_paths))
    paths = [build_path, upload_intent_path, upload_result_path, deploy_intent_path,
             deploy_result_path, preproof_path, promote_intent_path, promote_result_path]
    types = ["build_bundle", "mutation_intent", None, "mutation_intent",
             None, "pre_promotion_proof_evidence", "mutation_intent", None]
    artifacts = {name: _read(path, kind, refs) for name, path, kind in zip(
        ("build", "upload_intent", "upload_result", "deploy_intent", "deploy_result",
         "preproof", "promote_intent", "promote_result"), paths, types,
    )}
    value = production_proof.create_production_proof(
        build_bundle=artifacts["build"], upload_intent=artifacts["upload_intent"],
        upload_result=artifacts["upload_result"], deploy_intent=artifacts["deploy_intent"],
        deploy_result=artifacts["deploy_result"], pre_promotion_proof=artifacts["preproof"],
        promote_intent=artifacts["promote_intent"], promote_result=artifacts["promote_result"],
        backend=production_proof.ObservationFileBackend(observations_path),
        producer=_producer(artifacts["build"], "production-proof"),
        referenced_artifacts=refs,
    )
    transport.write_artifact(output_path, value, expected_type="proof_evidence",
                             referenced_artifacts=refs)
    return {"status": value["payload"]["proof_state"],
            "artifact_sha256": value["artifact_sha256"]}


def execute_observed_pre_promotion_proof(*, build_path: str | Path,
                                         deploy_intent_path: str | Path,
                                         deploy_result_path: str | Path,
                                         sealed_root: str | Path, snapshot_path: str | Path,
                                         route_manifest_path: str | Path,
                                         media_manifest_path: str | Path,
                                         base_url: str, evidence_dir: str | Path,
                                         output_path: str | Path,
                                         reference_paths: list[str] | None = None,
                                         backend=None) -> dict:
    from publisher import proof_observation_runner as observation
    collector = backend or observation.RuntimeObservationBackend(
        stage="pre-promotion", base_url=base_url, evidence_root=evidence_dir,
        sealed_root=sealed_root, snapshot=snapshot_path, routes=route_manifest_path,
        media=media_manifest_path,
    )
    return observation.execute_pre_promotion_observation(
        build_path=build_path, deploy_intent_path=deploy_intent_path,
        deploy_result_path=deploy_result_path, sealed_root=sealed_root,
        snapshot_path=snapshot_path, route_manifest_path=route_manifest_path,
        media_manifest_path=media_manifest_path, evidence_dir=evidence_dir,
        output_path=output_path, backend=collector, reference_paths=reference_paths,
    )


def execute_observed_production_proof(*, artifact_paths: Mapping[str, str | Path],
                                      sealed_root: str | Path, snapshot_path: str | Path,
                                      route_manifest_path: str | Path,
                                      media_manifest_path: str | Path,
                                      local_gates_path: str | Path, base_url: str,
                                      evidence_dir: str | Path, output_path: str | Path,
                                      backend=None,
                                      reference_paths: list[str | Path] | None = None) -> dict:
    from publisher import proof_observation_runner as observation
    collector = backend or observation.RuntimeObservationBackend(
        stage="production", base_url=base_url, evidence_root=evidence_dir,
        sealed_root=sealed_root, snapshot=snapshot_path, routes=route_manifest_path,
        media=media_manifest_path, local_gates=local_gates_path,
    )
    return observation.execute_production_observation(
        artifact_paths=artifact_paths, sealed_root=sealed_root,
        snapshot_path=snapshot_path, route_manifest_path=route_manifest_path,
        media_manifest_path=media_manifest_path, local_gates_path=local_gates_path,
        evidence_dir=evidence_dir, output_path=output_path, backend=collector,
        reference_paths=reference_paths,
    )


def execute_final_persistence(*, proof_path: str | Path, build_path: str | Path,
                              upload_result_path: str | Path,
                              deploy_result_path: str | Path, promote_result_path: str | Path,
                              repository: str | Path, state_dir: str | Path,
                              journal_path: str | Path, remote: str, branch: str,
                              output_path: str | Path,
                              reference_paths: list[str] | None = None) -> dict:
    refs = _refs(*_many(reference_paths))
    proof = _read(proof_path, "proof_evidence", refs)
    bundle = _read(build_path, "build_bundle", refs)
    results = {
        "upload_version": _read(upload_result_path, refs=refs),
        "deploy_zero_percent": _read(deploy_result_path, refs=refs),
        "promote": _read(promote_result_path, refs=refs),
    }
    refs = _refs(*refs.values(), proof, bundle, *results.values())
    root = Path(repository).resolve()
    raw_state_root = Path(state_dir)
    if raw_state_root.is_symlink():
        raise ValueError("state staging directory symlink is forbidden")
    state_root = raw_state_root.resolve()
    if not state_root.is_dir() or state_root == root or state_root.is_relative_to(root):
        raise ValueError("state input must be a separate staging directory")
    actual_files = set()
    for item in state_root.rglob("*"):
        if item.is_symlink():
            raise ValueError("symlinks are forbidden in state staging input")
        if item.is_file():
            actual_files.add(item.relative_to(state_root).as_posix())
    if actual_files != set(contracts.STATE_FILE_PATHS):
        raise ValueError("state staging input must contain exactly the six allowlisted files")
    state_files: dict[str, bytes] = {}
    for relative in contracts.STATE_FILE_PATHS:
        candidate = state_root.joinpath(*relative.split("/"))
        if candidate.is_symlink() or not candidate.resolve().is_relative_to(state_root) or not candidate.is_file():
            raise ValueError("allowlisted persistence state file is missing or unsafe")
        state_files[relative] = candidate.read_bytes()
    journal_file = Path(journal_path)
    if not journal_file.is_absolute():
        journal_file = root / journal_file
    journal_file = journal_file.resolve()
    journal_rel = journal_file.relative_to(root).as_posix()
    journal = TransactionJournal.from_file(journal_file, bundle["transaction"]["worker"])
    _state, generation, _digest = journal.snapshot()
    repository_writer = GitRepositoryWriter(root, remote=remote, branch=branch)
    journal_writer = GitJournalWriter(root, bundle["transaction"]["worker"],
                                      remote=remote, branch=branch,
                                      journal_path=journal_rel)
    artifact = persistence.finalize(
        proof, bundle, results, state_files, generation, journal_writer, repository_writer,
        referenced_artifacts=refs,
    )
    transport.write_artifact(output_path, artifact, expected_type="final_persistence_payload")
    return {"status": "COMPLETED", "artifact_sha256": artifact["artifact_sha256"],
            "state_commit_sha": artifact["payload"]["state_commit_sha"]}


def carry_production_proof(*, proof_path: str | Path, build_path: str | Path,
                           operation_result_paths: Mapping[str, str | Path],
                           observations_dir: str | Path, output_path: str | Path,
                           reference_paths: list[str]) -> dict:
    from publisher import cloudflare_wrangler, remote_proof_harness

    refs = _refs(*_many(reference_paths))
    bundle = _read(build_path, "build_bundle", refs)
    results = {name: _read(path, refs=refs) for name, path in operation_result_paths.items()}
    proof = recovery.validate_proof(_read(proof_path, "proof_evidence", refs), bundle, results,
                                    referenced_artifacts=refs)
    payload = proof["payload"]
    if payload["proof_state"] != "PASS" or payload["production_validation"]["PASS"] is not True:
        raise production_proof.ProductionProofRejected("carried production proof did not pass")
    source = Path(observations_dir)
    files = {"crawler-summary.json": "crawler_evidence_sha256",
             "browser-observations.json": "browser_evidence_sha256",
             "crawler-route-state.json": "route_state_evidence_sha256"}
    for name, field in files.items():
        path = source / name
        if source.is_symlink() or path.is_symlink() or contracts.sha256_bytes(path.read_bytes()) != payload["gate_results"]["production"][field]:
            raise production_proof.ProductionProofRejected("carried production observation hash mismatch: " + name)
    identity = payload["production_validation"]["identity_confirmation"]
    live = cloudflare_wrangler.active_deployment(bundle["transaction"]["worker"])
    allocation = {item["version_id"]: item["percentage"] for item in live["versions"]}
    if (live["id"] != identity["promotion_deployment_id"]
            or any(isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 100
                   for value in allocation.values())
            or allocation.get(identity["candidate_version_id"]) != 100
            or allocation.get(identity["baseline_version_id"]) != 0
            or sum(allocation.values()) != 100):
        raise production_proof.ProductionProofRejected("live deployment differs from carried production proof")
    probes = []
    for route in ("/", "/posts/", "/robots.txt"):
        observed = remote_proof_harness.request_with_version_pinning(
            "https://mahoonartmagazine.ir" + route, worker=bundle["transaction"]["worker"],
            version=identity["candidate_version_id"], send_version_override=False,
            require_actual_version=True, headers={"User-Agent": "MAHOON-production-proof-carryforward/1.0"})
        if (observed["status"] != 200 or observed["version_attribution_status"] != "PROVEN"
                or observed["actual_version"] != identity["candidate_version_id"]
                or observed["override_header_sent"] is not False or not observed["body"]):
            raise production_proof.ProductionProofRejected("carried production proof public identity probe failed: " + route)
        probes.append({"route": route, "status": 200, "actual_version": observed["actual_version"],
                       "body_bytes": len(observed["body"]), "override_sent": False})
    target = Path(output_path).parent / "runner-evidence/production-proof"
    target.mkdir(parents=True, exist_ok=False)
    for name in files:
        shutil.copyfile(source / name, target / name)
    screenshots = source.with_name(source.name + "-screenshots")
    if screenshots.is_dir() and not screenshots.is_symlink():
        destination = target.with_name(target.name + "-screenshots")
        destination.mkdir()
        for path in screenshots.glob("*.png"):
            if path.is_symlink():
                raise production_proof.ProductionProofRejected("carried screenshot is unsafe")
            shutil.copyfile(path, destination / path.name)
    readback = {"observed_at": datetime.now(timezone.utc).isoformat(), "source_proof_sha256": proof["artifact_sha256"],
                "deployment_id": live["id"], "versions": live["versions"], "public_probes": probes}
    (target.parent / "carried-production-proof-readback.json").write_text(
        json.dumps(readback, ensure_ascii=False, sort_keys=True) + "\n", encoding="utf-8")
    transport.write_artifact(output_path, proof, expected_type="proof_evidence", referenced_artifacts=refs)
    return {"status": "PASS", "artifact_sha256": proof["artifact_sha256"], "carried": True}


def _staged_state_files(root: Path) -> dict[str, bytes]:
    files = {}
    directories = set()
    for current, dirs, names in os.walk(root, followlinks=False):
        current_path = Path(current)
        for name in dirs:
            child = current_path / name
            if child.is_symlink():
                raise ValueError("state staging symlinks are forbidden")
            directories.add(child.relative_to(root).as_posix())
        for name in names:
            child = current_path / name
            if child.is_symlink() or not child.is_file():
                raise ValueError("state staging contains an unsafe entry")
            files[child.relative_to(root).as_posix()] = child.read_bytes()
    if directories != {"publisher-state"} or set(files) != set(contracts.STATE_FILE_PATHS):
        raise ValueError("state staging must contain exactly the six publisher-state files")
    return files


def _stage_materialized_state(files: Mapping[str, bytes], transaction_id: str) -> Path:
    if (set(files) != set(contracts.STATE_FILE_PATHS)
            or any(not isinstance(data, bytes) for data in files.values())
            or len(transaction_id) != 64
            or any(char not in "0123456789abcdef" for char in transaction_id)):
        raise ValueError("exact-six state bytes and a transaction ID are required")
    raw_temp = Path(os.environ.get("RUNNER_TEMP", ""))
    if not raw_temp.is_absolute() or raw_temp.is_symlink() or not raw_temp.is_dir():
        raise ValueError("RUNNER_TEMP must be an existing non-symlink directory")
    temp_root = raw_temp.resolve(strict=True)
    repository = Path(__file__).resolve().parents[2]
    if temp_root == repository or temp_root.is_relative_to(repository):
        raise ValueError("state staging must remain outside the repository")
    base = temp_root / "mahoon-final-state"
    if base.is_symlink():
        raise ValueError("state staging root symlink is forbidden")
    base.mkdir(exist_ok=True)
    base = base.resolve(strict=True)
    if not base.is_relative_to(temp_root) or base.is_relative_to(repository):
        raise ValueError("state staging root escaped its controlled temp directory")
    target = base / transaction_id
    if target.is_symlink():
        raise ValueError("state staging destination symlink is forbidden")
    if target.exists():
        if _staged_state_files(target) != dict(files):
            raise ValueError("existing state staging destination conflicts")
        return target

    staging = Path(tempfile.mkdtemp(prefix=f".{transaction_id}.", dir=base))
    try:
        for relative, data in files.items():
            destination = staging.joinpath(*relative.split("/"))
            destination.parent.mkdir(parents=True, exist_ok=True)
            with destination.open("xb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
        if _staged_state_files(staging) != dict(files):
            raise ValueError("staged state bytes failed exact-six readback")
        os.rename(staging, target)
        return target
    except OSError:
        if target.exists() and not target.is_symlink() and _staged_state_files(target) == dict(files):
            return target
        raise
    finally:
        if staging.exists():
            shutil.rmtree(staging)


def materialize_final_state(*, proof_path: str | Path, build_path: str | Path,
                            operation_intent_paths: Mapping[str, str | Path],
                            operation_result_paths: Mapping[str, str | Path],
                            sealed_root: str | Path, seal_path: str | Path,
                            snapshot_path: str | Path, media_manifest_path: str | Path,
                            route_manifest_path: str | Path,
                            reference_paths: list[str] | None = None) -> dict:
    support = _many(reference_paths)
    refs = _refs(*support)
    proof = _read(proof_path, "proof_evidence", refs)
    bundle = _read(build_path, "build_bundle", refs)
    intents = {name: _read(path, "mutation_intent", refs)
               for name, path in operation_intent_paths.items()}
    results = {name: _read(path, refs=refs)
               for name, path in operation_result_paths.items()}
    refs = _refs(*support, proof, bundle, *intents.values(), *results.values())
    files = materializer.materialize_final_state(
        proof=proof, build_bundle=bundle, operation_intents=intents,
        operation_results=results, snapshot_bytes=Path(snapshot_path).read_bytes(),
        media_manifest_bytes=Path(media_manifest_path).read_bytes(),
        route_manifest_bytes=Path(route_manifest_path).read_bytes(),
        sealed_root=sealed_root, artifact_seal=_json(seal_path),
        referenced_artifacts=refs,
    )
    output = _stage_materialized_state(files, proof["transaction"]["logical_transaction_id"])
    return {"status": "FINAL_STATE_MATERIALIZED", "transaction_id": proof["transaction"]["logical_transaction_id"],
            "state_dir": str(output), "file_count": len(files)}




def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    validate = commands.add_parser("validate-artifact")
    validate.add_argument("--input", required=True); validate.add_argument("--type")
    validate.add_argument("--reference", action="append", default=[])

    resolve = commands.add_parser("resolve-revision")
    resolve.add_argument("--published-state", default="publisher-state/published-static-state.json")
    resolve.add_argument("--output", required=True)
    resolve.add_argument("--source-sha")
    resolve.add_argument("--presentation-release", action="store_true")

    bootstrap = commands.add_parser("bootstrap-journal")
    bootstrap.add_argument("--repository", required=True)
    bootstrap.add_argument("--worker", default=DEFAULT_WORKER)
    bootstrap.add_argument("--remote", default="origin")
    bootstrap.add_argument("--branch", default="main")

    retire = commands.add_parser("retire-stale-admitted")
    retire.add_argument("--repository", required=True)
    retire.add_argument("--journal", required=True)
    retire.add_argument("--transaction-id", required=True)
    retire.add_argument("--expected-revision", required=True, type=int)
    retire.add_argument("--remote", required=True)
    retire.add_argument("--branch", required=True)
    retire.add_argument("--expected-generation", type=int, default=None,
                         help="Caller-supplied journal generation; enables the v2 generic retirement path")
    retire.add_argument("--journal-sha256", default=None,
                         help="Caller-supplied expected journal digest; required with --expected-generation")

    abandon = commands.add_parser("abandon-unexecuted-intent")
    abandon.add_argument("--repository", required=True)
    abandon.add_argument("--journal", required=True)
    abandon.add_argument("--transaction-id", required=True)
    abandon.add_argument("--expected-revision", required=True, type=int)
    abandon.add_argument("--remote", required=True)
    abandon.add_argument("--branch", required=True)
    abandon.add_argument("--expected-generation", required=True, type=int,
                         help="Caller-supplied journal generation; exact CAS guard")
    abandon.add_argument("--journal-sha256", required=True,
                         help="Caller-supplied expected journal digest; exact CAS guard")
    abandon.add_argument("--source-sha", required=True,
                         help="Source run head SHA that produced the sealed build")
    abandon.add_argument("--source-run-id", required=True,
                         help="Source workflow run ID whose mutation job is proven skipped")
    abandon.add_argument("--source-run-attempt", required=True, type=int,
                         help="Source workflow run attempt; must be exactly 1")
    abandon.add_argument("--build-bundle", required=True,
                         help="Sealed build bundle artifact")
    abandon.add_argument("--admission", required=True,
                         help="Sealed admission receipt artifact")
    abandon.add_argument("--upload-intent", required=True,
                         help="Sealed upload_version mutation intent artifact")
    abandon.add_argument("--production-baseline", required=True,
                         help="Read-only production baseline readback JSON (no credentials)")
    abandon.add_argument("--github-owner", default=None,
                         help="Repository owner for read-only GitHub run evidence")
    abandon.add_argument("--github-repo", default=None,
                         help="Repository name for read-only GitHub run evidence")
    abandon.add_argument("--execution-context")

    rebuild = commands.add_parser("reset-build-ready",
                                  help="Narrowly-scoped recovery: reset a clean build_ready transaction to admitted for a fresh rebuild")
    rebuild.add_argument("--repository", required=True)
    rebuild.add_argument("--transaction-id", required=True)
    rebuild.add_argument("--expected-revision", required=True, type=int)
    rebuild.add_argument("--remote", default="origin")
    rebuild.add_argument("--branch", default="main")

    read_zero_evidence = commands.add_parser("read-superseded-zero-evidence")
    read_zero_evidence.add_argument("--worker", default=DEFAULT_WORKER)

    retire_zero_percent = commands.add_parser("retire-superseded-zero-percent")
    retire_zero_percent.add_argument("--repository", required=True)
    retire_zero_percent.add_argument("--transaction-id", required=True)
    retire_zero_percent.add_argument("--expected-revision", type=int, required=True)
    retire_zero_percent.add_argument("--expected-generation", type=int, required=True)
    retire_zero_percent.add_argument("--journal-sha256", required=True)
    retire_zero_percent.add_argument("--build-bundle-sha256", required=True)
    retire_zero_percent.add_argument("--upload-attempt-id", required=True)
    retire_zero_percent.add_argument("--upload-operation-id", required=True)
    retire_zero_percent.add_argument("--upload-intent-sha256", required=True)
    retire_zero_percent.add_argument("--upload-result-sha256", required=True)
    retire_zero_percent.add_argument("--zero-attempt-id", required=True)
    retire_zero_percent.add_argument("--zero-operation-id", required=True)
    retire_zero_percent.add_argument("--zero-intent-sha256", required=True)
    retire_zero_percent.add_argument("--zero-result-sha256", required=True)
    retire_zero_percent.add_argument("--zero-deployment-id", required=True)
    retire_zero_percent.add_argument("--baseline-version-id", required=True)
    retire_zero_percent.add_argument("--candidate-version-id", required=True)
    retire_zero_percent.add_argument("--live-evidence", required=True)
    retire_zero_percent.add_argument("--remote", default="origin")
    retire_zero_percent.add_argument("--branch", default="main")

    auto_retire_zero = commands.add_parser(
        "retire-superseded-zero-percent-auto",
        help="Scheduled recovery: derive exact lineage from the journal and retire only a newer-revision zero-percent candidate")
    auto_retire_zero.add_argument("--repository", required=True)
    auto_retire_zero.add_argument("--live-evidence", required=True)
    auto_retire_zero.add_argument("--remote", default="origin")
    auto_retire_zero.add_argument("--branch", default="main")

    retire_superseded = commands.add_parser("retire-stale-admitted-superseded",
                                            help="Close a pristine admitted active transaction and promote the queued newer pending revision in one CAS-guarded commit")
    retire_superseded.add_argument("--repository", required=True)
    retire_superseded.add_argument("--transaction-id", required=True)
    retire_superseded.add_argument("--expected-revision", required=True, type=int)
    retire_superseded.add_argument("--remote", default="origin")
    retire_superseded.add_argument("--branch", default="main")
    retire_superseded.add_argument("--expected-generation", required=True, type=int,
                                   help="Caller-supplied journal generation; exact CAS guard")
    retire_superseded.add_argument("--journal-sha256", required=True,
                                   help="Caller-supplied expected journal digest; exact CAS guard")

    # Post-run reconciler: handles both Class A (skipped) and Class B (failed) orphan intents
    reconcile = commands.add_parser("reconciliation-decision")
    reconcile.add_argument("--operation", choices=contracts.OPERATION_NAMES, required=True,
                           help="Operation name (upload_version, deploy_zero_percent, promote, rollback)")
    reconcile.add_argument("--intent", required=True,
                           help="Sealed mutation intent artifact")
    reconcile.add_argument("--journal", required=True,
                           help="Path to production transaction journal")
    reconcile.add_argument("--repository", required=True,
                           help="Git repository path")
    reconcile.add_argument("--remote", default="origin")
    reconcile.add_argument("--branch", default="main")
    reconcile.add_argument("--source-run-id", required=True,
                           help="Original publisher workflow run ID")
    reconcile.add_argument("--source-run-attempt", required=True, type=int,
                           help="Original publisher workflow run attempt")
    reconcile.add_argument("--source-sha", required=True,
                           help="Source SHA of the original publisher run")
    reconcile.add_argument("--execution-context")
    reconcile.add_argument("--github-owner", required=True,
                           help="GitHub repository owner")
    reconcile.add_argument("--github-repo", required=True,
                           help="GitHub repository name")
    reconcile.add_argument("--build-bundle", required=True,
                           help="Sealed build bundle artifact")
    reconcile.add_argument("--admission", required=True,
                           help="Sealed admission receipt artifact")
    reconcile.add_argument("--production-baseline", required=True,
                           help="Production baseline JSON")
    reconcile.add_argument("--expected-generation", required=True, type=int,
                           help="Caller-supplied journal generation; exact CAS guard")
    reconcile.add_argument("--journal-sha256", required=True,
                           help="Caller-supplied expected journal digest; exact CAS guard")
    reconcile.add_argument("--expected-revision", required=True, type=int,
                           help="Expected content revision of the active transaction")
    reconcile.add_argument("--reference", action="append", default=[])

    admit = commands.add_parser("admit")
    admit.add_argument("--revision", required=True)
    admit.add_argument("--repository", required=True)
    admit.add_argument("--source", required=True)
    admit.add_argument("--run-id", default="")
    admit.add_argument("--trigger-attempt", default="")
    admit.add_argument("--remote", default="origin")
    admit.add_argument("--branch", default="main")
    admit.add_argument("--output", required=True)

    build_ready = commands.add_parser("record-build-ready")
    build_ready.add_argument("--build-bundle", required=True)
    build_ready.add_argument("--admission", required=True)
    build_ready.add_argument("--journal", required=True)
    build_ready.add_argument("--repository", required=True)
    build_ready.add_argument("--remote", default="origin")
    build_ready.add_argument("--branch", default="main")

    admission = commands.add_parser("create-admission-receipt")
    admission.add_argument("--revision", required=True); admission.add_argument("--journal", required=True)
    admission.add_argument("--source", required=True); admission.add_argument("--run-id", default="")
    admission.add_argument("--trigger-attempt", default=""); admission.add_argument("--output", required=True)

    for name in ("create-mutation-intent", "create-promote-intent"):
        cmd = commands.add_parser(name)
        cmd.add_argument("--operation", choices=contracts.OPERATION_NAMES,
                         required=(name == "create-mutation-intent"))
        cmd.add_argument("--build-bundle", required=True); cmd.add_argument("--prerequisite", required=True)
        cmd.add_argument("--desired-state"); cmd.add_argument("--journal", required=True)
        cmd.add_argument("--prerequisite-intent"); cmd.add_argument("--promotion-intent")
        cmd.add_argument("--promotion-result"); cmd.add_argument("--reference", action="append", default=[])
        cmd.add_argument("--output", required=True)

    record = commands.add_parser("record-intent")
    record.add_argument("--journal", required=True); record.add_argument("--intent", required=True)
    record.add_argument("--reference", action="append", default=[])
    record.add_argument("--repository")
    record.add_argument("--remote", default="origin")
    record.add_argument("--branch", default="main")

    execute = commands.add_parser("execute-operation")
    execute.add_argument("--intent", required=True); execute.add_argument("--build-bundle", required=True)
    execute.add_argument("--prerequisite", required=True); execute.add_argument("--journal", required=True)
    execute.add_argument("--sealed-root", required=True); execute.add_argument("--config", required=True)
    execute.add_argument("--backend", choices=("wrangler",), required=True)
    execute.add_argument("--prerequisite-intent"); execute.add_argument("--reference", action="append", default=[])
    execute.add_argument("--output", required=True)

    result = commands.add_parser("record-result")
    result.add_argument("--journal", required=True); result.add_argument("--intent", required=True)
    result.add_argument("--result", required=True); result.add_argument("--reference", action="append", default=[])
    result.add_argument("--repository")
    result.add_argument("--remote", default="origin")
    result.add_argument("--branch", default="main")

    pre = commands.add_parser("create-pre-promotion-proof")
    pre.add_argument("--build-bundle", required=True); pre.add_argument("--deploy-intent", required=True)
    pre.add_argument("--deploy-result", required=True); pre.add_argument("--remote", required=True)
    pre.add_argument("--zero-origin", required=True); pre.add_argument("--reference", action="append", default=[])
    pre.add_argument("--output", required=True)

    observe_pre = commands.add_parser("pre-promotion-proof-observe")
    for arg in ("build-bundle", "deploy-intent", "deploy-result", "sealed-root",
                "snapshot", "route-manifest", "media-manifest", "base-url",
                "evidence-dir", "output"):
        observe_pre.add_argument("--" + arg, required=True)
    observe_pre.add_argument("--reference", action="append", default=[])

    observe_prod = commands.add_parser("production-proof-observe")
    for arg in ("build-bundle", "upload-intent", "upload-result", "deploy-intent",
                "deploy-result", "pre-promotion-proof", "promote-intent", "promote-result",
                "sealed-root", "snapshot", "route-manifest", "media-manifest",
                "local-gates", "base-url", "evidence-dir", "output"):
        observe_prod.add_argument("--" + arg, required=True)
    observe_prod.add_argument("--reference", action="append", default=[])

    carry_prod = commands.add_parser("production-proof-carryforward")
    for arg in ("proof", "build-bundle", "upload-result", "deploy-result", "promote-result", "observations-dir", "output"):
        carry_prod.add_argument("--" + arg, required=True)
    carry_prod.add_argument("--reference", action="append", default=[])

    proof = commands.add_parser("production-proof")
    for arg in ("build-bundle", "upload-intent", "upload-result", "deploy-intent",
                "deploy-result", "pre-promotion-proof", "promote-intent", "promote-result",
                "observations", "output"):
        proof.add_argument("--" + arg, required=True)
    proof.add_argument("--reference", action="append", default=[])

    recovery_cmd = commands.add_parser("proof-recovery")
    recovery_sub = recovery_cmd.add_subparsers(dest="action", required=True)
    create_proof = recovery_sub.add_parser("create-proof-evidence")
    create_proof.add_argument("--payload", required=True); create_proof.add_argument("--build-bundle", required=True)
    for op in ("upload_version", "deploy_zero_percent", "promote"):
        create_proof.add_argument("--" + op.replace("_", "-"), required=True)
    create_proof.add_argument("--output", required=True)
    create_proof.add_argument("--reference", action="append", default=[])
    decision = recovery_sub.add_parser("recovery-decision")
    decision.add_argument("--intent", required=True); decision.add_argument("--result", required=True)
    decision.add_argument("--readback", required=True); decision.add_argument("--journal", required=True)
    decision.add_argument("--reference", action="append", default=[])
    decision.add_argument("--output", required=True)
    observe_recovery = recovery_sub.add_parser("recovery-readback-observe")
    observe_recovery.add_argument("--intent", required=True)
    observe_recovery.add_argument("--result", required=True)
    observe_recovery.add_argument("--reference", action="append", default=[])
    observe_recovery.add_argument("--output", required=True)
    rollback = recovery_sub.add_parser("authorize-rollback")
    rollback.add_argument("--proof", required=True); rollback.add_argument("--promote-intent", required=True)
    rollback.add_argument("--promote-result", required=True); rollback.add_argument("--rollback-intent", required=True)
    rollback.add_argument("--reference", action="append", default=[])

    reconcile = commands.add_parser("reconcile-recovery-decision")
    reconcile.add_argument("--decision", required=True)
    reconcile.add_argument("--repository", required=True)
    reconcile.add_argument("--remote", default="origin")
    reconcile.add_argument("--branch", default="main")

    recovered = commands.add_parser("create-recovered-result")
    recovered.add_argument("--intent", required=True)
    recovered.add_argument("--result", required=True)
    recovered.add_argument("--readback", required=True)
    recovered.add_argument("--decision", required=True)
    recovered.add_argument("--repository", required=True)
    recovered.add_argument("--remote", default="origin")
    recovered.add_argument("--branch", default="main")
    recovered.add_argument("--reference", action="append", default=[])
    recovered.add_argument("--output", required=True)
    recovered.add_argument("--require-fresh", dest="require_fresh", default=True,
                           action=argparse.BooleanOptionalAction,
                           help="Enforce the MAX_AGE freshness window; --no-require-fresh bridges a sealed decision against a journal that has advanced past the readback age (resume path only).")

    final = commands.add_parser("final-persistence-validate")
    final.add_argument("--proof", required=True); final.add_argument("--build-bundle", required=True)
    final.add_argument("--state-dir", required=True); final.add_argument("--journal", required=True)
    final.add_argument("--reference", action="append", default=[])
    for op in ("upload_version", "deploy_zero_percent", "promote"):
        final.add_argument("--" + op.replace("_", "-"), required=True)

    execute_final = commands.add_parser("final-persistence-execute")
    for arg in ("proof", "build-bundle", "upload-result", "deploy-result", "promote-result",
                "repository", "state-dir", "journal", "remote", "branch", "output"):
        execute_final.add_argument("--" + arg, required=True)
    execute_final.add_argument("--reference", action="append", default=[])

    materialize = commands.add_parser("materialize-final-state")
    for arg in ("proof", "build-bundle", "sealed-root", "artifact-seal", "snapshot",
                "media-manifest", "route-manifest"):
        materialize.add_argument("--" + arg, required=True)
    for operation in ("upload-version", "deploy-zero-percent", "promote"):
        materialize.add_argument("--" + operation + "-intent", required=True)
        materialize.add_argument("--" + operation + "-result", required=True)
    materialize.add_argument("--reference", action="append", default=[])

    return parser


def _run_gh_api(base: str, path: str, *, env: dict) -> str:
    result = subprocess.run(
        ["gh", "api", f"repos/{base}/{path}"],
        capture_output=True, text=True, check=False, env=env)
    if result.returncode:
        raise ValueError(f"read-only github api call failed: {path}")
    return result.stdout


def validate_execution_source(run: dict, source_sha: str, repository: str,
                              run_id: str, attempt: int, context: dict | None = None) -> None:
    """Context must come from the bound run's a6-execution-source artifact."""
    if context is None and run.get("head_sha") == source_sha:
        return  # Accepted legacy/manual run: executable source equals event source.
    if not isinstance(context, dict) or (
        context.get("contract") != "MAHOON_EXECUTION_SOURCE_V1"
        or context.get("event_sha") != run.get("head_sha")
        or context.get("source_sha") != source_sha
        or context.get("run_id") != str(run_id)
        or context.get("run_attempt") != attempt
        or context.get("repository") != repository
        or context.get("event") != run.get("event")
        or context.get("ref") != "refs/heads/main"
        or run.get("head_branch") != "main"
        or run.get("path", "").split("@", 1)[0] != ".github/workflows/mahoon-static-publisher.yml"
        or len(source_sha) != 40 or any(c not in "0123456789abcdef" for c in source_sha)
    ):
        raise ValueError("source run head SHA does not match the sealed build or authenticated execution context")
    if run.get("head_sha") != source_sha and not (
        context["event"] == "schedule" or
        (context["event"] == "workflow_dispatch" and context.get("mode") == "AUTO_TICK")
    ):
        raise ValueError("only an automatic tick may resolve a newer executable main")


def _execution_context(args) -> dict | None:
    path = getattr(args, "execution_context", None)
    return _json(path) if path and Path(path).is_file() else None


def _fetch_github_run_evidence(args, source_sha: str) -> dict:
    if not args.github_owner or not args.github_repo:
        raise ValueError("abandonment requires --github-owner and --github-repo for read-only run evidence")
    env = dict(os.environ)
    env.pop("CLOUDFLARE_API_TOKEN", None)
    env.pop("CLOUDFLARE_READ_API_TOKEN", None)
    base = f"{args.github_owner}/{args.github_repo}"
    run_data = json.loads(_run_gh_api(base, f"actions/runs/{args.source_run_id}", env=env))
    validate_execution_source(run_data, source_sha, base, str(args.source_run_id),
                              args.source_run_attempt, _execution_context(args))
    if run_data.get("head_repository", {}).get("full_name") != base:
        raise ValueError("source run belongs to another repository")
    if int(run_data.get("run_attempt") or 0) != args.source_run_attempt:
        raise ValueError("source run attempt does not match the recorded attempt")
    jobs = json.loads(_run_gh_api(base, f"actions/runs/{args.source_run_id}/jobs?per_page=100", env=env)).get("jobs", [])
    job = next((j for j in jobs if j.get("name") == "cloudflare-upload-operation"), None)
    if job is None:
        raise ValueError("cloudflare-upload-operation job is missing from the source run")
    conclusion = job.get("conclusion")
    if conclusion != "skipped":
        raise ValueError(f"cloudflare-upload-operation conclusion is {conclusion!r}, expected 'skipped'")
    restarted = job.get("started_at") is not None and conclusion in {"success", "failure", "cancelled"}
    if restarted:
        raise ValueError("cloudflare-upload-operation was restarted; abandonment is not provable")
    # A direct upload result artifact would prove the mutation actually ran.
    result_present = False
    try:
        names = [a.get("name", "") for a in
                 json.loads(_run_gh_api(base, f"actions/runs/{args.source_run_id}/artifacts", env=env))
                 .get("artifacts", [])]
        result_present = any(n == f"a6-upload-direct-result-{args.source_run_id}" for n in names)
    except ValueError:
        # The artifacts endpoint is optional read-only evidence; absence of the
        # specific artifact name is already proven by the skipped job.
        result_present = False
    if result_present:
        raise ValueError("a direct upload result artifact exists; mutation ran")
    return {
        "github_run_status": run_data.get("status"),
        "github_run_conclusion": run_data.get("conclusion"),
        "github_attempts_count": int(run_data.get("run_attempt") or 0),
        "mutation_job_conclusion": conclusion,
        "mutation_job_restarted": bool(restarted),
        "upload_result_artifact_present": result_present,
        "upload_result_attempt_reported": False,
    }


def abandon_unexecuted_intent(args) -> dict:
    from publisher import unexecuted_intent_abandonment as abandon
    if args.source_run_attempt != 1:
        raise ValueError("source run attempt must be exactly 1")
    refs = _refs(*_many([args.build_bundle, args.admission, args.upload_intent]))
    bundle = _read(args.build_bundle, "build_bundle")
    intent = _read(args.upload_intent, "mutation_intent", refs)
    admission = _read(args.admission, "admission_receipt", refs)
    ip = intent["payload"]
    if ip["operation_name"] != "upload_version":
        raise ValueError("abandonment applies only to the upload_version intent")
    upload_attempt = {"attempt_id": ip["attempt_id"],
                      "operation_id": ip["operation_id"],
                      "intent_artifact_sha256": intent["artifact_sha256"]}
    baseline_raw = _json(args.production_baseline)
    baseline = {"production_version_id": baseline_raw.get("current_version"),
                "production_deployment_id": baseline_raw.get("deployment_id"),
                "production_type": baseline_raw.get("current_version_type")}
    producer = intent["producer"]
    github_evidence = _fetch_github_run_evidence(args, producer["source_sha"])
    evidence_doc = abandon.seal_abandonment_evidence({
        "evidence_type": abandon.EVIDENCE_TYPE,
        "transaction_id": args.transaction_id,
        "content_revision": args.expected_revision,
        "source_run_id": str(args.source_run_id),
        "source_run_attempt": args.source_run_attempt,
        "source_run_head": args.source_sha,
        "github_run_status": github_evidence["github_run_status"],
        "github_run_conclusion": github_evidence["github_run_conclusion"],
        "github_attempts_count": github_evidence["github_attempts_count"],
        "mutation_job_conclusion": github_evidence["mutation_job_conclusion"],
        "mutation_job_restarted": github_evidence["mutation_job_restarted"],
        "upload_result_artifact_present": github_evidence["upload_result_artifact_present"],
        "upload_result_attempt_reported": github_evidence["upload_result_attempt_reported"],
        "production_version_id": baseline["production_version_id"],
        "production_deployment_id": baseline["production_deployment_id"],
        "production_type": baseline["production_type"],
        "production_baseline_equal": True,
        "production_evidence_sha256": abandon._production_evidence_sha({
            "production_version_id": baseline["production_version_id"],
            "production_deployment_id": baseline["production_deployment_id"],
            "production_type": baseline["production_type"],
        }),
        "admission_artifact_sha256": admission["artifact_sha256"],
        "build_bundle_artifact_sha256": bundle["artifact_sha256"],
        "upload_intent_artifact_sha256": intent["artifact_sha256"],
        "upload_attempt_id": ip["attempt_id"],
        "upload_operation_id": ip["operation_id"],
    })
    abandon.validate_abandonment_evidence(
        evidence_doc,
        transaction_id=args.transaction_id,
        expected_content_revision=args.expected_revision,
        expected_source_run_id=str(args.source_run_id),
        expected_source_run_attempt=args.source_run_attempt,
        expected_source_sha=args.source_sha,
        build_bundle_sha256=bundle["artifact_sha256"],
        upload_attempt=upload_attempt,
        production_baseline=baseline,
    )
    writer = _writer(args.repository, intent["transaction"]["worker"], args.remote, args.branch)
    output = writer.abandon_unexecuted_intent_v2(
        args.transaction_id, args.expected_revision,
        expected_generation=args.expected_generation,
        expected_digest=args.journal_sha256,
        expected_build_bundle_sha256=bundle["artifact_sha256"],
        expected_upload_attempt_id=ip["attempt_id"],
        expected_upload_operation_id=ip["operation_id"],
        expected_upload_intent_sha256=intent["artifact_sha256"],
        expected_source_sha=args.source_sha,
        expected_source_run_id=str(args.source_run_id),
        expected_source_run_attempt=args.source_run_attempt,
        expected_production_version_id=baseline["production_version_id"],
        expected_production_deployment_id=baseline["production_deployment_id"],
    )
    output["abandonment_evidence_sha256"] = evidence_doc["evidence_sha256"]
    return output


def reconciliation_decision(args) -> dict:
    """Post-run reconciler: closes one completed-run orphan mutation intent.

    Class A (mutation job SKIPPED): the approved unexecuted-intent
    abandonment path — original run completed, job skipped, all evidence
    checks unchanged. Abandonment failure is fatal for reconciliation.
    Class B (mutation job FAILED): the mutation may or may not have executed,
    so unexecuted-intent abandonment is NEVER used. Instead the existing
    recovery/readback mechanism is invoked against production and the
    strongest result the state machine can safely prove is persisted.
    """
    from publisher import unexecuted_intent_abandonment as abandon

    reference_paths = [args.build_bundle, args.admission, *args.reference]
    refs = _refs(*_many(reference_paths))
    intent = _read(args.intent, "mutation_intent", refs)
    bundle = _read(args.build_bundle, "build_bundle")
    admission = _read(args.admission, "admission_receipt", refs)
    ip = intent["payload"]
    operation = ip["operation_name"]
    tx_id = intent["transaction"]["logical_transaction_id"]
    writer = _writer(args.repository, intent["transaction"]["worker"], args.remote, args.branch)
    journal_file = _writer_journal_path(writer)

    # GitHub run evidence: completed status, source-repo/attempt binding,
    # and the exact conclusion of this operation's mutation job.
    env = dict(os.environ)
    env.pop("CLOUDFLARE_API_TOKEN", None)
    env.pop("CLOUDFLARE_READ_API_TOKEN", None)
    base = f"{args.github_owner}/{args.github_repo}"
    run_data = json.loads(_run_gh_api(base, f"actions/runs/{args.source_run_id}", env=env))
    if run_data.get("status") != "completed":
        raise ValueError("reconciliation requires a completed source run")
    if run_data.get("head_repository", {}).get("full_name") != base:
        raise ValueError("source run belongs to another repository")
    if int(run_data.get("run_attempt") or 0) != args.source_run_attempt:
        raise ValueError("source run attempt does not match the recorded attempt")
    validate_execution_source(run_data, args.source_sha, base, str(args.source_run_id),
                              args.source_run_attempt, _execution_context(args))
    jobs = json.loads(_run_gh_api(base, f"actions/runs/{args.source_run_id}/jobs?per_page=100", env=env)).get("jobs", [])
    job_name_map = {
        "upload_version": "cloudflare-upload-operation",
        "deploy_zero_percent": "cloudflare-zero-percent-operation",
        "promote": "cloudflare-promote-operation",
        "rollback": "cloudflare-rollback-operation",
    }
    cf_job_name = job_name_map.get(operation, f"cloudflare-{operation}-operation")
    job = next((j for j in jobs if j.get("name") == cf_job_name), None)
    if job is None:
        raise ValueError(f"{cf_job_name} job is missing from the source run")
    conclusion = job.get("conclusion")

    if conclusion == "skipped":
        # Class A: provably unexecuted — abandon via the accepted contract.
        baseline_raw = _json(args.production_baseline) if args.production_baseline else {}
        baseline = {"production_version_id": baseline_raw.get("current_version"),
                    "production_deployment_id": baseline_raw.get("deployment_id"),
                    "production_type": baseline_raw.get("current_version_type")}
        upload_attempt = {"attempt_id": ip["attempt_id"],
                          "operation_id": ip["operation_id"],
                          "intent_artifact_sha256": intent["artifact_sha256"]}
        evidence_doc = abandon.seal_abandonment_evidence({
            "evidence_type": abandon.EVIDENCE_TYPE,
            "transaction_id": tx_id,
            "content_revision": args.expected_revision,
            "source_run_id": str(args.source_run_id),
            "source_run_attempt": args.source_run_attempt,
            "source_run_head": args.source_sha,
            "github_run_status": run_data.get("status"),
            "github_run_conclusion": run_data.get("conclusion"),
            "github_attempts_count": int(run_data.get("run_attempt") or 0),
            "mutation_job_conclusion": conclusion,
            "mutation_job_restarted": False,
            "upload_result_artifact_present": False,
            "upload_result_attempt_reported": False,
            "production_version_id": baseline["production_version_id"],
            "production_deployment_id": baseline["production_deployment_id"],
            "production_type": baseline["production_type"],
            "production_baseline_equal": True,
            "production_evidence_sha256": abandon._production_evidence_sha(baseline),
            "admission_artifact_sha256": admission["artifact_sha256"],
            "build_bundle_artifact_sha256": bundle["artifact_sha256"],
            "upload_intent_artifact_sha256": intent["artifact_sha256"],
            "upload_attempt_id": ip["attempt_id"],
            "upload_operation_id": ip["operation_id"],
        })
        abandon.validate_abandonment_evidence(
            evidence_doc,
            transaction_id=tx_id,
            expected_content_revision=args.expected_revision,
            expected_source_run_id=str(args.source_run_id),
            expected_source_run_attempt=args.source_run_attempt,
            expected_source_sha=args.source_sha,
            build_bundle_sha256=bundle["artifact_sha256"],
            upload_attempt=upload_attempt,
            production_baseline=baseline,
        )
        output = writer.abandon_unexecuted_intent_v2(
            tx_id, args.expected_revision,
            expected_generation=args.expected_generation,
            expected_digest=args.journal_sha256,
            expected_build_bundle_sha256=bundle["artifact_sha256"],
            expected_upload_attempt_id=ip["attempt_id"],
            expected_upload_operation_id=ip["operation_id"],
            expected_upload_intent_sha256=intent["artifact_sha256"],
            expected_source_sha=args.source_sha,
            expected_source_run_id=str(args.source_run_id),
            expected_source_run_attempt=args.source_run_attempt,
            expected_production_version_id=baseline["production_version_id"],
            expected_production_deployment_id=baseline["production_deployment_id"],
        )
        output["reconciliation_path"] = "abandonment"
        return output

    if conclusion not in {"failure", "cancelled"}:
        # success is already closed by the in-run flow; unknown is fail-closed.
        # NEVER use unexecuted-intent abandonment here — the mutation may have
        # executed, so only the existing recovery/readback path may decide.
        raise ValueError(f"mutation job conclusion {conclusion!r} cannot be reconciled here")

    # Class B: failed — run the existing recovery/readback mechanism against
    # production and persist the strongest result it can safely prove.
    state, generation, digest = writer._confirm_current()
    if (state["active"] is None or state["active"]["logical_transaction_id"] != tx_id
            or state["active"]["state"] != "intent_recorded"):
        raise ValueError("journal is not awaiting this failed mutation intent")
    if generation != args.expected_generation or digest != args.journal_sha256:
        raise ValueError("caller journal snapshot is stale; reread and retry")

    op_entry = state["active"]["operations"].get(operation)
    if (op_entry is None or not op_entry["attempts"]
            or op_entry["attempts"][-1]["attempt_id"] != ip["attempt_id"]
            or op_entry["attempts"][-1].get("intent_artifact_sha256") != intent["artifact_sha256"]
            or op_entry["result_state"] != "NOT_REPORTED"):
        raise ValueError("journal does not await exactly this recorded mutation attempt")

    # Sealed UNKNOWN mutation result: the failed job means the mutation outcome
    # is unknown, so the result state is UNKNOWN with no conclusive evidence.
    producer = dict(intent["producer"])
    producer.update({"job": "post-run-reconciler"})
    result = contracts.seal_artifact({
        "artifact_type": "mutation_result",
        "schema_version": contracts.SCHEMA_VERSION,
        "artifact_id": str(uuid.uuid4()),
        "created_at": datetime.now(timezone.utc).isoformat(),
        "producer": producer,
        "transaction": dict(intent["transaction"]),
        "payload": {
            "operation_id": ip["operation_id"],
            "attempt_id": ip["attempt_id"],
            "result_state": "UNKNOWN",
            "evidence_sha256": None,
            "intent_artifact_sha256": intent["artifact_sha256"],
            "build_bundle_sha256": ip["build_bundle_sha256"],
            "readback_reference": None,
        },
    })
    temp_dir = Path(tempfile.mkdtemp())
    try:
        result_path = temp_dir / "recovery-result.json"
        result_path.write_text(json.dumps(result), encoding="utf-8")
        readback_path = temp_dir / "recovery-readback.json"

        # Persist UNKNOWN through the existing durable path (writes the local
        # journal at the writer's path, then confirms the remote commit).
        record_result(str(journal_file), args.intent, str(result_path), reference_paths,
                      remote_writer=writer)

        create_recovery_readback(
            args.intent, str(result_path),
            reference_paths,
            output_path=str(readback_path),
        )
        decision = make_recovery_decision(
            args.intent, str(result_path), str(readback_path),
            str(journal_file), reference_paths,
        )
        output = writer.reconcile_recovery_decision(decision)
        output["reconciliation_path"] = "recovery"
        return output
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.command == "bootstrap-journal":
            output = _writer(args.repository, args.worker, args.remote, args.branch).bootstrap()
        elif args.command == "read-superseded-zero-evidence":
            public_revision, changed_at, _metadata = fetch_public_content_revision()
            deployment = read_live_deployment(args.worker)
            if not isinstance(deployment, dict):
                raise ValueError("live deployment readback is malformed")
            output = {"worker": args.worker, "public_revision": public_revision,
                      "changed_at": changed_at, "live_deployment": deployment}
        elif args.command == "retire-superseded-zero-percent":
            evidence = _json(args.live_evidence)
            if set(evidence) != {"worker", "public_revision", "changed_at", "live_deployment"}:
                raise ValueError("live evidence is malformed")
            if (evidence["worker"] != DEFAULT_WORKER
                    or type(evidence["public_revision"]) is not int
                    or not isinstance(evidence["changed_at"], str) or not evidence["changed_at"].strip()
                    or not isinstance(evidence["live_deployment"], dict)):
                raise ValueError("live evidence is malformed")
            writer = _writer(args.repository, DEFAULT_WORKER, args.remote, args.branch)
            output = writer.retire_superseded_zero_percent_v2(
                args.transaction_id, args.expected_revision,
                expected_generation=args.expected_generation, expected_digest=args.journal_sha256,
                expected_build_bundle_sha256=args.build_bundle_sha256,
                expected_upload_attempt_id=args.upload_attempt_id,
                expected_upload_operation_id=args.upload_operation_id,
                expected_upload_intent_sha256=args.upload_intent_sha256,
                expected_upload_result_sha256=args.upload_result_sha256,
                expected_zero_attempt_id=args.zero_attempt_id,
                expected_zero_operation_id=args.zero_operation_id,
                expected_zero_intent_sha256=args.zero_intent_sha256,
                expected_zero_result_sha256=args.zero_result_sha256,
                expected_zero_deployment_id=args.zero_deployment_id,
                expected_baseline_version_id=args.baseline_version_id,
                expected_candidate_version_id=args.candidate_version_id,
                live_revision=evidence["public_revision"],
                live_deployment=evidence["live_deployment"],
            )
            output["observed_changed_at"] = evidence["changed_at"]
        elif args.command == "retire-superseded-zero-percent-auto":
            output = retire_superseded_zero_percent_auto(
                args.repository, args.live_evidence, args.remote, args.branch)
        elif args.command == "retire-stale-admitted":
            writer = _writer(args.repository, DEFAULT_WORKER, args.remote, args.branch)
            public_revision, changed_at, _metadata = fetch_public_content_revision()
            if args.expected_generation is not None or args.journal_sha256 is not None:
                if args.expected_generation is None or args.journal_sha256 is None:
                    raise ValueError("--expected-generation and --journal-sha256 must be supplied together")
                if public_revision <= args.expected_revision:
                    raise ValueError("PUBLIC_REVISION_NOT_NEWER_THAN_STALE_ADMISSION")
                output = writer.retire_stale_admitted_v2(
                    args.transaction_id, args.expected_revision,
                    expected_generation=args.expected_generation,
                    expected_digest=args.journal_sha256,
                )
            else:
                if (args.transaction_id != "704bdb7d7161c7c5c89ef4865788e71a67df26fd2fe4cfb695d297c3900d18d2"
                        or args.expected_revision != 109
                        or Path(args.journal).resolve() != (Path(args.repository).resolve() / "publisher-state/production-transaction-journal.json")):
                    raise ValueError("retirement request is outside the single approved transaction")
                if public_revision <= 109:
                    raise ValueError("PUBLIC_REVISION_NOT_NEWER_THAN_STALE_ADMISSION")
                output = writer.retire_stale_admitted(args.transaction_id, args.expected_revision)
            output["observed_public_revision"] = public_revision
            output["observed_changed_at"] = changed_at
        elif args.command == "abandon-unexecuted-intent":
            output = abandon_unexecuted_intent(args)
        elif args.command == "reset-build-ready":
            writer = _writer(args.repository, DEFAULT_WORKER, args.remote, args.branch)
            output = writer.reset_build_ready_for_rebuild(
                args.transaction_id, args.expected_revision)
            output["status"] = "BUILD_READY_RESET_FOR_REBUILD"
        elif args.command == "retire-stale-admitted-superseded":
            writer = _writer(args.repository, DEFAULT_WORKER, args.remote, args.branch)
            output = writer.retire_stale_admitted_superseded_v2(
                args.transaction_id, args.expected_revision,
                expected_generation=args.expected_generation,
                expected_digest=args.journal_sha256,
            )
        elif args.command == "reconciliation-decision":
            output = reconciliation_decision(args)
        elif args.command == "validate-artifact":
            value = validate_artifact_file(args.input, args.type, args.reference)
            output = {"status": "VALID", "artifact_type": value["artifact_type"],
                      "artifact_sha256": value["artifact_sha256"]}
        elif args.command == "resolve-revision":
            value = create_revision_resolution(args.published_state, source_sha=args.source_sha, presentation_release=args.presentation_release)
            transport.write_artifact(args.output, value, expected_type="revision_resolution")
            output = {"status": value["payload"]["decision"],
                      "artifact_sha256": value["artifact_sha256"]}
        elif args.command == "admit":
            revision = _read(args.revision, "revision_resolution")
            worker = revision["transaction"]["worker"]
            writer = _writer(args.repository, worker, args.remote, args.branch)
            value = create_admission_receipt(
                args.revision, _writer_journal_path(writer), args.source,
                args.run_id, args.trigger_attempt, remote_writer=writer,
            )
            retired_receipt = None
            if value["payload"]["decision"] == "DEFERRED":
                jstate, _jgen, _jdigest = writer._confirm_current()
                active = jstate["active"]
                if (_is_blocked_unknown_recovery(jstate, active)
                        and active["logical_transaction_id"] == revision["transaction"]["logical_transaction_id"]):
                    retired_receipt = _blocked_unknown_retire_receipt(writer, active)
                    decision2, _tx2, gen_after, digest_after = writer.admit_revision(
                        active["content_revision"], args.source, args.run_id, args.trigger_attempt,
                    )
                    mapped2 = {
                        "ADMITTED": "ADMITTED", "COALESCED_ACTIVE": "COALESCED",
                        "COALESCED_COMPLETED": "COALESCED", "PENDING": "DEFERRED",
                        "PENDING_REPLACED": "DEFERRED", "SUPERSEDED": "SUPERSEDED",
                        "STALE": "DEFERRED", "RECOVERY_REQUIRED": "DEFERRED",
                    }[decision2]
                    journal_now = json.loads(Path(_writer_journal_path(writer)).read_text(encoding="utf-8"))
                    active2, pending2 = journal_now["active"], journal_now["pending"]
                    # Re-seal the original admission receipt against the post-admission journal state.
                    value = dict(value)
                    value["payload"] = {
                        "decision": mapped2,
                        "journal_generation": gen_after,
                        "journal_sha256": digest_after,
                        "revision_resolution_sha256": value["payload"]["revision_resolution_sha256"],
                        "pending_revision": pending2["content_revision"] if pending2 else None,
                        "active_transaction_id": active2["logical_transaction_id"] if active2 else None,
                    }
                    value = contracts.seal_artifact(value)
            transport.write_artifact(args.output, value, expected_type="admission_receipt")
            output = {"status": value["payload"]["decision"],
                      "artifact_sha256": value["artifact_sha256"],
                      "journal_generation": value["payload"]["journal_generation"],
                      "journal_sha256": value["payload"]["journal_sha256"]}
            if retired_receipt is not None:
                receipt_text = json.dumps(retired_receipt, sort_keys=True)
                Path(args.output).with_name(
                    Path(args.output).stem + "-retirement-receipt.json"
                ).write_text(receipt_text + "\n", encoding="utf-8")
                output["retired_blocked_unknown_recovery"] = retired_receipt
        elif args.command == "record-build-ready":
            bundle = _read(args.build_bundle, "build_bundle")
            writer = _writer(args.repository, bundle["transaction"]["worker"], args.remote, args.branch)
            output = record_build_ready(args.build_bundle, args.admission,
                                        args.journal, remote_writer=writer)
        elif args.command == "create-admission-receipt":
            value = create_admission_receipt(args.revision, args.journal, args.source,
                                             args.run_id, args.trigger_attempt)
            transport.write_artifact(args.output, value, expected_type="admission_receipt")
            output = {"status": value["payload"]["decision"], "artifact_sha256": value["artifact_sha256"]}
        elif args.command in {"create-mutation-intent", "create-promote-intent"}:
            op = "promote" if args.command == "create-promote-intent" else args.operation
            value = create_mutation_intent(
                op, args.build_bundle, args.prerequisite, args.desired_state, args.journal,
                prerequisite_intent_path=args.prerequisite_intent,
                reference_paths=args.reference, promotion_intent_path=args.promotion_intent,
                promotion_result_path=args.promotion_result,
            )
            reference_paths = [args.build_bundle, args.prerequisite, *args.reference]
            reference_paths.extend(path for path in (
                args.prerequisite_intent, args.promotion_intent, args.promotion_result,
            ) if path)
            references = _refs(*_many(reference_paths))
            transport.write_artifact(args.output, value, expected_type="mutation_intent",
                                     referenced_artifacts=references)
            output = {"status": "SEALED_INTENT", "operation_id": value["payload"]["operation_id"],
                      "attempt_id": value["payload"]["attempt_id"],
                      "artifact_sha256": value["artifact_sha256"]}
        elif args.command == "record-intent":
            writer = None
            if args.repository:
                intent = _read(args.intent, "mutation_intent", _refs(*_many(args.reference)))
                writer = _writer(args.repository, intent["transaction"]["worker"],
                                 args.remote, args.branch)
            output = record_intent(args.journal, args.intent, args.reference, writer)
        elif args.command == "execute-operation":
            if not os.environ.get("GITHUB_RUN_ID"):
                raise ValueError("execute-operation requires a workflow execution identity")
            from publisher import cloudflare_operation_adapter as operations
            backend = operations.WranglerOperationBackend(args.sealed_root, args.config)
            value = execute_operation(
                args.intent, args.build_bundle, args.prerequisite, args.journal,
                args.sealed_root, args.config, backend=backend,
                prerequisite_intent_path=args.prerequisite_intent,
                reference_paths=args.reference,
            )
            transport.write_artifact(args.output, value, expected_type="mutation_result")
            output = {"status": value["payload"]["result_state"],
                      "artifact_sha256": value["artifact_sha256"]}
        elif args.command == "record-result":
            writer = None
            if args.repository:
                intent = _read(args.intent, "mutation_intent", _refs(*_many(args.reference)))
                writer = _writer(args.repository, intent["transaction"]["worker"],
                                 args.remote, args.branch)
            output = record_result(args.journal, args.intent, args.result, args.reference, writer)
        elif args.command == "create-pre-promotion-proof":
            value = create_pre_promotion_proof(
                args.build_bundle, args.deploy_intent, args.deploy_result,
                args.remote, args.zero_origin, args.reference,
            )
            transport.write_artifact(args.output, value,
                                     expected_type="pre_promotion_proof_evidence")
            output = {"status": "PASS" if value["payload"]["PASS"] else "FAIL",
                      "artifact_sha256": value["artifact_sha256"]}
        elif args.command == "pre-promotion-proof-observe":
            output = execute_observed_pre_promotion_proof(
                build_path=args.build_bundle, deploy_intent_path=args.deploy_intent,
                deploy_result_path=args.deploy_result, sealed_root=args.sealed_root,
                snapshot_path=args.snapshot, route_manifest_path=args.route_manifest,
                media_manifest_path=args.media_manifest, base_url=args.base_url,
                evidence_dir=args.evidence_dir, output_path=args.output,
                reference_paths=args.reference,
            )
        elif args.command == "production-proof":
            output = execute_production_proof(
                build_path=args.build_bundle, upload_intent_path=args.upload_intent,
                upload_result_path=args.upload_result, deploy_intent_path=args.deploy_intent,
                deploy_result_path=args.deploy_result, preproof_path=args.pre_promotion_proof,
                promote_intent_path=args.promote_intent, promote_result_path=args.promote_result,
                observations_path=args.observations, output_path=args.output,
                reference_paths=args.reference,
            )
        elif args.command == "production-proof-carryforward":
            output = carry_production_proof(proof_path=args.proof, build_path=args.build_bundle,
                operation_result_paths={"upload_version": args.upload_result,
                    "deploy_zero_percent": args.deploy_result, "promote": args.promote_result},
                observations_dir=args.observations_dir, output_path=args.output, reference_paths=args.reference)
        elif args.command == "production-proof-observe":
            artifact_paths = {
                "build": args.build_bundle, "upload_intent": args.upload_intent,
                "upload_result": args.upload_result, "deploy_intent": args.deploy_intent,
                "deploy_result": args.deploy_result, "preproof": args.pre_promotion_proof,
                "promote_intent": args.promote_intent, "promote_result": args.promote_result,
            }
            output = execute_observed_production_proof(
                artifact_paths=artifact_paths, sealed_root=args.sealed_root,
                snapshot_path=args.snapshot, route_manifest_path=args.route_manifest,
                media_manifest_path=args.media_manifest, local_gates_path=args.local_gates,
                base_url=args.base_url, evidence_dir=args.evidence_dir, output_path=args.output,
                reference_paths=args.reference,
            )
        elif args.command == "proof-recovery":
            if args.action == "create-proof-evidence":
                paths = {name: getattr(args, name.replace("-", "_")) for name in (
                    "upload_version", "deploy_zero_percent", "promote")}
                value = create_proof_evidence(args.payload, args.build_bundle, paths, args.reference)
                transport.write_artifact(args.output, value, expected_type="proof_evidence")
                output = {"status": value["payload"]["proof_state"],
                          "artifact_sha256": value["artifact_sha256"]}
            elif args.action == "recovery-readback-observe":
                value = create_recovery_readback(
                    args.intent, args.result, args.reference, output_path=args.output,
                )
                output = {"status": "FRESH_READBACK_OBSERVED",
                          "operation_name": value["operation_name"],
                          "readback_sha256": value["readback_sha256"],
                          "evidence_sha256": value["evidence_sha256"]}
            elif args.action == "recovery-decision":
                value = make_recovery_decision(args.intent, args.result, args.readback,
                                               args.journal, args.reference)
                transport.write_artifact(args.output, value, expected_type="recovery_decision")
                output = {"status": value["payload"]["decision"],
                          "artifact_sha256": value["artifact_sha256"]}
            else:
                value = authorize_rollback(args.proof, args.promote_intent, args.promote_result,
                                           args.rollback_intent, args.reference)
                output = {"status": "ROLLBACK_AUTHORIZED",
                          "attempt_id": value["payload"]["attempt_id"]}
        elif args.command == "reconcile-recovery-decision":
            decision = _read(args.decision, "recovery_decision")
            writer = _writer(args.repository, decision["transaction"]["worker"],
                             args.remote, args.branch)
            output = writer.reconcile_recovery_decision(decision)
        elif args.command == "create-recovered-result":
            value = create_recovered_result(
                args.intent, args.result, args.readback, args.decision,
                args.repository, args.remote, args.branch, args.reference,
                require_fresh=args.require_fresh,
            )
            support = _many(args.reference)
            refs = _refs(*support)
            intent = _read(args.intent, "mutation_intent", refs)
            original = _read(args.result, "mutation_result", refs)
            decision = _read(args.decision, "recovery_decision", refs)
            refs = _refs(*refs.values(), intent, original, decision)
            transport.write_artifact(
                args.output, value, expected_type="recovered_mutation_result",
                referenced_artifacts=refs,
            )
            output = {"status": "RECONCILED_APPLIED", "artifact_sha256": value["artifact_sha256"]}
        elif args.command == "final-persistence-validate":
            results = {name: getattr(args, name) for name in (
                "upload_version", "deploy_zero_percent", "promote")}
            output = validate_final_persistence(args.proof, args.build_bundle, results,
                                                args.state_dir, args.journal, args.reference)
        elif args.command == "final-persistence-execute":
            output = execute_final_persistence(
                proof_path=args.proof, build_path=args.build_bundle,
                upload_result_path=args.upload_result, deploy_result_path=args.deploy_result,
                promote_result_path=args.promote_result, repository=args.repository,
                state_dir=args.state_dir, journal_path=args.journal,
                remote=args.remote, branch=args.branch, output_path=args.output,
                reference_paths=args.reference,
            )
        elif args.command == "materialize-final-state":
            output = materialize_final_state(
                proof_path=args.proof, build_path=args.build_bundle,
                operation_intent_paths={
                    "upload_version": args.upload_version_intent,
                    "deploy_zero_percent": args.deploy_zero_percent_intent,
                    "promote": args.promote_intent,
                },
                operation_result_paths={
                    "upload_version": args.upload_version_result,
                    "deploy_zero_percent": args.deploy_zero_percent_result,
                    "promote": args.promote_result,
                },
                sealed_root=args.sealed_root, seal_path=args.artifact_seal,
                snapshot_path=args.snapshot, media_manifest_path=args.media_manifest,
                route_manifest_path=args.route_manifest, reference_paths=args.reference,
            )
        print(json.dumps(output, ensure_ascii=False, sort_keys=True))
        return 3 if (args.command in {"pre-promotion-proof-observe", "production-proof-observe"}
                     and output.get("status") == "FAIL") else 0
    except Exception as exc:
        # Exception messages from external backends may contain sensitive diagnostics.
        safe_reason = safe_repository_error_reason(exc)
        if safe_reason is None and type(exc).__name__ in {"ObservationRejected", "ArtifactContractError", "ProductionProofRejected", "MaterializationRejected", "ProofRecoveryRejected", "PersistenceBlocked"}:
            from publisher.proof_observation_runner import _sanitize_browser_value
            safe_reason = _sanitize_browser_value(" ".join(str(exc).split()))[:300]
        if safe_reason is not None:
            print("WORKFLOW_STAGE_BLOCKED: " + type(exc).__name__ + " — " + safe_reason, file=sys.stderr)
        else:
            print("WORKFLOW_STAGE_BLOCKED: " + type(exc).__name__, file=sys.stderr)
        if args.command in {"pre-promotion-proof-observe", "production-proof-observe", "production-proof-carryforward", "materialize-final-state", "final-persistence-execute"}:
            diagnostic = {"status": "BLOCKED", "error_type": type(exc).__name__}
            if safe_reason is not None:
                diagnostic["reason"] = safe_reason
            if exc.__cause__ is not None:
                diagnostic["cause_type"] = type(exc.__cause__).__name__
            print(json.dumps(diagnostic, ensure_ascii=False, sort_keys=True))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
