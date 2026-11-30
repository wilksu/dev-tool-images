#!/usr/bin/env python3
"""Mirror public image tags or pinned digests to ACR using remote sync state."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import pathlib
import re
import random
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor
from threading import Lock

from registry_http import RegistryHTTP, RegistryHTTPError


ROOT = pathlib.Path(__file__).resolve().parents[1]
SECRET_NAMES = ("ACR_REGISTRY", "ACR_NAMESPACE", "ACR_USERNAME", "ACR_PASSWORD")
PROCESS_SECRET_NAMES = (*SECRET_NAMES, "GH_TOKEN", "GITHUB_TOKEN", "GHCR_TOKEN")
REPOSITORY = r"[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*"
TAG = r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}"
SOURCE = re.compile(rf"[a-z0-9]+(?:[.-][a-z0-9]+)*(?::[0-9]+)?/(?:{REPOSITORY}/)*{REPOSITORY}(?::{TAG}(?:@sha256:[0-9a-f]{{64}})?|@sha256:[0-9a-f]{{64}})")
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
MIRROR_REPOSITORY = "mirror"
TRANSIENT_ERRORS = (
    "toomanyrequests", "too many requests", "rate limit", "ratelimit",
    "timeout", "timed out", "connection reset", "connection refused",
    "unexpected eof", "temporary failure", "tls handshake", "network is unreachable",
    "500 internal", "502 bad gateway", "503 service", "504 gateway",
    "status code 500", "status code 502", "status code 503", "status code 504",
)


@dataclass(frozen=True)
class Image:
    source: str

    def __post_init__(self):
        if not isinstance(self.source, str) or not SOURCE.fullmatch(self.source):
            raise ValueError("expected a fully qualified image tag or sha256 digest")

    @property
    def repository(self) -> str:
        name = self.source.split("@", 1)[0]
        return name.rsplit(":", 1)[0] if ":" in name.rsplit("/", 1)[-1] else name

    @property
    def pull_reference(self) -> str:
        return f"{self.repository}@{self.source.split('@', 1)[1]}" if "@" in self.source else self.source


def read_images(path: pathlib.Path) -> list[Image]:
    images = []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        fields = line.partition("#")[0].split()
        if not fields:
            continue
        if len(fields) != 1:
            raise ValueError(f"{path.name}:{number}: expected one source reference; target mappings are unsupported")
        images.append(Image(fields[0]))
    if not images:
        raise ValueError("image list is empty")
    return list(dict.fromkeys(images))


def manifest_digest(raw: bytes) -> str:
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def content_tag(digest: str) -> str:
    if not isinstance(digest, str) or not DIGEST.fullmatch(digest):
        raise ValueError("invalid manifest digest")
    return digest.replace(":", "-", 1)


class ManifestRejected(RuntimeError):
    """The destination explicitly refused a manifest, not its credentials or transport."""


def rate_limited(error: str) -> bool:
    return bool(re.search(r"\b429\b", error)) or any(
        marker in error for marker in ("toomanyrequests", "too many requests", "rate limit", "ratelimit"))


def transient_error(error: str) -> bool:
    return rate_limited(error) or any(marker in error for marker in TRANSIENT_ERRORS)


def destination_manifest_rejected(error: str) -> bool:
    error = error.lower()
    if ("writing manifest" not in error
            or transient_error(error) or "unauthorized" in error or "authentication" in error):
        return False
    # ACR uses DENIED for this explicit media-type rejection as well as for
    # access control. Only the specific manifest-class response is compatible
    # fallback; a generic DENIED must still fail delivery.
    if "denied" in error and "unknown manifest class" not in error:
        return False
    return any(marker in error for marker in (
        "manifest invalid", "manifest_invalid", "manifest unknown", "manifest_unknown",
        "unsupported", "unknown manifest class", "400 bad request", "status code 400",
        "405 method not allowed", "415 unsupported",
    ))


class Registry:
    def __init__(self, authfile: pathlib.Path, secrets: dict[str, str], *, read_only: bool = False):
        self.authfile = authfile
        self.secrets = secrets
        self.manifests: dict[str, bytes] = {}
        self.use_dockerhub_cache = False
        self.metadata = RegistryHTTP(secrets, read_only=read_only) if all(secrets.get(name) for name in SECRET_NAMES) else None
        # Credentials are passed only to login, never inherited by copy/inspect.
        self.environment = {key: value for key, value in os.environ.items() if key not in PROCESS_SECRET_NAMES}

    def redact(self, text: str) -> str:
        for value in sorted(set(self.secrets.values()), key=len, reverse=True):
            if value:
                text = text.replace(value, "***")
        return text

    def run(self, *arguments: str, password: str | None = None, timeout: int = 180) -> subprocess.CompletedProcess:
        command = list(arguments)
        # Only anonymous source reads by immutable digest may use the cache.
        # Never rewrite a destination, login, or a moving tag lookup.
        source_position = None
        if command[0] == "inspect" and "--no-creds" in command:
            source_position = len(command) - 1
        elif command[0] == "copy" and "--src-no-creds" in command:
            source_position = len(command) - 2
        source = command[source_position] if source_position is not None else ""
        cache_source = source.replace("docker://docker.io/", "docker://mirror.gcr.io/", 1)
        cache_eligible = source.startswith("docker://docker.io/") and bool(re.search(r"@sha256:[0-9a-f]{64}$", source))
        if cache_eligible and self.use_dockerhub_cache:
            command[source_position] = cache_source
        for attempt in range(4):
            try:
                result = subprocess.run(
                    ["skopeo", *command],
                    input=password.encode() if password is not None else None,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    env=self.environment,
                    timeout=timeout,
                    check=False,
                )
                error = result.stderr.decode(errors="replace").lower()
                source_throttled = command[0] == "inspect" or "pull rate limit" in error or "initializing source" in error
                if (result.returncode and source_throttled and cache_eligible and not self.use_dockerhub_cache and attempt < 3
                        and rate_limited(error)):
                    self.use_dockerhub_cache = True
                    command[source_position] = cache_source
                    print("Docker Hub source rate limit; retrying the same digest through mirror.gcr.io", flush=True)
                    continue
                if result.returncode == 0 or not transient_error(error) or attempt == 3:
                    return result
            except subprocess.TimeoutExpired:
                if attempt == 3:
                    raise RuntimeError("registry operation timed out after 4 attempts; rerun to resume") from None
            delay = min(5 * 2 ** attempt, 40) + random.uniform(0, 2)
            print(f"Temporary registry failure; retry {attempt + 2}/4 in {delay:.1f}s", flush=True)
            time.sleep(delay)

    def require_success(self, result: subprocess.CompletedProcess) -> None:
        if result.returncode:
            error = result.stderr.decode(errors="replace").strip()
            raise RuntimeError(self.redact(error) or "registry operation failed")

    def login(self, *, hostname: str | None = None, username: str | None = None, password: str | None = None) -> None:
        result = self.run(
            "login", "--authfile", str(self.authfile),
            "--username", username if username is not None else self.secrets["ACR_USERNAME"], "--password-stdin",
            hostname if hostname is not None else self.secrets["ACR_REGISTRY"],
            password=password if password is not None else self.secrets["ACR_PASSWORD"],
        )
        self.require_success(result)

    def inspect(self, reference: str, *, destination: bool = False) -> str | None:
        if destination and self.metadata is not None:
            raw = self.metadata.inspect(reference)
            if raw is None:
                return None
            self.manifests[reference] = raw
            return manifest_digest(raw)
        authentication = ["--authfile", str(self.authfile)] if destination else ["--no-creds"]
        result = self.run("inspect", "--raw", "--retry-times", "3", *authentication, f"docker://{reference}")
        if result.returncode:
            error = result.stderr.decode(errors="replace").lower()
            # Authentication, throttling and network errors must fail, not masquerade as an absent image.
            if destination and any(marker in error for marker in ("manifest unknown", "manifest_unknown", "name unknown", "name_unknown")):
                return None
            self.require_success(result)
        if not destination:
            if "@sha256:" in reference and manifest_digest(result.stdout) != reference.split("@", 1)[1]:
                raise RuntimeError("source manifest digest does not match the pinned digest")
        self.manifests[reference] = result.stdout
        return manifest_digest(result.stdout) if destination else manifest_digest(result.stdout)

    def copy(self, source: str, destination: str) -> None:
        result = self.run(
            "copy", "--all", "--preserve-digests", "--retry-times", "3",
            "--src-no-creds", "--dest-authfile", str(self.authfile),
            f"docker://{source}", f"docker://{destination}", timeout=600,
        )
        self.require_copy_success(result)

    def require_copy_success(self, result: subprocess.CompletedProcess) -> None:
        error = result.stderr.decode(errors="replace")
        if result.returncode and destination_manifest_rejected(error):
            raise ManifestRejected(self.redact(error.strip()))
        self.require_success(result)

    def copy_index(self, raw: bytes, destination: str) -> None:
        """Publish the ORIGINAL index bytes after all children have direct tags."""
        with tempfile.TemporaryDirectory(prefix="acr-index-") as directory:
            pathlib.Path(directory, "manifest.json").write_bytes(raw)
            result = self.run("copy", "--multi-arch", "index-only", "--preserve-digests",
                              "--retry-times", "3", "--dest-authfile", str(self.authfile),
                              f"dir:{directory}", f"docker://{destination}", timeout=600)
            self.require_copy_success(result)

    def tag_manifest(self, raw: bytes, destination: str) -> bool:
        if self.metadata is None:
            return False
        try:
            self.metadata.tag(raw, destination)
        except RegistryHTTPError as error:
            message = self.redact("writing manifest: " + str(error))
            if destination_manifest_rejected(message):
                raise ManifestRejected(message) from None
            raise RuntimeError(message) from None
        return True

    def platform(self, reference: str, *, destination: bool = False) -> dict:
        authentication = ["--authfile", str(self.authfile)] if destination else ["--no-creds"]
        result = self.run("inspect", "--config", "--retry-times", "3", *authentication, f"docker://{reference}")
        self.require_success(result)
        value = json.loads(result.stdout)
        return {key: value.get(key, "") for key in ("os", "architecture", "variant")}


@dataclass
class Manifest:
    digest: str
    raw: bytes | None
    clean: bool
    platform: dict
    children: list
    exists: bool = False


def excluded(descriptor: dict) -> bool:
    if not isinstance(descriptor, dict):
        raise ValueError("invalid manifest descriptor")
    platform = descriptor.get("platform") or {}
    annotations = descriptor.get("annotations") or {}
    if not isinstance(platform, dict) or not isinstance(annotations, dict):
        raise ValueError("invalid manifest platform or annotations")
    return (annotations.get("vnd.docker.reference.type") == "attestation-manifest"
            or platform.get("os") == "unknown" or platform.get("architecture") == "unknown"
            or descriptor.get("mediaType") == "application/vnd.oci.empty.v1+json"
            or bool(descriptor.get("artifactType")))


def resolve_graph(image: Image, destination: str, registry: Registry) -> Manifest:
    """Resolve metadata only; prefer an existing content tag during upstream outages."""
    root_digest = image.source.split("@", 1)[1] if "@" in image.source else registry.inspect(image.pull_reference)
    visited = []
    visited_lock = Lock()

    def visit(digest: str, descriptor: dict, depth: int = 0) -> Manifest:
        tag = content_tag(digest)
        with visited_lock:
            if depth > 8 or len(visited) >= 1000:
                raise ValueError("excessive manifest graph")
            visited.append(digest)
        platform = descriptor.get("platform") or {}
        auxiliary = excluded(descriptor)
        target = f"{destination}:{tag}"
        existing = registry.inspect(target, destination=True)
        if existing is not None and existing != digest:
            raise ValueError(f"content tag {tag} points to a different digest; refusing overwrite")
        reference = target if existing else f"{image.repository}@{digest}"
        if reference not in registry.manifests:
            registry.inspect(reference)
        raw = registry.manifests[reference]
        if manifest_digest(raw) != digest:
            raise ValueError("manifest content does not match its digest")
        value = json.loads(raw)
        if not isinstance(value, dict) or value.get("schemaVersion") != 2:
            raise ValueError("only OCI/Docker schema-2 manifests are supported")
        auxiliary = auxiliary or excluded(value) or bool(value.get("subject"))
        if "manifests" in value:
            if not isinstance(value["manifests"], list) or not value["manifests"]:
                raise ValueError("empty or invalid image index")
            if depth == 0:
                # Metadata only: at most four concurrent requests. The pool is
                # joined before the single Skopeo copy (six blob transfers).
                with ThreadPoolExecutor(max_workers=4) as pool:
                    children = list(pool.map(lambda child: visit(child["digest"], child, depth + 1), value["manifests"]))
            else:
                children = [visit(child["digest"], child, depth + 1) for child in value["manifests"]]
            return Manifest(digest, raw, not auxiliary and all(child.clean for child in children), platform, children, bool(existing))
        config = value.get("config") or {}
        if not isinstance(config, dict):
            raise ValueError("invalid image config descriptor")
        clean = (not auxiliary and config.get("mediaType") in {"application/vnd.oci.image.config.v1+json",
                                            "application/vnd.docker.container.image.v1+json"}
                 and isinstance(value.get("layers"), list))
        if clean and not platform:
            platform = registry.platform(reference, destination=bool(existing))
            clean = (platform.get("os") not in {None, "", "unknown"}
                     and platform.get("architecture") not in {None, "", "unknown"})
        return Manifest(digest, raw, clean, platform, [], bool(existing))

    return visit(root_digest, {})


def synchronize(image: Image, destination: str, registry: Registry, *, status_only: bool = False) -> list[dict]:
    started = time.monotonic()
    root = resolve_graph(image, destination, registry)
    nodes = {}
    def collect(node):
        for child in node.children:
            collect(child)
        nodes[node.digest] = node
    collect(root)
    if not any(node.clean and not node.children for node in nodes.values()):
        raise ValueError("source has no runnable manifests")
    print(f"Manifest graph checked: {len(nodes)} manifests; {time.monotonic() - started:.1f}s", flush=True)
    outer_accepted = root.exists
    outer_copied = False
    outer_rejected = False
    if root.children and not root.exists and not status_only:
        print(f"Trying complete original index mirror:{content_tag(root.digest)}", flush=True)
        try:
            copying = time.monotonic()
            registry.copy(f"{image.repository}@{root.digest}", f"{destination}:{content_tag(root.digest)}")
            if registry.inspect(f"{destination}:{content_tag(root.digest)}", destination=True) != root.digest:
                raise RuntimeError("destination digest does not match its content tag")
            outer_accepted = outer_copied = True
            print(f"Complete original index stored and verified; {time.monotonic() - copying:.1f}s", flush=True)
        except ManifestRejected as error:
            outer_rejected = True
            reason = registry.redact(str(error))
            print(f"ACR rejected original index: {reason}; retaining accepted child manifests", flush=True)
            append_summary(f"| `{image.source}` | `mirror:{content_tag(root.digest)}` | "
                           "destination manifest rejection; platform fallback |\n")
    results = []
    tagged = set()
    for node in nodes.values():
        tag = content_tag(node.digest)
        target = f"{destination}:{tag}"
        # resolve_graph already verified this tag. All writers share one lock;
        # avoid repeating the same authenticated metadata request here.
        existing = node.exists
        status = "present" if status_only and existing else "unchanged" if existing else "missing"
        if node is root and root.children:
            if outer_rejected:
                continue
            existing = outer_accepted
            status = "copied" if outer_copied else status
        if not status_only and node.children and not all(child.digest in tagged for child in node.children):
            if existing:
                raise RuntimeError("existing index has children without direct content tags")
            print(f"Omitting index mirror:{tag}: a child manifest was rejected", flush=True)
            continue
        if not existing and not status_only:
            print(f"Publishing content tag mirror:{tag}", flush=True)
            try:
                if outer_accepted and registry.tag_manifest(node.raw, target):
                    print("Tagged original manifest bytes only; no blob transfer", flush=True)
                elif node.children:
                    registry.copy_index(node.raw, target)
                else:
                    registry.copy(f"{image.repository}@{node.digest}", target)
            except ManifestRejected as error:
                # A failed full copy may have stored earlier attachments by
                # digest. Tag every accepted manifest, including attachments;
                # never leave successfully copied children untagged on purpose.
                if not outer_rejected or (node.clean and not node.children and node.platform.get("os") == "linux"):
                    raise
                print(f"ACR rejected child mirror:{tag}: {registry.redact(str(error))}", flush=True)
                continue
            if registry.inspect(target, destination=True) != node.digest:
                raise RuntimeError("destination digest does not match its content tag")
            status = "copied"
        if existing or status == "copied":
            tagged.add(node.digest)
        kind = "index" if node.children else "runtime" if node.clean else "attachment"
        result = {"digest": node.digest, "tag": tag, "status": status, "platform": node.platform, "kind": kind}
        results.append(result)
        print(f"mirror:{tag}: {status}", flush=True)
        append_summary(f"| `{image.source}` | `mirror:{tag}` | {status} |\n")
    if outer_rejected and not any(node.digest in tagged and node.clean and not node.children
                                  and node.platform.get("os") == "linux" for node in nodes.values()):
        raise RuntimeError("rejected index has no usable Linux platform fallback")
    return results


def append_summary(text: str) -> None:
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a", encoding="utf-8") as output:
            output.write(text)


def credentials() -> dict[str, str]:
    values = {name: os.environ.get(name, "") for name in SECRET_NAMES}
    if missing := [name for name, value in values.items() if not value]:
        raise ValueError("missing GitHub Actions Secrets: " + ", ".join(missing))
    if not re.fullmatch(r"[a-z0-9]+(?:[.-][a-z0-9]+)*(?::[0-9]+)?", values["ACR_REGISTRY"]):
        raise ValueError("ACR_REGISTRY must be a hostname without https:// or a path")
    if not re.fullmatch(REPOSITORY, values["ACR_NAMESPACE"]):
        raise ValueError("ACR_NAMESPACE must contain only the namespace name")
    return values


def run_requests(images: list[Image], *, status_only: bool = False, report_path: pathlib.Path | None = None) -> int:
    results = []
    images = list(dict.fromkeys(images))
    if images:
        secrets = credentials()
        destination = f"{secrets['ACR_REGISTRY']}/{secrets['ACR_NAMESPACE']}/{MIRROR_REPOSITORY}"
        append_summary(f"## ACR content-addressed {'status' if status_only else 'delivery'}\n\n"
                       f"Checked at {datetime.now(timezone.utc).isoformat(timespec='seconds')}.\n\n"
                       "| Source | Content tag | Result |\n| --- | --- | --- |\n")
        with tempfile.TemporaryDirectory(prefix="acr-auth-") as directory:
            registry = Registry(pathlib.Path(directory) / "auth.json", secrets, read_only=status_only)
            registry.login()
            for number, image in enumerate(images, 1):
                started = time.monotonic()
                print(f"[{number}/{len(images)}] Checking {image.source}", flush=True)
                try:
                    manifests = synchronize(image, destination, registry, status_only=status_only)
                    results.append({"source": image.source, "status": "ok", "manifests": manifests})
                except (RuntimeError, ValueError, KeyError, TypeError) as error:
                    print(f"{image.source}: FAILED: {registry.redact(str(error))}", file=sys.stderr, flush=True)
                    append_summary(f"| `{image.source}` | — | FAILED; see step log |\n")
                    results.append({"source": image.source, "status": "failed", "manifests": []})
                print(f"[{number}/{len(images)}] {results[-1]['status']}; "
                      f"{len(results[-1]['manifests'])} manifests; {time.monotonic() - started:.1f}s", flush=True)
                # Keep completed-source results even if a later transfer is
                # cancelled or times out. This file is diagnostic, never a
                # consumer lookup table.
                if report_path is not None:
                    report_path.write_text(json.dumps(results, indent=2) + "\n")
    if report_path is not None:
        report_path.write_text(json.dumps(results, indent=2) + "\n")
    return int(any(result["status"] == "failed" for result in results))


def select_images(images: list[Image], selection: str = "") -> list[Image]:
    if not selection:
        return list({image.pull_reference: image for image in images}.values())
    requested = {part.strip() for part in selection.split(",") if part.strip()}
    def keys(image):
        return {image.source, image.pull_reference, image.repository, image.repository.rsplit("/", 1)[-1]}
    known = set().union(*(keys(image) for image in images)) if images else set()
    if not requested or requested - known:
        raise ValueError("unknown or empty source selection")
    selected = [image for image in images if requested.intersection(keys(image))]
    return list({image.pull_reference: image for image in selected}.values())


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--list", type=pathlib.Path, default=ROOT / "mirrors/images.txt")
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--only", default=os.environ.get("MIRROR_IMAGES", ""))
    parser.add_argument("--status-only", action="store_true", default=os.environ.get("MIRROR_STATUS_ONLY") == "true")
    args = parser.parse_args()
    images = select_images(read_images(args.list), args.only)
    if args.check:
        print(f"Validated {len(images)} source references")
        return 0
    return run_requests(images, status_only=args.status_only)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValueError, RuntimeError, OSError) as error:
        message = str(error)
        for name in PROCESS_SECRET_NAMES:
            if value := os.environ.get(name):
                message = message.replace(value, "***")
        print(f"Synchronization failed: {message}", file=sys.stderr)
        sys.exit(1)
