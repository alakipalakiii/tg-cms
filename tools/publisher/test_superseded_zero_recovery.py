"""Focused tests for superseded zero-percent retirement and breaker recovery."""
import copy
import io
import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from publisher import repository_persistence as persistence
from publisher import scheduled_circuit_breaker as breaker
from publisher import transaction_journal as journal_mod
from publisher import workflow_stage_cli as cli
from publisher.transaction_journal import (
    FileJournalStore, TransactionJournal, journal_digest,
)

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github/workflows/mahoon-static-publisher.yml"
AUTO_WORKFLOW = ROOT / ".github/workflows/mahoon-superseded-zero-auto-recovery.yml"
WORKER = "mahoon-art-magazine"
JOURNAL = "publisher-state/production-transaction-journal.json"
REV = 656
LIVE_REV = 683
BUNDLE = "1" * 64
UPLOAD_ATT = "81bd06ff-7779-448c-a8f6-eb3c9720d602"
ZERO_ATT = "17f31994-69c7-4622-840b-7120fadbf157"
UPLOAD_INTENT = "2" * 64
UPLOAD_RESULT = "3" * 64
UPLOAD_EVIDENCE = "4" * 64
ZERO_INTENT = "5" * 64
ZERO_RESULT = "6" * 64
ZERO_EVIDENCE = "7" * 64
ZERO_DEPLOY = "0247b280-85f4-4863-880f-d71f637a5abd"
BASELINE = "ffa7bc87-7d56-4b44-8126-5af038fdf398"
CANDIDATE = "3a1b77bd-8615-4e33-9d38-e86f4529fefd"
CHANGED_AT = "2026-12-28 08:30:09"
INCIDENT_RUN = "49840341813"
FAILED_JOB = "pre-promotion-proof"
FIX_SHA = "8" * 40
TX = journal_mod.logical_transaction_id(WORKER, REV)
UPLOAD_OP = journal_mod._operation_id(TX, "upload_version")
ZERO_OP = journal_mod._operation_id(TX, "deploy_zero_percent")

A6_AUDIT = {
    "recovery_kind": "A6_VERIFIED_PRODUCTION_RECOVERY_V1",
    "incident_run": "43131553787",
    "fix_sha": "a" * 40,
    "safety_test_run_id": "1",
    "check_only_run_id": "2",
    "production_run_id": "3",
    "transaction_id": "b" * 64,
    "candidate_version": CANDIDATE,
    "production_proof_sha256": "c" * 64,
    "recovery_evidence_sha256": "d" * 64,
}
OPEN_STATE = {
    "contract": breaker.CONTRACT,
    "state": "OPEN",
    "reason": f"scheduled A6 run {INCIDENT_RUN}: {FAILED_JOB}",
    "failed_run_id": INCIDENT_RUN,
    "failed_job": FAILED_JOB,
    "head_sha": "e" * 40,
    "updated_at": "2026-12-16T17:05:51.879356Z",
    **A6_AUDIT,
}


def git(root, *args, check=True):
    result = subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, encoding="utf-8")
    if check and result.returncode:
        raise AssertionError(result.stderr)
    return result.stdout.strip()


def _evidence(reference, sha):
    return {"type": "mutation_result_artifact", "reference": reference, "sha256": sha}


def deployment(version_id=ZERO_DEPLOY, baseline=BASELINE, candidate=CANDIDATE,
               baseline_pct=100, candidate_pct=0):
    versions = [{"version_id": baseline, "percentage": baseline_pct}]
    if candidate is not None:
        versions.append({"version_id": candidate, "percentage": candidate_pct})
    return {"id": version_id, "created_on": "2026-12-16T16:24:40.069791Z", "versions": versions}


def live_evidence(revision=LIVE_REV, changed_at=CHANGED_AT, deploy=None, worker=WORKER):
    return {"worker": worker, "public_revision": revision, "changed_at": changed_at,
            "live_deployment": deployment() if deploy is None else deploy}


