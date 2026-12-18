#!/usr/bin/env python3
"""Submit one pinned ATG run and apply only its verified test-only patch."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import time
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

MAX_JSON_BYTES = 512 * 1024
MAX_PATCH_BYTES = 5_000_000
MAX_TEST_FILES = 10
DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
COMMIT_RE = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
RUN_ID_RE = re.compile(r"^testgen-run-[0-9a-f]{16,64}$")
IDEMPOTENCY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")


class ConsumerError(Exception):
    def __init__(self, code: str, run_id: str = "") -> None:
        super().__init__(code)
        self.code = code
        self.run_id = run_id


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def strict_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate_json_key")
        result[key] = value
    return result


def clean_json(data: bytes) -> Any:
    return json.loads(
        data.decode("utf-8"),
        object_pairs_hook=strict_object,
        parse_constant=lambda _: (_ for _ in ()).throw(ValueError("invalid_json_number")),
    )


def valid_digest(value: Any) -> bool:
    return isinstance(value, str) and DIGEST_RE.fullmatch(value) is not None


def canonical_repository(value: str) -> str:
    parsed = urlsplit(value)
    if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username or parsed.password:
        raise ConsumerError("invalid_repository_identity")
    if parsed.query or parsed.fragment:
        raise ConsumerError("invalid_repository_identity")
    path = parsed.path.rstrip("/")
    if path.endswith(".git"):
        path = path[:-4]
    authority = parsed.hostname.lower()
    if parsed.port:
        authority += f":{parsed.port}"
    return f"{parsed.scheme.lower()}://{authority}{path}"


def validate_path(value: Any) -> str:
    if not isinstance(value, str) or "\\" in value or any(char in value for char in "\x00\n\r\t"):
        raise ConsumerError("invalid_patch_path")
    path = PurePosixPath(value)
    if path.is_absolute() or any(part in ("", ".", "..") for part in path.parts):
        raise ConsumerError("invalid_patch_path")
    if len(path.parts) < 4 or path.parts[:3] != ("src", "test", "java") or path.suffix != ".java":
        raise ConsumerError("non_test_patch_path")
    return path.as_posix()


def git(root: Path, *args: str, input_data: bytes | None = None) -> bytes:
    try:
        result = subprocess.run(
            ["git", "-c", f"safe.directory={root.resolve(strict=True)}", *args], cwd=root,
            input=input_data, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, check=False, timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ConsumerError("git_operation_failed") from exc
    if result.returncode:
        raise ConsumerError("git_operation_failed")
    return result.stdout


def tracked_path_exists(root: Path, path: str) -> bool:
    return git(root, "ls-tree", "-r", "--name-only", "HEAD", "--", path) == (path + "\n").encode()


def validate_clean_checkout(root: Path, expected_commit: str, *, require_match: bool = True) -> None:
    if COMMIT_RE.fullmatch(expected_commit) is None:
        raise ConsumerError("invalid_pinned_commit")
    actual = git(root, "rev-parse", "HEAD").decode("ascii", errors="strict").strip()
    if require_match:
        if actual != expected_commit:
            raise ConsumerError("checkout_commit_mismatch")
    elif actual == expected_commit:
        # A differential candidate checkout must differ from the affected base.
        raise ConsumerError("invalid_candidate_checkout")
    # Tracked files must be unmodified. The shared Maven task intentionally
    # leaves untracked build-support files (for example maven-generate/
    # settings.xml) in the workspace; those sit outside the source tree and
    # cannot affect a test-only patch. Untracked files inside src/ (or a
    # stray untracked pom.xml) do affect the patch target, so reject them.
    dirty = git(root, "status", "--porcelain=v1", "-z", "--untracked-files=no")
    if dirty:
        entries = [entry.decode("utf-8", "replace") for entry in dirty.split(b"\0") if entry]
        raise ConsumerError("checkout_not_clean:" + "|".join(entries)[:256])
    others = git(root, "ls-files", "--others", "--exclude-standard", "-z")
    for entry in others.split(b"\0"):
        if not entry:
            continue
        name = entry.decode("utf-8", "replace")
        if name == "pom.xml" or name.startswith("src/"):
            raise ConsumerError("checkout_not_clean:" + name[:128])


def validate_patch_paths(root: Path, patch: bytes, expected_paths: Any) -> list[str]:
    if not isinstance(expected_paths, list) or not 1 <= len(expected_paths) <= MAX_TEST_FILES:
        raise ConsumerError("invalid_changed_test_paths")
    expected = [validate_path(path) for path in expected_paths]
    if len(set(expected)) != len(expected):
        raise ConsumerError("duplicate_changed_test_path")
    numstat = git(root, "apply", "--numstat", "-z", input_data=patch)
    actual: list[str] = []
    for entry in numstat.split(b"\0"):
        if not entry:
            continue
        fields = entry.split(b"\t", 2)
        if len(fields) != 3 or fields[0] in (b"-", b"0") or fields[1] != b"0":
            raise ConsumerError("patch_must_only_add_text_files")
        try:
            path = validate_path(fields[2].decode("utf-8", errors="strict"))
        except UnicodeDecodeError as exc:
            raise ConsumerError("invalid_patch_path") from exc
        if path in actual:
            raise ConsumerError("duplicate_changed_test_path")
        actual.append(path)
    if not actual or set(actual) != set(expected):
        raise ConsumerError("patch_path_mismatch")
    for path in actual:
        target = root.joinpath(*PurePosixPath(path).parts)
        parent = root
        for part in PurePosixPath(path).parts[:-1]:
            parent = parent / part
            if parent.exists() and parent.is_symlink():
                raise ConsumerError("patch_path_symlink")
        if target.exists() or target.is_symlink() or tracked_path_exists(root, path):
            raise ConsumerError("patch_modifies_existing_file")
    return sorted(actual)


def apply_patch_atomically(root: Path, patch: bytes, paths: list[str]) -> None:
    # Untracked files that existed before the patch (for example the Maven
    # task's build-support files) are tolerated; the patch must add exactly
    # its own paths on top of them.
    pre_existing = set(git(root, "ls-files", "--others", "--exclude-standard", "-z").split(b"\0"))
    git(root, "apply", "--check", "--", input_data=patch)
    git(root, "apply", "--", input_data=patch)
    records = git(root, "status", "--porcelain=v1", "-z", "--untracked-files=all").split(b"\0")
    changed: list[str] = []
    for record in records:
        if not record:
            continue
        if not record.startswith(b"?? "):
            rollback_new_files(root, paths)
            raise ConsumerError("workspace_changed_during_patch")
        name = record[3:]
        if name in pre_existing:
            continue
        try:
            changed.append(validate_path(name.decode("utf-8", errors="strict")))
        except (UnicodeDecodeError, ConsumerError):
            rollback_new_files(root, paths)
            raise ConsumerError("workspace_changed_during_patch")
    if sorted(changed) != paths:
        rollback_new_files(root, paths)
        raise ConsumerError("applied_patch_path_mismatch")
    for path in paths:
        target = root.joinpath(*PurePosixPath(path).parts)
        if target.is_symlink() or not target.is_file() or stat.S_IMODE(target.stat().st_mode) != 0o644:
            rollback_new_files(root, paths)
            raise ConsumerError("invalid_generated_test_file")


def rollback_new_files(root: Path, paths: list[str]) -> None:
    for path in paths:
        target = root.joinpath(*PurePosixPath(path).parts)
        if target.is_file() and not target.is_symlink():
            target.unlink()


class ATGConsumer:
    def __init__(
        self, *, api_url: str, token_file: Path, workspace: Path, source_subdirectory: str,
        pinned_commit: str, repository_url: str, profile_id: str, profile_version: str,
        profile_digest: str, atg_subdirectory: str, atg_base_branch: str, base_branch: str,
        issue_iid: str, objective: str,
        objective_id: str, objective_kind: str = "coverage", objective_priority: str = "medium",
        objective_acceptance: list[str] | tuple[str, ...] = (),
        driver_type: str = "", context_input: dict[str, Any] | None = None,
        review_mode: str = "automatic", poll_interval: float = 5.0, timeout: float = 1800.0,
        opener=None, clock=time.monotonic, sleeper=time.sleep,
    ) -> None:
        parsed = urlsplit(api_url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ConsumerError("invalid_api_url")
        if parsed.scheme == "http" and parsed.hostname not in ("localhost", "127.0.0.1", "::1") and not parsed.hostname.endswith(".svc") and not parsed.hostname.endswith(".svc.cluster.local"):
            raise ConsumerError("api_https_required")
        if not valid_digest(profile_digest) or not profile_id or not profile_version or review_mode != "automatic":
            raise ConsumerError("invalid_atg_profile_configuration")
        if not issue_iid or not objective.strip() or poll_interval <= 0 or timeout <= 0:
            raise ConsumerError("invalid_atg_request_configuration")
        if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}", objective_id) is None:
            raise ConsumerError("invalid_atg_request_configuration")
        if objective_kind not in ("regression", "behavior", "security", "compatibility", "coverage"):
            raise ConsumerError("invalid_atg_request_configuration")
        if objective_priority not in ("low", "medium", "high", "critical"):
            raise ConsumerError("invalid_atg_request_configuration")
        acceptance = list(objective_acceptance)
        if not 1 <= len(acceptance) <= 16 or any(not criterion.strip() or len(criterion) > 1024 for criterion in acceptance):
            raise ConsumerError("invalid_atg_request_configuration")
        if driver_type not in ("", "pull_request", "dependency_change", "vulnerability", "bug_report",
                               "contract_change", "test_gap", "user_objective", "scheduled"):
            raise ConsumerError("invalid_atg_request_configuration")
        if context_input is not None and (not isinstance(context_input, dict)
                                          or len(json.dumps(context_input).encode("utf-8")) > 65536):
            raise ConsumerError("invalid_atg_request_configuration")
        self.api_url = api_url.rstrip("/")
        self.token = self._read_token(token_file)
        self.workspace = workspace.resolve(strict=True)
        self.source_root = self.workspace.joinpath(*PurePosixPath(source_subdirectory).parts).resolve(strict=True)
        if not self.source_root.is_dir() or not self.source_root.is_relative_to(self.workspace):
            raise ConsumerError("invalid_source_workspace")
        self.pinned_commit = pinned_commit
        self.repository_url = canonical_repository(repository_url)
        self.profile_id = profile_id
        self.profile_version = profile_version
        self.profile_digest = profile_digest
        self.atg_subdirectory = atg_subdirectory or "."
        self.atg_base_branch = atg_base_branch
        self.base_branch = base_branch
        self.issue_iid = issue_iid
        self.objective = objective
        self.objective_id = objective_id
        self.objective_kind = objective_kind
        self.objective_priority = objective_priority
        self.objective_acceptance = acceptance
        self.driver_type = driver_type
        self.context_input = context_input
        self.candidate_commit = ""
        self.review_mode = review_mode
        self.poll_interval = poll_interval
        self.timeout = timeout
        self.opener = opener or build_opener(NoRedirect())
        self.clock = clock
        self.sleeper = sleeper
        self.run_id = ""

    @staticmethod
    def _read_token(path: Path) -> str:
        try:
            # Secret-backed workspaces mount keys as symlinks into ..data;
            # validate the file behind the link, not the link itself.
            resolved = path.resolve(strict=True)
            info = resolved.stat()
            if not stat.S_ISREG(info.st_mode) or info.st_size > 4096 or info.st_mode & 0o022:
                raise ConsumerError("invalid_atg_token_file")
            token = resolved.read_text(encoding="ascii").strip()
        except (OSError, UnicodeError) as exc:
            raise ConsumerError("atg_token_unavailable") from exc
        if len(token) < 24 or len(token) > 512 or re.fullmatch(r"[A-Za-z0-9._~-]+", token) is None:
            raise ConsumerError("invalid_atg_token")
        return token

    def _request(self, method: str, path: str, *, body: bytes | None = None, max_bytes: int = MAX_JSON_BYTES) -> bytes:
        request = Request(
            self.api_url + path,
            data=body,
            method=method,
            headers={
                "Authorization": f"Bearer {self.token}",
                "Accept": "application/json" if path.startswith("/test-generation-runs") else "application/octet-stream",
                "Content-Type": "application/json" if body is not None else "application/octet-stream",
            },
        )
        try:
            with self.opener.open(request, timeout=min(30.0, self.timeout)) as response:
                if not 200 <= response.status < 300:
                    raise ConsumerError("atg_http_status_" + str(response.status), self.run_id)
                data = response.read(max_bytes + 1)
        except HTTPError as exc:
            raise ConsumerError("atg_http_status_" + str(exc.code), self.run_id) from exc
        except (URLError, TimeoutError, OSError) as exc:
            raise ConsumerError("atg_transport_error", self.run_id) from exc
        if len(data) > max_bytes:
            raise ConsumerError("atg_response_too_large", self.run_id)
        return data

    def _json_request(self, method: str, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        raw = None if body is None else json.dumps(body, separators=(",", ":")).encode("utf-8")
        data = self._request(method, path, body=raw)
        try:
            decoded = clean_json(data)
        except (UnicodeError, ValueError) as exc:
            raise ConsumerError("invalid_atg_json_response", self.run_id) from exc
        if not isinstance(decoded, dict):
            raise ConsumerError("invalid_atg_json_response", self.run_id)
        return decoded

    def _validate_request_identity(self, request: Any) -> None:
        if not isinstance(request, dict):
            raise ConsumerError("atg_run_request_missing", self.run_id)
        generation = request.get("generation")
        if (
            canonical_repository(str(request.get("repository_url", ""))) != self.repository_url
            or request.get("revision") != self.pinned_commit
            or (self.driver_type == "vulnerability" and request.get("candidate_revision") != self.candidate_commit)
            or request.get("subdirectory") != self.atg_subdirectory
            or request.get("base_branch") != self.atg_base_branch
            or request.get("profile_id") != self.profile_id
            or request.get("profile_version") != self.profile_version
            or request.get("profile_digest") != self.profile_digest
            or not isinstance(generation, dict)
            or request.get("issue_iid") != self.issue_iid
            or generation.get("objective") != self.objective
        ):
            raise ConsumerError("atg_run_binding_mismatch", self.run_id)

    def _validate_run_identity(self, run: dict[str, Any]) -> None:
        if run.get("run_id") != self.run_id:
            raise ConsumerError("atg_run_identity_mismatch", self.run_id)
        self._validate_request_identity(run.get("request"))

    def execute(self, pipeline_run_uid: str) -> dict[str, Any]:
        if self.driver_type == "vulnerability":
            # Vulnerability mode: the workspace IS the fix candidate and the
            # pinned commit is the affected base. ATG clones and verifies both
            # immutable subjects; the patch is applied to this candidate tree.
            validate_clean_checkout(self.source_root, self.pinned_commit, require_match=False)
            self.candidate_commit = git(self.source_root, "rev-parse", "HEAD").decode("ascii", errors="strict").strip()
            if COMMIT_RE.fullmatch(self.candidate_commit) is None:
                raise ConsumerError("invalid_candidate_checkout")
        else:
            validate_clean_checkout(self.source_root, self.pinned_commit)
        if not self.atg_base_branch or self.base_branch != self.atg_base_branch:
            raise ConsumerError("base_branch_mismatch")
        if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}", pipeline_run_uid) is None:
            raise ConsumerError("invalid_pipeline_run_identity")
        idempotency = "tssc-" + hashlib.sha256(
            f"{pipeline_run_uid}\n{self.pinned_commit}\n{self.candidate_commit}".encode()).hexdigest()
        if IDEMPOTENCY_RE.fullmatch(idempotency) is None:
            raise ConsumerError("invalid_idempotency_key")
        request = {
            "issue_iid": self.issue_iid,
            "revision": self.pinned_commit,
            "canonical_objective": {
                "contract": "atg.objective",
                "version": "1.0",
                "objective_id": self.objective_id,
                "statement": self.objective,
                "kind": self.objective_kind,
                "priority": self.objective_priority,
                "acceptance": self.objective_acceptance,
                "evidence_refs": [],
            },
            "requested_capabilities": ["local-test-generation"],
            "required_review_mode": self.review_mode,
        }
        if self.driver_type:
            request["canonical_objective"]["driver_type"] = self.driver_type
            if self.driver_type == "vulnerability":
                request["candidate_revision"] = self.candidate_commit
        if self.context_input is not None:
            request["context_input"] = self.context_input
        body = json.dumps(request, separators=(",", ":")).encode("utf-8")
        response = self._post_idempotent(body, idempotency)
        run = response.get("run")
        if not isinstance(run, dict):
            raise ConsumerError("invalid_atg_create_response")
        self.run_id = str(run.get("run_id", ""))
        if RUN_ID_RE.fullmatch(self.run_id) is None:
            raise ConsumerError("invalid_atg_run_id")
        deadline = self.clock() + self.timeout
        while True:
            try:
                self._validate_run_identity(run)
            except ConsumerError as exc:
                if not exc.run_id:
                    exc.run_id = self.run_id
                raise
            status = run.get("status")
            if status == "completed":
                try:
                    return self._apply_completed_run(run)
                except ConsumerError as exc:
                    if not exc.run_id:
                        exc.run_id = self.run_id
                    raise
            if status in ("failed", "cancelled"):
                raise ConsumerError("atg_run_" + str(status), self.run_id)
            remaining = deadline - self.clock()
            if remaining <= 0:
                raise ConsumerError("atg_run_timeout", self.run_id)
            self.sleeper(min(self.poll_interval, remaining))
            response = self._json_request("GET", f"/test-generation-runs/{quote(self.run_id, safe='')}")
            run = response.get("run")
            if not isinstance(run, dict):
                raise ConsumerError("invalid_atg_poll_response", self.run_id)

    def _post_idempotent(self, body: bytes, key: str) -> dict[str, Any]:
        path = "/test-generation-runs"
        data = b""
        for attempt in range(2):
            request = Request(
                self.api_url + path, data=body, method="POST",
                headers={"Authorization": f"Bearer {self.token}", "Accept": "application/json",
                         "Content-Type": "application/json", "Idempotency-Key": key},
            )
            try:
                with self.opener.open(request, timeout=min(30.0, self.timeout)) as response:
                    if response.status not in (200, 201):
                        raise ConsumerError("atg_http_status_" + str(response.status))
                    data = response.read(MAX_JSON_BYTES + 1)
                break
            except HTTPError as exc:
                if attempt == 0 and exc.code in (500, 502, 503, 504):
                    continue
                raise ConsumerError("atg_http_status_" + str(exc.code)) from exc
            except (URLError, TimeoutError, OSError) as exc:
                if attempt == 0:
                    continue
                raise ConsumerError("atg_transport_error") from exc
        if len(data) > MAX_JSON_BYTES:
            raise ConsumerError("atg_response_too_large")
        try:
            decoded = clean_json(data)
        except (UnicodeError, ValueError) as exc:
            raise ConsumerError("invalid_atg_json_response") from exc
        if not isinstance(decoded, dict):
            raise ConsumerError("invalid_atg_json_response")
        return decoded

    def _apply_completed_run(self, run: dict[str, Any]) -> dict[str, Any]:
        tests_added = run.get("tests_added")
        paths = run.get("changed_test_paths")
        result_ref = run.get("result_artifact_ref")
        if type(tests_added) is not int or tests_added < 0 or not isinstance(paths, list) or not valid_digest(result_ref):
            raise ConsumerError("invalid_completed_atg_result", self.run_id)
        raw_manifest = self._request("GET", f"/artifacts/{quote(result_ref, safe=':')}")
        if "sha256:" + hashlib.sha256(raw_manifest).hexdigest() != result_ref:
            raise ConsumerError("atg_result_digest_mismatch", self.run_id)
        try:
            manifest = clean_json(raw_manifest)
        except (UnicodeError, ValueError) as exc:
            raise ConsumerError("invalid_atg_result_manifest", self.run_id) from exc
        if not isinstance(manifest, dict) or manifest.get("schema_version") != "atg.execution_run_manifest/v1" or \
                manifest.get("mode") != "model_generation_patch_only" or manifest.get("run_id") != self.run_id:
            raise ConsumerError("invalid_atg_result_manifest", self.run_id)
        self._validate_request_identity(manifest.get("request"))
        if manifest.get("resolved_commit") != self.pinned_commit or type(manifest.get("cleanup_confirmed")) is not bool:
            raise ConsumerError("atg_result_binding_mismatch", self.run_id)
        manifest_paths = manifest.get("changed_test_paths")
        manifest_patch = manifest.get("patch_digest") or ""
        manifest_test_artifact = manifest.get("test_artifact_digest") or ""
        if not isinstance(manifest_paths, list) or manifest_paths != paths or manifest_patch != (run.get("patch_digest") or "") or \
                manifest_test_artifact != (run.get("test_artifact_digest") or ""):
            raise ConsumerError("atg_result_artifact_mismatch", self.run_id)
        if tests_added == 0:
            if paths or run.get("patch_digest") or manifest_test_artifact:
                raise ConsumerError("inconsistent_empty_atg_result", self.run_id)
            return {"run_id": self.run_id, "tests_added": 0, "patch_digest": "",
                    "result_artifact_ref": result_ref, "test_artifact_digest": "",
                    "cleanup_confirmed": manifest["cleanup_confirmed"]}
        if tests_added > MAX_TEST_FILES or not valid_digest(run.get("patch_digest")) or not valid_digest(run.get("result_artifact_ref")):
            raise ConsumerError("invalid_completed_atg_result", self.run_id)
        if not valid_digest(run.get("test_artifact_digest")):
            raise ConsumerError("invalid_completed_atg_result", self.run_id)
        if tests_added != len(paths):
            raise ConsumerError("atg_test_count_mismatch", self.run_id)
        paths = [validate_path(path) for path in paths]
        if len(set(paths)) != len(paths):
            raise ConsumerError("duplicate_changed_test_path", self.run_id)
        digest = run["patch_digest"]
        raw_patch = self._request("GET", f"/artifacts/{quote(digest, safe=':')}", max_bytes=MAX_PATCH_BYTES)
        if "sha256:" + hashlib.sha256(raw_patch).hexdigest() != digest:
            raise ConsumerError("atg_patch_digest_mismatch", self.run_id)
        paths = validate_patch_paths(self.source_root, raw_patch, paths)
        try:
            apply_patch_atomically(self.source_root, raw_patch, paths)
        except ConsumerError as exc:
            if not exc.run_id:
                exc.run_id = self.run_id
            raise
        return {"run_id": self.run_id, "tests_added": len(paths), "patch_digest": digest,
                "test_artifact_digest": run["test_artifact_digest"], "result_artifact_ref": result_ref,
                "cleanup_confirmed": manifest["cleanup_confirmed"]}


def _write_result(env_name: str, value: str) -> None:
    path = os.environ.get(env_name)
    if path:
        Path(path).write_text(value[:2048] + "\n", encoding="utf-8")


def main() -> int:
    from argparse import ArgumentParser

    parser = ArgumentParser()
    parser.add_argument("--workspace", type=Path, required=True)
    parser.add_argument("--source-subdirectory", required=True)
    parser.add_argument("--token-file", type=Path, required=True)
    parser.add_argument("--pipeline-run-uid", required=True)
    parser.add_argument("--poll-interval", type=float, default=5.0)
    parser.add_argument("--timeout", type=float, default=1800.0)
    args = parser.parse_args()
    env = os.environ
    run_id = ""
    _write_result("ATG_RESULT_TESTS_ADDED", "0")
    try:
        consumer = ATGConsumer(
            api_url=env["ATG_API_URL"], token_file=args.token_file, workspace=args.workspace,
            source_subdirectory=args.source_subdirectory, pinned_commit=env["ATG_PINNED_COMMIT"],
            repository_url=env["ATG_REPOSITORY_URL"], profile_id=env["ATG_PROFILE_ID"],
            profile_version=env["ATG_PROFILE_VERSION"], profile_digest=env["ATG_PROFILE_DIGEST"],
            atg_subdirectory=env.get("ATG_SUBDIRECTORY", "."),
            atg_base_branch=env["ATG_BASE_BRANCH"], base_branch=env["BASE_BRANCH"],
            issue_iid=env["ISSUE_IID"],
            objective=env["ATG_OBJECTIVE"], review_mode=env.get("ATG_REVIEW_MODE", "automatic"),
            objective_id=env.get("ATG_OBJECTIVE_ID", ""),
            objective_kind=env.get("ATG_OBJECTIVE_KIND", "coverage"),
            objective_priority=env.get("ATG_OBJECTIVE_PRIORITY", "medium"),
            objective_acceptance=json.loads(env["ATG_OBJECTIVE_ACCEPTANCE"]) if env.get("ATG_OBJECTIVE_ACCEPTANCE") else [],
            driver_type=env.get("ATG_DRIVER_TYPE", ""),
            context_input=json.loads(env["ATG_CONTEXT_INPUT"]) if env.get("ATG_CONTEXT_INPUT") else None,
            poll_interval=args.poll_interval, timeout=args.timeout,
        )
        run_id = consumer.run_id
        outcome = consumer.execute(args.pipeline_run_uid)
        run_id = outcome["run_id"]
    except ConsumerError as exc:
        _write_result("ATG_RESULT_RUN_ID", exc.run_id or run_id)
        _write_result("ATG_RESULT_LAST_ERROR", exc.code)
        print(f"ATG consumer failed: {exc.code}; run_id={exc.run_id or run_id or 'unknown'}", file=sys.stderr)
        return 1
    except (KeyError, ValueError) as exc:
        _write_result("ATG_RESULT_RUN_ID", run_id)
        _write_result("ATG_RESULT_LAST_ERROR", "invalid_atg_task_configuration")
        print("ATG consumer failed: invalid_atg_task_configuration", file=sys.stderr)
        return 1
    _write_result("ATG_RESULT_RUN_ID", outcome["run_id"])
    _write_result("ATG_RESULT_PATCH_DIGEST", outcome["patch_digest"])
    _write_result("ATG_RESULT_TEST_ARTIFACT_DIGEST", outcome["test_artifact_digest"])
    _write_result("ATG_RESULT_ARTIFACT_REF", outcome["result_artifact_ref"])
    _write_result("ATG_RESULT_CLEANUP_CONFIRMED", str(outcome["cleanup_confirmed"]).lower())
    _write_result("ATG_RESULT_TESTS_ADDED", str(outcome["tests_added"]))
    _write_result("ATG_RESULT_LAST_ERROR", "")
    print(json.dumps(outcome, sort_keys=True, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
