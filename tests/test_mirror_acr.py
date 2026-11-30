"""Transport safety and content-addressed, directly tagged manifest graph tests."""
import io
import json
import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "scripts"))
from mirror_acr import (Image, ManifestRejected, Registry, content_tag, destination_manifest_rejected,
                        manifest_digest, read_images, run_requests, select_images, synchronize)


def raw(value):
    return json.dumps(value, separators=(",", ":")).encode()


def runtime(**extra):
    return raw({"schemaVersion": 2, "mediaType": "application/vnd.oci.image.manifest.v1+json",
                "config": {"mediaType": "application/vnd.oci.image.config.v1+json"}, "layers": [], **extra})


def descriptor(body, os="linux", arch="amd64", **extra):
    return {"digest": manifest_digest(body), "size": len(body), "mediaType": json.loads(body)["mediaType"],
            "platform": {"os": os, "architecture": arch}, **extra}


def index(children):
    return raw({"schemaVersion": 2, "mediaType": "application/vnd.oci.image.index.v1+json", "manifests": children})


class MemoryRegistry:
    def __init__(self, source, destination=None, rejected=()):
        self.source = {f"registry.example/ns/image@{manifest_digest(body)}": body for body in source}
        self.destination = destination or {}
        self.manifests, self.reads, self.copies = {}, [], []
        self.rejected = set(rejected)
        self.attempts = []

    def redact(self, value):
        return value

    def tag_manifest(self, body, target):
        return False

    def reject_graph(self, body):
        if manifest_digest(body) in self.rejected:
            raise ManifestRejected("writing manifest: manifest invalid")
        for child in json.loads(body).get("manifests", []):
            self.reject_graph(self.source["registry.example/ns/image@" + child["digest"]])

    def inspect(self, reference, *, destination=False):
        self.reads.append((reference, destination))
        body = (self.destination if destination else self.source).get(reference)
        if body is None:
            if destination: return None
            raise RuntimeError("upstream unavailable")
        self.manifests[reference] = body
        return manifest_digest(body)

    def copy(self, source, target):
        body = self.source[source]
        self.attempts.append(manifest_digest(body))
        self.reject_graph(body)
        self.destination[target] = body
        self.copies.append((manifest_digest(body), "all" if "manifests" in json.loads(body) else "runtime"))

    def copy_index(self, body, target):
        if manifest_digest(body) in self.rejected:
            raise ManifestRejected("writing manifest: manifest invalid")
        for item in json.loads(body)["manifests"]:
            assert "acr.example/ns/mirror:" + content_tag(item["digest"]) in self.destination
        self.destination[target] = body
        self.copies.append((manifest_digest(body), "index"))

    def platform(self, reference, *, destination=False):
        body = json.loads((self.destination if destination else self.source)[reference])
        return {"os": body.get("os", "linux"), "architecture": body.get("architecture", "amd64")}


