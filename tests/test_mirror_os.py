"""Unit tests for signed OS image mirroring to ACR."""

import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from mirror_os import (
    SourceImage,
    Tools,
    credentials,
    signature_tag,
    sync_os_image,
    validate_target_repo,
)

DIGEST_A = "sha256:" + "a" * 64
DIGEST_B = "sha256:" + "b" * 64
SIG_TAG_A = "sha256-" + "a" * 64 + ".sig"
SRC = SourceImage("ghcr.io/ublue-os/bazzite-dx:stable")
DEST_REPO = "registry.example/ns/bazzite-dx"


class FakeTools:
    def __init__(self, *, src_digest=DIGEST_A, src_sig_ok=True, dest_digest=None, dest_sig=None, dest_sig_ok=True):
        self.src_digest = src_digest
        self.src_sig_ok = src_sig_ok
        self.dest_digest = dest_digest
        self.dest_sig = dest_sig
        self.dest_sig_ok = dest_sig_ok
        self.events = []

    def inspect_digest(self, reference, *, destination=False):
        self.events.append(("inspect", reference, destination))
        if not destination:
            return self.src_digest
        if reference.endswith(".sig"):
            return self.dest_sig
        return self.dest_digest

    def verify_signature(self, reference):
        self.events.append(("verify", reference))
        if reference.startswith("ghcr.io/"):
            return self.src_sig_ok
        return self.dest_sig_ok

    def copy_digest_and_signature(self, source_digest_ref, dest_tag_ref):
        self.events.append(("copy", source_digest_ref, dest_tag_ref))
        self.dest_sig = DIGEST_B

    def promote_tag(self, dest_digest_ref, dest_tag_ref):
        self.events.append(("promote", dest_digest_ref, dest_tag_ref))
        self.dest_digest = self.src_digest


