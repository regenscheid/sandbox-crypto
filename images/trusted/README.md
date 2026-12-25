# Trusted service images

These targets (`trusted-app`, `trusted-worker`) are separate from the agent runtime and research images.
They use the digest-pinned Ubuntu/base stages and exact shared
`orchestrator/conda-lock.yml` bootstrap. Hashed, wheel-only requirements exported
from `uv.lock` fix the service versions; the image record distinguishes bootstrap
Conda metadata from the actual installed Python distributions. Neither trusted
target installs Sage/Jupyter research kernels; the worker omits the orchestrator
and workspace application wheels.

Trusted apt installation retains the exact Ubuntu snapshot and normal signature/TLS
verification. A shared build helper uses five apt transport retries and makes any
index failure fatal before installation. This prevents an unavailable snapshot from
being misreported as nonexistent packages; a persistent archive outage still stops
the build. It never falls back to current packages or changes the snapshot date.
Only the worker target installs apt tools: git and OpenSSH support its OpenShell
bridges. The application and its web builder need neither; pinned Node extraction
uses the existing Python lzma/tarfile support with the data extraction filter, so
they do not depend on external xz or worker-only apt downloads. Built-in and already
imported skills work without git. Importing a new skill pack from git remains a
separate operator preparation command that requires git; the application image
does not claim that optional import capability.

`trusted-app` installs contracts, policy, launcher, orchestrator and workspace, including
the wheel's built-in skills. The launcher and policy wheels and the OpenShell CLI are
there for the Kubernetes runtime manager ([KRB-24](../../docs/specs/kubernetes-runtime-bootstrap.md)),
which drives the gateway as the worker does; the image's agent loop still lives only in
the separate `orchestrator` image. Its immutable web files are at `/usr/share/sandbox-science/workspace`
and math/figure checker files at `/usr/share/sandbox-science/math`. The Node binary
is `/usr/local/bin/node`, and the OpenShell CLI `/usr/local/bin/openshell`, the same
pinned binary as the worker's. `trusted-worker` installs contracts, policy, event store,
worker, policy middleware, package cache and the launcher (for `sandbox-science-unit`, the
entry point of the [worker-side unit](../../docs/UNIT.md) that each pool container runs), with `/usr/local/bin/openshell`,
snapshot-pinned OpenSSH client/git dependencies and the native shims under
`/usr/local/lib/sandbox-science/shim/<source-sha256>/`, built for the image's architecture
by the research images' `scheduler-shim` stage, which the worker uploads to a sandbox whose
image lacks them. It has no C compiler. No gateway server, VM driver,
cluster token or default deployment config is embedded.

The web builder retains the repository's `web/workspace` directory layout and
receives the authoritative root `LICENSE` through a narrow, explicit build
context. The unchanged notice generator checks its manifest digest and emits it
beside each GUI, PDF viewer, figure, math and figure-check distribution. Package
notices and embedded-component texts still come from their checked web inputs;
the application build never substitutes empty notices or skips aggregation.

`images/build_trusted.sh trusted-app|trusted-worker` takes exactly one profile,
loads the result locally and accepts no arbitrary Buildx arguments, exporters,
registry outputs or push flags. `PLATFORM=linux/amd64|linux/arm64` and `BUILDER`
select local build machinery. Building does not publish an image, and does not
qualify either architecture on a real cluster.

Publication is a separate path with the same inputs (`prepare_trusted_inputs` in
`images/common/build_recipe.sh` serves both): `images/publish_arch.sh PROFILE
ghcr.io/OWNER/REPO/PROFILE RUN_ID` builds natively on one architecture, pushes a
run-specific tag, pulls the digest and runs `images/test_trusted.sh` on it. The manual
`arm64 image qualification` workflow runs it for both architectures and
`images/publish_index.py` joins the two tested digests, exactly as for the other
profiles. Dispatch it with `publish=true` and `publish_scope=trusted` (these two
profiles only; no `crypto_base` needed) or `all`. The packages are `ghcr.io/<repository>/trusted-app`
and `.../trusted-worker`; new GHCR packages start private, so a cluster needs a pull
secret or an operator-chosen visibility. The bundle names the resulting `@sha256` digests.

`images/test_trusted.sh trusted-app|trusted-worker [LOCAL_IMAGE]` runs an existing
local image with pull and network disabled, a read-only root, no capabilities and
bounded scratch/memory/PIDs. It checks installed CLIs and identities, and for the worker
its shims (present for the installed worker's source revisions, valid for the image's
architecture) and the absence of a compiler; the application
also checks packaged skills, S3 support, web/preview assets, actual math/figure
bundles through their production checkers, the launcher and policy imports and
`openshell --version` (the runtime manager's console script, once it exists). It does not start a model, use keys or
connect to a gateway, cluster or existing service. A passing smoke test is not live
OpenShell/Kubernetes qualification.

Native binary pins in the Containerfile were checked against primary release
manifests on 2026-10-20:

- Node **24.24.0** (checked 2026-12-25), the maintained Node 24 LTS patch released
  2026-12-07, a security release like the 24.22.3 it follows, matching the repository's CI
  version and `>=22.12` engine. Both architecture checksums come from the
  [official SHA256 manifest](https://nodejs.org/dist/v24.24.0/SHASUMS256.txt), whose
  detached signature is by a release key listed in `nodejs/node`, and the version/date from
  the [official release index](https://nodejs.org/dist/index.json).
- OpenShell CLI **v0.1.14** (in both images, checked 2026-12-25) for AMD64 and ARM64 uses
  the official Linux musl assets `openshell-x86_64-unknown-linux-musl.tar.gz` and
  `openshell-aarch64-unknown-linux-musl.tar.gz`, pinned by SHA-256 from the
  [release checksum file](https://github.com/ai-openshell/openshell/releases/download/v0.1.14/openshell-checksums-sha256.txt),
  matching the [release](https://github.com/ai-openshell/openshell/releases/tag/v0.1.14) and
  the cluster's gateway and supervisor, which must independently be that release
  ([babbage](../../docs/PERSONAL-BABBAGE.md) runs its own, earlier one). The assets carry
  GitHub build provenance for `ai-openshell/openshell` (`gh attestation verify`), from the
  release workflow on `main`. Since 0.1.13 it names the commit the workflow ran at
  (`90520bd8`) instead of the tag's (`7cccb5af`, its parent), which the workflow checks out
  to build ([upstream issue 6873](https://github.com/ai-openshell/openshell/issues/6873)), so
  it binds the assets to the repository and its workflow but not to the tag. Its upstream
  LICENSE is pinned by SHA-256 at the v0.1.14 tag commit (unchanged since v0.1.3).

The native archives' upstream LICENSE files remain in the images. Python and web
dependencies retain their checked package notices. Startup/configuration, state
mounts and keys are deployment concerns, not image defaults. A trusted image is
not the restricted orchestrator runtime profile and fails that runtime's profile
check if accidentally used there.
