# dev-tool-images

Public, reproducible development tool images used by Star-Ferry and other
consumers. This repository owns the source configuration and release process;
consumers accept immutable OCI digests instead of rebuilding these toolchains.

## Images

| Logical name | Purpose | Browser binaries |
| --- | --- | --- |
| `go-contract-tools` | Go, controller-gen, Buf, Protobuf/Python gRPC, OpenAPI, TypeScript, and Prettier tools | N/A |
| `playwright-client-tools` | Playwright client, Node types, and TypeScript for browserless test discovery and execution | No |
| `android-go-tools` | JDK, Go, Android SDK and NDK for Hermes APK builds; Linux amd64 host | N/A |

[`catalog/images.json`](catalog/images.json) is the internal authority for all
three tools, their own platform sets, build drivers, fixtures and change inputs.
Android keeps its [SDK configuration and tests](images/android-go-tools/README.md)
and supports only `linux/amd64`; Go and Playwright support both `linux/amd64`
and `linux/arm64`. All three use the same verification and release pipeline.
The compatible discovery API for existing Go and Playwright consumers remains
[`catalog/v1/images.json`](catalog/v1/images.json),
which also publishes the inventory pointers and their
[`inventory.schema.json`](catalog/v1/inventory.schema.json).
That v1 API is validated against a projection of the internal catalog. Its
existing two-image structure is unchanged. Go and Playwright entries point to
a schema-3 `image.json` with a schema-2 inventory. Each image file owns its base images,
constraints, npm lock location, verifier, and normalized
`inventory.components` array. Every directly selected runtime,
Go module, npm package, Alpine package, release binary, and source-built tool
has a machine-readable component ID, kind, package name, exact version, and
upstream source. Release binaries also expose per-platform URLs and checksums;
source-built tools expose the exact upstream revision. Component versions,
source revisions, and artifact checksums appear once in the inventory; build
arguments are projections generated from the adjacent `*_arg` names. README prose and
`THIRD_PARTY.md` are human projections, not machine interfaces.

For example, consumers and update automation can enumerate the Contract tools
without parsing a Dockerfile or Markdown:

```sh
jq '.inventory.components[] | {id, kind, package, version}' \
  images/go-contract-tools/image.json
```

The committed inventory intentionally covers direct inputs. Release-specific
transitive packages are authoritative in the published SBOM attestation.

## Identity model

The repository has these responsibilities:

1. The internal catalog owns tool discovery, platforms, change routing and
   release policy; the public v1 catalog preserves the existing consumer API.
2. `image.json` plus exact npm manifests own source/build configuration.
3. the published OCI manifest owns released binary identity, platform
   manifests, OCI labels, SBOM, and provenance;
4. each consumer lock owns the exact digest and source revision it has accepted.

The ACR delivery pipeline copies declared external dependencies and completed
tool releases. It does not build applications, choose dependency upgrades,
deploy containers or update consumer locks. Intermediate build stages and
project application images do not belong in the external mirror list.

Source revisions are the release identity. Git revision tags and OCI
`sha-<revision>` tags are discovery handles only. Runtime and CI consumers must
use a manifest digest:

```text
ghcr.io/wilksu/dev-tool-images/go-contract-tools@sha256:<digest>
ghcr.io/wilksu/dev-tool-images/playwright-client-tools@sha256:<digest>
```

The catalog stores no released digest: accepting a release is a consumer-owned
decision. Normal consumer CI must never resolve public `master` or a discovery
tag dynamically.

## Local development

Docker Buildx, Python 3.12+, Make, and the pinned `requirements-ci.txt` validators
are the host requirements. CI installs the Python validator only on the hosted
runner; this repository does not require host Go, Node, npm, or project Python
packages. Build and verify one image on the native platform with:

```sh
make build IMAGE=go-contract-tools
make verify IMAGE=go-contract-tools

make build IMAGE=playwright-client-tools
make verify IMAGE=playwright-client-tools

make build IMAGE=android-go-tools
make verify IMAGE=android-go-tools
```

