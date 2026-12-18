import hashlib
import json
import subprocess
import socket
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from atg_consumer import ATGConsumer, ConsumerError


COMMIT = "a" * 40
REPOSITORY = "https://github.com/lzspangler/spring-boot-example-application"
PROFILE_DIGEST = "sha256:" + "b" * 64
TEST_PATH = "src/test/java/demo/GeneratedTest.java"
PATCH = (
    "diff --git a/src/test/java/demo/GeneratedTest.java b/src/test/java/demo/GeneratedTest.java\n"
    "new file mode 100644\n"
    "index 0000000..e69de29\n"
    "--- /dev/null\n"
    "+++ b/src/test/java/demo/GeneratedTest.java\n"
    "@@ -0,0 +1,3 @@\n"
    "+package demo;\n"
    "+class GeneratedTest { }\n"
    "+\n"
).encode()


class StubATG:
    def __init__(self, *, status="completed", tests_added=1, paths=None, patch=PATCH, patch_digest=None,
                 revision=COMMIT, candidate_revision=None):
        self.status = status
        self.tests_added = tests_added
        self.paths = [TEST_PATH] if paths is None and tests_added else (paths or [])
        self.patch = patch
        self.patch_digest = patch_digest or "sha256:" + hashlib.sha256(patch).hexdigest()
        self.posts = 0
        self.post_keys = []
        self.drop_first_post = False
        self.gets = 0
        self.reviews = 0
        self.request = None
        self.idempotency_key = None
        self.authorization = None
        self.run_id = "testgen-run-" + "c" * 32
        self.test_artifact_digest = "sha256:" + "e" * 64 if tests_added else ""
        self.revision = revision
        self.candidate_revision = candidate_revision
        self.run = self.make_run()
        self.manifest = self.make_manifest()
        self.result_ref = "sha256:" + hashlib.sha256(self.manifest).hexdigest()
        self.run["result_artifact_ref"] = self.result_ref
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                return

            def send(self, status, body, content_type="application/json"):
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                owner.authorization = self.headers.get("Authorization")
                if self.path == "/test-generation-runs":
                    owner.posts += 1
                    owner.idempotency_key = self.headers.get("Idempotency-Key")
                    owner.post_keys.append(owner.idempotency_key)
                    owner.request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                    if owner.drop_first_post and owner.posts == 1:
                        self.connection.shutdown(socket.SHUT_RDWR)
                        self.connection.close()
                        return
                    self.send(201, json.dumps({"run": owner.run}).encode())
                elif self.path.endswith("/reviews"):
                    owner.reviews += 1
                    self.send(200, b"{}")
                else:
                    self.send(404, b"{}")

            def do_GET(self):
                owner.authorization = self.headers.get("Authorization")
                if self.path == f"/test-generation-runs/{owner.run_id}":
                    owner.gets += 1
                    if owner.run["status"] == "running":
                        owner.run["status"] = "completed"
                    self.send(200, json.dumps({"run": owner.run}).encode())
                elif self.path == f"/artifacts/{owner.patch_digest}":
                    self.send(200, owner.patch, "text/x-diff")
                elif self.path == f"/artifacts/{owner.result_ref}":
                    self.send(200, owner.manifest, "application/json")
                else:
                    self.send(404, b"{}")

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def make_run(self):
        request = {
            "repository_url": REPOSITORY + ".git",
            "revision": self.revision,
            "subdirectory": ".",
            "base_branch": "main",
            "issue_iid": "5195",
            "profile_id": "ssc-java17-maven",
            "profile_version": "1.0.10",
            "profile_digest": PROFILE_DIGEST,
            "generation": {"objective": "Add focused unit tests for the requested gap"},
        }
        if self.candidate_revision:
            request["candidate_revision"] = self.candidate_revision
        return {
            "run_id": self.run_id,
            "status": self.status,
            "request": request,
            "tests_added": self.tests_added,
            "changed_test_paths": self.paths,
            "patch_digest": self.patch_digest if self.tests_added else "",
            "test_artifact_digest": self.test_artifact_digest,
        }

    def make_manifest(self):
        return json.dumps({
            "schema_version": "atg.execution_run_manifest/v1",
            "mode": "model_generation_patch_only",
            "run_id": self.run_id,
            "request": self.run["request"],
            "resolved_commit": self.revision,
            "test_artifact_digest": self.test_artifact_digest,
            "patch_digest": self.patch_digest if self.tests_added else "",
            "changed_test_paths": self.paths,
            "cleanup_confirmed": False,
        }, separators=(",", ":")).encode()

    def close(self):
        self.server.shutdown()
        self.thread.join(timeout=2)
        self.server.server_close()


class ATGConsumerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.run_git("init", "-q", "-b", "main")
        self.run_git("config", "user.name", "ATG consumer test")
        self.run_git("config", "user.email", "atg-consumer@example.test")
        (self.repo / "src/main/java/demo").mkdir(parents=True)
        (self.repo / "src/main/java/demo/Service.java").write_text("package demo;\n", encoding="utf-8")
        self.run_git("add", ".")
        self.run_git("commit", "-q", "-m", "base")
        self.run_git("remote", "add", "origin", REPOSITORY + ".git")
        # Use the pinned commit advertised by the stub without depending on a real hash.
        self.expected_commit = self.run_git("rev-parse", "HEAD").strip()
        self.token_file = self.root / "atg-token"
        self.token_file.write_text("test-token-that-is-long-enough-for-validation\n", encoding="ascii")
        self.token_file.chmod(0o600)

    def tearDown(self):
        self.temp.cleanup()

    def run_git(self, *args):
        result = subprocess.run(["git", *args], cwd=self.repo, check=True, capture_output=True, text=True)
        return result.stdout

    def make_client(self, stub, **overrides):
        self.stub = stub
        stub.revision = self.expected_commit
        stub.run = stub.make_run()
        stub.manifest = stub.make_manifest()
        stub.result_ref = "sha256:" + hashlib.sha256(stub.manifest).hexdigest()
        stub.run["result_artifact_ref"] = stub.result_ref
        values = {
            "api_url": stub.url,
            "token_file": self.token_file,
            "workspace": self.repo,
            "source_subdirectory": ".",
            "pinned_commit": self.expected_commit,
            "repository_url": REPOSITORY,
            "profile_id": "ssc-java17-maven",
            "profile_version": "1.0.10",
            "profile_digest": PROFILE_DIGEST,
            "atg_subdirectory": ".",
            "atg_base_branch": "main",
            "base_branch": "main",
            "issue_iid": "5195",
            "objective": "Add focused unit tests for the requested gap",
            "objective_id": "tssc-unit-additive",
            "objective_kind": "coverage",
            "objective_priority": "medium",
            "objective_acceptance": ["Only add new test files."],
            "poll_interval": 0.01,
            "timeout": 1.0,
        }
        values.update(overrides)
        return ATGConsumer(**values)

    def test_fetches_digest_bound_patch_and_applies_only_new_test_file(self):
        stub = StubATG(status="running")
        try:
            client = self.make_client(stub)
            outcome = client.execute("pipelinerun-uid-1")
            self.assertEqual(outcome["run_id"], stub.run_id)
            self.assertEqual(outcome["tests_added"], 1)
            self.assertEqual(outcome["patch_digest"], stub.patch_digest)
            self.assertEqual(outcome["result_artifact_ref"], stub.result_ref)
            self.assertEqual(outcome["test_artifact_digest"], stub.test_artifact_digest)
            self.assertFalse(outcome["cleanup_confirmed"])
            self.assertEqual((self.repo / TEST_PATH).read_bytes(), b"package demo;\nclass GeneratedTest { }\n\n")
            self.assertEqual(stub.posts, 1)
            self.assertGreaterEqual(stub.gets, 1)
            self.assertEqual(stub.authorization, "Bearer test-token-that-is-long-enough-for-validation")
            self.assertEqual(stub.request["required_review_mode"], "automatic")
            self.assertEqual(stub.request["issue_iid"], "5195")
            self.assertEqual(stub.request["revision"], self.expected_commit)
            self.assertEqual(stub.request["requested_capabilities"], ["local-test-generation"])
            objective = stub.request["canonical_objective"]
            self.assertEqual(objective["contract"], "atg.objective")
            self.assertEqual(objective["version"], "1.0")
            self.assertEqual(objective["objective_id"], "tssc-unit-additive")
            self.assertEqual(objective["statement"], "Add focused unit tests for the requested gap")
            self.assertEqual(objective["kind"], "coverage")
            self.assertEqual(objective["priority"], "medium")
            self.assertEqual(objective["acceptance"], ["Only add new test files."])
            self.assertEqual(objective["evidence_refs"], [])
            self.assertTrue(stub.idempotency_key.startswith("tssc-"))
            self.assertEqual(stub.reviews, 0)
        finally:
            stub.close()

    def test_accepts_secret_workspace_symlink_token(self):
        stub = StubATG()
        try:
            linked = self.root / "linked-token"
            linked.symlink_to(self.token_file)
            client = self.make_client(stub, token_file=linked)
            self.assertEqual(client.token, "test-token-that-is-long-enough-for-validation")
        finally:
            stub.close()

    def test_tolerates_untracked_build_support_files_and_rejects_source_changes(self):
        stub = StubATG()
        try:
            (self.repo / "src/test/java/demo").mkdir(parents=True)
            (self.repo / "src/test/java/demo/Stray.java").write_text("package demo;", encoding="utf-8")
            with self.assertRaisesRegex(ConsumerError, "checkout_not_clean:src/"):
                self.make_client(stub).execute("pipelinerun-uid-1")
            self.assertEqual(stub.posts, 0)
            (self.repo / "src/test/java/demo/Stray.java").unlink()
        finally:
            stub.close()
        stub = StubATG()
        try:
            (self.repo / "src/main/java/demo/Service.java").write_text("package demo;\n// drift\n", encoding="utf-8")
            with self.assertRaisesRegex(ConsumerError, "checkout_not_clean:"):
                self.make_client(stub).execute("pipelinerun-uid-1")
            self.assertEqual(stub.posts, 0)
            self.run_git("checkout", "--", "src/main/java/demo/Service.java")
        finally:
            stub.close()
        stub = StubATG()
        try:
            (self.repo / "maven-generate").mkdir()
            (self.repo / "maven-generate" / "settings.xml").write_text("<settings/>", encoding="utf-8")
            outcome = self.make_client(stub).execute("pipelinerun-uid-1")
            self.assertEqual(outcome["tests_added"], 1)
            self.assertEqual(stub.posts, 1)
        finally:
            stub.close()

    def test_vulnerability_mode_submits_and_binds_both_subjects(self):
        base = "f" * 40
        stub = StubATG()
        try:
            client = self.make_client(
                stub,
                pinned_commit=base,
                objective_kind="security",
                driver_type="vulnerability",
                context_input={"canonical_record": {"fixed": "6.4.0"}},
            )
            stub.revision = base
            stub.candidate_revision = self.expected_commit
            stub.run = stub.make_run()
            stub.manifest = stub.make_manifest()
            stub.result_ref = "sha256:" + hashlib.sha256(stub.manifest).hexdigest()
            stub.run["result_artifact_ref"] = stub.result_ref
            outcome = client.execute("pipelinerun-uid-cve")
            self.assertEqual(outcome["tests_added"], 1)
            self.assertEqual(stub.request["revision"], base)
            self.assertEqual(stub.request["candidate_revision"], self.expected_commit)
            self.assertEqual(stub.request["canonical_objective"]["driver_type"], "vulnerability")
            self.assertEqual(stub.request["context_input"]["canonical_record"]["fixed"], "6.4.0")
            self.assertEqual(stub.posts, 1)
        finally:
            stub.close()

    def test_vulnerability_mode_rejects_candidate_equal_to_base(self):
        stub = StubATG()
        try:
            client = self.make_client(
                stub,
                pinned_commit=self.expected_commit,
                driver_type="vulnerability",
            )
            with self.assertRaisesRegex(ConsumerError, "invalid_candidate_checkout"):
                client.execute("pipelinerun-uid-cve")
            self.assertEqual(stub.posts, 0)
        finally:
            stub.close()

    def test_rejects_checkout_mismatch_before_submitting(self):
        stub = StubATG()
        try:
            client = self.make_client(stub, pinned_commit="0" * 40)
            with self.assertRaisesRegex(ConsumerError, "checkout_commit_mismatch"):
                client.execute("pipelinerun-uid-1")
            self.assertEqual(stub.posts, 0)
        finally:
            stub.close()

    def test_rejects_base_branch_mismatch_before_submitting(self):
        stub = StubATG()
        try:
            client = self.make_client(stub, base_branch="master")
            with self.assertRaisesRegex(ConsumerError, "base_branch_mismatch"):
                client.execute("pipelinerun-uid-1")
            self.assertEqual(stub.posts, 0)
        finally:
            stub.close()

    def test_rejects_failed_run_without_applying_patch(self):
        stub = StubATG(status="failed", tests_added=0, paths=[], patch=b"")
        try:
            client = self.make_client(stub)
            with self.assertRaisesRegex(ConsumerError, "atg_run_failed"):
                client.execute("pipelinerun-uid-1")
            self.assertFalse((self.repo / TEST_PATH).exists())
        finally:
            stub.close()

    def test_empty_success_returns_zero_without_fetching_patch(self):
        stub = StubATG(status="completed", tests_added=0, paths=[], patch=b"")
        try:
            outcome = self.make_client(stub).execute("pipelinerun-uid-1")
            self.assertEqual(outcome["tests_added"], 0)
            self.assertFalse((self.repo / TEST_PATH).exists())
        finally:
            stub.close()

    def test_retries_lost_create_ack_with_same_idempotency_key(self):
        stub = StubATG()
        stub.drop_first_post = True
        try:
            outcome = self.make_client(stub).execute("pipelinerun-uid-1")
            self.assertEqual(outcome["tests_added"], 1)
            self.assertEqual(stub.posts, 2)
            self.assertEqual(stub.post_keys[0], stub.post_keys[1])
        finally:
            stub.close()

    def test_rejects_digest_mismatch_without_applying_patch(self):
        stub = StubATG(patch_digest="sha256:" + "e" * 64)
        try:
            with self.assertRaisesRegex(ConsumerError, "atg_patch_digest_mismatch"):
                self.make_client(stub).execute("pipelinerun-uid-1")
            self.assertFalse((self.repo / TEST_PATH).exists())
        finally:
            stub.close()

    def test_rejects_paths_outside_test_tree(self):
        stub = StubATG(paths=["pom.xml"])
        try:
            with self.assertRaisesRegex(ConsumerError, "non_test_patch_path"):
                self.make_client(stub).execute("pipelinerun-uid-1")
            self.assertFalse((self.repo / "pom.xml").exists())
        finally:
            stub.close()


if __name__ == "__main__":
    unittest.main()
