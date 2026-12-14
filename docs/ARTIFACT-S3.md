# Optional S3 artifact backing

Install the SDK from the workspace root with `uv sync --extra s3`. An installed
orchestrator package uses `sandbox-science-orchestrator[s3]`. Every trusted process
that reads artifacts needs that extra and the same adjacent backing configuration.
Without configuration, existing local artifact behavior is unchanged.

Configure an existing control database once:

```bash
uv run --extra s3 sandbox-science-artifacts configure \
  --database /srv/sandbox-science/control.sqlite3 \
  --bucket research-artifacts --prefix instance-a \
  --endpoint https://objects.example.invalid --addressing-style path
```

Omit `--endpoint` for AWS S3, and use `--region` as appropriate (`us-east-1` by
default). The bucket must already exist and support full/ranged `GetObject`,
`HeadObject` and `PutObject`. Each `PutObject` carries `If-None-Match: *`, and a store
that honors it refuses an overwrite with 412; a store that ignores it, such as Garage
([no conditional writes](#stores-without-conditional-writes)), is accepted too. The SDK uses Signature
Version 4, finite connection/read timeouts and one HTTP attempt. Optional SDK
checksum extensions are disabled; the application verifies exact length and
SHA-256 independently after upload. See the official [SDK configuration](https://docs.aws.amazon.com/boto3/latest/guide/configuration.html)
and [conditional PUT](https://docs.aws.amazon.com/boto3/latest/reference/services/s3/client/put_object.html).

The default socket inactivity timeout is 15 seconds. An upload, and a full read, each
have an elapsed budget of 300 seconds plus the time the object's size takes at 1 MiB/s
(`S3_FLOOR_RATE`), so a 1 GiB file has 300 s and 1024 s more for each; a publication's
upload and read-back instead share what is left of its transfer's deadline (30 minutes by
default, [held reservations](ARTIFACTS.md#held-reservations)), and a prefix read has 300
seconds. The budget is checked before each read of the upload's body, between
full-read chunks and after prefix reads; these checks do not preempt an SDK call while
it is still receiving data, so they are not a strict wall-clock deadline against a
trickling peer. Backing endpoints are trusted operator configuration. Cancellation retains admitted I/O and transfer ownership
until that I/O drains.

The owner-only `control.sqlite3.artifacts/storage.toml` stores the destination.
Credentials use the SDK's standard chain, including workload roles, environment or
the operator's AWS configuration. Never add keys or tokens to this TOML, artifact
metadata, agent configuration or command arguments. New publications require a
verified remote copy before they succeed; existing local content stays readable.
Long-lived readers observe newly installed backing without reconstructing stores.
Repeating the same configuration is safe; a different destination is refused and
requires an explicit migration preserving archived content.

Archive the database's referenced external blobs, inspect eviction, then apply it:

```bash
uv run --extra s3 sandbox-science-artifacts archive --database /srv/sandbox-science/control.sqlite3
uv run --extra s3 sandbox-science-artifacts evict --database /srv/sandbox-science/control.sqlite3
uv run --extra s3 sandbox-science-artifacts evict --database /srv/sandbox-science/control.sqlite3 --apply
```

Each command reports JSON lines with the SHA-256, size and outcome. Eviction is a
dry-run unless `--apply` is present. It verifies both local and remote content first;
a failed copy or verification preserves the local file. It never deletes remote
objects, staging, orphans, reservations, worker copies, upload records, legacy
inline SQLite content or environment PVCs. Logical retention quota usage is unchanged.

## Stores without conditional writes

Garage (2.x) ignores `If-None-Match: *` and overwrites (upstream issue 1052, kept open
because conditional writes conflict with its weakly consistent replication). The
backing does not depend on the 412: every object key is the SHA-256 of its content, and
every write is read back and checked for its exact length and hash before a publication
succeeds or a local copy may be evicted. What changes without the 412:

- A retry, or a second writer of the same content, rewrites identical bytes under the
  same key; the read-back verifies and nothing is lost.
- A write of different bytes under an existing key is not prevented: it replaces the
  object, and the writer's read-back fails. Only a holder of a write key can do that, so
  immutability rests on the keys: give write access only to the processes that write
  (control, and the workspace, which writes user upload originals), put checkpoints in a
  bucket of their own with their own key, give any other reader a read-only key, and
  grant no key the bucket-owner right, which also covers lifecycle rules.
- A replaced object is found when it is read whole: full cold reads and eviction verify
  the hash, so a wrong object is refused rather than served. Ranged provenance-prefix
  reads check only the range and size, so they do not detect it.
- The opt-in endpoint qualification below passes on such a store, since it does not test
  the 412. Check the store's behavior once by hand (two `PutObject` calls with
  `If-None-Match: *` on one scratch key) and record which kind it is.

The [checkpoint transport](WORKER.md#offline-complete-workspace-checkpoints) uses the same
hash-named keys with read-back, so the same holds for its chunks and manifests. Checkpoint
Jobs therefore write a separate upload bucket with a key that can write nothing else; the
worker verifies each checkpoint there with a read-only key, and only the operator's keeper
key, which never enters the cluster, writes the kept bucket
([workspace checkpoints](KUBERNETES-BUNDLE.md#workspace-checkpoints)).

## Bounded cache maintenance

`sandbox-science-artifacts maintain` runs one operator policy pass. Use the
[example policy](../examples/kubernetes/artifact-retention.toml), then inspect:

```bash
sandbox-science-artifacts maintain --database /srv/sandbox-science/control.sqlite3 \
  --policy /etc/sandbox-science/artifact-retention.toml
```

It scans at most `max_references` committed external hashes and selects at most
`max_bytes` of content per pass. Full local/remote verification may read selected
bytes several times; those limits are not a strict network-byte or elapsed deadline.
The SDK retains its finite socket/between-chunk budgets. `min_age_seconds` preserves
recent local files. Missing local copies report `not_cached` without claiming remote
verification or downloading content just to discard it. Logical scientific quotas,
metadata, inline uploads, transfers, worker copies, orphans and PVCs remain intact.
Schema 76 adds covering hash/size indexes. Each page merges bounded index seeks
from artifact and upload references, including first/last size checks for shared
hashes; it does not repeatedly scan or sort the full revision history.

Use `--apply` for verified local eviction. `archive_before_evict = true` first
archives historical local content in apply mode; previews never write remote objects.
Remote failures preserve local bytes and report `unavailable` without leaking private
endpoint details. A pass exits unsuccessfully if any entry failed.

Manual pagination accepts `--after SHA256`. For an opt-in external scheduler, supply
`--cursor-file /srv/sandbox-science/maintenance-apply.json` instead. Its parent must
already exist; it stores private progress under an exclusive nonblocking lock. Repeated
invocations continue bounded pages and wrap after the last page, revisiting failures
and newly inserted lower hashes. Cursor advancement is progress, not a retention
receipt. Dry-run and apply use distinct policy-bound cursor files; changing policy,
database path or mode requires a new progress file. A crash before progress commits
may repeat verification, but never replays a research operation or deletes remote data.
No timer or background controller is enabled implicitly.

`--at-use-percent N` (1–100) makes a scheduled pass conditional on the control volume's
use: it measures the file system holding the database (`statvfs`, counted as `df` does,
the root reserve excluded) and, below `N`, prints
`{"apply": …, "skipped": "below_threshold", "use_percent": …, "at_use_percent": N}` and
exits 0 without reading the policy, opening the database or advancing the cursor. At or
above `N` the pass runs as usual. On Kubernetes the bundle's opt-in `[maintenance]`
section renders a CronJob that runs
`maintain --apply --cursor-file … --at-use-percent 70` (by default daily) with this
policy from a ConfigMap, one pass at a time
([cache trimming](KUBERNETES-BUNDLE.md#cache-trimming-opt-in)); the operator enables it,
nothing starts it otherwise.

New user-upload originals also use this store and its verified S3 backing. The workspace writes them, so its credentials need write access to the artifact bucket as well as read; with read-only credentials every upload fails as unavailable. Per component: control and the workspace read and write the artifact bucket; any other reader gets read only. Their
immutable metadata and references live in schema 74; existing inline originals are
read without rewriting their rows. Archive/evict includes the new upload references,
so removing a verified local cache copy preserves the original in object storage.
Upload IDs, names, media types, USER attribution, hashes, sequence numbers and
the existing 2 GiB/project and 8 GiB/overall quotas span both representations.

Upload ingestion admits at most four transfers overall and two per project, each
up to 100 MiB. An unknown-length body reserves that maximum before reading.
Received bytes stream to private scratch, then copy into the hash store after the
digest is known; receive scratch closes before remote I/O. The transient copy can
use twice the admitted bytes (800 MiB overall). Configure `TMPDIR` accordingly.
These are upload-ingestion bounds; cold-download scratch has separate consumer
admission. Small document and existing worker-delivery consumers may still use a
bounded convenience read, up to the existing 100 MiB worker protocol limit.

An interrupted installed upload keeps its exact digest and reservation. Retrying
the same ID and bytes reuses that reservation after the old owner drains, then
reconciles its immutable receipt. Changed bytes or metadata conflict. Storage
failures report a retryable unavailable result; quota and identity errors retain
their own kinds. No cleanup drops an installed or prior unknown hold implicitly.
Process-safe ownership uses 4,096 stable advisory lock stripes under
`upload-locks/`; collisions with another live owner are retryable. Keep lock files
in place, on the same local/block-backed filesystem as the control database;
NFS-style shared filesystems are outside this ownership guarantee.

After eviction, full reads use a private temporary file, verify the remote bytes,
rewind it and remove it when the consumer closes. This supports existing pinned
downloads and byte ranges.
Temporary files honor `TMPDIR`; cluster manifests must provide bounded ephemeral
scratch or an explicitly selected volume for cold downloads. These files are
removed on close; they do not populate a persistent cache. Provenance prefixes
use bounded range requests with exact range/size checks, as
local prefixes rely on verification at ingestion. Back up the metadata database,
configuration, still-local blobs and object store together. Do not expire referenced
objects through a bucket lifecycle rule.

The deterministic suite uses a fake SDK plus botocore's request model. An optional
endpoint qualification uses a dedicated existing bucket and standard credentials:

```bash
SS_INTEGRATION=1 SS_ARTIFACT_S3_TEST_BUCKET=dedicated-test-bucket \
  SS_ARTIFACT_S3_TEST_ENDPOINT=https://objects.example.invalid \
  uv run --extra s3 pytest -q packages/orchestrator/tests/test_artifact_s3.py::test_opt_in_compatible_endpoint
```

Set `SS_ARTIFACT_S3_TEST_REGION` if needed. This creates one small object beneath a
fresh `qualification/` prefix, exercises verified upload, local eviction and cold
retrieval, and intentionally leaves the remote object for operator cleanup. It
does not establish Kubernetes deployment or environment restoration support.