class ContentAddressedTests(unittest.TestCase):
    def sync(self, body, others=(), destination=None, status_only=False, rejected=()):
        registry = MemoryRegistry([body, *others], destination, rejected)
        image = Image("registry.example/ns/image@" + manifest_digest(body))
        results = synchronize(image, "acr.example/ns/mirror", registry, status_only=status_only)
        return registry, results

    def test_single_manifest_preserves_hash_and_has_no_alias(self):
        body = runtime()
        registry, results = self.sync(body)
        digest = manifest_digest(body)
        self.assertEqual(set(registry.destination), {"acr.example/ns/mirror:" + content_tag(digest)})
        self.assertEqual(results[0]["digest"], digest)
        self.assertEqual(results[0]["status"], "copied")

    def test_plain_index_and_every_child_have_direct_tags_without_rewriting(self):
        amd, arm = runtime(architecture="amd64"), runtime(architecture="arm64")
        outer = index([descriptor(amd), descriptor(arm, arch="arm64")])
        registry, results = self.sync(outer, [amd, arm])
        self.assertEqual(registry.copies, [(manifest_digest(outer), "all"), (manifest_digest(amd), "runtime"), (manifest_digest(arm), "runtime")])
        self.assertEqual(registry.destination["acr.example/ns/mirror:" + content_tag(manifest_digest(outer))], outer)
        self.assertEqual(len(results), 3)

    def test_proof_index_is_attempted_and_preserved_with_every_child_directly_tagged(self):
        amd, arm, win = [runtime(architecture=x) for x in ("amd64", "arm64", "windows")]
        proof = runtime(config={"mediaType": "application/vnd.oci.empty.v1+json"})
        outer = index([descriptor(amd), descriptor(arm, arch="arm64"), descriptor(win, os="windows"),
                       descriptor(proof, os="unknown", arch="unknown", annotations={"vnd.docker.reference.type": "attestation-manifest"})])
        registry, results = self.sync(outer, [amd, arm, win, proof])
        self.assertEqual(registry.copies[0], (manifest_digest(outer), "all"))
        self.assertEqual({r["digest"] for r in results}, {manifest_digest(x) for x in (amd, arm, win, proof, outer)})
        self.assertEqual(registry.destination["acr.example/ns/mirror:" + content_tag(manifest_digest(outer))], outer)
        self.assertEqual(next(r["kind"] for r in results if r["digest"] == manifest_digest(proof)), "attachment")

    def test_explicit_attachment_rejection_falls_back_and_tags_all_accepted_children(self):
        body = runtime()
        accepted = runtime(proof="supported")
        rejected = runtime(config={"mediaType": "application/vnd.oci.empty.v1+json"})
        outer = index([descriptor(body), descriptor(accepted, os="unknown", arch="unknown"),
                       descriptor(rejected, os="unknown", arch="unknown")])
        registry, results = self.sync(outer, [body, accepted, rejected], rejected=[manifest_digest(rejected)])
        self.assertEqual(registry.attempts[0], manifest_digest(outer))
        self.assertEqual({r["digest"] for r in results}, {manifest_digest(body), manifest_digest(accepted)})
        self.assertNotIn("acr.example/ns/mirror:" + content_tag(manifest_digest(outer)), registry.destination)

    def test_rejected_outer_still_tags_accepted_proofs_and_original_nested_indexes(self):
        body = runtime()
        proof = runtime(config={"mediaType": "application/vnd.oci.empty.v1+json"})
        nested = index([descriptor(body), descriptor(proof, os="unknown", arch="unknown")])
        outer = index([descriptor(nested)])
        registry, results = self.sync(outer, [body, proof, nested], rejected=[manifest_digest(outer)])
        self.assertEqual({r["digest"] for r in results}, {manifest_digest(x) for x in (body, proof, nested)})

    def test_transport_and_authentication_errors_never_become_platform_fallback(self):
        body = runtime()
        outer = index([descriptor(body)])
        for message in ("network timeout", "unauthorized", "upstream unavailable", "too many requests"):
            registry = MemoryRegistry([body, outer])
            with patch.object(registry, "copy", side_effect=RuntimeError(message)) as copy:
                with self.assertRaisesRegex(RuntimeError, message):
                    synchronize(Image("registry.example/ns/image@" + manifest_digest(outer)), "acr.example/ns/mirror", registry)
                copy.assert_called_once()
            self.assertFalse(registry.destination)

    def test_failed_required_child_after_accepted_outer_cannot_report_success(self):
        body = runtime()
        proof = runtime(config={"mediaType": "application/vnd.oci.empty.v1+json"})
        outer = index([descriptor(body), descriptor(proof, os="unknown", arch="unknown")])
        destination = {"acr.example/ns/mirror:" + content_tag(manifest_digest(outer)): outer}
        with self.assertRaises(ManifestRejected):
            self.sync(outer, [body, proof], destination, rejected=[manifest_digest(proof)])

    def test_rejected_linux_runtime_cannot_be_hidden_by_outer_fallback(self):
        body = runtime()
        outer = index([descriptor(body)])
        with self.assertRaises(ManifestRejected):
            self.sync(outer, [body], rejected=[manifest_digest(outer), manifest_digest(body)])

    def test_complete_attestation_graph_needs_no_upstream_reads_on_rerun(self):
        body = runtime()
        proof = runtime(config={"mediaType": "application/vnd.oci.empty.v1+json"})
        outer = index([descriptor(body), descriptor(proof, os="unknown", arch="unknown")])
        destination = {"acr.example/ns/mirror:" + content_tag(manifest_digest(m)): m for m in (body, proof, outer)}
        registry, result = self.sync(outer, [], destination)
        self.assertTrue(all(destination for _, destination in registry.reads))
        self.assertFalse(registry.copies)
        self.assertEqual([m["status"] for m in result], ["unchanged"] * 3)

    def test_accepted_outer_tags_children_without_reentering_layer_copy(self):
        body = runtime()
        proof = runtime(config={"mediaType": "application/vnd.oci.empty.v1+json"})
        outer = index([descriptor(body), descriptor(proof, os="unknown", arch="unknown")])
        registry = MemoryRegistry([body, proof, outer])
        tagged = []
        def manifest_only(raw, target):
            registry.destination[target] = raw
            tagged.append(manifest_digest(raw))
            return True
        registry.tag_manifest = manifest_only
        result = synchronize(Image("registry.example/ns/image@" + manifest_digest(outer)), "acr.example/ns/mirror", registry)
        self.assertEqual(registry.copies, [(manifest_digest(outer), "all")])
        self.assertEqual(tagged, [manifest_digest(body), manifest_digest(proof)])
        self.assertTrue(all(m["status"] == "copied" for m in result))

    def test_read_only_reports_missing_outer_and_attachment_without_copying(self):
        body = runtime()
        proof = runtime(config={"mediaType": "application/vnd.oci.empty.v1+json"})
        outer = index([descriptor(body), descriptor(proof, os="unknown", arch="unknown")])
        destination = {"acr.example/ns/mirror:" + content_tag(manifest_digest(body)): body}
        registry, result = self.sync(outer, [body, proof], destination, status_only=True)
        self.assertEqual([m["status"] for m in result], ["present", "missing", "missing"])
        self.assertFalse(registry.attempts)

    def test_empty_config_hidden_behind_valid_platform_is_detected(self):
        body = runtime()
        proof = runtime(config={"mediaType": "application/vnd.oci.empty.v1+json"})
        outer = index([descriptor(body), descriptor(proof)])
        registry, results = self.sync(outer, [body, proof])
        self.assertEqual(len(results), 3)
        self.assertEqual(next(r["kind"] for r in results if r["digest"] == manifest_digest(proof)), "attachment")

    def test_all_linux_architectures_and_nested_clean_indexes_are_retained(self):
        body = runtime()
        nested = index([descriptor(body, arch="ppc64le")])
        outer = index([descriptor(nested, arch="ppc64le")])
        registry, results = self.sync(outer, [body, nested])
        self.assertEqual(len(results), 3)
        self.assertEqual(results[0]["platform"]["architecture"], "ppc64le")

    def test_filtered_root_keeps_clean_nested_entrypoints_with_all_children_tagged(self):
        body = runtime()
        nested = index([descriptor(body)])
        proof = runtime(config={"mediaType": "application/vnd.oci.empty.v1+json"})
        outer = index([descriptor(nested), descriptor(proof, os="unknown", arch="unknown")])
        registry, results = self.sync(outer, [body, nested, proof], rejected=[manifest_digest(proof)])
        self.assertEqual([v["digest"] for v in results], [manifest_digest(body), manifest_digest(nested)])
        self.assertNotIn(manifest_digest(outer), [digest for digest, _ in registry.copies])

    def test_existing_plain_graph_survives_upstream_outage_and_skips_layers(self):
        body = runtime()
        outer = index([descriptor(body)])
        destination = {"acr.example/ns/mirror:" + content_tag(manifest_digest(x)): x for x in (body, outer)}
        registry, results = self.sync(outer, [], destination)
        self.assertTrue(all(destination for _, destination in registry.reads))
        self.assertEqual(len(registry.reads), 2)
        self.assertFalse(registry.copies)
        self.assertTrue(all(r["status"] == "unchanged" for r in results))

    def test_existing_outer_does_not_hide_a_missing_direct_child_tag(self):
        body = runtime()
        outer = index([descriptor(body)])
        destination = {"acr.example/ns/mirror:" + content_tag(manifest_digest(outer)): outer}
        registry, results = self.sync(outer, [body], destination)
        self.assertEqual([r["status"] for r in results], ["copied", "unchanged"])
        self.assertEqual(len(registry.copies), 1)

    def test_status_only_never_writes_even_when_missing(self):
        registry, results = self.sync(runtime(), status_only=True)
        self.assertEqual(results[0]["status"], "missing")
        self.assertFalse(registry.copies)

    def test_unknown_platform_without_descriptor_hint_is_not_a_runtime(self):
        with self.assertRaisesRegex(ValueError, "no runnable"):
            self.sync(runtime(os="unknown", architecture="unknown"))

    def test_wrong_hash_tag_fails_without_overwrite(self):
        body = runtime()
        destination = {"acr.example/ns/mirror:" + content_tag(manifest_digest(body)): runtime(changed=True)}
        with self.assertRaisesRegex(ValueError, "refusing overwrite"):
            self.sync(body, destination=destination)

    def test_interrupted_tagging_repairs_missing_children_even_after_outer_succeeded(self):
        amd, arm = runtime(architecture="amd64"), runtime(architecture="arm64")
        outer = index([descriptor(amd), descriptor(arm, arch="arm64")])
        registry = MemoryRegistry([outer, amd, arm])
        image = Image("registry.example/ns/image@" + manifest_digest(outer))
        copy = registry.copy
        def interrupted(source, target):
            if source.endswith(manifest_digest(arm)): raise RuntimeError("temporary failure")
            copy(source, target)
        with patch.object(registry, "copy", side_effect=interrupted), self.assertRaises(RuntimeError):
            synchronize(image, "acr.example/ns/mirror", registry)
        self.assertIn("acr.example/ns/mirror:" + content_tag(manifest_digest(outer)), registry.destination)
        result = synchronize(image, "acr.example/ns/mirror", registry)
        self.assertEqual([r["status"] for r in result], ["unchanged", "copied", "unchanged"])

    def test_same_manifest_used_by_multiple_descriptors_gets_one_tag(self):
        body = runtime()
        outer = index([descriptor(body), descriptor(body)])
        registry, result = self.sync(outer, [body])
        self.assertEqual(len(result), 2)
        self.assertEqual(len(registry.copies), 2)

    def test_source_failure_is_redacted_and_does_not_stop_other_sources(self):
        images = [Image("docker.io/library/nginx:1"), Image("docker.io/library/redis:7")]
        secrets = {"ACR_USERNAME": "user", "ACR_PASSWORD": "password", "ACR_REGISTRY": "acr.example", "ACR_NAMESPACE": "private-ns"}
        with tempfile.TemporaryDirectory() as directory, patch("mirror_acr.credentials", return_value=secrets), \
                patch.object(Registry, "login"), patch("mirror_acr.synchronize", side_effect=[RuntimeError("password"), []]), \
                patch("sys.stderr", new_callable=io.StringIO) as stderr:
            report = pathlib.Path(directory) / "report.json"
            self.assertEqual(run_requests(images, report_path=report), 1)
            self.assertNotIn("password", stderr.getvalue())
            self.assertEqual([v["status"] for v in json.loads(report.read_text())], ["failed", "ok"])
            self.assertNotIn("private-ns", report.read_text())

    def test_list_is_source_only_and_selection_uses_sources(self):
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory) / "images.txt"
            path.write_text("docker.io/library/nginx:1 # pin\ndocker.io/library/nginx:1\n")
            images = read_images(path)
            self.assertEqual(len(images), 1)
            self.assertEqual(select_images(images, "nginx"), images)
            with self.assertRaises(ValueError): select_images(images, "nginx:legacy-alias")
            for invalid in ("nginx", "docker.io/library/nginx:1 nginx:1", "docker.io/library/nginx:1 runtime-only"):
                path.write_text(invalid)
                with self.assertRaises(ValueError): read_images(path)

    def test_source_alias_filter_is_applied_before_digest_deduplication(self):
        digest = "sha256:" + "a" * 64
        first = Image("docker.io/library/nginx:first@" + digest)
        second = Image("docker.io/library/nginx:second@" + digest)
        self.assertEqual(select_images([first, second], first.source), [first])
        self.assertEqual(len(select_images([first, second])), 1)


