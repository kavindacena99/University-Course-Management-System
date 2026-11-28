# Stable release automation

This document describes the stable artifact publication pipeline implemented by
[`infrastructure/scripts/release_pipeline.py`](../../infrastructure/scripts/release_pipeline.py)
and [`.github/workflows/release-stable.yml`](../../.github/workflows/release-stable.yml).

The pipeline is implemented and tested but has not been used to create the
`v0.1.0` tag or GitHub Release. Stable publication remains an explicit,
reviewed action. It is not a deployment.

## Scope and non-goals

The pipeline publishes the reviewed stable release identity and its evidence:

- an annotated stable Git tag pointing to the exact RC-tested source commit;
- a GitHub Release containing the release manifest, digest-pinned image
  environment, QA evidence, original publication manifest, release notes,
  release evidence and checksums;
- post-publication verification of the tag, release, assets and checksums.

It does not:

- rebuild, retag, republish or pull application images for execution;
- deploy to QA, PROD-like, production or any other environment;
- expand runtime security scope or approve the Silo image for execution;
- create signatures, approvals, QA results or performance claims;
- move, overwrite or delete tags, releases or assets;
- treat stable artifact publication as production readiness.

## Authoritative inputs

The stable release is defined by the committed records, not by workflow input:

| Input | Current value |
| --- | --- |
| Release manifest | `release-manifests/v0.1.0/release-manifest.json` |
| Version / tag | `0.1.0` / `v0.1.0` |
| Source commit | `91f53ba8b3b68c74b4de99c70baa20639102c181` |
| Source branch | `main` |
| QA evidence | `release-manifests/v0.1.0-rc.3/qa-validation.json` |
| QA verdict | `passed` |
| Original publication manifest | `release-manifests/phase-4/91f53ba8b3b68c74b4de99c70baa20639102c181/image-manifest.json` |
| Publication manifest SHA-256 | `9babf035033ee644f5eaedd65fe3578f4f55c3fe07e3d8c980e90494c9c1b234` |
| Risk policy | `infrastructure/registry/release-risk-policy.json` |

The stable tag must target the source commit above. It must not target the
current `main` tip if `main` has advanced after RC3. A source change requires a
new RC, new images, new QA evidence and a new stable manifest.

## Preconditions

Before an approved publication:

1. The stable manifest, `images.env`, QA record and original publication
   manifest are committed and reviewed on protected `main`.
2. The stable manifest has `channel: stable`, no RC number, nine images, QA
   status `passed`, and a QA reference whose source commit matches the stable
   source commit.
3. Every `images.env` digest matches the stable manifest exactly. Every source
   image and runtime digest matches the original publication manifest.
4. The publication manifest SHA-256 matches the stable manifest. The QA
   record's RC manifest SHA-256 must also match its retained RC manifest;
   line-ending-only differences from Windows evidence generation are
   normalized before comparison.
5. The canonical repository is `kavindacena99/University-Course-Management-System`.
6. The workflow runs from the protected default branch `main`.
7. In repository **Settings > Environments > stable-release**, select
   `kavindacena99` as a required reviewer, leave **Prevent self-review** off
   so the owner can approve their own run, and restrict the Environment to
   protected branches. The publication job verifies GitHub's review history
   for the current first-attempt workflow run and requires an explicit
   `approved` review by `kavindacena99`; administrator bypass without that
   recorded approval fails closed even if GitHub permits bypass in settings.
   Owner review does not provide independent review. A workflow reference
   may create an empty Environment automatically; that is not an approval gate.
   The workflow fails closed if these protections cannot be read or verified.
8. The token used for verification can read Environments and workflow run
   approvals (Actions read access). The
   workflow uses `secrets.RELEASE_ENVIRONMENT_TOKEN` when configured and falls
   back to `GITHUB_TOKEN`. If `GITHUB_TOKEN` cannot read the environment, add
   the dedicated secret rather than weakening the check.

## Workflow operation