class ZeroRetirementRepo:
    def __init__(self, parent, promote=False, rollback=False):
        self.root, self.remote = parent / "repo", parent / "remote.git"
        self.root.mkdir()
        git(parent, "init", "--bare", str(self.remote))
        git(self.root, "init", "-b", "main")
        git(self.root, "config", "user.name", "Retirement test")
        git(self.root, "config", "user.email", "retirement@example.invalid")
        path = self.root / JOURNAL
        path.parent.mkdir(parents=True)
        store = FileJournalStore(path)
        store.initialize(WORKER)
        j = TransactionJournal.from_file(path, WORKER)
        decision, tx_id = j.admit(REV, "workflow_dispatch", INCIDENT_RUN, "1")
        assert decision == "ADMITTED" and tx_id == TX
        j.record_build_ready(TX, BUNDLE)
        up_op, _ = j.record_intent(TX, "upload_version", attempt_id=UPLOAD_ATT,
                                   intent_artifact_sha256=UPLOAD_INTENT)
        j.record_result(TX, up_op, UPLOAD_ATT, "APPLIED", _evidence(UPLOAD_RESULT, UPLOAD_EVIDENCE))
        zero_op, _ = j.record_intent(TX, "deploy_zero_percent", attempt_id=ZERO_ATT,
                                     intent_artifact_sha256=ZERO_INTENT)
        j.record_result(TX, zero_op, ZERO_ATT, "APPLIED", _evidence(ZERO_RESULT, ZERO_EVIDENCE))
        if promote:
            j.record_intent(TX, "promote", attempt_id="11111111-1111-4111-8111-111111111111",
                            intent_artifact_sha256="9" * 64)
        if rollback:
            j.record_intent(TX, "rollback", attempt_id="22222222-2222-4222-8222-222222222222",
                            intent_artifact_sha256="a" * 64)
        git(self.root, "add", JOURNAL)
        git(self.root, "commit", "-m", "accepted zero-percent journal fixture")
        git(self.root, "remote", "add", "origin", str(self.remote))
        git(self.root, "push", "-u", "origin", "main")

    def writer(self):
        return persistence.GitJournalWriter(self.root, WORKER, "origin", "main")

    def journal(self):
        head = git(self.root, "rev-parse", "origin/main")
        return json.loads(git(self.root, "show", f"{head}:{JOURNAL}"))

    def gen_and_digest(self):
        value = self.journal()
        return value["generation"], journal_digest(value)

    def retire(self, **overrides):
        generation, digest = self.gen_and_digest()
        kwargs = {
            "expected_generation": generation,
            "expected_digest": digest,
            "expected_build_bundle_sha256": BUNDLE,
            "expected_upload_attempt_id": UPLOAD_ATT,
            "expected_upload_operation_id": UPLOAD_OP,
            "expected_upload_intent_sha256": UPLOAD_INTENT,
            "expected_upload_result_sha256": UPLOAD_RESULT,
            "expected_zero_attempt_id": ZERO_ATT,
            "expected_zero_operation_id": ZERO_OP,
            "expected_zero_intent_sha256": ZERO_INTENT,
            "expected_zero_result_sha256": ZERO_RESULT,
            "expected_zero_deployment_id": ZERO_DEPLOY,
            "expected_baseline_version_id": BASELINE,
            "expected_candidate_version_id": CANDIDATE,
            "live_revision": LIVE_REV,
            "live_deployment": deployment(),
        }
        kwargs.update(overrides)
        return self.writer().retire_superseded_zero_percent_v2(TX, REV, **kwargs)


class SupersededZeroRetirementTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mahoon-zero-retire-")
        self.addCleanup(self.temp.cleanup)
        self.repo = ZeroRetirementRepo(Path(self.temp.name))

    def test_retires_exact_candidate_as_one_journal_only_commit(self):
        before = git(self.repo.root, "rev-parse", "HEAD")
        generation, _digest = self.repo.gen_and_digest()
        result = self.repo.retire()
        state = self.repo.journal()
        self.assertEqual("RETIRED_BLOCKED", result["status"])
        self.assertEqual(generation + 1, result["generation"])
        self.assertEqual(generation + 1, state["generation"])
        self.assertIsNone(state["active"])
        self.assertIsNone(state["pending"])
        old = next(x for x in state["history"] if x["logical_transaction_id"] == TX)
        self.assertEqual((REV, "blocked"), (old["content_revision"], old["state"]))
        self.assertEqual("blocked", old["transitions"][-1]["to"])
        self.assertEqual(LIVE_REV, result["observed_public_revision"])
        self.assertEqual((ZERO_DEPLOY, BASELINE, CANDIDATE),
                         (result["zero_percent_deployment_id"], result["baseline_version_id"],
                          result["candidate_version_id"]))
        commit = result["remote_head"]
        self.assertEqual(before, git(self.repo.root, "rev-parse", f"{commit}^"))
        self.assertEqual(JOURNAL, git(self.repo.root, "diff-tree", "--no-commit-id", "--name-only", "-r", commit))
        self.assertEqual(commit, git(self.repo.root, "rev-parse", "origin/main"))

    def test_rejects_wrong_identity_arguments_without_remote_write(self):
        generation, digest = self.repo.gen_and_digest()
        cases = {
            "revision": {"live_revision": REV},
            "old revision": {"live_revision": REV - 1},
            "generation": {"expected_generation": generation + 1},
            "digest": {"expected_digest": "0" * 64},
            "bundle": {"expected_build_bundle_sha256": "0" * 64},
            "upload attempt": {"expected_upload_attempt_id": "0" * 36},
            "upload op": {"expected_upload_operation_id": "0" * 64},
            "upload intent": {"expected_upload_intent_sha256": "0" * 64},
            "upload result": {"expected_upload_result_sha256": "0" * 64},
            "zero attempt": {"expected_zero_attempt_id": "0" * 36},
            "zero op": {"expected_zero_operation_id": "0" * 64},
            "zero intent": {"expected_zero_intent_sha256": "0" * 64},
            "zero result": {"expected_zero_result_sha256": "0" * 64},
            "deployment id": {"expected_zero_deployment_id": "other"},
            "baseline": {"expected_baseline_version_id": "other"},
            "candidate": {"expected_candidate_version_id": "other"},
            "same baseline/candidate": {"expected_candidate_version_id": BASELINE},
            "bad live revision type": {"live_revision": True},
            "malformed deployment": {"live_deployment": None},
            "wrong deployment id": {"live_deployment": deployment(version_id="other")},
            "non-zero candidate": {"live_deployment": deployment(candidate_pct=10, baseline_pct=90)},
            "baseline not 100": {"live_deployment": deployment(baseline_pct=90, candidate_pct=10)},
            "extra version": {
                "live_deployment": {
                    "id": ZERO_DEPLOY,
                    "versions": [
                        {"version_id": BASELINE, "percentage": 100},
                        {"version_id": CANDIDATE, "percentage": 0},
                        {"version_id": "extra", "percentage": 0},
                    ],
                }
            },
            "duplicate version": {
                "live_deployment": {
                    "id": ZERO_DEPLOY,
                    "versions": [
                        {"version_id": BASELINE, "percentage": 100},
                        {"version_id": BASELINE, "percentage": 0},
                    ],
                }
            },
            "bool percentage": {
                "live_deployment": {
                    "id": ZERO_DEPLOY,
                    "versions": [
                        {"version_id": BASELINE, "percentage": 100},
                        {"version_id": CANDIDATE, "percentage": False},
                    ],
                }
            },
            "missing versions": {"live_deployment": {"id": ZERO_DEPLOY}},
        }
        for label, override in cases.items():
            with self.subTest(label=label):
                with self.assertRaises(persistence.RepositoryPersistenceError):
                    self.repo.retire(**override)
        self.assertEqual((generation, digest), self.repo.gen_and_digest())
        self.assertIsNotNone(self.repo.journal()["active"])

    def test_wrong_transaction_or_revision_rejects(self):
        generation, digest = self.repo.gen_and_digest()
        with self.assertRaises(persistence.RepositoryPersistenceError):
            self.repo.writer().retire_superseded_zero_percent_v2(
                "0" * 64, REV, expected_generation=generation, expected_digest=digest,
                expected_build_bundle_sha256=BUNDLE,
                expected_upload_attempt_id=UPLOAD_ATT, expected_upload_operation_id=UPLOAD_OP,
                expected_upload_intent_sha256=UPLOAD_INTENT, expected_upload_result_sha256=UPLOAD_RESULT,
                expected_zero_attempt_id=ZERO_ATT, expected_zero_operation_id=ZERO_OP,
                expected_zero_intent_sha256=ZERO_INTENT, expected_zero_result_sha256=ZERO_RESULT,
                expected_zero_deployment_id=ZERO_DEPLOY, expected_baseline_version_id=BASELINE,
                expected_candidate_version_id=CANDIDATE, live_revision=LIVE_REV,
                live_deployment=deployment(),
            )
        with self.assertRaises(persistence.RepositoryPersistenceError):
            self.repo.writer().retire_superseded_zero_percent_v2(
                TX, REV + 1, expected_generation=generation, expected_digest=digest,
                expected_build_bundle_sha256=BUNDLE,
                expected_upload_attempt_id=UPLOAD_ATT, expected_upload_operation_id=UPLOAD_OP,
                expected_upload_intent_sha256=UPLOAD_INTENT, expected_upload_result_sha256=UPLOAD_RESULT,
                expected_zero_attempt_id=ZERO_ATT, expected_zero_operation_id=ZERO_OP,
                expected_zero_intent_sha256=ZERO_INTENT, expected_zero_result_sha256=ZERO_RESULT,
                expected_zero_deployment_id=ZERO_DEPLOY, expected_baseline_version_id=BASELINE,
                expected_candidate_version_id=CANDIDATE, live_revision=LIVE_REV,
                live_deployment=deployment(),
            )
        self.assertEqual(generation, self.repo.gen_and_digest()[0])

    def test_promote_or_rollback_progress_blocks_retirement(self):
        for kwargs in ({"promote": True}, {"rollback": True}):
            with self.subTest(kwargs=kwargs):
                temp = tempfile.TemporaryDirectory(prefix="mahoon-zero-progress-")
                self.addCleanup(temp.cleanup)
                repo = ZeroRetirementRepo(Path(temp.name), **kwargs)
                with self.assertRaises(persistence.RepositoryPersistenceError):
                    repo.retire()
                self.assertIsNotNone(repo.journal()["active"])

    def test_repeated_retirement_does_not_make_another_generation(self):
        self.repo.retire()
        head = git(self.repo.root, "rev-parse", "HEAD")
        with self.assertRaises(persistence.RepositoryPersistenceError):
            self.repo.retire()
        self.assertEqual(head, git(self.repo.root, "rev-parse", "HEAD"))

    def test_remote_advance_is_not_overwritten(self):
        racer = self.repo.root.parent / "racer"
        git(self.repo.root.parent, "clone", "--branch", "main", str(self.repo.remote), str(racer))
        git(racer, "config", "user.name", "Racer")
        git(racer, "config", "user.email", "racer@example.invalid")
        (racer / "unrelated.txt").write_text("advanced", encoding="utf-8")
        git(racer, "add", "unrelated.txt")
        git(racer, "commit", "-m", "concurrent remote advance")
        git(racer, "push", "origin", "main")
        advanced = git(racer, "rev-parse", "HEAD")
        with self.assertRaises(persistence.RepositoryPersistenceError):
            self.repo.retire()
        self.assertEqual(advanced, git(racer, "rev-parse", "origin/main"))

    def test_lost_push_is_reconciled_by_exact_remote_readback(self):
        real_push = persistence._push

        def push_then_lose_reply(*args, **kwargs):
            real_push(*args, **kwargs)
            raise persistence.RepositoryPersistenceError("simulated lost push response")

        with mock.patch.object(persistence, "_push", side_effect=push_then_lose_reply):
            result = self.repo.retire()
        self.assertEqual("RETIRED_BLOCKED", result["status"])
        self.assertEqual(result["remote_head"], git(self.repo.root, "rev-parse", "origin/main"))
        self.assertIsNone(self.repo.journal()["active"])

    def test_failed_push_without_remote_change_fails_closed(self):
        generation, digest = self.repo.gen_and_digest()
        with mock.patch.object(persistence, "_push",
                               side_effect=persistence.RepositoryPersistenceError("offline")):
            with self.assertRaises(persistence.RepositoryPersistenceError):
                self.repo.retire()
        self.assertEqual(generation, self.repo.journal()["generation"])
        self.assertEqual(digest, journal_digest(self.repo.journal()))

    def _cli_retire_args(self, evidence_path):
        return [
            "retire-superseded-zero-percent",
            "--repository", str(self.repo.root),
            "--transaction-id", TX,
            "--expected-revision", str(REV),
            "--expected-generation", str(self.repo.gen_and_digest()[0]),
            "--journal-sha256", self.repo.gen_and_digest()[1],
            "--build-bundle-sha256", BUNDLE,
            "--upload-attempt-id", UPLOAD_ATT,
            "--upload-operation-id", UPLOAD_OP,
            "--upload-intent-sha256", UPLOAD_INTENT,
            "--upload-result-sha256", UPLOAD_RESULT,
            "--zero-attempt-id", ZERO_ATT,
            "--zero-operation-id", ZERO_OP,
            "--zero-intent-sha256", ZERO_INTENT,
            "--zero-result-sha256", ZERO_RESULT,
            "--zero-deployment-id", ZERO_DEPLOY,
            "--baseline-version-id", BASELINE,
            "--candidate-version-id", CANDIDATE,
            "--live-evidence", str(evidence_path),
            "--remote", "origin", "--branch", "main",
        ]

    def test_cli_reads_fresh_evidence_and_retires_from_consumed_file(self):
        captured = io.StringIO()
        with mock.patch.object(cli, "fetch_public_content_revision",
                               return_value=(LIVE_REV, CHANGED_AT, {"offline": True})), \
                mock.patch.object(cli, "read_live_deployment", return_value=deployment()), \
                redirect_stdout(captured):
            self.assertEqual(0, cli.main(["read-superseded-zero-evidence"]))
        evidence = json.loads(captured.getvalue())
        self.assertEqual({"worker", "public_revision", "changed_at", "live_deployment"}, set(evidence))
        self.assertEqual((WORKER, LIVE_REV, CHANGED_AT), (evidence["worker"], evidence["public_revision"],
                                                          evidence["changed_at"]))
        evidence_path = self.repo.root / "live-evidence.json"
        evidence_path.write_text(json.dumps(evidence), encoding="utf-8")
        captured = io.StringIO()
        with redirect_stdout(captured):
            self.assertEqual(0, cli.main(self._cli_retire_args(evidence_path)))
        receipt = json.loads(captured.getvalue())
        self.assertEqual("RETIRED_BLOCKED", receipt["status"])
        self.assertEqual(LIVE_REV, receipt["observed_public_revision"])
        self.assertEqual(CHANGED_AT, receipt["observed_changed_at"])
        self.assertIsNone(self.repo.journal()["active"])

    def test_cli_rejects_malformed_evidence_without_remote_write(self):
        generation, digest = self.repo.gen_and_digest()
        good = live_evidence()
        bad_values = (
            {k: v for k, v in good.items() if k != "worker"},
            {**good, "worker": "other"},
            {**good, "public_revision": "683"},
            {**good, "changed_at": ""},
            {**good, "live_deployment": []},
            {**good, "extra": True},
        )
        for index, value in enumerate(bad_values):
            path = self.repo.root / f"bad-evidence-{index}.json"
            path.write_text(json.dumps(value), encoding="utf-8")
            with self.subTest(index=index), redirect_stdout(io.StringIO()):
                self.assertEqual(2, cli.main(self._cli_retire_args(path)))
        self.assertEqual((generation, digest), self.repo.gen_and_digest())

    def _write_published_state(self):
        path = self.repo.root / "publisher-state/published-static-state.json"
        path.write_text(json.dumps({"current_version_type": "STATIC",
                                    "current_version": BASELINE}), encoding="utf-8")
        git(self.repo.root, "add", "publisher-state/published-static-state.json")
        git(self.repo.root, "commit", "-m", "published baseline fixture")
        git(self.repo.root, "push", "origin", "main")

    def _write_auto_evidence(self, evidence, name="auto-live-evidence.json"):
        path = self.repo.root.parent / name
        path.write_text(json.dumps(evidence), encoding="utf-8")
        return path

    def _auto_retire(self, evidence=None):
        evidence_path = self._write_auto_evidence(live_evidence() if evidence is None else evidence)
        captured = io.StringIO()
        with redirect_stdout(captured):
            code = cli.main([
                "retire-superseded-zero-percent-auto",
                "--repository", str(self.repo.root),
                "--live-evidence", str(evidence_path),
                "--remote", "origin", "--branch", "main",
            ])
        return code, json.loads(captured.getvalue())

    def test_auto_cli_derives_lineage_and_retires_exactly_once(self):
        self._write_published_state()
        before = git(self.repo.root, "rev-parse", "HEAD")
        generation, _digest = self.repo.gen_and_digest()
        code, result = self._auto_retire()
        self.assertEqual(0, code)
        self.assertEqual("RETIRED_BLOCKED", result["status"])
        self.assertEqual(generation + 1, result["generation"])
        self.assertEqual((TX, REV, LIVE_REV, CHANGED_AT, BASELINE, CANDIDATE, ZERO_DEPLOY),
                         (result["retired_transaction_id"], result["retired_revision"],
                          result["observed_public_revision"], result["observed_changed_at"],
                          result["baseline_version_id"], result["candidate_version_id"],
                          result["zero_percent_deployment_id"]))
        self.assertIsNone(self.repo.journal()["active"])
        self.assertEqual(before, git(self.repo.root, "rev-parse", f"{result['remote_head']}^"))
        head = git(self.repo.root, "rev-parse", "HEAD")
        code, result = self._auto_retire()
        self.assertEqual((0, "NO_ACTION", "NO_ACTIVE_TRANSACTION"),
                         (code, result["status"], result["reason"]))
        self.assertEqual(head, git(self.repo.root, "rev-parse", "HEAD"))

    def test_auto_cli_no_action_when_revision_not_newer_or_shape_not_candidate(self):
        self._write_published_state()
        generation, digest = self.repo.gen_and_digest()
        for revision in (REV, REV - 1):
            with self.subTest(revision=revision):
                code, result = self._auto_retire(live_evidence(revision=revision))
                self.assertEqual((0, "NO_ACTION", "NO_NEWER_PUBLIC_REVISION"),
                                 (code, result["status"], result["reason"]))
        self.assertEqual((generation, digest), self.repo.gen_and_digest())
        with tempfile.TemporaryDirectory(prefix="mahoon-zero-auto-progress-") as temp:
            repo = ZeroRetirementRepo(Path(temp), promote=True)
            evidence_path = Path(temp) / "auto-live-evidence.json"
            evidence_path.write_text(json.dumps(live_evidence()), encoding="utf-8")
            captured = io.StringIO()
            with redirect_stdout(captured):
                code = cli.main([
                    "retire-superseded-zero-percent-auto", "--repository", str(repo.root),
                    "--live-evidence", str(evidence_path), "--remote", "origin", "--branch", "main",
                ])
            result = json.loads(captured.getvalue())
            self.assertEqual((0, "NO_ACTION", "NOT_SUPERSEDED_ZERO_CANDIDATE"),
                             (code, result["status"], result["reason"]))
            self.assertIsNotNone(repo.journal()["active"])

    def test_auto_cli_rejects_bad_live_split_without_remote_write(self):
        self._write_published_state()
        generation, digest = self.repo.gen_and_digest()
        bad_deployments = (
            deployment(candidate_pct=10, baseline_pct=90),
            deployment(candidate=None),
            {**deployment(), "versions": deployment()["versions"] + [
                {"version_id": "extra", "percentage": 0}]},
            deployment(version_id=""),
        )
        for index, bad in enumerate(bad_deployments):
            evidence_path = self._write_auto_evidence(
                live_evidence(deploy=bad), f"bad-auto-live-evidence-{index}.json")
            with self.subTest(index=index), redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                code = cli.main([
                    "retire-superseded-zero-percent-auto",
                    "--repository", str(self.repo.root),
                    "--live-evidence", str(evidence_path),
                    "--remote", "origin", "--branch", "main",
                ])
                self.assertEqual(2, code)
        self.assertEqual((generation, digest), self.repo.gen_and_digest())
        self.assertIsNotNone(self.repo.journal()["active"])

class SupersededZeroBreakerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mahoon-zero-breaker-")
        self.addCleanup(self.temp.cleanup)
        self.repo = ZeroRetirementRepo(Path(self.temp.name))
        result = self.repo.retire()
        self.receipt = {**result, "observed_changed_at": CHANGED_AT}
        self.journal = self.repo.journal()
        self.live = live_evidence()
        self.published = {"current_version_type": "STATIC", "current_version": BASELINE}

    def close(self, **overrides):
        kwargs = {
            "transaction_id": TX,
            "expected_revision": REV,
            "incident_run": INCIDENT_RUN,
            "failed_job": FAILED_JOB,
            "fix_sha": FIX_SHA,
            "authorized": True,
        }
        kwargs.update(overrides)
        return breaker.superseded_zero_percent_closed_state(
            OPEN_STATE, self.journal, self.published, self.receipt, self.live, **kwargs)

    def test_closes_open_breaker_and_drops_old_a6_audit_keys(self):
        closed = self.close(updated_at="2026-12-28T09:00:00Z")
        self.assertEqual("CLOSED", closed["state"])
        self.assertEqual(breaker.REQUIRED_KEYS | breaker.SUPERSEDED_ZERO_AUDIT_KEYS, set(closed))
        self.assertTrue(breaker._valid_state(closed))
        self.assertIsNone(closed["failed_run_id"])
        self.assertIsNone(closed["failed_job"])
        self.assertEqual(FIX_SHA, closed["head_sha"])
        self.assertEqual(breaker.SUPERSEDED_ZERO_RECOVERY_KIND, closed["recovery_kind"])
        self.assertEqual(TX, closed["transaction_id"])
        self.assertEqual(REV, closed["retired_revision"])
        for key in (breaker.A6_AUDIT_KEYS - breaker.SUPERSEDED_ZERO_AUDIT_KEYS) & set(closed):
            self.fail(f"old A6 audit key retained: {key}")
        self.assertEqual(INCIDENT_RUN, closed["incident_run"])

    def test_rejects_unauthorized_or_wrong_incident(self):
        for label, override in {
            "unauthorized": {"authorized": False},
            "wrong incident": {"incident_run": "other"},
            "wrong failed job": {"failed_job": "other"},
            "wrong tx": {"transaction_id": "0" * 64},
            "wrong revision": {"expected_revision": REV + 1},
            "bad fix sha": {"fix_sha": "short"},
        }.items():
            with self.subTest(label=label), self.assertRaises(ValueError):
                self.close(**override)

    def test_rejects_stale_or_malformed_receipt(self):
        bad_receipts = []
        for key, value in (
            ("status", "RETIRED_FAILED"),
            ("retired_transaction_id", "0" * 64),
            ("retired_revision", REV + 1),
            ("generation", 0),
            ("journal_sha256", "0" * 64),
            ("observed_public_revision", REV),
            ("observed_changed_at", ""),
            ("zero_percent_deployment_id", "other"),
            ("baseline_version_id", CANDIDATE),
        ):
            bad_receipts.append({**self.receipt, key: value})
        bad_receipts.append({k: v for k, v in self.receipt.items() if k != "generation"})
        bad_receipts.append({**self.receipt, "extra": True})
        for index, receipt in enumerate(bad_receipts):
            with self.subTest(index=index), self.assertRaises(ValueError):
                breaker.superseded_zero_percent_closed_state(
                    OPEN_STATE, self.journal, self.published, receipt, self.live,
                    transaction_id=TX, expected_revision=REV, incident_run=INCIDENT_RUN,
                    failed_job=FAILED_JOB, fix_sha=FIX_SHA, authorized=True)

    def test_rejects_non_idle_or_mismatched_journal_and_published_baseline(self):
        not_idle = copy.deepcopy(self.journal)
        not_idle["pending"] = copy.deepcopy(not_idle["history"][-1])
        with self.assertRaises((ValueError, journal_mod.JournalInvalid)):
            breaker.superseded_zero_percent_closed_state(
                OPEN_STATE, not_idle, self.published, self.receipt, self.live,
                transaction_id=TX, expected_revision=REV, incident_run=INCIDENT_RUN,
                failed_job=FAILED_JOB, fix_sha=FIX_SHA, authorized=True)
        for published in (
            {"current_version_type": "DYNAMIC", "current_version": BASELINE},
            {"current_version_type": "STATIC", "current_version": CANDIDATE},
        ):
            with self.subTest(published=published), self.assertRaises(ValueError):
                breaker.superseded_zero_percent_closed_state(
                    OPEN_STATE, self.journal, published, self.receipt, self.live,
                    transaction_id=TX, expected_revision=REV, incident_run=INCIDENT_RUN,
                    failed_job=FAILED_JOB, fix_sha=FIX_SHA, authorized=True)

    def test_rejects_stale_or_wrong_live_evidence(self):
        bad_live = (
            live_evidence(worker="other"),
            live_evidence(revision=REV),
            live_evidence(changed_at="different"),
            live_evidence(deploy=deployment(version_id="other")),
            live_evidence(deploy=deployment(candidate_pct=10, baseline_pct=90)),
            {**self.live, "extra": True},
        )
        for index, live in enumerate(bad_live):
            with self.subTest(index=index), self.assertRaises(ValueError):
                breaker.superseded_zero_percent_closed_state(
                    OPEN_STATE, self.journal, self.published, self.receipt, live,
                    transaction_id=TX, expected_revision=REV, incident_run=INCIDENT_RUN,
                    failed_job=FAILED_JOB, fix_sha=FIX_SHA, authorized=True)

    def test_cli_writes_closed_state_and_preflight_allows_publish(self):
        state_path = self.repo.root / "breaker.json"
        state_path.write_text(json.dumps(OPEN_STATE), encoding="utf-8")
        journal_path = self.repo.root / JOURNAL
        published_path = self.repo.root / "published.json"
        published_path.write_text(json.dumps(self.published), encoding="utf-8")
        receipt_path = self.repo.root / "receipt.json"
        receipt_path.write_text(json.dumps(self.receipt), encoding="utf-8")
        live_path = self.repo.root / "live.json"
        live_path.write_text(json.dumps(self.live), encoding="utf-8")
        argv = [
            "recover-superseded-zero-percent", "--path", str(state_path),
            "--journal", str(journal_path), "--published-state", str(published_path),
            "--receipt", str(receipt_path), "--live-evidence", str(live_path),
            "--transaction-id", TX, "--expected-revision", str(REV),
            "--incident-run", INCIDENT_RUN, "--failed-job", FAILED_JOB,
            "--fix-sha", FIX_SHA, "--authorized",
        ]
        with redirect_stdout(io.StringIO()):
            self.assertEqual(0, breaker.main(argv))
        state = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertEqual("CLOSED", state["state"])
        self.assertTrue(breaker._valid_state(state))
        self.assertEqual({"publish_allowed": True, "breaker_state": "CLOSED"},
                         breaker.preflight(state_path, journal_path))


class SupersededZeroWorkflowContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.workflow = yaml.load(WORKFLOW.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
        cls.jobs = cls.workflow["jobs"]

    def test_mode_is_declared_and_isolated_from_bootstrap_and_other_jobs(self):
        inputs = self.workflow["on"]["workflow_dispatch"]["inputs"]
        self.assertIn("RECOVER_SUPERSEDED_ZERO_PERCENT", inputs["mode"]["options"])
        bootstrap = self.jobs["journal-bootstrap"]["if"]
        self.assertIn("RECOVER_SUPERSEDED_ZERO_PERCENT", bootstrap)
        for name in ("retire-stale-admitted", "content-diagnostic", "browser-runtime-diagnostic",
                     "safety-tests-only"):
            with self.subTest(job=name):
                self.assertNotIn("RECOVER_SUPERSEDED_ZERO_PERCENT", str(self.jobs[name].get("if", "")))
        # Only the two new jobs are gated directly on the recovery mode.
        gated = {name for name, job in self.jobs.items()
                 if "RECOVER_SUPERSEDED_ZERO_PERCENT" in str(job.get("if", ""))}
        self.assertEqual({"journal-bootstrap", "superseded-zero-percent-readback",
                          "recover-superseded-zero-percent"}, gated)

    def test_readback_job_is_read_only_and_fresh(self):
        job = self.jobs["superseded-zero-percent-readback"]
        self.assertEqual({"contents": "read"}, job["permissions"])
        self.assertIn("CLOUDFLARE_READ_API_TOKEN", job["env"]["CLOUDFLARE_API_TOKEN"])
        self.assertIn("inputs.mode == 'RECOVER_SUPERSEDED_ZERO_PERCENT'", job["if"])
        self.assertIn("inputs.ready == 'YES'", job["if"])
        self.assertIn("b50584b14fd6d161ffdfbcff62863902b6c9083ff9b1f92127a15b11edad6507", job["if"])
        checkout = next(s for s in job["steps"] if str(s.get("uses", "")).startswith("actions/checkout"))
        self.assertEqual("main", checkout["with"]["ref"])
        self.assertNotIn("path", checkout["with"])
        self.assertTrue(any("read-superseded-zero-evidence" in str(s.get("run", ""))
                            for s in job["steps"]))

    def test_recovery_job_has_contents_write_only_and_exact_constants(self):
        job = self.jobs["recover-superseded-zero-percent"]
        self.assertEqual({"contents": "write"}, job["permissions"])
        self.assertEqual(["superseded-zero-percent-readback"], job["needs"]
                         if isinstance(job["needs"], list) else [job["needs"]])
        self.assertIn("needs.superseded-zero-percent-readback.result == 'success'", job["if"])
        self.assertIn("inputs.ready == 'YES'", job["if"])
        serialized = yaml.dump(job, sort_keys=True)
        self.assertNotIn("CLOUDFLARE", serialized)
        self.assertNotIn("secrets.", serialized)
        self.assertIsNone(job.get("env"))
        runs = "\n".join(str(s.get("run", "")) for s in job["steps"])
        for value in (
            "b50584b14fd6d161ffdfbcff62863902b6c9083ff9b1f92127a15b11edad6507",
            "d3f522a7d59d88a5549526b1e57e58c7226126a1c2faddfba2e757fe7ef18750",
            "9139dcd2b79d7b8b843b7978f6e9084800489fe45c91dd0339d7c9ba670cf604",
            "81bd06ff-7779-448c-a8f6-eb3c9720d602",
            "d5684ef2359d1a0c3187ec88ac46cff49327e4abcc70efc0abd68d3f3db34ae1",
            "c3f83cece7b939bb7aacb57ec0381ab9cd1dc0aed291274d9e1073debef435a9",
            "a71c6e57773e616993db225e9a833ebae4d1ecb1094465a3254c3828d7ef8b64",
            "17f31994-69c7-4622-840b-7120fadbf157",
            "ada1f2fa99268416074cb6b0ba7ab25377f48385a2e22e044e9fd783d6cfcf19",
            "1345c3f8ad3919dcf2453bea8c2ac23437a5863470ad85f5e63007b90fb94539",
            "d583a96171f1878799aa15abe85a12c6be0b82b8acbb61f1578cca673257c420",
            "0247b280-85f4-4863-880f-d71f637a5abd",
            "ffa7bc87-7d56-4b44-8126-5af038fdf398",
            "3a1b77bd-8615-4e33-9d38-e86f4529fefd",
            "expected-generation 541",
            "expected-revision 656",
            "incident-run '49840341813'",
            "failed-job 'pre-promotion-proof'",
        ):
            self.assertIn(value, runs)


class SupersededZeroAutoWorkflowContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.workflow = yaml.load(AUTO_WORKFLOW.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
        cls.jobs = cls.workflow["jobs"]

    def test_schedule_and_concurrency_serialize_with_publisher(self):
        triggers = self.workflow["on"]
        self.assertEqual("5,35 * * * *", triggers["schedule"][0]["cron"])
        self.assertIn("workflow_dispatch", triggers)
        self.assertEqual("mahoon-production-publisher", self.workflow["concurrency"]["group"])
        self.assertEqual("false", self.workflow["concurrency"]["cancel-in-progress"])

    def test_readback_job_is_read_only_and_uses_read_token(self):
        job = self.jobs["superseded-zero-readback"]
        self.assertEqual({"contents": "read"}, job["permissions"])
        self.assertIn("CLOUDFLARE_READ_API_TOKEN", job["env"]["CLOUDFLARE_API_TOKEN"])
        runs = "\n".join(str(s.get("run", "")) for s in job["steps"])
        self.assertIn("read-superseded-zero-evidence", runs)
        self.assertNotIn("retire-superseded-zero-percent-auto", runs)

    def test_retire_job_is_contents_write_only_without_cloudflare(self):
        job = self.jobs["retire-superseded-zero"]
        self.assertEqual({"contents": "write"}, job["permissions"])
        self.assertEqual(["superseded-zero-readback"], job["needs"]
                         if isinstance(job["needs"], list) else [job["needs"]])
        self.assertIn("needs.superseded-zero-readback.result == 'success'", job["if"])
        serialized = yaml.dump(job, sort_keys=True)
        self.assertNotIn("CLOUDFLARE", serialized)
        self.assertNotIn("secrets.", serialized)
        self.assertIsNone(job.get("env"))
        runs = "\n".join(str(s.get("run", "")) for s in job["steps"])
        for value in (
            "retire-superseded-zero-percent-auto",
            "recover-superseded-zero-percent",
            "--authorized",
            "auto-recovery-result.json",
        ):
            self.assertIn(value, runs)


if __name__ == "__main__":
    unittest.main()