class TransportTests(unittest.TestCase):
    def test_manifest_rejection_requires_an_explicit_destination_manifest_error(self):
        for message in ("writing manifest: manifest invalid", "writing manifest: unsupported media type",
                        "writing manifest: denied: unknown manifest class for application/vnd.oci.empty.v1+json",
                        "writing manifest sha256:" + "a429" * 16 + ": denied: unknown manifest class for application/vnd.oci.empty.v1+json",
                        "writing manifest list: status code 400", "writing manifest: MANIFEST_UNKNOWN"):
            self.assertTrue(destination_manifest_rejected(message))
            registry = Registry(pathlib.Path("/tmp/auth.json"), {})
            registry.run = Mock(return_value=subprocess.CompletedProcess([], 1, b"", message.encode()))
            with self.assertRaises(ManifestRejected): registry.copy("source", "destination")
        for message in ("reading manifest: manifest unknown", "initializing source: unsupported media type",
                        "writing manifest: unauthorized", "writing manifest: denied",
                        "writing manifest: status code 503", "writing manifest: rate limit",
                        "writing manifest: TLS handshake timeout", "writing manifest: connection reset"):
            self.assertFalse(destination_manifest_rejected(message))

    def test_source_rate_limit_uses_same_digest_cache_without_rewriting_destination(self):
        digest = "sha256:" + "a" * 64
        source = f"docker://docker.io/aquasec/trivy@{digest}"
        cached = f"docker://mirror.gcr.io/aquasec/trivy@{digest}"
        destination = "docker://acr.example/ns/trivy:0.58.2"
        throttled = subprocess.CompletedProcess([], 1, b"", b"toomanyrequests: unauthenticated pull rate limit")
        success = subprocess.CompletedProcess([], 0, b"{}", b"")
        registry = Registry(pathlib.Path("/tmp/auth.json"), {})
        with patch("subprocess.run", side_effect=[throttled, success, success]) as run, patch("time.sleep"):
            registry.run("copy", "--src-no-creds", source, destination)
            self.assertEqual(run.call_args_list[0].args[0][-2:], [source, destination])
            self.assertEqual(run.call_args_list[1].args[0][-2:], [cached, destination])
            registry.run("inspect", "--no-creds", source)
            self.assertEqual(run.call_args.args[0][-1], cached)
        for arguments in (("inspect", "--no-creds", "docker://docker.io/library/nginx:latest"),
                          ("inspect", "--authfile", "/tmp/auth.json", source)):
            registry = Registry(pathlib.Path("/tmp/auth.json"), {})
            with patch("subprocess.run", side_effect=[throttled, success]) as run, patch("time.sleep"):
                registry.run(*arguments)
                self.assertEqual(run.call_args.args[0], ["skopeo", *arguments])
                self.assertFalse(registry.use_dockerhub_cache)
        registry = Registry(pathlib.Path("/tmp/auth.json"), {})
        destination_limit = subprocess.CompletedProcess([], 1, b"", b"writing manifest: toomanyrequests: concurrent operation limit")
        with patch("subprocess.run", side_effect=[destination_limit, success]) as run, patch("time.sleep"):
            registry.run("copy", "--src-no-creds", source, destination)
            self.assertEqual(run.call_args.args[0][-2:], [source, destination])
            self.assertFalse(registry.use_dockerhub_cache)

    def test_pinned_upstream_manifest_is_verified_before_use(self):
        raw = b'{"schemaVersion":2}'
        registry = Registry(pathlib.Path("/tmp/auth.json"), {})
        registry.run = Mock(return_value=subprocess.CompletedProcess([], 0, raw, b""))
        self.assertEqual(registry.inspect("docker.io/library/alpine@" + manifest_digest(raw)), manifest_digest(raw))
        with self.assertRaisesRegex(RuntimeError, "source manifest digest"):
            registry.inspect("docker.io/library/alpine@sha256:" + "a" * 64)

    def test_throttling_retries_with_backoff_but_authentication_does_not(self):
        throttled = subprocess.CompletedProcess([], 1, b"", b"TOOMANYREQUESTS: concurrent operation limit")
        success = subprocess.CompletedProcess([], 0, b"{}", b"")
        denied = subprocess.CompletedProcess([], 1, b"", b"unauthorized: invalid credentials")
        registry = Registry(pathlib.Path("/tmp/auth.json"), {})
        with patch("subprocess.run", side_effect=[throttled, throttled, success]) as run, patch("time.sleep") as sleep:
            self.assertEqual(registry.run("inspect").returncode, 0)
            self.assertEqual(run.call_count, 3)
            self.assertEqual(sleep.call_count, 2)
            self.assertLess(sleep.call_args_list[0].args[0], sleep.call_args_list[1].args[0])
        with patch("subprocess.run", return_value=denied) as run, patch("time.sleep") as sleep:
            self.assertEqual(registry.run("login").returncode, 1)
            run.assert_called_once()
            sleep.assert_not_called()

    def test_retry_budget_is_bounded_and_timeouts_retry(self):
        failure = subprocess.CompletedProcess([], 1, b"", b"503 Service Unavailable")
        registry = Registry(pathlib.Path("/tmp/auth.json"), {})
        with patch("subprocess.run", return_value=failure) as run, patch("time.sleep"):
            self.assertEqual(registry.run("copy").returncode, 1)
            self.assertEqual(run.call_count, 4)
        with patch("subprocess.run", side_effect=[subprocess.TimeoutExpired("skopeo", 1), subprocess.CompletedProcess([], 0, b"{}", b"")]) as run, patch("time.sleep"):
            self.assertEqual(registry.run("inspect").returncode, 0)
            self.assertEqual(run.call_count, 2)

    def test_only_explicit_not_found_is_treated_as_missing(self):
        registry = Registry(pathlib.Path("/tmp/auth.json"), {"ACR_PASSWORD": "sensitive-password"})
        for error in (b"manifest unknown", b"MANIFEST_UNKNOWN", b"name unknown"):
            registry.run = Mock(return_value=subprocess.CompletedProcess([], 1, b"", error))
            self.assertIsNone(registry.inspect("acr/ns/nginx:latest", destination=True))
            with self.assertRaises(RuntimeError):
                registry.inspect("docker.io/library/nginx:latest")
        for error in (b"unauthorized: sensitive-password", b"denied", b"429 Too Many Requests", b"TLS handshake timeout"):
            registry.run = Mock(return_value=subprocess.CompletedProcess([], 1, b"", error))
            with self.assertRaises(RuntimeError) as caught:
                registry.inspect("acr/ns/nginx:latest", destination=True)
            self.assertNotIn("sensitive-password", str(caught.exception))

    def test_subprocesses_do_not_inherit_secrets_and_password_uses_stdin(self):
        secrets = {"ACR_USERNAME": "test-user", "ACR_PASSWORD": "test-password", "ACR_REGISTRY": "test.example", "ACR_NAMESPACE": "test-ns"}
        with patch.dict("os.environ", secrets), patch("subprocess.run") as run:
            run.return_value = subprocess.CompletedProcess([], 0, b"", b"")
            registry = Registry(pathlib.Path("/tmp/auth.json"), secrets)
            registry.login()
            arguments, options = run.call_args
            self.assertNotIn("test-password", arguments[0])
            self.assertEqual(options["input"], b"test-password")
            self.assertTrue(set(secrets).isdisjoint(options["env"]))
