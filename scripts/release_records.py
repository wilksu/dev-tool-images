#!/usr/bin/env python3
"""Owned release identities; ACR addresses are derived exclusively from manifests."""

import json
import re

from image_config import RUNNERS, load_catalog
from mirror_acr import Image, manifest_digest

SHA = re.compile(r"[0-9a-f]{40}")
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
FIELDS = {"schema", "kind", "repository", "image", "revision", "release_tag", "source_run_id", "source", "platforms"}
LEGACY_FIELDS = {"target", "copy_mode", "acr_digest", "acr_manifest"}


def validate_record(record: dict, catalog: dict | None = None) -> dict:
    catalog = catalog or load_catalog()
    if not isinstance(record, dict) or type(record.get("schema")) is not int:
        raise ValueError("invalid release record shape")
    # Completed v1 assets remain immutable. Their old ACR mapping fields are
    # accepted as historical metadata, but never used for delivery.
    expected = FIELDS | LEGACY_FIELDS if record["schema"] == 1 else FIELDS
    if record["schema"] not in {1, 2} or set(record) != expected:
        raise ValueError("invalid release record shape")
    if any(not isinstance(record[key], str) for key in
           ("kind", "repository", "image", "revision", "release_tag", "source")):
        raise ValueError("release identity fields must be strings")
    if record["repository"] != catalog["source_repository"] or record["image"] not in catalog["images"]:
        raise ValueError("release record belongs to an unknown repository or image")
    name, revision = record["image"], record["revision"]
    prefix = catalog["images"][name]["registry"] + "@"
    if not record["source"].startswith(prefix) or not DIGEST.fullmatch(record["source"][len(prefix):]):
        raise ValueError("release source must be a pinned owned GHCR image")
    platforms = record["platforms"]
    if (not isinstance(platforms, list) or not platforms or any(not isinstance(p, str) for p in platforms)
            or len(platforms) != len(set(platforms)) or any(p not in RUNNERS for p in platforms)):
        raise ValueError("invalid release platforms")
    if (record["kind"] != "published" or not SHA.fullmatch(revision)
            or record["release_tag"] != f"{name}/rev-{revision}"
            or type(record["source_run_id"]) is not int or record["source_run_id"] <= 0):
        raise ValueError("invalid published release identity")
    return record


def make_record(image: str, revision: str, digest: str, raw: bytes, run_id: int, catalog: dict | None = None) -> dict:
    catalog = catalog or load_catalog()
    if manifest_digest(raw) != digest:
        raise ValueError("source root digest mismatch")
    return validate_record({
        "schema": 2, "kind": "published", "repository": catalog["source_repository"], "image": image,
        "revision": revision, "release_tag": f"{image}/rev-{revision}", "source_run_id": run_id,
        "source": f"{catalog['images'][image]['registry']}@{digest}", "platforms": catalog["images"][image]["platforms"],
    }, catalog)


def to_request(record: dict) -> Image:
    validate_record(record)
    return Image(record["source"])