Go and Playwright verification runs without network access, with a read-only root filesystem,
without Linux capabilities, and with `no-new-privileges`. The contract fixture
exercises controller-gen DeepCopy generation, Buf lint/generation, Go and Connect generators, the ES generator,
protoc Python/typing generation, the gRPC Python generator, both OpenAPI
generators, Go build/vet/lint, TypeScript, and Prettier formatting. The Playwright
fixture proves client loading, type checking, and test discovery without
installing or launching a browser.

Android verification first warms Gradle dependencies, then repeats APK builds,
unit tests and lint without networking and checks both APK ABIs and ownership.
Its CI also verifies component-layer reuse. Docker Buildx and Skopeo are required
for CI candidate verification; local `make check` requires Make, Python and the
pinned requirements. `make verify` uses Docker and, for Android, curl and unzip.

CI always runs contract and pipeline regression checks on pull requests and
`master`. [`scripts/change_plan.py`](scripts/change_plan.py) then selects builds:

| Changed input | Native runtime verification |
| --- | --- |
| One tool's source/configuration/fixture | Only that tool's declared platforms |
| Shared build or verification code / internal catalog | All tools |
| External mirror list, delivery/publish code, imported records, documentation | Contract and pipeline checks only |
| Manual CI, `images=all` or comma-separated tool names | Selected tools; no publication |

Android is included in pull-request verification. Deleted files and moves
between tool directories are included in routing. The stable **CI result** job
requires all selected checks to pass and also reports success when no build is
needed. Configure this check as the branch-protection requirement if desired.
Actions use exact commit SHAs; the shared Buildx daemon is pinned by digest.

## Releases

One Git tag releases exactly one image from the commit named in the tag:

```text
go-contract-tools/rev-<40-hex-source-revision>
playwright-client-tools/rev-<40-hex-source-revision>
android-go-tools/rev-<40-hex-source-revision>
```

The **Publish** workflow checks the catalog, exact commit, actual Git tag and
commit ancestry on `master`. Branch pushes never publish. Each platform is
built once on a native runner into an OCI archive with SBOM and max-mode
provenance. The fixture runs against that archive's runtime content; a receipt
is emitted only after successful verification. Publication verifies the complete
blob graph, receipts, platform coverage and source labels, combines those same
runtime manifests and proofs, and copies them to GHCR without rebuilding.
Only the `:sha-<revision>` discovery tag is written. GitHub build provenance and
an anonymous GHCR digest/platform check must also pass.

A generated schema-2 `release.json` asset on the matching GitHub Release records
only source identity: source digest, platforms, revision and source run. It
contains no ACR aliases, transformed indexes or consumer mapping. The workflow
saves it in a draft before writing the GHCR tag and completes it after publication
checks. Retrying reuses the verified candidate or existing GHCR content instead
of rebuilding a published identity. Candidate artifacts are retained for 90 days;
completed releases and ACR repairs use durable source records. Existing schema-1
release assets remain immutable; delivery ignores their obsolete mapping fields.

After **Publish** succeeds, a `workflow_run` event wakes **Mirror images to ACR**.
The listener uses default-branch code and reads only bounded JSON from that exact
successful canonical run. It checks the workflow, tag, revision, ancestry and
completed durable record before ACR login. It never executes notification code.
ACR failure leaves GHCR publication intact and can be retried independently.
This run artifact is internal transport; consumers never download it or consult
release records to calculate ACR addresses. No personal access token is needed.

The first publish of each GHCR package is a bootstrap operation. The OCI source
label links the package to this public repository, and the release must prove an
anonymous manifest read after publishing. If a package does not inherit public
visibility, an administrator must correct that through the package settings; the
workflow intentionally does not have or seek permission to change visibility.

## Content-addressed mirror in ACR

All delivery uses one repository:

```text
<ACR_REGISTRY>/<ACR_NAMESPACE>/mirror:sha256-<64 lowercase hex characters>
```

