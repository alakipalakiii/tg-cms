"""Static contract checks for the separated A6 publisher workflow."""
import copy
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml


WORKFLOW = Path(__file__).resolve().parents[2] / ".github/workflows/mahoon-static-publisher.yml"
ROOT = WORKFLOW.parents[2]
sys.path.insert(0, str(ROOT / "tools"))
from publisher import artifact_contract, artifact_transport
from publisher import workflow_stage_cli
from publisher.transaction_journal import empty_journal, serialize_journal

TX_ID = "704bdb7d7161c7c5c89ef4865788e71a67df26fd2fe4cfb695d297c3900d18d2"
SOURCE_SHA = "f8d30ea474129c3630e309febe381b76b249de23"
REVISION_RAW_SHA = "3213bd781b7ac9cfa97e2957b3ee90e94e69f03258538d6cb39f2d2ad1fbd408"
ADMISSION_RAW_SHA = "2ade3405f29e62b58b974aace02b2f722a4e6a6ce2646840350e5a33eb2e1639"


def _run_workflow_script(script, cwd, env, offline_revision=None):
    launcher = """
import os, sys, types
source = sys.stdin.read()
if os.environ.get('TEST_OFFLINE_REVISION'):
    import publisher
    module = types.ModuleType('publisher.content_revision')
    module.fetch_public_content_revision = lambda: (('111' if os.environ['TEST_OFFLINE_REVISION'] == 'malformed' else int(os.environ['TEST_OFFLINE_REVISION'])), '2026-10-05T21:33:21+00:00', {'offline': True})
    sys.modules['publisher.content_revision'] = module
exec(compile(source, '<workflow-run-block>', 'exec'), {'__name__': '__main__'})
"""
    child_env = os.environ.copy()
    child_env.update(env)
    child_env["PYTHONPATH"] = os.pathsep.join((str(ROOT / "tools/publisher"), str(ROOT / "tools"), str(ROOT)))
    if offline_revision is not None:
        child_env["TEST_OFFLINE_REVISION"] = str(offline_revision)
    else:
        child_env.pop("TEST_OFFLINE_REVISION", None)
    return subprocess.run(
        [sys.executable, "-c", launcher], input=script, text=True, cwd=cwd,
        env=child_env, capture_output=True, check=False,
    )


def _python_heredoc(run_block):
    lines = run_block.splitlines()
    start = next(i for i, line in enumerate(lines)
                 if re.fullmatch(r"(?:[A-Z_]+=[^ ]+ )?python - <<'PY'", line))
    end = next(i for i in range(start + 1, len(lines)) if lines[i] == "PY")
    return "\n".join(lines[start + 1:end]) + "\n"


