"""Focused tests for same-version deployment baseline reconciliation."""
import io
import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from publisher import same_version_baseline_recovery as recovery

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github/workflows/mahoon-same-version-baseline-recovery.yml"
WORKER = "mahoon-art-magazine"
ACCOUNT = "1" * 32
HOSTNAME = "mahoonartmagazine.ir"
OLD = "82c0eed3-f3a4-491f-98b6-4fb2448aab99"
LIVE = "0247b280-85f4-4863-880f-d71f637a5abd"
VERSION = "ffa7bc87-7d56-4b44-8126-5af038fdf398"
CANDIDATE = "3a1b77bd-8615-4e33-9d38-e86f4529fefd"


def git(root, *args, check=True):
    result = subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, encoding="utf-8")
    if check and result.returncode:
        raise AssertionError(result.stderr)
    return result.stdout.strip()


def state_bytes(old=OLD, version=VERSION):
    return (json.dumps({
        "current_version": version,
        "previous_version": "83533153-5405-4753-add3-6c74d3ab5820",
        "current_version_type": "STATIC",
        "deployment_id": old,
        "artifact_seal": "9" * 64,
        "content_fingerprint": "a" * 64,
    }, indent=2) + "\n").encode("utf-8")


def fake_get(live_id=LIVE, version=VERSION, percentage=100,
             include_worker=True, include_domain=True):
    def get(url):
        if "/workers/scripts/" in url and "/deployments" in url:
            result = {"deployments": [{"id": live_id, "versions": [
                {"version_id": version, "percentage": percentage},
                {"version_id": CANDIDATE, "percentage": 100 - percentage},
            ]}]}
        elif "/workers/domains" in url:
            result = ([{"hostname": HOSTNAME, "service": WORKER, "environment": "production"}]
                      if include_domain else [])
        elif url.endswith("/workers/scripts"):
            result = [{"id": WORKER}] if include_worker else [{"id": "other"}]
        else:
            raise AssertionError(url)
        return {"success": True, "result": result}
    return get


class BaselineRecoveryRepo:
    def __init__(self, parent):
        self.root, self.remote = parent / "repo", parent / "remote.git"
        self.root.mkdir()
        git(parent, "init", "--bare", str(self.remote))
        git(self.root, "init", "-b", "main")
        git(self.root, "config", "user.name", "Recovery test")
        git(self.root, "config", "user.email", "recovery@example.invalid")
        path = self.root / recovery.STATE_PATH
        path.parent.mkdir(parents=True)
        path.write_bytes(state_bytes())
        git(self.root, "add", recovery.STATE_PATH)
        git(self.root, "commit", "-m", "base state")
        git(self.root, "remote", "add", "origin", str(self.remote))
        git(self.root, "push", "-u", "origin", "main")

    def evidence(self):
        return recovery.read_evidence(self.root, WORKER, HOSTNAME, ACCOUNT, get_json=fake_get())

    def apply(self, evidence=None, **overrides):
        kwargs = {
            "worker": WORKER,
            "expected_old": OLD,
            "expected_live": LIVE,
            "expected_version": VERSION,
        }
        kwargs.update(overrides)
        return recovery.apply_reconciliation(
            self.root, self.evidence() if evidence is None else evidence, **kwargs)


class SameVersionBaselineRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mahoon-same-version-")
        self.addCleanup(self.temp.cleanup)
        self.repo = BaselineRecoveryRepo(Path(self.temp.name))

    def test_read_evidence_accepts_same_version_new_deployment_with_zero_placeholder(self):
        evidence = self.repo.evidence()
        self.assertEqual(recovery.CONTRACT, evidence["contract"])
        self.assertEqual((OLD, LIVE, VERSION), (
            evidence["persisted_deployment_id"], evidence["live_deployment_id"],
            evidence["persisted_current_version"]))
        self.assertEqual({VERSION: 100, CANDIDATE: 0}, evidence["live_version_allocation"])
        self.assertEqual(("PASS", "PASS", "PASS"), (
            evidence["worker_identity_status"], evidence["domain_mapping_status"],
            evidence["active_deployment_status"]))

    def test_read_evidence_rejects_wrong_identity_or_allocation_or_unchanged_drift(self):
        cases = {
            "worker": fake_get(include_worker=False),
            "domain": fake_get(include_domain=False),
            "not 100": fake_get(percentage=90),
            "live same as persisted": fake_get(live_id=OLD),
            "other version": fake_get(version=CANDIDATE),
        }
        for label, get_json in cases.items():
            with self.subTest(label=label), self.assertRaises(recovery.RecoveryBlocked):
                recovery.read_evidence(self.repo.root, WORKER, HOSTNAME, ACCOUNT, get_json=get_json)

    def test_apply_updates_only_deployment_id_in_one_commit_and_pushes_remote(self):
        before = state_bytes()
        evidence = self.repo.evidence()
        head = git(self.repo.root, "rev-parse", "HEAD")
        result = self.repo.apply(evidence)
        after = state_bytes(old=LIVE)
        self.assertEqual("RECONCILED", result["status"])
        self.assertEqual((OLD, LIVE, VERSION), (
            result["old_deployment_id"], result["new_deployment_id"], result["current_version"]))
        self.assertEqual([recovery.STATE_PATH], result["changed_files"])
        self.assertEqual(after, (self.repo.root / recovery.STATE_PATH).read_bytes())
        self.assertEqual(result["commit"], git(self.repo.root, "rev-parse", "HEAD"))
        self.assertEqual(result["commit"], git(self.repo.root, "rev-parse", "origin/main"))
        self.assertEqual(head, git(self.repo.root, "rev-parse", f"{result['commit']}^"))
        self.assertEqual(recovery.STATE_PATH, git(self.repo.root, "diff-tree", "--no-commit-id",
                                                   "--name-only", "-r", result["commit"]))
        changed_before = json.loads(before)
        changed_after = json.loads(after)
        changed_before.pop("deployment_id")
        changed_after.pop("deployment_id")
        self.assertEqual(changed_before, changed_after)

    def test_apply_rejects_identity_evidence_and_state_mismatches_without_write(self):
        good = self.repo.evidence()
        head = git(self.repo.root, "rev-parse", "HEAD")
        cases = []
        cases.append(("evidence old", good, {"expected_old": "other"}))
        cases.append(("evidence live", good, {"expected_live": "other"}))
        cases.append(("evidence version", good, {"expected_version": "other"}))
        for key in list(good):
            missing = dict(good)
            missing.pop(key)
            cases.append((f"missing {key}", missing, {}))
        cases.append(("extra key", {**good, "extra": True}, {}))
        cases.append(("bad contract", {**good, "contract": "other"}, {}))
        cases.append(("bad hash", {**good, "persisted_state_sha256": "0" * 64}, {}))
        cases.append(("bad status", {**good, "domain_mapping_status": "FAIL"}, {}))
        cases.append(("old equals live", {**good, "live_deployment_id": OLD}, {"expected_live": OLD}))
        cases.append(("bad allocation", {**good, "live_version_allocation": {VERSION: 90}}, {}))
        cases.append(("extra allocation", {**good, "live_version_allocation": {VERSION: 100, CANDIDATE: 10}}, {}))
        for label, evidence, overrides in cases:
            with self.subTest(label=label), self.assertRaises(recovery.RecoveryBlocked):
                self.repo.apply(evidence, **overrides)
        self.assertEqual(head, git(self.repo.root, "rev-parse", "HEAD"))
        self.assertEqual(state_bytes(), (self.repo.root / recovery.STATE_PATH).read_bytes())

    def test_apply_rejects_stale_state_bytes_and_moved_remote_head(self):
        evidence = self.repo.evidence()
        path = self.repo.root / recovery.STATE_PATH
        original = path.read_bytes()
        path.write_bytes(original + b"\n")
        with self.assertRaises(recovery.RecoveryBlocked):
            self.repo.apply(evidence)
        path.write_bytes(original)
        racer = self.repo.root.parent / "racer"
        git(self.repo.root.parent, "clone", "--branch", "main", str(self.repo.remote), str(racer))
        git(racer, "config", "user.name", "Racer")
        git(racer, "config", "user.email", "racer@example.invalid")
        (racer / "unrelated.txt").write_text("advanced", encoding="utf-8")
        git(racer, "add", "unrelated.txt")
        git(racer, "commit", "-m", "concurrent remote advance")
        git(racer, "push", "origin", "main")
        advanced = git(racer, "rev-parse", "HEAD")
        with self.assertRaises(recovery.RecoveryBlocked):
            self.repo.apply(evidence)
        git(self.repo.root, "fetch", "origin", "main")
        self.assertEqual(advanced, git(self.repo.root, "rev-parse", "FETCH_HEAD"))

    def test_cli_applies_evidence_file_once(self):
        evidence_path = self.repo.root.parent / "evidence.json"
        receipt_path = self.repo.root.parent / "receipt.json"
        evidence_path.write_text(json.dumps(self.repo.evidence()), encoding="utf-8")
        with redirect_stdout(io.StringIO()):
            code = recovery.main([
                "apply", "--repository", str(self.repo.root), "--worker", WORKER,
                "--evidence", str(evidence_path),
                "--expected-old-deployment-id", OLD,
                "--expected-live-deployment-id", LIVE,
                "--expected-current-version", VERSION,
                "--output", str(receipt_path),
            ])
        self.assertEqual(0, code)
        self.assertEqual("RECONCILED", json.loads(receipt_path.read_text(encoding="utf-8"))["status"])
        stderr = io.StringIO()
        with redirect_stderr(stderr), redirect_stdout(io.StringIO()):
            code = recovery.main([
                "apply", "--repository", str(self.repo.root), "--worker", WORKER,
                "--evidence", str(evidence_path),
                "--expected-old-deployment-id", OLD,
                "--expected-live-deployment-id", LIVE,
                "--expected-current-version", VERSION,
            ])
        self.assertEqual(2, code)
        self.assertIn("PERSISTED_STATE_BYTES_CHANGED", stderr.getvalue())


class SameVersionBaselineWorkflowContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.workflow = yaml.load(WORKFLOW.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
        cls.jobs = cls.workflow["jobs"]

    def test_readback_job_is_read_only_and_uses_read_token(self):
        job = self.jobs["same-version-readback"]
        self.assertEqual({"contents": "read"}, job["permissions"])
        self.assertIn("CLOUDFLARE_READ_API_TOKEN", job["env"]["CLOUDFLARE_API_TOKEN"])
        self.assertIn("inputs.ready == 'YES'", job["if"])
        serialized = yaml.dump(job, sort_keys=True)
        self.assertNotIn("secrets.CLOUDFLARE_API_TOKEN", serialized)
        checkout = next(s for s in job["steps"] if str(s.get("uses", "")).startswith("actions/checkout"))
        self.assertEqual("main", checkout["with"]["ref"])
        self.assertEqual("false", str(checkout["with"]["persist-credentials"]).lower())
        self.assertTrue(any("same_version_baseline_recovery.py read-evidence" in str(s.get("run", ""))
                            for s in job["steps"]))

    def test_write_jobs_have_no_cloudflare_credentials_and_are_sequential(self):
        state_job = self.jobs["reconcile-baseline-state"]
        reset_job = self.jobs["reset-build-ready"]
        self.assertEqual({"contents": "write"}, state_job["permissions"])
        self.assertEqual({"contents": "write"}, reset_job["permissions"])
        self.assertEqual(["same-version-readback"], state_job["needs"])
        self.assertEqual(["reconcile-baseline-state"], reset_job["needs"])
        self.assertIn("needs.same-version-readback.result == 'success'", state_job["if"])
        self.assertIn("needs.reconcile-baseline-state.result == 'success'", reset_job["if"])
        for job in (state_job, reset_job):
            serialized = yaml.dump(job, sort_keys=True)
            self.assertNotIn("CLOUDFLARE", serialized)
            self.assertNotIn("secrets.", serialized)
            self.assertIsNone(job.get("env"))
        state_runs = "\n".join(str(s.get("run", "")) for s in state_job["steps"])
        reset_runs = "\n".join(str(s.get("run", "")) for s in reset_job["steps"])
        self.assertIn("same_version_baseline_recovery.py apply", state_runs)
        self.assertIn("workflow_stage_cli.py reset-build-ready", reset_runs)
        for value in ("EXPECTED_OLD_DEPLOYMENT_ID", "EXPECTED_LIVE_DEPLOYMENT_ID",
                      "EXPECTED_CURRENT_VERSION"):
            self.assertIn(value, state_runs)
        for value in ("TRANSACTION_ID", "EXPECTED_REVISION"):
            self.assertIn(value, reset_runs)


if __name__ == "__main__":
    unittest.main()