The workflow is manual only (`workflow_dispatch`) and has three jobs:

| Job | Purpose | Mutations |
| --- | --- | --- |
| `guard` | Require the canonical repository, protected `main` and the expected ref | None |
| `validate` | Validate the request, stable records, source, remote tags, build and verify the package | None |
| `publish` | Revalidate after environment approval, create/verify the tag, create a draft release, verify assets, publish, verify published state | Tag, draft release, assets, publication |

Inputs:

| Input | Default | Meaning |
| --- | --- | --- |
| `version` | required | Stable version, for example `0.1.0` |
| `dry_run` | `true` | Validate and package without creating a tag or release |
| `confirm_publish` | empty | Must equal `version` for publication |

The `publish` job is skipped unless all of the following are true:

- `validate` succeeded;
- `dry_run` is false;
- `confirm_publish` equals `version`;
- the run is in the canonical repository, from protected `main`.

The `publish` job uses the protected `stable-release` environment. GitHub waits
for Environment approval before starting the job; the job then re-fetches `main` and tags,
revalidates the request, environment, stable records, source and downloaded
package before any mutation.

## Operator commands

Use the virtual environment that contains the pipeline dependencies. On
Windows:

```powershell
$python = '.\.infra-venv\Scripts\python.exe'
$pipeline = 'infrastructure\scripts\release_pipeline.py'

& $python $pipeline stable-plan --version 0.1.0 --verify-remote
& $python $pipeline package --version 0.1.0 --output .\release-package
& $python $pipeline verify-package --version 0.1.0 --directory .\release-package
& $python $pipeline validate-request --version 0.1.0 --dry-run
& $python $pipeline publish --version 0.1.0 --directory .\release-package --dry-run
```

After an approved publication, verify independently:

```powershell
& $python $pipeline verify-published --version 0.1.0 --directory .\release-package `
  --assets .\published-assets --release-json .\release-view.json --verify-remote