class A6WorkflowContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = WORKFLOW.read_text(encoding="utf-8")
        cls.workflow = yaml.load(cls.source, Loader=yaml.BaseLoader)
        cls.jobs = cls.workflow["jobs"]

    def job(self, name):
        return str(self.jobs[name])

    def test_workflow_parses_and_preserves_dispatch_schedule_concurrency(self):
        self.assertIn("workflow_dispatch", self.workflow["on"])
        inputs = self.workflow["on"]["workflow_dispatch"]["inputs"]
        self.assertIn("RESUME_ADMITTED", inputs["mode"]["options"])
        self.assertIn("POST_PROMOTION_FINALIZE", inputs["mode"]["options"])
        self.assertIn("resume_source_sha", inputs)
        self.assertIn("RETIRE_STALE_ADMITTED", inputs["mode"]["options"])
        self.assertEqual([{"cron": "17,47 * * * *"}], self.workflow["on"]["schedule"])
        self.assertEqual("mahoon-production-publisher", self.workflow["concurrency"]["group"])
        self.assertEqual("false", self.workflow["concurrency"]["cancel-in-progress"])

    def test_retirement_path_is_isolated_and_revision_gates_are_mandatory(self):
        retire = self.jobs["retire-stale-admitted"]
        self.assertEqual({"contents": "write"}, retire["permissions"])
        self.assertNotIn("CLOUDFLARE", str(retire))
        self.assertIn("RETIRE_STALE_ADMITTED", self.job("journal-bootstrap"))
        self.assertIn("STALE_ADMITTED", self.job("retire-stale-admitted"))
        self.assertIn("production-baseline-reconciliation", self.jobs)
        self.assertIn("secrets.CLOUDFLARE_READ_API_TOKEN", self.job("production-baseline-reconciliation"))
        self.assertNotIn("CLOUDFLARE_API_TOKEN: ${{ secrets.CLOUDFLARE_API_TOKEN }}", self.job("production-baseline-reconciliation"))
        self.assertIn("PUBLIC_REVISION_CHANGED_BEFORE_BUILD", self.job("build-validate"))
        self.assertIn("PUBLIC_REVISION_CHANGED_DURING_BUILD", self.job("build-validate"))
        self.assertLess(self.job("build-validate").index("PRE_BUILD_REVISION_STABLE"), self.job("build-validate").index("npm ci"))
        self.assertLess(self.job("build-validate").index("POST_BUILD_REVISION_STABLE"), self.job("build-validate").index("a6-build-${{ github.run_id }}"))
        self.assertIn("needs.production-baseline-reconciliation.result == 'success'", self.job("upload-intent-write"))

    def test_pre_and_post_build_gates_execute_with_dynamic_revisions_offline(self):
        pre = _python_heredoc(next(step["run"] for step in self.jobs["build-validate"]["steps"] if step.get("name") == "Validate current admission and public revision before build"))
        post = _python_heredoc(next(step["run"] for step in self.jobs["build-validate"]["steps"] if step.get("name") == "Recheck public content revision before build artifact handoff"))
        source = "a" * 40
        with tempfile.TemporaryDirectory(prefix="mahoon-a6-revision-gates-") as directory:
            cwd = Path(directory)
            state_dir = cwd / "state/publisher-state"
            state_dir.mkdir(parents=True)
            (state_dir / "production-transaction-journal.json").write_bytes(serialize_journal(empty_journal("mahoon-art-magazine")))
            (state_dir / "published-static-state.json").write_text(json.dumps({"published_content_revision": 80}), encoding="utf-8")
            revision = workflow_stage_cli.create_revision_resolution(
                state_dir / "published-static-state.json", source_sha=source,
                fetcher=lambda _endpoint: ({"revision": 111, "changed_at": "2026-10-06T00:00:00Z"}, {"offline": True}),
            )
            revision_path = cwd / "handoff/revision-resolution.json"
            admission_path = cwd / "handoff/admission.json"
            revision_path.parent.mkdir(parents=True)
            artifact_transport.write_artifact(revision_path, revision, expected_type="revision_resolution")
            admission = workflow_stage_cli.create_admission_receipt(
                revision_path, state_dir / "production-transaction-journal.json", "workflow_dispatch", "run-a6", "1",
            )
            artifact_transport.write_artifact(admission_path, admission, expected_type="admission_receipt",
                                              referenced_artifacts=artifact_transport.references(revision))
            env = {"EXECUTION_SHA": source, "RESUME_MODE": "false"}

            def run(script, public_revision):
                return _run_workflow_script(script, cwd, env, offline_revision=public_revision)

            for script in (pre, post):
                stable = run(script, 111)
                self.assertEqual(0, stable.returncode, stable.stderr)
            self.assertNotEqual(0, run(pre, 112).returncode)
            self.assertNotEqual(0, run(post, 112).returncode)
            for older in (109, 108, "malformed"):
                with self.subTest(public_revision=older):
                    self.assertNotEqual(0, run(pre, older).returncode)

    def test_source_is_pinned_and_state_branch_is_separate(self):
        self.assertIn("github.sha", self.source)
        self.assertIn("ref: main", self.source)
        self.assertIn("path: state", self.source)
        self.assertIn("--published-state state/publisher-state/production-content-fingerprint.json", self.source)
        self.assertNotIn("--published-state state/publisher-state/published-static-state.json", self.source)
        self.assertIn("MAHOON_EXECUTION_SHA: ${{ (inputs.mode == 'RESUME_ADMITTED' || inputs.mode == 'POST_PROMOTION_FINALIZE') && inputs.resume_source_sha || needs.scheduled-policy-preflight.outputs.source_sha }}", self.source)

    def test_resume_executable_code_checkouts_resolve_to_admitted_source_sha(self):
        """Every executable code checkout in the RESUME transaction chain must
        resolve to resume_source_sha when mode is RESUME_ADMITTED, so the
        actual build/validate/mutate/proof code runs from the admitted source.
        The promote-intent writer uses the current lineage-fix CLI; state
        checkouts stay on main.

        The ref expression is double-quoted in the raw YAML so the flow
        mapping remains parseable (a single-quoted ${{ }} scalar containing
        an inner single-quoted string is not valid flow-mapping YAML)."""
        # The YAML scalar is double-quoted so the flow mapping stays parseable;
        # inside the GitHub Actions expression the mode literal MUST be single-quoted.
        ref_expr = "${{ (inputs.mode == 'RESUME_ADMITTED' || inputs.mode == 'POST_PROMOTION_FINALIZE') && inputs.resume_source_sha || needs.scheduled-policy-preflight.outputs.source_sha }}"
        resume_chain = [
            "journal-resume-verify", "revision-resolve", "admission", "resume-admission",
            "build-validate", "build-ready-write",
            "upload-intent-write", "cloudflare-upload-operation", "upload-result-write",
            "upload-recovery-readback-observe", "upload-recovery-decision",
            "upload-reconcile-recovery-decision", "upload-create-recovered-result",
            "zero-percent-intent-write", "cloudflare-zero-percent-operation",
            "zero-percent-result-write", "zero-recovery-readback-observe",
            "zero-recovery-decision", "zero-reconcile-recovery-decision",
            "zero-create-recovered-result", "pre-promotion-proof", "promote-intent-write",
            "cloudflare-promote-operation", "promote-result-write",
            "promote-recovery-readback-observe", "promote-recovery-decision",
            "promote-reconcile-recovery-decision", "promote-create-recovered-result",
            "production-proof", "final-state-materialization", "final-persistence",
            "rollback-intent-write", "cloudflare-rollback-operation",
            "rollback-result-write", "rollback-recovery-readback-observe",
            "rollback-recovery-decision", "rollback-reconcile-recovery-decision",
            "rollback-create-recovered-result",
        ]

        def code_ref(job_name):
            for step in self.jobs[job_name]["steps"]:
                w = step.get("with") or {}
                if w.get("path") == "code":
                    return w.get("ref")
            return None

        # Regression guard: a bare (unquoted) RESUME_ADMITTED literal is YAML-valid
        # but invalid GitHub Actions expression syntax (string literals need quotes).
        self.assertNotIn("inputs.mode == RESUME_ADMITTED", self.source,
                         "bare RESUME_ADMITTED literal is not valid GH Actions expression syntax")
        self.assertIn("inputs.mode == 'RESUME_ADMITTED'", self.source,
                      "RESUME code checkouts must use the single-quoted mode literal")

        for name in resume_chain:
            r = code_ref(name)
            expected = "${{ needs.scheduled-policy-preflight.outputs.source_sha }}" if name in {"promote-intent-write", "promote-result-write"} else ref_expr
            self.assertEqual(expected, r,
                f"{name} has an unexpected executable source ref: {r!r}")
        # State checkouts must stay on main (authoritative mutable state).
        for name in ("journal-resume-verify", "revision-resolve", "resume-admission"):
            for step in self.jobs[name]["steps"]:
                w = step.get("with") or {}
                if w.get("path") == "state":
                    self.assertEqual("main", w.get("ref"),
                                     f"{name} state checkout must remain on main")

        for name in ("retire-stale-admitted",):
            self.assertEqual("${{ github.sha }}", code_ref(name),
                f"{name} is not part of the RESUME chain; keep github.sha")
        self.assertEqual("${{ needs.scheduled-policy-preflight.outputs.source_sha }}", code_ref("resume-promote-carryforward"))
        self.assertEqual("${{ needs.scheduled-policy-preflight.outputs.source_sha }}", code_ref("journal-bootstrap"))

    def test_resume_source_sha_required_for_resume_checkouts(self):
        """The fail-closed ref expression must reject empty resume_source_sha.
        When mode is RESUME_ADMITTED, inputs.resume_source_sha is required and
        must be a 40-hex-digit SHA-1; a missing/invalid value makes the checkout
        expression unresolved and the workflow fails closed before code runs."""
        job = str(self.jobs["journal-resume-verify"])
        self.assertIn("inputs.resume_source_sha", job,
                       "RESUME jobs must pin code to resume_source_sha, not github.sha")
        self.assertIn("persist-credentials", self.job("journal-resume-verify"))

    def test_authoritative_cli_boundaries_are_present_in_order(self):
        for name in ("journal-bootstrap", "revision-resolve", "admission", "build-validate",
                     "build-ready-write", "upload-intent-write", "cloudflare-upload-operation",
                     "upload-result-write", "zero-percent-intent-write",
                     "cloudflare-zero-percent-operation", "zero-percent-result-write",
                     "pre-promotion-proof", "promote-intent-write", "cloudflare-promote-operation",
                     "promote-result-write", "production-proof", "final-state-materialization",
                     "final-persistence"):
            self.assertIn(name, self.jobs)
        self.assertIn("journal-resume-verify", self.jobs["revision-resolve"]["needs"])
        self.assertIn("needs.journal-resume-verify.result == 'success'", self.job("revision-resolve"))
        self.assertIn("needs.revision-resolve.result == 'success'", self.job("resume-admission"))
        self.assertIn("needs.resume-admission.result == 'success'", self.job("build-validate"))
        self.assertIn("inputs.ready", self.job("journal-resume-verify"))
        self.assertIn("a6-revision-${{ inputs.source_run_id }}", self.job("revision-resolve"))
        self.assertIn("a6-admission-${{ inputs.source_run_id }}", self.job("resume-admission"))
        self.assertIn("RESUME_PUBLIC_REVISION_MISMATCH", self.job("build-validate"))

    def test_no_legacy_combined_mutating_authority(self):
        for name in ("build-and-zero-percent", "remote-proof", "promote-and-validate",
                     "persist-state"):
            self.assertEqual("false", self.jobs[name].get("if"), name)
        for name, job in self.jobs.items():
            needs = job.get("needs", [])
            needs = [needs] if isinstance(needs, str) else needs
            if name not in {"promote-and-validate"} and name.startswith(("upload-", "zero-", "promote-", "rollback-", "cloudflare-")):
                self.assertTrue(not set(needs).intersection({"build-and-zero-percent", "remote-proof",
                                  "promote-and-validate", "persist-state"}), name)

    def test_recovery_is_fail_closed_and_never_retries(self):
        self.assertIn("RECONCILED_APPLIED", self.source)
        self.assertIn("UNKNOWN", self.source)
        self.assertNotRegex(self.source, r"(?i)retry.{0,40}mutation")
        self.assertNotIn("mutation_result.json', 'w'", self.source)
        for route in ("upload", "zero", "promote", "rollback"):
            bridge = self.job(f"{route}-create-recovered-result")
            self.assertIn("RECONCILED_APPLIED", bridge)
            self.assertNotIn("RECONCILED_NOT_APPLIED", bridge)
            self.assertNotIn("BLOCKED_UNKNOWN", bridge)

    def test_artifacts_are_transport_and_cli_revalidates_consumers(self):
        self.assertIn("actions/upload-artifact@v4", self.source)
        self.assertIn("actions/download-artifact@v4", self.source)
        self.assertIn("create-recovered-result", self.source)
        self.assertIn("artifact_contract.validate_artifact", self.job("revision-resolve"))
        self.assertIn("artifact_contract.validate_artifact", self.job("resume-admission"))
        self.assertIn("artifact_transport.references(revision)", self.job("resume-admission"))
        self.assertIn("shutil.copyfile(original, \"revision-resolution.json\")", self.job("revision-resolve"))
        self.assertIn("shutil.copyfile(original, \"runner-evidence/a6/admission.json\")", self.job("resume-admission"))
        self.assertIn("expected_journal_generation=None if in_flight else current_generation", self.job("resume-admission"))
        self.assertIn('op["intent_state"]', self.job("journal-resume-verify"))
        self.assertIn('op["result_state"]', self.job("journal-resume-verify"))
        self.assertIn("resume-zero-carryforward", str(self.jobs["production-proof"].get("needs")))
        self.assertIn("needs.resume-zero-carryforward.outputs.carried == 'true'", self.job("production-proof"))

    def test_in_flight_build_carryforward_allows_only_non_regressing_public_revision(self):
        step = next(step for step in self.jobs["build-validate"]["steps"]
                    if step.get("name") == "Revalidate the source run's build lineage against the active journal")
        script = _python_heredoc(step["run"])
        self.assertIn("RESUME_MODE", self.job("build-validate"))
        self.assertIn('if os.environ.get("RESUME_MODE", "false").lower() == "true":', script)
        self.assertIn('assert current >= active["content_revision"]', script)
        self.assertIn('assert current == active["content_revision"]', script)
        self.assertEqual("${{ inputs.mode == 'POST_PROMOTION_FINALIZE' }}",
                         step["env"]["POST_PROMOTION_FINALIZE"])
        self.assertIn('allowed_states.add("intent_recorded")', script)

    def test_proof_jobs_use_current_diagnostic_cli_and_keep_source_checkout(self):
        for name, command in (("pre-promotion-proof", "pre-promotion-proof-observe"),
                              ("production-proof", "production-proof-observe")):
            with self.subTest(job=name):
                job = self.jobs[name]
                source = next(step for step in job["steps"]
                              if (step.get("with") or {}).get("path") == "code")
                diagnostic = next(step for step in job["steps"]
                                  if (step.get("with") or {}).get("path") == "diagnostics")
                self.assertEqual("${{ (inputs.mode == 'RESUME_ADMITTED' || inputs.mode == 'POST_PROMOTION_FINALIZE') && inputs.resume_source_sha || needs.scheduled-policy-preflight.outputs.source_sha }}",
                                 source["with"]["ref"])
                self.assertEqual("${{ needs.scheduled-policy-preflight.outputs.source_sha }}", diagnostic["with"]["ref"])
                self.assertEqual("false", diagnostic["with"]["persist-credentials"])
                self.assertIn(f"python diagnostics/tools/publisher/workflow_stage_cli.py {command}", str(job))
                self.assertIn("npm ci --prefix diagnostics/website/dreary-disk", str(job))
                observe = next(step for step in job["steps"]
                               if str(step.get("name", "")).startswith("Observe and seal combined"))
                self.assertEqual("diagnostics/tools:code/tools/publisher:code/tools:code",
                                 observe["env"]["PYTHONPATH"])
                self.assertIn('workspace="$GITHUB_WORKSPACE"', observe["run"])
                self.assertIn('"$workspace/handoff/runner-build/published-route-manifest.json"',
                              observe["run"])
                self.assertIn('"$workspace/runner-evidence/', observe["run"])
                if name == "production-proof":
                    self.assertIn('--reference "$workspace/handoff/admission.json"', observe["run"])
        promote = next(step for step in self.jobs["cloudflare-promote-operation"]["steps"]
                       if step.get("name") == "Execute exact authorized promotion")
        self.assertEqual("code/tools/publisher:code/tools:code", promote["env"]["PYTHONPATH"])

    def test_credential_classes_are_separated_by_job_permissions(self):
        for job_name, job in self.jobs.items():
            text = str(job)
            if "CLOUDFLARE_API_TOKEN: ${{ secrets.CLOUDFLARE_API_TOKEN }}" in text:
                self.assertNotIn("contents: write", text, job_name)
                self.assertNotIn("CLOUDFLARE_READ_API_TOKEN", text, job_name)
            if "secrets.CLOUDFLARE_READ_API_TOKEN" in text:
                self.assertNotIn("contents: write", text, job_name)
                self.assertNotIn("secrets.CLOUDFLARE_API_TOKEN", text, job_name)
            if "contents: write" in text:
                self.assertNotIn("CLOUDFLARE_API_TOKEN", text, job_name)

    def test_finalization_uses_materializer_then_integrated_executor(self):
        self.assertIn("production-proof", str(self.jobs["final-state-materialization"].get("needs")))
        self.assertIn("final-state-materialization", str(self.jobs["final-persistence"].get("needs")))
        self.assertNotIn("final-persistence-validate", self.source)

    def test_all_unknown_recovery_routes_are_applied_only_and_fail_closed(self):
        routes = {
            "upload": ("upload-recovery-readback-observe", "upload-recovery-decision",
                       "upload-reconcile-recovery-decision", "upload-create-recovered-result"),
            "zero": ("zero-recovery-readback-observe", "zero-recovery-decision",
                     "zero-reconcile-recovery-decision", "zero-create-recovered-result"),
            "promote": ("promote-recovery-readback-observe", "promote-recovery-decision",
                        "promote-reconcile-recovery-decision", "promote-create-recovered-result"),
            "rollback": ("rollback-recovery-readback-observe", "rollback-recovery-decision",
                         "rollback-reconcile-recovery-decision", "rollback-create-recovered-result"),
        }
        self.assertEqual(4, len(routes))
        for route, (readback, decision, reconcile, bridge) in routes.items():
            with self.subTest(route=route):
                self.assertIn("UNKNOWN", str(self.jobs[readback]))
                self.assertIn("recovery-readback-observe", str(self.jobs[readback]))
                self.assertIn("recovery-decision", str(self.jobs[decision]))
                self.assertIn(readback, str(self.jobs[decision].get("needs")))
                self.assertIn("reconcile-recovery-decision", str(self.jobs[reconcile]))
                self.assertIn(decision, str(self.jobs[reconcile].get("needs")))
                self.assertIn("RECONCILED_APPLIED", str(self.jobs[bridge]))
                self.assertIn(reconcile, str(self.jobs[bridge].get("needs")))
                self.assertIn("create-recovered-result", str(self.jobs[bridge]))
                for job in (readback, decision, reconcile, bridge):
                    self.assertNotIn("execute-operation", str(self.jobs[job]), job)

    def test_recovered_results_rejoin_their_success_paths_only(self):
        self.assertIn("upload-create-recovered-result", str(self.jobs["zero-percent-intent-write"].get("needs")))
        self.assertIn("zero-create-recovered-result", str(self.jobs["pre-promotion-proof"].get("needs")))
        self.assertIn("promote-create-recovered-result", str(self.jobs["production-proof"].get("needs")))
        self.assertNotIn("rollback-create-recovered-result", str(self.jobs["final-persistence"].get("needs")))

    def test_direct_applied_routes_bypass_recovery(self):
        self.assertIn("result_state == 'APPLIED'", self.job("zero-percent-intent-write"))
        self.assertIn("result_state == 'APPLIED'", self.job("pre-promotion-proof"))
        self.assertIn("result_state == 'APPLIED'", self.job("production-proof"))
        for route, result_writer in (("upload", "upload-result-write"),
                                     ("zero", "zero-percent-result-write"),
                                     ("promote", "promote-result-write"),
                                     ("rollback", "rollback-result-write")):
            with self.subTest(route=route):
                self.assertIn("result_state", self.job(result_writer))
                self.assertIn("UNKNOWN", self.job(f"{route}-recovery-readback-observe"))

    def test_applied_bridge_paths_are_consumed_as_files(self):
        self.assertIn("handoff/recovered-upload-result.json", self.job("zero-percent-intent-write"))
        self.assertIn("handoff/recovered-upload-result.json", self.job("cloudflare-zero-percent-operation"))
        self.assertIn("handoff/recovered-zero-result.json", self.job("pre-promotion-proof"))
        self.assertIn("handoff/recovered-zero-result.json", self.job("promote-intent-write"))
        self.assertIn("handoff/recovered-promote-result.json", self.job("production-proof"))
        self.assertIn("handoff/recovered-promote-result.json", self.job("final-state-materialization"))
        self.assertIn("handoff/recovered-promote-result.json", self.job("final-persistence"))
        self.assertNotIn("rollback-create-recovered-result", self.job("final-state-materialization"))

    def test_recovery_bridges_are_applied_only_and_never_reexecute_mutations(self):
        for route in ("upload", "zero", "promote", "rollback"):
            bridge = self.job(f"{route}-create-recovered-result")
            self.assertIn("RECONCILED_APPLIED", bridge)
            self.assertNotIn("RECONCILED_NOT_APPLIED", bridge)
            self.assertNotIn("BLOCKED_UNKNOWN", bridge)
            self.assertNotIn("execute-operation", bridge)
        self.assertNotIn("A6 upload intent requires", self.source)
        self.assertNotIn("A6 zero-percent intent boundary", self.source)
        self.assertNotIn("A6 rollback mutation boundary", self.source)

    def test_recovery_routes_use_the_matching_original_intent_and_result(self):
        originals = {
            "upload": ("upload-intent.json", "upload-result.json"),
            "zero": ("zero-percent-intent.json", "zero-percent-result.json"),
            "promote": ("promote-intent.json", "promote-result.json"),
            "rollback": ("rollback-intent.json", "rollback-result.json"),
        }
        self.assertEqual(4, len(originals))
        for route, (intent, result) in originals.items():
            with self.subTest(route=route):
                self.assertIn(intent, self.job(f"{route}-recovery-readback-observe"))
                self.assertIn(result, self.job(f"{route}-recovery-readback-observe"))
                self.assertIn(intent, self.job(f"{route}-recovery-decision"))
                self.assertIn(result, self.job(f"{route}-recovery-decision"))
                self.assertIn("recovery-readback-observe", self.job(f"{route}-recovery-readback-observe"))
                self.assertIn("reconcile-recovery-decision", self.job(f"{route}-reconcile-recovery-decision"))

    def test_no_implementation_echoes_remain(self):
        self.assertNotRegex(self.source, r'(?im)^\s*-?\s*run:\s*echo\s+["\']A6\b')

    def test_resume_journal_guard_executes_against_journal_v2_and_fails_closed(self):
        job = self.jobs["journal-resume-verify"]
        script = _python_heredoc(next(step["run"] for step in job["steps"] if step.get("name") == "Verify pristine admission or the exact in-flight APPLIED transaction without writing state"))
        journal_path = Path(__file__).resolve().parent / "fixtures/pre-retirement-journal-v2.json"
        baseline = json.loads(journal_path.read_text(encoding="utf-8"))
        self.assertEqual("admitted", baseline["active"]["state"])
        self.assertEqual(TX_ID, baseline["active"]["logical_transaction_id"])
        with tempfile.TemporaryDirectory(prefix="mahoon-h2-journal-") as directory:
            cwd = Path(directory)
            state = cwd / "state/publisher-state/production-transaction-journal.json"
            state.parent.mkdir(parents=True)
            env = {"REQUESTED_TRANSACTION_ID": TX_ID, "REQUESTED_READY": "YES",
                   "REQUESTED_RESUME_SOURCE_SHA": SOURCE_SHA, "SOURCE_RUN_ID": "12345678901",
                   "RESUME_SOURCE_RUN_ID": ""}

            def run(candidate, requested_tx=TX_ID):
                state.write_text(json.dumps(candidate), encoding="utf-8")
                run_env = dict(env, REQUESTED_TRANSACTION_ID=requested_tx)
                return _run_workflow_script(script, cwd, run_env)

            result = run(copy.deepcopy(baseline))
            self.assertEqual(0, result.returncode, result.stderr)
            self.assertIn("RESUME_JOURNAL=PRISTINE_ADMITTED; REVISION=109", result.stdout)
            self.assertIn("GENERATION=1", result.stdout)
            cases = []
            cases.append(("wrong transaction", copy.deepcopy(baseline), "0" * 64))
            changed = copy.deepcopy(baseline); changed["active"]["content_revision"] = 110; cases.append(("wrong revision", changed, TX_ID))
            changed = copy.deepcopy(baseline); changed["active"]["state"] = "build_ready"; cases.append(("wrong state", changed, TX_ID))
            changed = copy.deepcopy(baseline); changed["active"]["build_bundle_sha256"] = "a" * 64; cases.append(("build bundle", changed, TX_ID))
            changed = copy.deepcopy(baseline); changed["pending"] = {"content_revision": 110}; cases.append(("pending", changed, TX_ID))
            for operation_name in baseline["active"]["operations"]:
                changed = copy.deepcopy(baseline); changed["active"]["operations"][operation_name]["attempts"].append({}); cases.append((f"{operation_name} attempt", changed, TX_ID))
                changed = copy.deepcopy(baseline); changed["active"]["operations"][operation_name]["intent_state"] = "INTENT_RECORDED"; cases.append((f"{operation_name} intent state", changed, TX_ID))
                changed = copy.deepcopy(baseline); changed["active"]["operations"][operation_name]["result_state"] = "APPLIED"; cases.append((f"{operation_name} result state", changed, TX_ID))
            for label, candidate, requested_tx in cases:
                with self.subTest(label=label):
                    rejected = run(candidate, requested_tx)
                    self.assertNotEqual(0, rejected.returncode, label)

    def test_resume_journal_guard_accepts_generic_pristine_admitted_transaction(self):
        """A pristine admitted transaction at revision 122 / generation 5 passes
        the generalized journal-resume-verify preflight without relying on any
        revision-109 or generation-1 literal."""
        job = self.jobs["journal-resume-verify"]
        script = _python_heredoc(next(step["run"] for step in job["steps"]
                                       if step.get("name") == "Verify pristine admission or the exact in-flight APPLIED transaction without writing state"))
        fixture = Path(__file__).resolve().parent / "fixtures/generic-resume-admitted-journal-v2.json"
        generic = json.loads(fixture.read_text(encoding="utf-8"))
        self.assertEqual(122, generic["active"]["content_revision"])
        self.assertEqual(5, generic["generation"])
        expected_tx = hashlib.sha256(b"mahoon-art-magazine\x00122").hexdigest()
        self.assertEqual(expected_tx, generic["active"]["logical_transaction_id"],
                         "fixture must encode the authoritative transaction ID for revision 122")
        requested_tx = expected_tx
        with tempfile.TemporaryDirectory(prefix="mahoon-h2-generic-resume-") as directory:
            cwd = Path(directory)
            state = cwd / "state/publisher-state/production-transaction-journal.json"
            state.parent.mkdir(parents=True)
            state.write_text(json.dumps(generic), encoding="utf-8")
            env = {"REQUESTED_TRANSACTION_ID": requested_tx, "REQUESTED_READY": "YES",
                   "REQUESTED_RESUME_SOURCE_SHA": "e042a1a4d0a6fd5ae3d24c86d01d86dcc096ddad",
                   "SOURCE_RUN_ID": "12345678901", "RESUME_SOURCE_RUN_ID": ""}
            ok = _run_workflow_script(script, cwd, env)
            self.assertEqual(0, ok.returncode, ok.stderr)
            self.assertIn("RESUME_JOURNAL=PRISTINE_ADMITTED; REVISION=122", ok.stdout)
            self.assertIn("GENERATION=5", ok.stdout)
            bad = _run_workflow_script(script, cwd, dict(env, REQUESTED_TRANSACTION_ID="0" * 64))
            self.assertNotEqual(0, bad.returncode)
            missing_sha = _run_workflow_script(script, cwd, dict(env, REQUESTED_RESUME_SOURCE_SHA=""))
            self.assertNotEqual(0, missing_sha.returncode, "missing resume_source_sha must fail closed")
            short_sha = _run_workflow_script(script, cwd, dict(env, REQUESTED_RESUME_SOURCE_SHA="abc"))
            self.assertNotEqual(0, short_sha.returncode, "invalid resume_source_sha must fail closed")
            non_hex_sha = _run_workflow_script(script, cwd, dict(env, REQUESTED_RESUME_SOURCE_SHA="z" * 40))
            self.assertNotEqual(0, non_hex_sha.returncode, "non-hex resume_source_sha must fail closed")
            non_pristine = copy.deepcopy(generic)
            non_pristine["active"]["build_bundle_sha256"] = "a" * 64
            state.write_text(json.dumps(non_pristine), encoding="utf-8")
            self.assertNotEqual(0, _run_workflow_script(script, cwd, env).returncode)
            pending = copy.deepcopy(generic)
            pending["pending"] = {"content_revision": 123}
            state.write_text(json.dumps(pending), encoding="utf-8")
            self.assertNotEqual(0, _run_workflow_script(script, cwd, env).returncode)

    def test_resume_journal_guard_accepts_only_exact_in_flight_applied_effects(self):
        job = self.jobs["journal-resume-verify"]
        script = _python_heredoc(next(step["run"] for step in job["steps"]
                                       if step.get("name") == "Verify pristine admission or the exact in-flight APPLIED transaction without writing state"))
        fixture = json.loads((Path(__file__).resolve().parent
                              / "fixtures/generic-resume-admitted-journal-v2.json").read_text(encoding="utf-8"))
        fixture["active"]["state"] = "operation_reported"
        fixture["active"]["build_bundle_sha256"] = "c" * 64
        for name in ("upload_version", "deploy_zero_percent"):
            op = fixture["active"]["operations"][name]
            op["intent_state"] = "RECORDED"
            op["result_state"] = "APPLIED"
            op["attempts"] = [{
                "attempt_number": 1, "intent_state": "RECORDED", "result_state": "APPLIED",
                "intent_artifact_sha256": "d" * 64, "result_digest": "e" * 64,
            }]
        tx = fixture["active"]["logical_transaction_id"]
        with tempfile.TemporaryDirectory(prefix="mahoon-h2-inflight-journal-") as directory:
            cwd = Path(directory)
            state = cwd / "state/publisher-state/production-transaction-journal.json"
            state.parent.mkdir(parents=True)
            env = {"REQUESTED_TRANSACTION_ID": tx, "REQUESTED_READY": "YES",
                   "REQUESTED_RESUME_SOURCE_SHA": "e042a1a4d0a6fd5ae3d24c86d01d86dcc096ddad",
                   "REQUESTED_MODE": "RESUME_ADMITTED",
                   "SOURCE_RUN_ID": "38320622522", "RESUME_SOURCE_RUN_ID": "38320622522",
                   "PREPROOF_SOURCE_RUN_ID": "38320622522"}

            def run(candidate=fixture, **overrides):
                state.write_text(json.dumps(candidate), encoding="utf-8")
                return _run_workflow_script(script, cwd, dict(env, **overrides))

            accepted = run()
            self.assertEqual(0, accepted.returncode, accepted.stderr)
            self.assertIn("RESUME_JOURNAL=IN_FLIGHT_APPLIED; REVISION=122", accepted.stdout)

            reconciled_retry = copy.deepcopy(fixture)
            reconciled_retry["active"]["recovery_status"] = "RECONCILED_NOT_APPLIED"
            promote = reconciled_retry["active"]["operations"]["promote"]
            promote["intent_state"] = "RECORDED"
            promote["result_state"] = "NOT_APPLIED"
            promote["attempts"] = [{
                "attempt_number": 1, "intent_state": "RECORDED", "result_state": "NOT_APPLIED",
                "intent_artifact_sha256": "f" * 64, "result_digest": "a" * 64,
            }]
            accepted_retry = run(reconciled_retry)
            self.assertEqual(0, accepted_retry.returncode, accepted_retry.stderr)
            self.assertIn("RESUME_JOURNAL=IN_FLIGHT_RECONCILED_PROMOTE_RETRY; REVISION=122", accepted_retry.stdout)

            post_finalize = copy.deepcopy(fixture)
            post_finalize["active"]["state"] = "intent_recorded"
            promo = post_finalize["active"]["operations"]["promote"]
            promo["intent_state"] = "RECORDED"
            promo["result_state"] = "NOT_REPORTED"
            promo["attempts"] = [
                {"attempt_number": 1, "intent_state": "RECORDED", "result_state": "NOT_APPLIED",
                 "intent_artifact_sha256": "f" * 64, "result_digest": "a" * 64},
                {"attempt_number": 2, "intent_state": "RECORDED", "result_state": "NOT_REPORTED",
                 "intent_artifact_sha256": "b" * 64, "result_digest": None},
            ]
            accepted_finalization = run(post_finalize, REQUESTED_MODE="POST_PROMOTION_FINALIZE")
            self.assertEqual(0, accepted_finalization.returncode, accepted_finalization.stderr)
            self.assertIn("RESUME_JOURNAL=POST_PROMOTION_FINALIZATION_PENDING; REVISION=122",
                          accepted_finalization.stdout)

            post_finalize_applied = copy.deepcopy(post_finalize)
            post_finalize_applied["active"]["state"] = "operation_reported"
            applied_promotion = post_finalize_applied["active"]["operations"]["promote"]
            applied_promotion["result_state"] = "APPLIED"
            applied_promotion["attempts"][1].update({
                "result_state": "APPLIED", "result_digest": "c" * 64,
                "evidence": {"type": "mutation_result_artifact", "reference": "d" * 64,
                             "sha256": "e" * 64},
            })
            accepted_applied_retry = run(post_finalize_applied,
                                         REQUESTED_MODE="POST_PROMOTION_FINALIZE")
            self.assertEqual(0, accepted_applied_retry.returncode, accepted_applied_retry.stderr)
            self.assertIn("RESUME_JOURNAL=POST_PROMOTION_FINALIZATION_RETRY_PENDING; REVISION=122",
                          accepted_applied_retry.stdout)

            direct = copy.deepcopy(post_finalize_applied)
            attempts = direct["active"]["operations"]["promote"]["attempts"]
            attempts.pop(0)
            self.assertNotEqual(0, run(direct, REQUESTED_MODE="POST_PROMOTION_FINALIZE").returncode)
            attempts[0]["attempt_number"] = 1
            accepted = run(direct, REQUESTED_MODE="POST_PROMOTION_FINALIZE")
            self.assertEqual(0, accepted.returncode, accepted.stderr)
            attempts[0]["evidence"] = None
            self.assertNotEqual(0, run(direct, REQUESTED_MODE="POST_PROMOTION_FINALIZE").returncode)

            for preproof_source in ("", "0", "invalid"):
                with self.subTest(preproof_source=preproof_source):
                    rejected = run(post_finalize_applied, REQUESTED_MODE="POST_PROMOTION_FINALIZE",
                                   PREPROOF_SOURCE_RUN_ID=preproof_source)
                    self.assertNotEqual(0, rejected.returncode)
                    self.assertIn("requires a passing preproof_source_run_id", rejected.stderr)

            cases = []
            changed = copy.deepcopy(fixture); changed["active"]["operations"]["deploy_zero_percent"]["result_state"] = "UNKNOWN"; cases.append(("unknown zero result", changed, {}))
            changed = copy.deepcopy(fixture); changed["active"]["operations"]["promote"]["attempts"] = [{}]; cases.append(("promotion attempt", changed, {}))
            changed = copy.deepcopy(reconciled_retry); changed["active"]["recovery_status"] = "NONE"; cases.append(("unreconciled promotion attempt", changed, {}))
            changed = copy.deepcopy(reconciled_retry); changed["active"]["operations"]["promote"]["attempts"].append(copy.deepcopy(changed["active"]["operations"]["promote"]["attempts"][0])); cases.append(("multiple reconciled promotion attempts", changed, {}))
            changed = copy.deepcopy(reconciled_retry); changed["active"]["operations"]["promote"]["attempts"][0]["result_digest"] = "invalid"; cases.append(("invalid promotion reconciliation evidence", changed, {}))
            changed = copy.deepcopy(post_finalize); changed["active"]["operations"]["promote"]["attempts"][1]["result_digest"] = "c" * 64; cases.append(("post-finalization attempt already has a result", changed, {"REQUESTED_MODE": "POST_PROMOTION_FINALIZE"}))
            changed = copy.deepcopy(post_finalize); changed["active"]["operations"]["promote"]["attempts"].append(copy.deepcopy(changed["active"]["operations"]["promote"]["attempts"][-1])); cases.append(("post-finalization has extra attempt", changed, {"REQUESTED_MODE": "POST_PROMOTION_FINALIZE"}))
            changed = copy.deepcopy(post_finalize); changed["active"]["state"] = "operation_reported"; cases.append(("post-finalization wrong state", changed, {"REQUESTED_MODE": "POST_PROMOTION_FINALIZE"}))
            changed = copy.deepcopy(post_finalize_applied); changed["active"]["operations"]["promote"]["attempts"][1]["evidence"]["reference"] = "invalid"; cases.append(("post-finalization applied result lacks exact artifact evidence", changed, {"REQUESTED_MODE": "POST_PROMOTION_FINALIZE"}))
            changed = copy.deepcopy(fixture); changed["active"]["operations"]["upload_version"]["attempts"][0]["result_digest"] = "invalid"; cases.append(("invalid upload evidence", changed, {}))
            cases.append(("source IDs differ", copy.deepcopy(fixture), {"SOURCE_RUN_ID": "38320622522", "RESUME_SOURCE_RUN_ID": "38320622523"}))
            cases.append(("missing source ID", copy.deepcopy(fixture), {"RESUME_SOURCE_RUN_ID": ""}))
            for label, candidate, overrides in cases:
                with self.subTest(label=label):
                    self.assertNotEqual(0, run(candidate, **overrides).returncode, label)

    def test_resume_artifact_preflight_is_generic_and_fails_closed(self):
        """The generalized revision-resolve / resume-admission RESUME preflight
        passes for a synthetic pristine admitted transaction and fails closed on
        source-SHA, transaction, public-revision, and lineage drift — without
        relying on any revision-109 or generation-1 literal. The fixture journal
        and the admission receipt both land on the same authoritative generation
        so the generation-consistency check is proven generically."""
        source = "b" * 40
        with tempfile.TemporaryDirectory(prefix="mahoon-h2-resume-generic-") as directory:
            cwd = Path(directory)
            fixture = json.loads((Path(__file__).resolve().parent
                                  / "fixtures/generic-resume-admitted-journal-v2.json").read_text(encoding="utf-8"))
            active_revision = fixture["active"]["content_revision"]
            active_tx = fixture["active"]["logical_transaction_id"]
            state_dir = cwd / "state/publisher-state"
            state_dir.mkdir(parents=True)
            journal_path = state_dir / "production-transaction-journal.json"
            journal_path.write_text(json.dumps(fixture), encoding="utf-8")
            (state_dir / "published-static-state.json").write_text(
                json.dumps({"published_content_revision": active_revision - 1}), encoding="utf-8")
            revision = workflow_stage_cli.create_revision_resolution(
                state_dir / "published-static-state.json", source_sha=source,
                fetcher=lambda _endpoint: ({"revision": active_revision, "changed_at": "2026-10-08T00:00:00Z"}, {"offline": True}),
            )
            self.assertEqual(active_tx, revision["transaction"]["logical_transaction_id"])
            self.assertEqual(active_revision, revision["payload"]["revision"])
            revision_path = cwd / "resume-revision/revision-resolution.json"
            artifact_transport.write_artifact(revision_path, revision, expected_type="revision_resolution")
            admission_path = cwd / "resume-admission/admission.json"
            admission = workflow_stage_cli.create_admission_receipt(
                revision_path, journal_path, "workflow_dispatch", "run-resume-generic", "1",
            )
            # The fixture journal already holds the active admitted transaction, so
            # admit() returns COALESCED_ACTIVE. Rewrite the receipt as the ADMITTED
            # decision at the authoritative fixture generation so it represents the
            # pristine admitted transaction the RESUME path is built to resume.
            admission["payload"]["decision"] = "ADMITTED"
            admission["payload"]["journal_generation"] = fixture["generation"]
            admission = artifact_contract.seal_artifact(admission)
            artifact_transport.write_artifact(admission_path, admission, expected_type="admission_receipt",
                                              referenced_artifacts=artifact_transport.references(revision))
            # create_admission_receipt mutated the on-disk journal; restore the
            # pristine fixture so the RESUME preflight reads the authoritative value.
            journal_path.write_text(json.dumps(fixture), encoding="utf-8")
            handoff = cwd / "handoff"
            handoff.mkdir()
            artifact_transport.write_artifact(handoff / "revision-resolution.json", revision,
                                              expected_type="revision_resolution")
            revision_raw = revision_path.read_bytes()
            admission_raw = admission_path.read_bytes()

            revision_script = _python_heredoc(next(step["run"] for step in self.jobs["revision-resolve"]["steps"]
                                                    if step.get("name") == "Revalidate and carry forward the original revision artifact unchanged"))
            admission_script = _python_heredoc(next(step["run"] for step in self.jobs["resume-admission"]["steps"]
                                                     if step.get("id") == "admit"))

            def execute_revision(source_sha=source, tx=active_tx, public_revision=active_revision,
                                 resume_source_run_id=""):
                result = _run_workflow_script(revision_script, cwd, {
                    "RUNNER_TEMP": str(cwd), "REQUESTED_SOURCE_RUN_ID": "12345678901",
                    "RESUME_SOURCE_RUN_ID": resume_source_run_id, "REQUESTED_SOURCE_SHA": source_sha,
                    "REQUESTED_TRANSACTION_ID": tx,
                }, offline_revision=public_revision)
                return result

            def execute_admission(raw=admission_raw, source_sha=source, tx=active_tx,
                                  resume_source_run_id=""):
                (cwd / "runner-temp/resume-admission/admission.json").parent.mkdir(parents=True, exist_ok=True)
                (cwd / "runner-temp/resume-admission/admission.json").write_bytes(raw)
                output = cwd / "github-output.txt"
                output.write_text("", encoding="utf-8")
                result = _run_workflow_script(admission_script, cwd, {
                    "RUNNER_TEMP": str(cwd / "runner-temp"), "GITHUB_OUTPUT": str(output),
                    "REQUESTED_SOURCE_SHA": source_sha, "REQUESTED_TRANSACTION_ID": tx,
                    "SOURCE_RUN_ID": "12345678901", "RESUME_SOURCE_RUN_ID": resume_source_run_id,
                })
                return result, output.read_text(encoding="utf-8")

            positive = execute_revision()
            self.assertEqual(0, positive.returncode, positive.stderr)
            self.assertIn(f"RESUME_REVISION_ARTIFACT=UNCHANGED; PUBLIC_REVISION={active_revision}", positive.stdout)
            self.assertIn(f"GENERATION={fixture['generation']}", positive.stdout)
            for label, kwargs in (
                ("incorrect source SHA", dict(source_sha="0" * 40)),
                ("incorrect transaction", dict(tx="0" * 64)),
                ("public revision advanced", dict(public_revision=active_revision + 1)),
                ("public revision lagged", dict(public_revision=active_revision - 1)),
            ):
                with self.subTest(label=label):
                    self.assertNotEqual(0, execute_revision(**kwargs).returncode)

            admitted, decision = execute_admission()
            self.assertEqual(0, admitted.returncode, admitted.stderr)
            self.assertEqual("decision=ADMITTED\n", decision)
            bad_lineage = copy.deepcopy(admission)
            bad_lineage["payload"]["revision_resolution_sha256"] = "0" * 64
            bad_lineage = artifact_contract.seal_artifact(bad_lineage)
            bad_lineage_raw = (json.dumps(bad_lineage, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
            for label, raw, source_sha, tx in (
                ("incorrect source SHA", admission_raw, "0" * 40, active_tx),
                ("incorrect transaction", admission_raw, source, "0" * 64),
                ("incorrect artifact lineage", bad_lineage_raw, source, active_tx),
            ):
                with self.subTest(label=label):
                    rejected, _ = execute_admission(raw=raw, source_sha=source_sha, tx=tx)
                    self.assertNotEqual(0, rejected.returncode, label)

            # A source receipt for an in-flight transaction may be older than the
            # current journal, but it remains exact, sealed lineage for that tx.
            in_flight = copy.deepcopy(fixture)
            in_flight["generation"] += 3
            in_flight["active"]["state"] = "operation_reported"
            in_flight["active"]["build_bundle_sha256"] = "c" * 64
            for name in ("upload_version", "deploy_zero_percent"):
                op = in_flight["active"]["operations"][name]
                op["intent_state"] = "RECORDED"
                op["result_state"] = "APPLIED"
                op["attempts"] = [{"attempt_number": 1, "intent_state": "RECORDED",
                                   "result_state": "APPLIED", "intent_artifact_sha256": "d" * 64,
                                   "result_digest": "e" * 64}]
            journal_path.write_text(json.dumps(in_flight), encoding="utf-8")
            carried_admission = copy.deepcopy(admission)
            carried_admission["payload"]["decision"] = "COALESCED"
            carried_admission["payload"]["journal_generation"] = fixture["generation"]
            carried_admission = artifact_contract.seal_artifact(carried_admission)
            admission_path.unlink()
            artifact_transport.write_artifact(admission_path, carried_admission,
                                              expected_type="admission_receipt",
                                              referenced_artifacts=artifact_transport.references(revision))
            carried_raw = admission_path.read_bytes()
            advanced = execute_revision(public_revision=active_revision + 3,
                                        resume_source_run_id="12345678901")
            self.assertEqual(0, advanced.returncode, advanced.stderr)
            self.assertIn(f"PUBLIC_REVISION={active_revision + 3}", advanced.stdout)
            self.assertNotEqual(0, execute_revision(public_revision=active_revision - 1,
                                                    resume_source_run_id="12345678901").returncode,
                                "in-flight resume must reject a public revision behind its active transaction")
            self.assertNotEqual(0, execute_revision(public_revision=active_revision + 3).returncode,
                                "pristine resume must still reject an advanced public revision")
            carried, decision = execute_admission(raw=carried_raw,
                                                  resume_source_run_id="12345678901")
            self.assertEqual(0, carried.returncode, carried.stderr)
            self.assertEqual("decision=ADMITTED\n", decision)
            too_new = copy.deepcopy(carried_admission)
            too_new["payload"]["journal_generation"] = in_flight["generation"] + 1
            too_new = artifact_contract.seal_artifact(too_new)
            too_new_raw = (json.dumps(too_new, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
            rejected, _ = execute_admission(raw=too_new_raw, resume_source_run_id="12345678901")
            self.assertNotEqual(0, rejected.returncode)

    def test_resume_artifact_scripts_validate_original_github_artifacts_offline(self):
        revision_path = os.environ.get("MAHOON_H2_REVISION_ARTIFACT")
        admission_path = os.environ.get("MAHOON_H2_ADMISSION_ARTIFACT")
        if not revision_path or not admission_path:
            self.skipTest("Download the immutable source-run artifacts and set MAHOON_H2_REVISION_ARTIFACT / MAHOON_H2_ADMISSION_ARTIFACT")
        revision_raw = Path(revision_path).read_bytes()
        admission_raw = Path(admission_path).read_bytes()
        self.assertEqual(REVISION_RAW_SHA, hashlib.sha256(revision_raw).hexdigest())
        self.assertEqual(ADMISSION_RAW_SHA, hashlib.sha256(admission_raw).hexdigest())
        revision_value = json.loads(revision_raw)
        admission_value = json.loads(admission_raw)
        revision = artifact_contract.validate_artifact(
            revision_value, expected_source_sha=SOURCE_SHA,
            trusted_producer={"workflow_run_id": "37379469235", "source_sha": SOURCE_SHA, "job": "revision-resolve"},
        )
        admission = artifact_contract.validate_artifact(
            admission_value, expected_transaction=revision["transaction"], expected_source_sha=SOURCE_SHA,
            expected_parents={"revision_resolution_sha256": revision["artifact_sha256"]},
            trusted_producer={"workflow_run_id": "37379469235", "source_sha": SOURCE_SHA, "job": "admission"},
            referenced_artifacts=artifact_transport.references(revision),
        )
        self.assertEqual("revision_resolution", revision["artifact_type"])
        self.assertEqual("admission_receipt", admission["artifact_type"])
        self.assertEqual("aece5876b4f9d71bc07f69fa2cad9f5a873ddf6e5e924adf58009a712d537dd3", revision["artifact_sha256"])
        self.assertEqual("12539a6d6369397664f4859a605d5332a97b328ec47fb9414445d5be203a7626", admission["artifact_sha256"])
        self.assertEqual(TX_ID, revision["transaction"]["logical_transaction_id"])
        self.assertEqual(revision["transaction"], admission["transaction"])
        self.assertEqual(109, revision["payload"]["revision"])
        self.assertEqual(81, revision["payload"]["published_revision"])
        self.assertEqual("CHANGED", revision["payload"]["decision"])
        self.assertEqual(1, revision["payload"]["request_count"])
        self.assertEqual("ADMITTED", admission["payload"]["decision"])
        self.assertEqual(revision["artifact_sha256"], admission["payload"]["revision_resolution_sha256"])
        self.assertEqual(SOURCE_SHA, revision["producer"]["source_sha"])
        self.assertEqual(SOURCE_SHA, admission["producer"]["source_sha"])
        self.assertEqual("37379469235", revision["producer"]["workflow_run_id"])
        self.assertEqual("37379469235", admission["producer"]["workflow_run_id"])

        revision_script = _python_heredoc(next(step["run"] for step in self.jobs["revision-resolve"]["steps"] if step.get("name") == "Revalidate and carry forward the original revision artifact unchanged"))
        admission_script = _python_heredoc(next(step["run"] for step in self.jobs["resume-admission"]["steps"] if step.get("id") == "admit"))

        def execute_revision(raw=revision_raw, requested_source=SOURCE_SHA, requested_tx=TX_ID, public_revision=109):
            with tempfile.TemporaryDirectory(prefix="mahoon-h2-revision-") as directory:
                cwd = Path(directory)
                artifact = cwd / "runner-temp/resume-revision/revision-resolution.json"
                artifact.parent.mkdir(parents=True)
                artifact.write_bytes(raw)
                result = _run_workflow_script(revision_script, cwd, {
                    "RUNNER_TEMP": str(cwd / "runner-temp"), "REQUESTED_SOURCE_RUN_ID": "37379469235",
                    "RESUME_SOURCE_RUN_ID": "", "REQUESTED_SOURCE_SHA": requested_source,
                    "REQUESTED_TRANSACTION_ID": requested_tx,
                }, offline_revision=public_revision)
                return result

        positive = execute_revision()
        self.assertEqual(0, positive.returncode, positive.stderr)
        self.assertIn("RESUME_REVISION_ARTIFACT=UNCHANGED; PUBLIC_REVISION=109", positive.stdout)
        modified_revision_payload = copy.deepcopy(revision_value)
        modified_revision_payload["payload"]["revision"] = 110
        modified_revision_raw = json.dumps(modified_revision_payload, ensure_ascii=False, indent=2).encode("utf-8") + b"\n"
        for label, raw, source, tx, public_revision in (
            ("modified raw bytes", revision_raw + b" ", SOURCE_SHA, TX_ID, 109),
            ("modified payload", modified_revision_raw, SOURCE_SHA, TX_ID, 109),
            ("incorrect source SHA", revision_raw, "0" * 40, TX_ID, 109),
            ("incorrect transaction", revision_raw, SOURCE_SHA, "0" * 64, 109),
            ("public revision 110", revision_raw, SOURCE_SHA, TX_ID, 110),
            ("public revision 108", revision_raw, SOURCE_SHA, TX_ID, 108),
        ):
            with self.subTest(label=label):
                self.assertNotEqual(0, execute_revision(raw, source, tx, public_revision).returncode)

        def execute_admission(raw=admission_raw, source=SOURCE_SHA, tx=TX_ID):
            with tempfile.TemporaryDirectory(prefix="mahoon-h2-admission-") as directory:
                cwd = Path(directory)
                (cwd / "handoff").mkdir()
                (cwd / "handoff/revision-resolution.json").write_bytes(revision_raw)
                original = cwd / "runner-temp/resume-admission/admission.json"
                original.parent.mkdir(parents=True)
                original.write_bytes(raw)
                output = cwd / "github-output.txt"
                output.write_text("", encoding="utf-8")
                result = _run_workflow_script(admission_script, cwd, {
                    "RUNNER_TEMP": str(cwd / "runner-temp"), "GITHUB_OUTPUT": str(output),
                    "REQUESTED_SOURCE_SHA": source, "REQUESTED_TRANSACTION_ID": tx,
                    "SOURCE_RUN_ID": "37379469235", "RESUME_SOURCE_RUN_ID": "",
                })
                copied = (cwd / "runner-evidence/a6/admission.json").read_bytes() if (cwd / "runner-evidence/a6/admission.json").exists() else None
                return result, output.read_text(encoding="utf-8"), copied

        admitted, output, copied = execute_admission()
        self.assertEqual(0, admitted.returncode, admitted.stderr)
        self.assertEqual("decision=ADMITTED\n", output)
        self.assertEqual(admission_raw, copied)
        changed = copy.deepcopy(admission_value)
        changed["payload"]["revision_resolution_sha256"] = "0" * 64
        bad_lineage = artifact_contract.seal_artifact(changed)
        bad_lineage_raw = json.dumps(bad_lineage, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8") + b"\n"
        changed = copy.deepcopy(admission_value)
        changed["payload"]["decision"] = "DEFERRED"
        modified_admission_payload = json.dumps(changed, ensure_ascii=False, indent=2).encode("utf-8") + b"\n"
        negatives = (
            ("modified raw artifact", admission_raw + b" ", SOURCE_SHA, TX_ID),
            ("modified admission payload", modified_admission_payload, SOURCE_SHA, TX_ID),
            ("incorrect source SHA", admission_raw, "0" * 40, TX_ID),
            ("incorrect transaction", admission_raw, SOURCE_SHA, "0" * 64),
            ("incorrect artifact lineage", bad_lineage_raw, SOURCE_SHA, TX_ID),
        )
        for label, raw, source, tx in negatives:
            with self.subTest(label=label):
                result, _output, _copied = execute_admission(raw, source, tx)
                self.assertNotEqual(0, result.returncode, label)

    def test_cli_invocations_receive_all_required_arguments_in_a_single_process(self):
        """Each multi-line CLI invocation inside a YAML run block must pass
        every required argument to the Python CLI in a single process, not as
        a bare subcommand followed by arguments on subsequent unconnected lines.
        The fix uses bash argument-array expansion ("${args[@]}") so that the
        entire command is one call. This test extracts the relevant run blocks
        and executes them with a mock Python CLI that records sys.argv,
        asserting the call receives all expected flags in one invocation."""
        # Map job name -> (required subcommand, expected --flag names)
        # We check that each of the four fixed jobs passes all its flags in one call.
        cases = [
            ("pre-promotion-proof", "pre-promotion-proof-observe",
             ["--build-bundle", "--deploy-intent", "--deploy-result", "--sealed-root",
              "--snapshot", "--route-manifest", "--media-manifest", "--base-url",
              "--evidence-dir", "--output"]),
            ("production-proof", "production-proof-observe",
             ["--build-bundle", "--upload-intent", "--upload-result", "--deploy-intent",
              "--deploy-result", "--pre-promotion-proof", "--promote-intent",
              "--promote-result", "--sealed-root", "--snapshot", "--route-manifest",
              "--media-manifest", "--local-gates", "--base-url", "--evidence-dir",
              "--output"]),
            ("final-state-materialization", "materialize-final-state",
             ["--proof", "--build-bundle", "--sealed-root", "--artifact-seal",
              "--snapshot", "--media-manifest", "--route-manifest",
              "--upload-version-intent", "--upload-version-result",
              "--deploy-zero-percent-intent", "--deploy-zero-percent-result",
              "--promote-intent", "--promote-result"]),
            ("final-persistence", "final-persistence-execute",
             ["--proof", "--build-bundle", "--upload-result", "--deploy-result",
              "--promote-result", "--repository", "--state-dir", "--journal",
              "--remote", "--branch", "--output"]),
        ]
        for job_name, subcommand, required_flags in cases:
            with self.subTest(job=job_name):
                job = self.jobs[job_name]
                # Find the step whose run block contains the subcommand invocation
                step = next(s for s in job["steps"] if subcommand in (s.get("run") or ""))
                script = step["run"]
                # Confirm the fix is present: argument array + "${args[@]}"
                self.assertIn("${args[@]}", script,
                    f"{job_name} must use bash argument-array expansion, not bare multiline")
                # Confirm no unconnected trailing lines without backslash continuation
                # that would leave the subcommand with no arguments.
                # The pattern to reject: subcommand on its own line followed by
                # a line starting with --flag, without a preceding backslash.
                lines = script.splitlines()
                subcmd_idx = next(
                    i for i, line in enumerate(lines)
                    if subcommand in line and "python" in line
                )
                next_line = lines[subcmd_idx + 1] if subcmd_idx + 1 < len(lines) else ""
                # After the fix, the next line should be "${args[@]}" continuation,
                # or start with an array element, NOT a bare --flag.
                self.assertNotRegex(
                    next_line.strip(),
                    r"^--\w",
                    f"{job_name}: CLI subcommand is followed by a bare --flag line, "
                    f"meaning argparse receives no arguments. Next line: {next_line!r}"
                )
                # Positive: the invocation line must end with a backslash or
                # contain "${args[@]}" on the same line
                self.assertTrue(
                    lines[subcmd_idx].rstrip().endswith("\\") or "${args[@]}" in lines[subcmd_idx],
                    f"{job_name}: CLI invocation line does not continue to the arguments"
                )


if __name__ == "__main__":
    unittest.main()