class MirrorOsTests(unittest.TestCase):
    def test_source_and_signature_tag_validation(self):
        self.assertEqual(SRC.repository, "ghcr.io/ublue-os/bazzite-dx")
        self.assertEqual(SRC.tag, "stable")
        self.assertEqual(signature_tag(DIGEST_A), SIG_TAG_A)
        for bad in ("bazzite-dx:stable", "ghcr.io/ublue-os/bazzite-dx", "ghcr.io/ublue-os/bazzite-dx@" + DIGEST_A):
            with self.assertRaises(ValueError):
                SourceImage(bad)
        with self.assertRaises(ValueError):
            signature_tag("sha256:bad")
        self.assertEqual(validate_target_repo("bazzite-dx"), "bazzite-dx")
        with self.assertRaises(ValueError):
            validate_target_repo("ns/bazzite-dx")

    def test_unchanged_destination_skips_copy_and_promote(self):
        tools = FakeTools(dest_digest=DIGEST_A, dest_sig=DIGEST_B, dest_sig_ok=True)
        result = sync_os_image(SRC, DEST_REPO, "stable", tools)
        self.assertEqual(result["status"], "unchanged")
        self.assertFalse(any(e[0] in {"copy", "promote"} for e in tools.events))

    def test_check_only_never_writes(self):
        missing = FakeTools(dest_digest=None, dest_sig=None)
        self.assertEqual(sync_os_image(SRC, DEST_REPO, "stable", missing, check_only=True)["status"], "missing")
        self.assertFalse(any(e[0] in {"copy", "promote"} for e in missing.events))

        outdated = FakeTools(dest_digest=DIGEST_B, dest_sig=None)
        self.assertEqual(sync_os_image(SRC, DEST_REPO, "stable", outdated, check_only=True)["status"], "outdated")
        self.assertFalse(any(e[0] in {"copy", "promote"} for e in outdated.events))

        bad_sig = FakeTools(dest_digest=DIGEST_A, dest_sig=DIGEST_B, dest_sig_ok=False)
        self.assertEqual(
            sync_os_image(SRC, DEST_REPO, "stable", bad_sig, check_only=True)["status"],
            "signature_missing_or_invalid",
        )
        self.assertFalse(any(e[0] in {"copy", "promote"} for e in bad_sig.events))

        present = FakeTools(dest_digest=DIGEST_A, dest_sig=DIGEST_B, dest_sig_ok=True)
        self.assertEqual(sync_os_image(SRC, DEST_REPO, "stable", present, check_only=True)["status"], "present")
        self.assertFalse(any(e[0] in {"copy", "promote"} for e in present.events))

    def test_sync_verifies_upstream_then_copies_then_verifies_acr_then_promotes(self):
        tools = FakeTools(dest_digest=DIGEST_B, dest_sig=None, dest_sig_ok=True)
        result = sync_os_image(SRC, DEST_REPO, "stable", tools)
        self.assertEqual(result["status"], "synced")
        self.assertEqual(result["digest"], DIGEST_A)
        self.assertEqual(result["sig_tag"], SIG_TAG_A)
        order = [event[0] for event in tools.events]
        self.assertEqual(order, ["inspect", "verify", "inspect", "inspect", "copy", "verify", "promote", "inspect"])
        self.assertEqual(
            tools.events[4],
            ("copy", f"ghcr.io/ublue-os/bazzite-dx@{DIGEST_A}", f"{DEST_REPO}:stable"),
        )
        self.assertEqual(
            tools.events[6],
            ("promote", f"{DEST_REPO}@{DIGEST_A}", f"{DEST_REPO}:stable"),
        )

    def test_upstream_signature_failure_aborts_before_copy(self):
        tools = FakeTools(src_sig_ok=False)
        with self.assertRaisesRegex(RuntimeError, "upstream signature verification failed"):
            sync_os_image(SRC, DEST_REPO, "stable", tools)
        self.assertFalse(any(e[0] in {"copy", "promote"} for e in tools.events))

    def test_acr_signature_failure_does_not_promote_mutable_tag(self):
        tools = FakeTools(dest_digest=DIGEST_B, dest_sig=None, dest_sig_ok=False)
        with self.assertRaisesRegex(RuntimeError, "ACR signature verification failed"):
            sync_os_image(SRC, DEST_REPO, "stable", tools)
        self.assertTrue(any(e[0] == "copy" for e in tools.events))
        self.assertFalse(any(e[0] == "promote" for e in tools.events))

    def test_missing_signature_on_matching_tag_repairs_without_repromoting(self):
        tools = FakeTools(dest_digest=DIGEST_A, dest_sig=None, dest_sig_ok=True)
        result = sync_os_image(SRC, DEST_REPO, "stable", tools)
        self.assertEqual(result["status"], "synced")
        self.assertTrue(any(e[0] == "copy" for e in tools.events))
        self.assertFalse(any(e[0] == "promote" for e in tools.events))

    def test_credentials_and_isolated_subprocess_env(self):
        secrets = {
            "ACR_REGISTRY": "registry.cn-hangzhou.aliyuncs.com",
            "ACR_NAMESPACE": "my-ns",
            "ACR_USERNAME": "user",
            "ACR_PASSWORD": "super-secret-password",
        }
        with patch.dict("os.environ", secrets, clear=True):
            self.assertEqual(credentials(), secrets)
            with tempfile.TemporaryDirectory() as tmp:
                tools = Tools(pathlib.Path(tmp), secrets, ROOT / "mirrors/os/ublue-os.pub")
                with patch("subprocess.run", return_value=subprocess.CompletedProcess([], 0, b"", b"")) as run:
                    tools.login()
                    args, kwargs = run.call_args
                    self.assertNotIn("super-secret-password", args[0])
                    self.assertEqual(kwargs["input"], b"super-secret-password")
                    self.assertTrue(set(secrets).isdisjoint(kwargs["env"]))
                    self.assertEqual(kwargs["env"]["DOCKER_CONFIG"], tmp)
                self.assertNotIn("super-secret-password", tools.redact("err super-secret-password"))

    def test_inspect_treats_only_not_found_as_missing_on_destination(self):
        with tempfile.TemporaryDirectory() as tmp:
            tools = Tools(pathlib.Path(tmp), {"ACR_PASSWORD": "pw"}, ROOT / "mirrors/os/ublue-os.pub")
            tools.run = Mock(return_value=subprocess.CompletedProcess([], 1, b"", b"manifest unknown"))
            self.assertIsNone(tools.inspect_digest(f"{DEST_REPO}:stable", destination=True))
            with self.assertRaises(RuntimeError):
                tools.inspect_digest(SRC.reference, destination=False)
            tools.run = Mock(return_value=subprocess.CompletedProcess([], 1, b"", b"unauthorized: pw"))
            with self.assertRaises(RuntimeError) as caught:
                tools.inspect_digest(f"{DEST_REPO}:stable", destination=True)
            self.assertNotIn("pw", str(caught.exception))

    def test_workflow_isolation_and_least_privilege(self):
        workflow = yaml.safe_load((ROOT / ".github/workflows/mirror-os.yml").read_text(encoding="utf-8"))
        # PyYAML parses bare `on` as boolean True.
        triggers = workflow.get("on", workflow.get(True))
        self.assertNotIn("pull_request", triggers)
        self.assertNotIn("push", triggers)
        self.assertEqual(workflow["permissions"], {"contents": "read"})
        sync = workflow["jobs"]["sync"]
        self.assertEqual(sync["concurrency"]["queue"], "max")
        self.assertFalse(sync["concurrency"]["cancel-in-progress"])
        self.assertIn("acr-os-delivery", sync["concurrency"]["group"])
        self.assertIn("github.ref == 'refs/heads/master'", sync["if"])
        checkout = next(step for step in sync["steps"] if step.get("uses", "").startswith("actions/checkout@"))
        self.assertFalse(checkout["with"]["persist-credentials"])


if __name__ == "__main__":
    unittest.main()