```

The workflow enforces environment approval and revalidation. The CLI rejects
`publish --execute` outside the protected `publish` job. Before a tag is
created it fetches the Environment configuration, the current workflow run
and its review history through GitHub's API. The run must be a first-attempt
manual run on the expected source and have an explicit owner approval for
`stable-release`. A failed job must be retried through a new workflow run;
rerunning an old job does not reuse its approval. Environment variables alone
are not a substitute for the GitHub review record. Do not run the execute
command locally.

From protected `main`, request a non-mutating run:

```powershell
gh workflow run release-stable.yml --ref main -f version=0.1.0 -f dry_run=true
```

After reviewing the dry-run package and configuring the protected
`stable-release` Environment, request publication explicitly:

```powershell
gh workflow run release-stable.yml --ref main -f version=0.1.0 -f dry_run=false -f confirm_publish=0.1.0
```

The second command requests protected Environment review. It does not grant
that approval. Neither command deploys the application.

## Package contents

`package` creates exactly these assets:

| Asset | Purpose |
| --- | --- |
| `release-manifest.json` | Stable release identity and nine image records |
| `images.env` | Digest-pinned image environment |
| `qa-validation.json` | RC3 QA acceptance evidence |
| `image-manifest.json` | Original Phase 4 publication manifest |
| `RELEASE_NOTES.md` | Release notes, limitations, risks and verification instructions |
| `release-evidence.json` | Machine-readable release evidence and package hashes |
| `SHA256SUMS` | SHA-256 for every other asset |

`SHA256SUMS` does not hash itself. `release-evidence.json` records the hashes of
the other package assets before its own hash is added to `SHA256SUMS`.

The package is deterministic for the same committed inputs. `verify-package`
rejects missing, extra, modified, symlinked or checksum-mismatched assets and
recomputes the expected notes and evidence from the committed records.

## Safety invariants

The pipeline enforces these rules:

- annotated tags only; lightweight tags are rejected;
- the tag target is the stable source commit, not the current `main` tip;
- tag identity fields must match repository, release, channel, source commit
  and stable manifest SHA-256;
- local and remote tag objects must match; remote-only or lightweight tags
  fail closed;
- no force push, tag deletion, release deletion or asset overwrite;
- an existing matching tag is reused idempotently;
- an existing complete published release is verified and returned without
  mutation;
- a draft release is resumed only when its tag, body and asset sizes match;
  missing assets are uploaded, then all assets are downloaded and verified
  before publication;
- an existing published release with missing or unexpected assets fails closed;
- the GitHub Release body must match `RELEASE_NOTES.md`;
- the published release must not be a draft or prerelease;
- the tag and downloaded assets are verified again after publication.

## Failure and recovery

- **Dry run:** no tag or release is created. Validation and packaging still run.
- **Failure before tag creation:** fix the cause and rerun. No release mutation
  occurred.
- **Tag exists and matches:** rerun safely; the tag is reused.
- **Tag exists but target, object, identity or type differs:** stop. Do not
  force, move or delete it. The release owner must investigate and document a
  corrected release process.
- **Tag pushed but draft creation failed:** rerun. The matching tag is reused
  and a draft is created.
- **Draft exists with matching tag and body:** rerun. Missing assets are
  uploaded; existing assets are not overwritten. All assets are downloaded and
  checksum-verified before publication.
- **Draft has extra assets, wrong sizes, wrong body or a wrong tag:** stop. Do
  not delete assets automatically; resolve manually with owner review.
- **Concurrent draft creation:** the pipeline re-reads the release and continues
  only if the resulting state is a safe draft.
- **Failure after publication:** rerun verification. A complete published
  release is verified without mutation. An incomplete or unexpected published
  release fails closed.
- **Environment or approval check fails:** configure the owner reviewer and
  protected branches, then approve the new run. The token needs Actions read
  access to inspect review history. An administrator bypass without a recorded
  owner approval does not satisfy the check.

## Risk policy

`infrastructure/registry/release-risk-policy.json` separates artifact
publication from production deployment:

- stable artifact publication does **not** require a separate risk-acceptance
  record because it does not execute or deploy the images;
- production deployment **does** require a recorded, unexpired acceptance that
  names the owner, evidence, exact nine image digests and risk identifiers.

The release notes disclose the current known risks, including:

- Silo supporting image raw HIGH `CVE-2026-39414`, requiring exact-digest
  runtime approval and the mandatory guard before any execution;
- all `signed_attestation` values are `false`; SPDX and SLSA statements are
  referenced by digest but are not cryptographic signatures;
- QA was isolated local consolidated-target QA, not production or production-like
  deployment;
- browser and recovery coverage is incomplete;
- later `main` changes are outside the accepted RC3 source;
- stable artifact publication is not a production deployment.

Do not add performance, availability, recovery, approval or signature claims
that are not supported by the retained evidence.

## Verification checklist

1. Confirm `git rev-parse v0.1.0^{commit}` equals the stable source commit.
2. Confirm the tag is annotated and its message contains the expected
   repository, release, channel, source commit and manifest SHA-256.
3. Download the release assets and run `sha256sum -c SHA256SUMS`.
4. Confirm the release is neither a draft nor a prerelease.
5. Confirm the release body matches `RELEASE_NOTES.md`.
6. Confirm all nine image digests and runtime digests in
   `release-manifest.json` match `images.env` and the original publication
   manifest.
7. Retain the post-publication evidence artifact for audit.
8. Remember that verification of the release does not authorize deployment.

## Tests

Run the infrastructure suite with the project virtual environment:

```powershell
.\.infra-venv\Scripts\python.exe -B -m unittest discover -s tests/infrastructure -v
```

The stable-release tests cover strict digest validation, manifest and QA
binding, package determinism and tamper detection, annotated tag safety,
reconciliation of absent/draft/published releases, release-body verification,
post-publication verification, environment validation and workflow guardrails.