Every tag is exactly its original manifest's SHA256 with `:` replaced by `-`.
Each push preserves digests and checks the destination hash against the tag.
A hash tag containing different content is an error and is never overwritten.
There is no encoded source repository name, custom version alias, rewritten
index, or downstream snapshot lookup. Consumers derive the tag from an original
manifest digest and pull layers from ACR.

[`mirrors/images.txt`](mirrors/images.txt) has one public source reference per
line, with optional comments. It contains the original 48 dependency sources
and four historical tool-image sources; existing pinned digests are unchanged.
New owned releases enter automatically through Publish notifications and durable
release discovery, without hand-maintaining target mappings or tool versions in
this list. The old imported mapping archive has been removed.

```text
docker.io/library/redis:7.4-alpine@sha256:<64-hex-digest>
docker.io/library/nginx:1.30.4-alpine
ghcr.io/wilksu/dev-tool-images/go-contract-tools@sha256:<64-hex-digest>
```

A digest is authoritative even when preceded by a tag. A tag without a digest
tracks that exact tag; it never selects a newer version number. The current
snapshot also pins the previously requested `latest` references. Upgrades remain
explicit source-list edits. The MinIO exception continues to use the byte-identical
community archive [`ghcr.io/netvark/minio`](https://github.com/netvark/minio-docker-build#image-mirrors),
retaining its original index and amd64, arm64 and ppc64le manifests.

Delivery inspects and hash-checks the complete manifest graph, including proofs:

* Ordinary image manifests are copied unchanged to their content tag.
* For every missing multi-platform outer tag, first attempt the **complete
  original index** with `skopeo copy --all --preserve-digests`. Attestation
  annotations, unknown platforms and OCI-empty configs do not predict whether
  this ACR instance will accept an index. Never omit it based on those hints.
* **Every stored child manifest/index, including accepted attachments, also
  receives its own direct content tag.** The original outer digest and every
  child tag are verified. An existing outer tag does not hide missing child
  tags; an interrupted tagging pass is repaired on the next run.
* Only an explicit destination manifest rejection permits platform fallback.
  For example, ACR can return `denied: unknown manifest class for
  application/vnd.oci.empty.v1+json` while writing a manifest. Accepted children
  still receive direct tags, including attachments copied before the rejection;
  valid Linux runtime manifests must be available. Nested indexes are retained
  only when all their children have direct tags. No replacement index is made.
  Authentication, source-read, network and throttling errors never masquerade as
  compatibility fallback. All owned tool images follow this same policy.

This applies the strict requirement that each stored image manifest/index has
its own directly addressable tag. Config/layer blobs are referenced by their
image manifests and do not receive tags. Only an outer index actually rejected
by ACR lacks its original content tag: consumers resolve a platform digest from
upstream metadata, then download image content using the corresponding ACR tag.
Source metadata requests may be required for these rejected indexes and moving
tags; image layers need no upstream download on the consumer side. Metadata size
varies by image/index and is not guaranteed to be 2 KB.

| Trigger | Scope |
| --- | --- |
| Successful **Publish** | Only that run's owned release |
| Source list changes on `master` | Entire source list |
| Daily 09:23 Asia/Kuala_Lumpur (01:23 UTC) | Source list plus completed generated releases |
| Manual **Mirror images to ACR** | Same reconciliation, with optional source filter and read-only status |

The scheduled planner skips its pass when an older delivery/status run is active
or queued. Manual requests, source-list updates and Publish notifications keep
their intent and enter the shared queue normally. A skipped scheduled pass
creates no registry jobs and accesses no ACR credentials.

Changes to delivery code and docs run pipeline checks without copying images.
Removing obsolete delivery-only catalog metadata also runs checks without tool
builds; changes to actual tool platforms/configuration still build the tools.
Pull requests receive no ACR credentials. Manual delivery requires `master`.
The `images` field accepts comma-separated full source references, source
repository paths or their last name (for example `minio` or `go-contract-tools`).
`check_only` inspects remote tags without writes. Summary and optional `acr-results`
reports are diagnostic only; consumers never need to download an Actions ZIP.

Keep the four existing repository Actions Secrets: `ACR_USERNAME`, `ACR_PASSWORD`,
`ACR_REGISTRY`, `ACR_NAMESPACE`. The repository name is fixed as `mirror`, so no
new secret is needed. The ACR RAM account must have pull/push access to this
repository; pre-create it as **private**, or use the namespace's private automatic
creation setting. Delivery never changes visibility or uses management APIs.

The trusted planner groups at most four sources per job, without registry
credentials. Jobs run one at a time and retain a separate diagnostic report;
completed-job logs are available even while later groups are still running.
Use `gh api repos/wilksu/dev-tool-images/actions/jobs/<job-id>/logs
--allow-escape-sequences` for a completed job; `gh run view --log` can still
refuse while the overall run is in progress. Logs for the active job may not
be available from the archive API until that job ends.
Failed groups can be retried independently with GitHub's **Re-run failed jobs**.
Report names include the group and run attempt, preserving prior diagnostics
without immutable-artifact name conflicts on retries.
Each source logs its position, manifest count and elapsed time, and checkpoints
its result so a later interruption does not discard completed-source diagnostics.

All upload entry points share `acr-delivery`, with `queue: max` and cancellation
disabled. Each source first checks metadata with at most four workers; that
phase finishes before the single complete-image copy begins. Skopeo's default
six concurrent blob transfers leave room below the requested ten-operation limit.
Destination manifest reads reuse a scoped bearer token. After a complete copy,
child tags are published by PUT of the original manifest bytes, then read back
and hash-checked; this path makes no blob requests and never re-enters layer
copy just to add a tag. Registry credentials only reach the configured registry
or its region's Aliyun token service; redirects are refused. Status-only runs
request pull scope and cannot publish through the manifest client.
Temporary failures use four outer attempts with backoff/jitter and transport
retries; each copy attempt has a ten-minute timeout. Per-source failures do not
stop the remaining sources, and reruns reuse matching hash tags. Immutable Docker
Hub reads may use `mirror.gcr.io` after throttling, always checking the original
pinned manifest hash. Authentication failures never count as missing images.

An existing complete hash-tagged graph can be verified entirely against ACR during
an upstream outage. Rejected indexes still require their original index metadata
because the rejected outer index is not stored. No image is rebuilt or deployed
by synchronization, and no Star-Ferry consumer file is changed.

The first migration copies all declared sources into `mirror`. **Old repositories
are retained until consumers validate the new protocol.** No automatic deletion
is implemented. Any future garbage collector must include current source-list
intents **and automatically published owned release records**, and walk their
manifest graphs; cleaning from only the third-party list could remove live tool
releases. Removing a source entry does not itself delete tags.

Validate without credentials or registry access:

```sh
python3 -m pip install -r requirements-ci.txt
make check
```

`actionlint` 1.7.12 needs the narrow option
`-ignore 'unexpected key "queue" for "concurrency" section'` for GitHub's
[documented queue setting](https://docs.github.com/en/actions/how-tos/write-workflows/choose-when-workflows-run/control-workflow-concurrency).
Pipeline tests check the queue/cancellation contract independently. GitHub
scheduled runs can be delayed or disabled after prolonged public-repo inactivity;
manual reconciliation remains available.

## Supply-chain boundary

Builds use only public dependencies and do not accept secrets. Do not pass
credentials through build arguments or environment variables: provenance can
record build parameters. Base images, BuildKit, direct Alpine packages, npm
direct dependencies, and Go tool versions are exact. The machine-contract check
derives Docker build arguments from inventory values, requires the npm inventory
to equal the exact root manifest and lock, validates inventory against the
published JSON Schema, and rejects un-digested or divergent BuildKit
configuration. Updating an image means changing its owned inventory,
regenerating the exact npm lock when applicable, passing native CI, and creating
a new image-specific revision tag for the final source commit.

See [SECURITY.md](SECURITY.md) for vulnerability reporting and
[THIRD_PARTY.md](THIRD_PARTY.md) for the direct tool inventory. Published SBOM
attestations are the release-specific transitive inventory.
