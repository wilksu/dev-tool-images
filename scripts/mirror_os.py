#!/usr/bin/env python3
"""Mirror signed OS images (e.g. bazzite-dx) to a dedicated ACR repository.

Preserves original manifest digests and legacy cosign `.sig` attachment tags,
verifies upstream and destination signatures against the pinned official public
key, and only advances the mutable destination tag after ACR verification passes.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import pathlib
import random
import re
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime, timezone

ROOT = pathlib.Path(__file__).resolve().parents[1]
DEFAULT_SOURCE = "ghcr.io/ublue-os/bazzite-dx:stable"
DEFAULT_TARGET_REPO = "bazzite-dx"
DEFAULT_KEY = ROOT / "mirrors/os/ublue-os.pub"
SECRET_NAMES = ("ACR_REGISTRY", "ACR_NAMESPACE", "ACR_USERNAME", "ACR_PASSWORD")
PROCESS_SECRET_NAMES = (*SECRET_NAMES, "GH_TOKEN", "GITHUB_TOKEN", "GHCR_TOKEN")
REPOSITORY = r"[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*"
TAG = r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}"
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
SOURCE_PATTERN = re.compile(
    rf"[a-z0-9]+(?:[.-][a-z0-9]+)*(?::[0-9]+)?/(?:{REPOSITORY}/)*{REPOSITORY}:{TAG}"
)
TRANSIENT_ERRORS = (
    "toomanyrequests", "too many requests", "rate limit", "ratelimit",
    "timeout", "timed out", "connection reset", "connection refused",
    "unexpected eof", "temporary failure", "tls handshake", "network is unreachable",
    "500 internal", "502 bad gateway", "503 service", "504 gateway",
    "status code 500", "status code 502", "status code 503", "status code 504",
)


@dataclass(frozen=True)
class SourceImage:
    reference: str

    def __post_init__(self) -> None:
        if not SOURCE_PATTERN.fullmatch(self.reference):
            raise ValueError("source must be a fully qualified image reference with an explicit tag")

    @property
    def repository(self) -> str:
        return self.reference.rsplit(":", 1)[0]

    @property
    def tag(self) -> str:
        return self.reference.rsplit(":", 1)[1]


def manifest_digest(raw: bytes) -> str:
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def signature_tag(digest: str) -> str:
    if not DIGEST.fullmatch(digest):
        raise ValueError("invalid sha256 manifest digest")
    return digest.replace(":", "-", 1) + ".sig"


def transient_error(error: str) -> bool:
    lowered = error.lower()
    return bool(re.search(r"\b429\b", lowered)) or any(marker in lowered for marker in TRANSIENT_ERRORS)


def credentials() -> dict[str, str]:
    values = {name: os.environ.get(name, "") for name in SECRET_NAMES}
    if missing := [name for name, value in values.items() if not value]:
        raise ValueError("missing GitHub Actions Secrets: " + ", ".join(missing))
    if not re.fullmatch(r"[a-z0-9]+(?:[.-][a-z0-9]+)*(?::[0-9]+)?", values["ACR_REGISTRY"]):
        raise ValueError("ACR_REGISTRY must be a hostname without https:// or a path")
    if not re.fullmatch(REPOSITORY, values["ACR_NAMESPACE"]):
        raise ValueError("ACR_NAMESPACE must contain only the namespace name")
    return values


def validate_target_repo(name: str) -> str:
    if not re.fullmatch(REPOSITORY, name):
        raise ValueError("target repository name must be a single valid repository segment")
    return name


def append_summary(text: str) -> None:
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a", encoding="utf-8") as output:
            output.write(text)


class Tools:
    def __init__(self, docker_config_dir: pathlib.Path, secrets: dict[str, str], key_path: pathlib.Path):
        self.docker_config_dir = docker_config_dir
        self.authfile = docker_config_dir / "config.json"
        self.secrets = secrets
        self.key_path = key_path
        # Credentials are passed only via stdin to skopeo login, never via process env.
        self.env = {key: value for key, value in os.environ.items() if key not in PROCESS_SECRET_NAMES}
        self.env["DOCKER_CONFIG"] = str(docker_config_dir)

    def redact(self, text: str) -> str:
        for value in sorted(set(self.secrets.values()), key=len, reverse=True):
            if value:
                text = text.replace(value, "***")
        return text

    def run(
        self,
        command: list[str],
        *,
        password: str | None = None,
        timeout: int = 180,
        attempts: int = 4,
    ) -> subprocess.CompletedProcess:
        for attempt in range(attempts):
            try:
                result = subprocess.run(
                    command,
                    input=password.encode() if password is not None else None,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    env=self.env,
                    timeout=timeout,
                    check=False,
                )
                error = result.stderr.decode(errors="replace")
                if result.returncode == 0 or not transient_error(error) or attempt == attempts - 1:
                    return result
            except subprocess.TimeoutExpired:
                if attempt == attempts - 1:
                    raise RuntimeError(f"{command[0]} timed out after {attempts} attempts") from None
            delay = min(5 * 2 ** attempt, 40) + random.uniform(0, 2)
            print(f"Temporary failure running {command[0]}; retry {attempt + 2}/{attempts} in {delay:.1f}s", flush=True)
            time.sleep(delay)
        raise RuntimeError(f"{command[0]} failed after {attempts} attempts")

    def require_success(self, result: subprocess.CompletedProcess, action: str) -> None:
        if result.returncode:
            error = result.stderr.decode(errors="replace").strip()
            raise RuntimeError(f"{action} failed: {self.redact(error) or 'unknown error'}")

    def login(self) -> None:
        result = self.run(
            [
                "skopeo", "login", "--authfile", str(self.authfile),
                "--username", self.secrets["ACR_USERNAME"], "--password-stdin",
                self.secrets["ACR_REGISTRY"],
            ],
            password=self.secrets["ACR_PASSWORD"],
            attempts=3,
        )
        self.require_success(result, "ACR login")

    def inspect_digest(self, reference: str, *, destination: bool = False) -> str | None:
        auth = ["--authfile", str(self.authfile)] if destination else ["--no-creds"]
        result = self.run(
            ["skopeo", "inspect", "--raw", "--retry-times", "3", *auth, f"docker://{reference}"],
            timeout=180,
        )
        if result.returncode:
            error = result.stderr.decode(errors="replace").lower()
            if destination and any(
                marker in error for marker in ("manifest unknown", "manifest_unknown", "name unknown", "name_unknown")
            ):
                return None
            self.require_success(result, f"inspect {reference}")
        return manifest_digest(result.stdout)

    def verify_signature(self, reference: str) -> bool:
        result = self.run(
            [
                "cosign", "verify",
                "--key", str(self.key_path),
                "--new-bundle-format=false",
                reference,
            ],
            timeout=180,
            attempts=3,
        )
        if result.returncode:
            detail = self.redact(result.stderr.decode(errors="replace").strip())
            if detail:
                print(f"cosign verify failed for {reference}: {detail}", flush=True)
        return result.returncode == 0

    def copy_digest_and_signature(self, source_digest_ref: str, dest_tag_ref: str) -> None:
        # Copy the tiny legacy `.sig` tag first and the image manifest second
        # using skopeo --preserve-digests (same transport used by mirror_acr.py).
        # This avoids cosign's deprecated parallel copy, keeps exact digests and
        # mediaTypes, and fails fast before transferring GBs if ACR rejects .sig.
        src_repo, src_digest = source_digest_ref.split("@", 1)
        dest_repo = dest_tag_ref.rsplit(":", 1)[0]
        sig_tag = signature_tag(src_digest)
        content_tag = src_digest.replace(":", "-", 1)

        print(f"Step 1/2: copying signature tag {sig_tag}", flush=True)
        sig_result = self.run(
            [
                "skopeo", "copy", "--preserve-digests", "--retry-times", "3",
                "--src-no-creds",
                "--dest-authfile", str(self.authfile),
                f"docker://{src_repo}:{sig_tag}",
                f"docker://{dest_repo}:{sig_tag}",
            ],
            timeout=300,
            attempts=3,
        )
        self.require_success(sig_result, f"copy signature tag {sig_tag}")
        print(f"Signature tag {sig_tag} copied", flush=True)

        print(f"Step 2/2: copying image manifest {content_tag}", flush=True)
        img_result = self.run(
            [
                "skopeo", "copy", "--all", "--preserve-digests", "--retry-times", "3",
                "--src-no-creds",
                "--dest-authfile", str(self.authfile),
                f"docker://{source_digest_ref}",
                f"docker://{dest_repo}:{content_tag}",
            ],
            timeout=2500,
            attempts=2,
        )
        self.require_success(img_result, f"copy image manifest {content_tag}")
        print(f"Image manifest {content_tag} copied", flush=True)

    def promote_tag(self, dest_digest_ref: str, dest_tag_ref: str) -> None:
        # Promote within the same ACR repository after verification passes so
        # layers are already present and the mutable tag moves only once verified.
        result = self.run(
            [
                "skopeo", "copy", "--all", "--preserve-digests", "--retry-times", "3",
                "--src-authfile", str(self.authfile),
                "--dest-authfile", str(self.authfile),
                f"docker://{dest_digest_ref}",
                f"docker://{dest_tag_ref}",
            ],
            timeout=300,
            attempts=3,
        )
        self.require_success(result, "promote destination tag")


def sync_os_image(
    source: SourceImage,
    dest_repo: str,
    dest_tag: str,
    tools: Tools,
    *,
    check_only: bool = False,
) -> dict[str, str]:
    src_digest = tools.inspect_digest(source.reference)
    if src_digest is None:
        raise RuntimeError(f"upstream image not found: {source.reference}")
    src_digest_ref = f"{source.repository}@{src_digest}"
    dest_tag_ref = f"{dest_repo}:{dest_tag}"
    dest_digest_ref = f"{dest_repo}@{src_digest}"
    sig_tag = signature_tag(src_digest)
    dest_sig_ref = f"{dest_repo}:{sig_tag}"

    print(f"Upstream {source.reference} -> {src_digest}", flush=True)
    if not tools.verify_signature(src_digest_ref):
        raise RuntimeError(f"upstream signature verification failed for {src_digest_ref}")
    print("Upstream signature verified", flush=True)

    dest_digest = tools.inspect_digest(dest_tag_ref, destination=True)
    dest_sig_digest = tools.inspect_digest(dest_sig_ref, destination=True)
    tag_matches = dest_digest == src_digest
    sig_present = dest_sig_digest is not None

    if tag_matches and sig_present and tools.verify_signature(dest_digest_ref):
        status = "present" if check_only else "unchanged"
        print(f"Destination {dest_tag_ref} already matches {src_digest} with valid signature ({status})", flush=True)
        return {"source": source.reference, "digest": src_digest, "sig_tag": sig_tag, "status": status}

    if check_only:
        if dest_digest is None:
            status = "missing"
        elif not tag_matches:
            status = "outdated"
        else:
            status = "signature_missing_or_invalid"
        print(f"Check-only result for {dest_tag_ref}: {status} (dest={dest_digest}, sig_present={sig_present})", flush=True)
        return {"source": source.reference, "digest": src_digest, "sig_tag": sig_tag, "status": status}

    print(f"Copying {src_digest_ref} and its legacy signature tag ({sig_tag}) to {dest_repo}", flush=True)
    tools.copy_digest_and_signature(src_digest_ref, dest_tag_ref)

    if not tools.verify_signature(dest_digest_ref):
        raise RuntimeError(f"ACR signature verification failed for {dest_digest_ref}; {dest_tag_ref} was NOT updated")
    print("ACR signature verified", flush=True)

    if not tag_matches:
        print(f"Promoting {dest_tag_ref} -> {src_digest}", flush=True)
        tools.promote_tag(dest_digest_ref, dest_tag_ref)
        promoted = tools.inspect_digest(dest_tag_ref, destination=True)
        if promoted != src_digest:
            raise RuntimeError(f"promoted tag {dest_tag_ref} digest mismatch: got {promoted}, expected {src_digest}")

    return {"source": source.reference, "digest": src_digest, "sig_tag": sig_tag, "status": "synced"}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", default=os.environ.get("OS_SOURCE_IMAGE", DEFAULT_SOURCE))
    parser.add_argument("--target-repo", default=os.environ.get("OS_TARGET_REPO", DEFAULT_TARGET_REPO))
    parser.add_argument("--key", type=pathlib.Path, default=DEFAULT_KEY)
    parser.add_argument("--check-only", action="store_true", default=os.environ.get("OS_CHECK_ONLY") == "true")
    args = parser.parse_args()

    source = SourceImage(args.source)
    target_repo = validate_target_repo(args.target_repo)
    if not args.key.is_file():
        raise ValueError(f"missing public key file: {args.key}")

    secrets = credentials()
    dest_repo = f"{secrets['ACR_REGISTRY']}/{secrets['ACR_NAMESPACE']}/{target_repo}"

    with tempfile.TemporaryDirectory(prefix="acr-os-auth-") as tmpdir:
        tools = Tools(pathlib.Path(tmpdir), secrets, args.key)
        tools.login()
        result = sync_os_image(source, dest_repo, source.tag, tools, check_only=args.check_only)

    append_summary(
        f"## ACR OS image {'status' if args.check_only else 'sync'}\n\n"
        f"Checked at {datetime.now(timezone.utc).isoformat(timespec='seconds')}.\n\n"
        "| Source | Target | Digest | Signature tag | Result |\n"
        "| --- | --- | --- | --- | --- |\n"
        f"| `{result['source']}` | `{target_repo}:{source.tag}` | `{result['digest']}` | `{result['sig_tag']}` | {result['status']} |\n"
    )
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValueError, RuntimeError, OSError) as error:
        message = str(error)
        for name in PROCESS_SECRET_NAMES:
            if value := os.environ.get(name):
                message = message.replace(value, "***")
        print(f"OS image sync failed: {message}", file=sys.stderr)
        sys.exit(1)
