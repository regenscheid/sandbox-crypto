# Base profile images

Separate [trusted service targets](../images/trusted/README.md) prepare
the Kubernetes control/workspace/runtime-manager (`trusted-app`) and worker/middleware
(`trusted-worker`) services; both carry the OpenShell CLI v0.1.14. The worker image also
carries the native shims, as the research images do (`scheduler-shim`, `signal-shim` below),
built for its own architecture, and uploads them to a sandbox whose image lacks them; it has
no compiler ([worker](WORKER.md#running-under-openshell)). Use
`images/build_trusted.sh trusted-app|trusted-worker`, which only loads locally;
`images/test_trusted.sh` checks an existing local image without network or pulls.
They keep distinct build profiles and are published like the other profiles
([arm64](#arm64)): `publish_scope=trusted` (or `all`) of the manual image workflow.
Recipes and deterministic tests do not establish native ARM64 or Kubernetes runtime
qualification.

Research sandboxes start from one of two standard base profiles (D46, D22). The orchestrator's own sandbox starts from a third image, `orchestrator`, which has the harness installed. The MCP proxy's image, `mcp-proxy`, went with the proxy on 2026-10-26 (D98): it is neither built nor published, and its recipe is deleted. Their recipes are in `images/`: one `Containerfile` with a target per profile, a Conda environment and lockfile per profile, and scripts to lock, build and test them. The worker maps each research profile to an image (`[openshell.environments] profiles`, [worker](WORKER.md#environments)). This page is the contract the images follow, and how to build and check them.

| Profile | Contents | Licensing |
| --- | --- | --- |
| `minimal` | Ubuntu 24.04; Python 3.14 with ipykernel and jupyter_client; micromamba for runtime installs | Permissive, apart from the base distribution's runtime libraries; its AMD64 variant is currently in a private GHCR package (tier 2 in [licensing](LICENSING.md)) |
| `crypto-base` | The same, plus SageMath 10.9 with its `sagemath` kernel (without Jmol and its Java runtime), fpylll, fplll, PARI, FLINT, G6K, lattice-estimator, conda-forge's C and C++ compilers, TeX Live 2023 (`latexmk`, `pdflatex`), poppler-utils, qpdf, pdf_oxide and git | Contains GPL tools. The recipe is MIT; the image is built privately and may be copied only to a verified private registry (D46) |
| `orchestrator` | Ubuntu 24.04; Python 3.14 with aiohttp, pydantic, PyYAML and the Markdown parser of living documents (markdown-it-py, mdit-py-plugins); the harness (`sandbox-science-harness`) and its contracts, built from this repository. No kernels ([below](#the-orchestrator-image)) | Permissive like `minimal`, which the build checks the same way; the harness is MIT |

## Contract

Every profile follows it; the orchestrator image differs where [the orchestrator image](#the-orchestrator-image) says.

- **Base.** Ubuntu 24.04, from Docker Hub's `ubuntu:24.04`, pinned by digest.
- **Account.** The image's `sandbox` account has uid and gid 1000 and home `/sandbox`. Ubuntu's own uid 1000 account (`ubuntu`) is removed, since it would shadow it. The image runs as uid 1000 with `HOME=/sandbox`, as OpenShell's VM driver runs workloads: as the image's `sandbox` account, or uid 1000 when there is none. Nothing needs root at runtime.
- **`/sandbox`** is the home directory and workdir, holding the project (`/sandbox/project`) and the workspace prefix (`/sandbox/.sandbox-science-prefix`): in the research images a small writable layer over the read-only base environment `/opt/sandbox-science-base`, which runtime installs go into ([the environment outside the workspace](#the-environment-outside-the-workspace-b11)). Research build cleanup preserves that layer and removes other home files. Trusted service images keep an empty home and their separate read-only `/opt` prefix.
- **Interpreter.** `/opt/sandbox-science/bin/python` runs the executor, so the worker's `python` setting is the same for every profile. It has ipykernel and jupyter_client.
- **Kernels.** Every kernelspec the worker offers is in the environment's `share/jupyter/kernels` (in the research images the base's, on `JUPYTER_PATH`), where that interpreter's Jupyter installation finds it: `python3`, and `sagemath` in crypto-base. The build fails if one is missing.
- **Conda prefix.** `/opt/sandbox-science` is micromamba's root prefix and base environment. In both research images it is a link to the workspace prefix `/sandbox/.sandbox-science-prefix`, the layer, retaining interpreter paths, shebangs and kernelspecs across local, Mac and Kubernetes drivers; in the services' images it is the environment itself, owned by uid 1000 and read-only to their sandboxes:
  - `bin/` holds the interpreter and every program of the environment (in the layer, links to the base's and what runtime installs added), so the executor's `PATH` finds them;
  - `pkgs/` micromamba's package cache, empty in the image. After a lockfile install micromamba keeps the extracted packages there, partly as hard links into the environment, and `micromamba clean -a` leaves them. The build removes them from the base, which saves 96 MB in minimal and 1.1 GB in crypto-base;
  - `envs/` environments created at runtime;
  - in the research images, the base `/opt/sandbox-science-base` holds the environment the image installed, with its kernelspecs in `share/jupyter/kernels/`, and in crypto-base links to the frozen trees the image keeps read-only under `/opt/sandbox-science-frozen` ([prefix layout](#prefix-layout)).
- **Runtime installs** go into the layer: `micromamba install …` and `pip install …` install into the root environment, which is the layer, so kernels see them at once beside the base's packages. The layer is retained with the writable workspace (D48). An active workspace volume holds the layer, runtime installs and research data; the base's package bytes stay in the image ([the environment outside the workspace](#the-environment-outside-the-workspace-b11)).
  - `/usr/local/bin/micromamba` sets `MAMBA_ROOT_PREFIX` and `CONDA_PREFIX` to `/opt/sandbox-science` when they are unset. OpenShell's VM driver does not apply an image's environment variables, and without them micromamba would cache packages under `/sandbox`.
  - The worker's package-client configuration points micromamba, pip and the other clients at the package cache ([package cache](PACKAGE-CACHE.md)). The image sets none of the variables it uses (`CONDARC`, `PIP_CONFIG_FILE`, `CARGO_HOME`, …) and ships no Conda configuration.
- **Environment variables**, for runtimes that apply them: `PATH` starting with `/opt/sandbox-science/bin` (then, in the research images, `/opt/sandbox-science-base/bin`), `HOME=/sandbox`, `MAMBA_ROOT_PREFIX` and `CONDA_PREFIX` naming the prefix, `JUPYTER_PATH` naming the base's Jupyter data in the research images, `LANG=C.UTF-8`. Under OpenShell the executor sets `PATH`, `CONDA_PREFIX` and `JUPYTER_PATH` itself.
- **Writable paths** (D48): `/sandbox`, `/opt/sandbox-science`, `/tmp` and `/dev/shm`. Everything else may be read-only, and `/opt/sandbox-science-base` and `/opt/sandbox-science-frozen` always are.
- **No image policy.** The images carry no `/etc/openshell/policy.yaml`; the worker always supplies the policy.
- **Record.** `/usr/share/sandbox-science/image.json` names the profile, the recipe's revision, the base image, the Ubuntu snapshot, the micromamba release, the lockfile's SHA-256 and the trees built from source. It lists every Conda, pip and Ubuntu package with its version and license. The Conda lockfile is beside it. Restoring and rebuilding environments (D22, D48) can start from these.
- **Labels.**
- `org.opencontainers.image.source`: the repository, except on `crypto-base` to prevent automatic access inheritance for its private GHCR package;
  - `org.opencontainers.image.revision`: the recipe's commit, the last to change what the build reads, with `-dirty` for uncommitted changes there;
  - `org.opencontainers.image.version`: its short form, also the tag;
  - `org.opencontainers.image.licenses`: the licenses in `images/<profile>/licenses.txt`, joined into one SPDX expression;
  - `org.opencontainers.image.base.name`: the Ubuntu image;
  - `io.github.regenscheid.sandbox-science.profile`: the profile's name.

### OpenShell filesystem paths

OpenShell's Landlock baseline lets sandbox processes open only `/usr`, `/lib`, `/etc`, `/app`, `/var/log`, `/proc` and `/dev/urandom` read-only, and `/tmp`, `/dev/null` and the workdir `/sandbox` read-write. The policy compiler lists that baseline itself, less `/app`, because OpenShell's supervisor adds only paths that exist on its own host, and requires Landlock (`hard_requirement`), so a sandbox does not start without filesystem confinement. It adds the devices research code needs ([policy](POLICY.md), "Mapping to enforcement"). Both research images need two more paths, so the OpenShell targets file must list:

```yaml
sandbox:
  filesystem:
    read_only: [/var/lib/texmf]          # TeX's formats and file databases (crypto-base)
    read_write: [/opt/sandbox-science]   # the Conda prefix
```

- `images/common/sandbox-filesystem.yml` holds this section, and the tests apply it.
- One section suits both images: OpenShell skips a path an image lacks.
- OpenShell fixes the filesystem section when it creates a sandbox, so the targets file must list these before the worker creates sandboxes from the images.
- Everything else the images use is under the baseline: micromamba in `/usr/local`, the record in `/usr/share/sandbox-science`, apt's programs in `/usr`. `/bin`, `/lib64` and `/sbin` are links into `/usr`.
- Without `/var/lib/texmf`, `pdflatex` cannot read its format file. Without `/opt/sandbox-science`, nothing in the prefix runs.
- The compiler adds `/opt/sandbox-science-frozen` and `/opt/sandbox-science-base` to every research sandbox, read-only (`RESEARCH_IMAGE_READ_ONLY`), so the targets file need not list them: crypto-base's [frozen trees](#prefix-layout) and each research image's [base environment](#the-environment-outside-the-workspace-b11) are there, and without them Landlock refuses the interpreter, GAP, Maxima, Giac and the compilers. No filesystem section may name either, or a directory above them such as `/opt`, writable; the targets file is refused if one does.
- The compiler also adds `/sys/fs/cgroup` to every research sandbox, read-only (`KERNEL_INTERFACES_READ_ONLY`): the sandbox's cgroup, whose CPU limit (`cpu.max`) joblib's default `loky` backend and other CPU-count code read to size their worker pools. Where the container runtime gives a sandbox a cgroup namespace (containers, Kata, Kubernetes) the file exists, and loky stops with `PermissionError` if Landlock refuses it; where it is absent, as with OpenShell's VM driver, OpenShell skips the path. It is never writable, since a cgroup's files can be writable by its owner: no filesystem section may name it, a directory above it such as `/sys`, or a path inside it, writable. The orchestrator's and the MCP egress sandboxes do not get it.

### The environment outside the workspace (B11)

OpenShell copies the image's `/sandbox` into every new environment's workspace, file by file, within a fixed grace ([Kubernetes](KUBERNETES.md#persistent-research-prefix-increment)), so the research images keep their Python environment out of it (the owner's decision of 2026-10-26, backlog B11; "option C" before). A new workspace receives only a small layer, and the environment itself stays in the image.

**The base.** The build installs each research profile's Conda lockfile at `/opt/sandbox-science-base`, as root, and leaves it there: owned by root, writable by nobody else, and read-only under Landlock, which the policy compiler gives every research sandbox (`RESEARCH_IMAGE_READ_ONLY`, beside the frozen trees). Everything in it names its own path, as Conda's installer wrote it, so its programs, libraries, compilers, `pkg-config` files and Sage's configuration find each other there. crypto-base's frozen trees still move to `/opt/sandbox-science-frozen` with a link at each place in the base ([prefix layout](#prefix-layout)), which workspaces seeded from earlier images link to as well. G6K, lattice-estimator and pdf_oxide are installed into the base too.

**The layer.** `/sandbox/.sandbox-science-prefix`, the workspace prefix's path as before, is a writable environment over the base, written by `prefix_layout.py layer` once the base is complete:

- `pyvenv.cfg`, which makes it a Python virtual environment of the base's interpreter that sees the base's packages (`home = /opt/sandbox-science-base/bin`, `include-system-site-packages = true`). Python started through the layer has `sys.prefix` in the layer and searches the layer's `site-packages` before the base's;
- `conda-meta/`: each base package's Conda record, whose file list names only the layer's own entries for the package (below), with the base record's time; the base's `history`; and `pinned`, the base's pins and Python's at the base's build, since the layer's interpreter is the base's. The layer is a Conda prefix whose records say what the base holds, so micromamba solves against the base, and replacing a base package removes the layer's entries for it before the new build is linked;
- `bin/`: a copy of each base script (a text file with a shebang: 167 in crypto-base, among them `pip`, `jupyter`, `ipython`, `cython`) and a link to each other base program, the interpreter included, so `/opt/sandbox-science/bin/<program>` keeps working and an upgrade writes the layer's script, never into the base through a link; `lib/`: a link to each base shared library, so that a package installed in the layer, whose programs and libraries look for theirs in `$ORIGIN/../lib` as conda-forge builds them, finds the base's;
- an empty `lib/python3.14/site-packages`, and `.sandbox-science-layer`, the marker naming the base, the image's revision and the base's identity (a digest of its packages' names, versions and builds).

`/opt/sandbox-science` is still the link to the workspace prefix, so the worker's `python` setting (`/opt/sandbox-science/bin/python`), the targets file's writable path and the prefix identity protocol are unchanged. The build points the base's Python launchers at it: the first lines of its Python scripts (`#!` lines, and pip's `'''exec'` form in `sage`) and its kernelspecs' `argv[0]` name `/opt/sandbox-science/bin/python`, so `jupyter`, `pip`, `sage` and the kernels run the layer's interpreter and see what was installed at runtime. The executor puts the layer's `bin` and then the base's on `PATH`, names the layer in `CONDA_PREFIX`, adds the base's Jupyter data, where the kernelspecs are, to `JUPYTER_PATH`, and puts the layer's `share` (`/opt/sandbox-science/share`) first on `XDG_DATA_DIRS`, where Sage looks for databases beside its own, for shells, jobs and kernels alike; the image sets `PATH` and `JUPYTER_PATH` the same way for runtimes that apply its variables.

**Why this layering.** A pip `--target` or `--prefix` overlay with a `sitecustomize` would serve pip alone, with every other installer (`python -m pip`, `uv`, Jupyter's `--sys-prefix`) configured one by one, since the interpreter's own prefix would be the read-only base. A separate Conda environment stacked by `.pth` files and `PATH` order would be solved empty, so micromamba would install Python and every dependency again, and its native packages would not find the base's libraries. A virtual environment alone keeps pip working but not Conda. The layer is all three at once: a virtual environment, so that Python's own prefix is writable; a Conda prefix with the base's records, so that micromamba adds only what is new; and links to the base's programs and libraries, so that what it adds runs. Both installers keep working unconfigured, which the provisioning tool, the shell wrappers and `%pip` rely on.

**Runtime installs** go through the provisioning tool, the wrappers and the package cache as before (the cache's configuration and path are unchanged):

- `pip install` writes to the layer's `site-packages`; a newer version of a base package shadows the base's. `pip uninstall` of a base package is refused by pip ("outside environment") and changes nothing.
- `micromamba install` links new packages into the layer. Replacing a base package (an upgrade or downgrade the solve asks for, such as `pygments<2.19`, which has a command) removes the layer's record and entries for it and installs the new build into the layer, which shadows the base's for Python, for `PATH` and for programs installed in the layer. The base's own programs keep loading the base's copies of their libraries, since their `$ORIGIN` is the base.
- The provisioning tool refuses a request whose solve would remove an installed package without replacing it, at its dry run, naming the package and the request, before anything changes: `sympy<1.14` removes Sage, which requires sympy 1.14, and is refused. A command run in a shell is the user's; a `micromamba remove` of a base package there removes the layer's record, the files stay in the read-only base, importable, and the lockfile still lists the package.
- After a package command that fails, the layer gets back the record and entries of every base package it has no record of, at the time the worker gives every copy it writes (`provisioning.COPY_TIME`, 2001-01-01 UTC), which the fingerprint leaves out as it leaves out the build's, so the package fingerprint reads as before: micromamba cannot put back a package whose files it never had. A distribution Conda left in the layer without a record keeps the base's record out, and the lockfile lists it as it is.
- Python itself cannot be replaced in the layer: it is pinned at the base's build, and a solve that would change it fails.
- A data or plug-in package that a base program finds only through its own compiled-in prefix installs, but that program does not see it; it belongs in the image. crypto-base holds PARI's `pari-elldata` (Cremona's tables, which `ellinit("11a1")` reads), `pari-galdata` and `pari-seadata-small`, Sage's `sagemath-db-elliptic-curves`, `-graphs`, `-polytopes` and `-combinatorial-designs`, `conway-polynomials` and GAP's default package set (`gap-defaults`). Sage finds a database installed at runtime under `/opt/sandbox-science/share` (on `XDG_DATA_DIRS`); `pari-seadata-big`, `pari-galpol`, `pari-nftables`, the full GAP package set (`gap`) and R libraries need an image change. The frozen trees' packages stay pinned, as before.

**Lockfiles and fingerprints.** The lockfile's format is unchanged. It lists what the layer's interpreter finds: the layer's Conda packages, then the base's of other names (only a package a runtime `remove` dropped from the layer), the layer's pip distributions, then the base's not shadowed by one of the same name, without the distributions a Conda package owns. Revision 0 is the base alone, so the image's lockfile has the same packages as before, and what runtime installs added is the difference from revision 0, which a job sandbox's replay installs into its own layer and compares as before. The package fingerprint is two halves: the layer's places, by their entries' sizes and times as before, leaving out the layer's copies of base records (`"sandbox_science": "base"` in the record), and the base's identity, by its packages' names alone. A copy counts as a copy by its time: the base record's, as the build writes it, or `provisioning.COPY_TIME`, which the worker gives every copy it writes itself, over any base. An image rebuilt with the same packages leaves the fingerprint unchanged; one with other packages under a retained workspace changes the second half only, which the worker records as a new revision rather than a recovery hold ([compatibility](COMPATIBILITY.md#research-images-and-the-worker)). A workspace whose seed keeps no file times (OpenShell's init container on Kubernetes, [Kubernetes](KUBERNETES.md#persistent-research-prefix-increment)) is the exception: its copies have the seed's times, so the layer's half counts them as its own packages until the layer first moves, which settles them and reports the base it moved onto and the halves it found (below). The binding inventory scans the base's records with the layer's.

**A new base under a kept layer.** When the executor starts and the layer's marker names another base identity than the image's, it moves the layer onto the new base before anything reads its packages (`provisioning.rebase_layer`): the layer's copies of base records, and their copied scripts and links, are replaced by the new base's, for every package the layer has not installed itself; a package installed in the layer, by Conda, pip or uv, keeps its record and files, and what the new base has in `bin` and `lib` for a package Conda replaced in the layer stays out. Entries of packages the new base dropped go, and links into the base that no longer resolve. What stays as it is, whatever it holds, is every file in `bin` or `lib` that no record of the layer's own claims: a program research code put there itself, and the layer's copy of a script that only a base distribution's `RECORD` names (G6K's nine, in crypto-base), since the base's `RECORD` files say what the base holds, never what the layer's entry of that name is. Where the new base has a file of that name too, the move says in its notes that the layer's is what runs. An entry that a copy of a base record names is that package's and follows it, patched in the layer or not, since the copy would otherwise name a version that is not what runs: a patched `cython`, `sphinx-build` or `isympy` is this image's copy again. The exception is an entry a record in the layer claims as well — a Conda record of the layer's own, or a `RECORD` of a distribution pip or uv installed there, which may name a program in `bin`, the interpreter's own link included: what an install in the layer put there is the layer's and stays, and the move says in its notes that this image's file of that name is not what runs — unless the layer holds that entry as a link into a base path this image no longer has, which the sweep of links that no longer resolve takes away, so no note claims it stays. A `RECORD` is a file in the layer like any other, so research code can write one itself; what that buys it is the same note, not silence. Where this image has that package as the copy names it, build and all, the move says in its notes that the entry was not this image's copy of it and is again, so that a change made in the layer is not lost in silence; of a package the image changed it says nothing, since the base's old file went with it and an upgrade reads the same as a patch. The pins become the new base's and Python's (pins added by hand are not kept); the marker names the new base and the image's revision. Then the lockfile follows the new base.

The layer's path is used as it was given, `/opt/sandbox-science`, in everything the move writes: the records' file lists, the copied scripts and their shebangs, and the links. Only the lock file follows the link to the layer's own directory, since `/opt` is read-only in every supported deployment: starters take turns on `/sandbox/.sandbox-science-prefix.lock`, an exclusive `flock` on the workspace's own file system, and the executor also waits for the environment's package lock, which a package command holds while it changes the layer. The file may stay in place; deleting it is harmless. A starter that waited for another finds the layer moved and does nothing; one that waits longer than 60 s (a stuck package command or mover) reports `the layer stays over its old base` with the reason and starts over the old base's records, which the worker hears of in the hello below.

Research code writes the workspace, so the move clears what it finds where it must write, and what it cannot clear holds the environment instead of passing unnoticed. **Cleared:** whatever stands at a path the move writes — a record's path, the pins, the marker, an entry in `bin` or `lib`, the layer's `site-packages`, a leftover of the move's own names, or the lock beside the layer, which no sweep in the layer reaches — and the directories those paths lead through inside the layer, so a regular file, a dangling link or a FIFO at `conda-meta`, `bin`, `lib` or `lib/python3.N` is replaced as one at `site-packages` is. A directory goes with what it holds, and one made unwritable is given its permissions back and removed, since the workspace's own user made it so; a regular file, a link, a socket or a FIFO is replaced whole by the write itself. A directory the clearing cannot even list gets its permissions back too, but not in time for that pass: that move ends naming it (below) and the start after it removes the tree. At the lock path, a directory, a link or a socket is cleared away and the lock made afresh, while a file research code only took the permissions from keeps its inode, which another starter may hold: what that trusts is that nothing in the workspace keeps anything of its own at the platform's lock path, not that the lock alone keeps two starters apart — research code can part them by deleting the file, which is why the move writes every file whole and the next start finishes it.

**Held, with the reason:** the layer is the workspace's to write, so clearing cannot reach everything. Above the layer the platform touches one path, the lock beside it: a directory there that cannot otherwise be removed has the owner permissions of its own path and of that path's parent restored, and the lock's parent is the workspace's own root. The permissions taken off a directory the move writes into (`conda-meta`, the layer's `site-packages`), and a workspace directory the lock itself cannot be created in, each end the move; so would a shape nobody has thought of. The move raises then, naming the path it could not use, rather than becoming a stranger error from a later write; the start reports `the layer stays over its old base` with that reason ([worker](WORKER.md#persistent-research-prefix-continuity)), and where the workspace prefix is required the worker logs the path and puts the environment on a `workspace-prefix` recovery hold, so no lockfile or binding inventory reports as settled on this image's base a layer whose move is unfinished. Which records such a layer holds depends on how far the move got: a failure at its last step, writing the notes, has already written every record, entry and pin of this image's base, while one before any record is written leaves an older image's; neither is accounted for by a move the layer can report. The way out keeps the workspace: clear what the reason names, and a later start moves the layer and ends the hold against the packages there are. Putting the image the layer is on back does not end a hold whose move had already begun: the marker says `"moving"` from the first step of the move, and a layer whose marker says so is over another base whatever image it runs under, so the start under the old image moves it again and ends on the same path. A failure at any step before that marker is written is the exception: the environment's package lock and the layer's own lock, which a move takes first; the base's records, read before the layer's; the directories the move's paths lead through, which it makes again; the sweep of what a killed start left at the move's own names; and the write of the marker itself, which is a file in the layer like any other. None of them leaves a marker that says a move began, so there the old image finds the layer over the base it names, with no move due and nothing reported, and the hold ends at that start. Two shapes reach the layout check's hold of the same kind instead, since neither leaves a move due: a marker it cannot read (the layer then names no base) and settings it cannot read (`pyvenv.cfg`, whose version line is then not rewritten).

A start can be killed at any moment of the move — a daemon's bootstrap gives a start about 15 s ([worker](WORKER.md#sandbox-daemon-and-recovery)) — and the next start finishes it. Every file is replaced whole, the new base's records come before the old ones go, and nothing the new base still has is ever missing, the interpreter's link above all. The marker says `"moving"` until the move ends, so the next start works through the layer again even when the deployment went back to the image it came from, which moves the layer back; until it ends, the marker still names the base the layer came from, and a start reports no move onto this one. The layer's copies carry `COPY_TIME` from the step that follows the marker's write, so from there on the layer's half of the fingerprint is its own packages' alone however the move goes; a move that fails at that write itself leaves the copies the times they had, and until the old image's start reads them against its own base's records again the layer's half counts every copy as its own package. The half in the marker is the one the layer reads once the move has written every record, a copy no reader can parse included.

Every start tells the worker of the last move in its `hello` (`layer_rebase`): the base the layer has moved onto, the halves of the fingerprint that moves found, by which the worker recognises the packages it recorded, and the notes of the move (`prefix_continuity.LayerMove`). The worker may never hear from the start that made it — it was killed, or its sandbox was recycled before its hello was read — so each start reports it until the layer's own packages change. A seed that keeps no file times leaves a half no later start can compute again, which no half the move names can stand for: there the worker accounts for the layer by the move onto the very base the start reports, since nothing else can, and a hold would otherwise outlive the image rollback that clears one today ([compatibility](COMPATIBILITY.md#research-images-and-the-worker)). The notes go to the one revision the new base makes ([worker](WORKER.md#persistent-research-prefix-continuity)): a package installed in the layer that the new base leaves without a dependency, that stays over the new base's version of the same package (a Conda, pip or uv install alike), or that was installed for a Python version the new base no longer has; a file of the layer's own that stays in place of this image's; and an entry of a package this image has unchanged that was not its copy and is again. The marker holds at most 16 notes and 2,560 bytes of them, the line counting those left out included, and the last says how many it leaves out. A move that failed is reported too: the worker logs the reason, which names the path in the way, and where the workspace prefix is required it holds the environment until a start moves the layer (above). The next start tries the move again.

**Workspaces seeded from an earlier image.** Their `.sandbox-science-prefix` is that image's whole environment, without the layer's marker, and `/opt/sandbox-science` links to it in either image: the executor finds a whole prefix (its interpreter is no virtual environment), checks the frozen links as before, and keeps using it, runtime installs included, until the environment is recreated from a newer image. Nothing is migrated in place. The worker's layout check chooses by the marker: a layer must name `/opt/sandbox-science-base`, have the virtual environment's settings and interpreter link above, and run under that base; a whole prefix must have no `pyvenv.cfg`. Anything else fails the layout and puts the environment on a recovery hold, as a missing prefix does. Images of this layout need the worker of the same change, which still serves earlier images; the frozen trees' manifest, in `minimal` too (with no trees), is at version 2, which an older worker's layout check refuses ([compatibility](COMPATIBILITY.md#research-images-and-the-worker)).

**The seed.** A new workspace receives the layer (linux-64, 2026-10-26): in crypto-base 1,691 entries (555 files, 1,130 links; 3.3 MB) instead of the environment's 60,896 (2.65 GB), in minimal 284 entries (94 files, 184 links; 0.17 MB) instead of 16,317 (271 MB). Copying `/sandbox` file by file with a sync after each file, as the seed does, into an empty directory on babbage's NVMe disk took 6.9 s and 6.5 s for crypto-base and 1.0 s and 0.9 s for minimal; the earlier images' `/sandbox`, copied the same way at the same time, took 795 s and 138 s. The machine was busy with other test runs then (a load of 6 to 10), so these are slower than the 290 s of the 2026-10-24 measurement below; the ratio is what carries over. (Those copies were of the first layout, which linked every program; copying scripts instead adds 168 small files and changes nothing measurable.) Most of the layer is its entries for the base's programs (167 script copies and 409 links in crypto-base) and shared libraries (721 links) and the base's 384 records. The workspace keeps what runtime installs add, and an image's revision 0 lockfile is the base's lockfile: 384 Conda packages (383 before `pari-elldata`) and three pip distributions in crypto-base, and 62 Conda packages in minimal.

### Prefix layout

OpenShell copies the image's `/sandbox` into every new environment's workspace (on Kubernetes, a volume, by its init container, which writes and syncs each file and must finish within a fixed 5-minute grace; [Kubernetes](KUBERNETES.md#persistent-research-prefix-increment)). Images before the [layer](#the-environment-outside-the-workspace-b11) seeded their whole environment, so the research images leave out of it what a sandbox never reads and keep what no runtime install may change in a read-only path (the owner's decision of 2026-10-24). Both still apply to the base: trimming keeps the image smaller, and workspaces seeded from those earlier images link to the frozen trees. `images/common/prefix_layout.py` does it, as root, in the build step that installs the lockfile, so that no image layer keeps what it removes or moves; the record step checks the result with the layer's (`prefix_layout.py check … --layer`) and fails the build otherwise.

**Trimmed** (both research profiles):

- documentation: `share/doc` (license texts stay), `share/man`, `share/gtk-doc` and conda's package test files, `etc/conda/test-files`. `share/info` stays: Maxima reads its help index there as it starts, and it is 65 files;
- static libraries (`lib*.a`) that have a shared library of the same name beside them, such as `lib/libpari.a` beside `libpari.so`; the linker takes the shared one anyway. The compilers' own archives in their trees (`libgcc.a`, `libstdc++.a`, the sysroot's `libc_nonshared.a`) and an archive with no shared library beside it (NumPy's `libnpymath.a`, ECL's modules) stay;
- Jmol and its Java runtime (400 MB, 2,400 files), which crypto-base's lockfile no longer has: the environment names `sagelib` and the `sage` metapackage's other dependencies instead of `sage`, whose only addition they were. Sage shows 3D plots with three.js (`threejs-sage`). A runtime `micromamba install sage` or `jmol` would bring Java back; nothing else in the environment depends on them.

**Frozen** (crypto-base): GAP (`share/gap`), Giac (`share/giac`), Maxima's data (`share/maxima`), ECL's library tree (`lib/ecl-24.5.10`) and the compiler toolchain (`lib/gcc`, `libexec/gcc`, `x86_64-conda-linux-gnu` or `aarch64-conda-linux-gnu` with its sysroot) move to `/opt/sandbox-science-frozen/<the same relative path>`, owned by root and writable by nobody else. The base keeps an absolute link at each original place (in an earlier image, the workspace prefix did, and the workspace copy copied it as a link).

- The relative layout is the prefix's, so a relative path from one frozen tree to another, as the compilers use (`lib/gcc/…/../../../../x86_64-conda-linux-gnu/bin`), resolves the same. A relative link that left its tree, such as `lib/gcc/…/libgomp.so -> ../../../libgomp.so`, is rewritten to the absolute path through the prefix.
- Programs stay out of the frozen trees when they find their libraries through `$ORIGIN`, which the dynamic linker resolves from their real place: Maxima's binary (`lib/maxima`, one file) stays in the prefix. The build's check runs `ldd` on every program and library in the frozen trees.
- The compilers' own specs (`conda.specs`) name the prefix's `include` and `lib` absolutely, so `gcc p.c -lpari -lgmp` and Sage's `cython()` find the prefix's headers and shared libraries as before.
- The Conda packages that own a file in a frozen tree are pinned at their installed build in `conda-meta/pinned` (in crypto-base on linux-64: binutils_impl, conda-gcc-specs, ecl, gap-core, gap-defaults, gcc_impl, gfortran_impl, giac, gxx_impl, kernel-headers, ld_impl, libgcc-devel, libstdcxx-devel, maxima and sysroot). micromamba honors it: a solve that would replace one fails (`pin on gap-core ==4.15.1 h60ec763_2 is not installable`) rather than writing through a link into the read-only path, and the worker's provisioning reports that the package is frozen in the image and that only a new image changes it. Packages beside them install and upgrade as before. The pin file is in the workspace, where research code can remove it; the read-only path is what holds.
- `/opt/sandbox-science-frozen/manifest.json` lists the trees and the pinned packages. In a whole prefix seeded from an earlier image, the worker's prefix check (`workspace_prefix.py`, in the executor's `hello`) requires each tree to be the image's exact link, or a directory of the prefix's own in a prefix seeded before the image moved it; a link anywhere else, or one behind a linked parent directory, fails the layout and puts the environment on a recovery hold, since it would put other files behind packages the lockfile names unchanged. The split changes no `conda-meta` record or package metadata directory, so the package fingerprint is the one the same packages had before; the build checks that too.
- Workspace checkpoints store the links as links (`checkpoint_stream.py` never follows one); a checkpoint restores onto an image with the same frozen trees.

In numbers (linux-64, 2026-10-24), when the environment was still copied into each workspace: crypto-base's went from 5.34 GB in 100,918 entries to 2.65 GB in 60,897 entries (53,240 files, 1,694 links), and the frozen trees hold 1.64 GB in 24,093 entries. Copying it file by file with a sync after each file, as the seed does, onto a new volume on babbage's NVMe disk took about 500 s before and 290 s after (two runs each; a cluster volume is slower). Most of what remained was Python's `site-packages` (about 42,000 files); since the [layer](#the-environment-outside-the-workspace-b11) none of it is copied. `minimal` freezes nothing: it has no heavy trees, and freezing the one linker link its Python brings (`x86_64-conda-linux-gnu/bin/ld`) would pin the linker against a runtime install of the compilers. Its trimming removes 395 documentation and test files and three static libraries (4 MB): minimal's environment holds 16,317 entries.

The orchestrator's sandbox gets no devices from the compiler (`compile_orchestrator()`), and needs only the prefix, read-only. The targets file's `orchestrator` entry must list it, beside the interpreter that may reach the services:

```yaml
orchestrator:
  binaries: [/opt/sandbox-science/bin/python*]
  filesystem:
    read_only: [/opt/sandbox-science]    # the harness's interpreter and packages
```

- `images/orchestrator/filesystem.yml` holds this section, and the tests apply it; `examples/openshell/targets.yaml` lists the same.
- Without it, Landlock refuses to start the harness's interpreter (`EACCES` from `execve`), as the tests show when given an empty section.

### The orchestrator image

The `orchestrator` image runs the normal launcher's agent runtime in a dedicated OpenShell sandbox (Z2 in the [threat model](THREAT-MODEL.md)). It owns root and child model/tool loops, model adapters and queue selection. A trusted host control service keeps durable repositories and validates scoped tool/state capabilities; the GUI remains independent. The compiled policy permits only the configured worker, model, control and optional MCP service endpoints. The normal launcher has no host agent fallback. Historical [lab 12](../.agents/docs/agent-reports/babbage-openshell-lab-12-2026-10-11.md) predates this transport and does not qualify its replacement behavior; the [confinement contract](specs/orchestrator-confinement.md) defines the required disposable acceptance. The image differs from the contract above in these points:

- **Harness.** `sandbox-science-harness` and its contracts are in the prefix, installed from wheels of `packages/contracts` and `packages/orchestrator` that `build.sh` builds from the checkout (`uv build`) and passes to the build as the named context `wheels`.
  - pip installs only those two, with `--no-deps --no-index`. aiohttp, pydantic and their dependencies come from the lockfile, in the minor versions `uv.lock` pins (aiohttp 3.14, pydantic 2.14); a test keeps them in step.
  - The build fails unless `pip check` passes and `sandbox-science-harness --help` runs. The image checks also require the control and agent runtime entrypoints to accept `--settings`.
  - Building the `orchestrator` target without the `wheels` context stops with a message, rather than looking for an image named `wheels`.
- **No kernels.** It has no ipykernel, jupyter_client or kernelspecs, and nothing else from the research profiles: the orchestrator runs no research code (D11). micromamba is there, from the shared base stage.
- **Read-only prefix.** The harness installs nothing at runtime, so `/opt/sandbox-science` is read-only, and the writable paths are `/sandbox` and `/tmp`. The runtime stores replaceable scratch/configuration under `/sandbox/runtime`; the durable control store and worker credential stay on the host.
- **Running it.** OpenShell's VM driver does not apply the image's `PATH`, so run the harness by its full path, `/opt/sandbox-science/bin/sandbox-science-harness`. Its first line names the prefix's `python`, which is what the targets file's `orchestrator.binaries` admits to the worker API and the model gateway.

### The MCP proxy image (retired)

The `mcp-proxy` image ran the MCP proxy in an OpenShell sandbox of its own, with a launcher, `mcp-proxy-run`, as its command, until the proxy retired on 2026-10-26 (D98, [MCP connectors](MCP-CONNECTORS.md#the-mcp-proxy-retired-2026-10-26)). Its recipe (`images/mcp-proxy/`, the Containerfile's `mcp-proxy` target), its in-image checks and its build, test and publication in `.github/workflows/arm64-images.yml` are deleted; `build.sh`, `lock.sh`, `test.sh` and the publication scripts take the other profiles only. An image already published stays in its private GHCR package until the owner deletes it. The agent's MCP client runs in the `orchestrator` image's sandbox instead.

Research runtimes must seed the image's `/sandbox` tree before mounting a fresh
workspace over it. An empty bind mount or tmpfs hides the layer, and with it the
interpreter's path, and cannot run these shared research images. Docker initializes a
new empty named or anonymous volume from image contents; `images/test.sh` uses that
behavior. Pinned OpenShell Kubernetes uses an explicit init-container copy into its
workspace PVC ([details and capacity configuration](KUBERNETES.md#persistent-research-prefix-increment)).
An existing workspace must retain its original prefix, a layer or a whole prefix
seeded from an earlier image; do not delete or reseed it to disguise a failed
initialization or recovery. The copy is the layer only (about 1,700 entries in
crypto-base); interrupted upstream seed and native ARM64 execution remain live
qualification gates.

## Pinned sources

Every download is pinned and checked:

| Source | Pin | Check | License |
| --- | --- | --- | --- |
| Ubuntu 24.04 | `docker.io/library/ubuntu:24.04@sha256:541f4bc68ba6724c7bbf055e3f8e9fd1be134f690a5521a22e7904249ed82f09` (24.04.5, rebuilt 2026-12-14) | Image digest | Ubuntu's packages, each under its own license |
| Ubuntu packages | The archive as it was at snapshot `20261222T000000Z` ([snapshot.ubuntu.com](https://snapshot.ubuntu.com)); the record lists each version | apt's signed indexes | Each package's own (`/usr/share/doc/*/copyright`) |
| micromamba | Release `2.10.0-0` from `mamba-org/micromamba-releases`, a static binary | Its published SHA-256 | BSD-3-Clause, with bundled libraries under MIT, OpenSSL and similar terms |
| Conda packages | `images/<profile>/conda-lock.yml`: every package from conda-forge for linux-64 and linux-aarch64 | Each package's SHA-256, which micromamba checks | Each package's own; listed in the record |
| G6K | `fplll/g6k` at `c71e084dd003e1ffbfe8c91a7211b0ce9da22245` (2025-11-09, version 0.1.2) | Git commit hash | GPL-2.0-or-later |
| lattice-estimator | `malb/lattice-estimator` at `67e4e7d7f658b572128c22698a0fb6226e1e8358` (2026-11-27) | Git commit hash | LGPL-3.0-or-later |
| pdf_oxide | 0.3.78 wheels from PyPI (`images/crypto-base/requirements.txt`) | pip `--require-hashes` | MIT OR Apache-2.0 |
| The harness (orchestrator) | `packages/contracts` and `packages/orchestrator` from this checkout, built into wheels by `build.sh` | Not downloaded: the image's tag and record name the commit, `-dirty` when the sources have uncommitted changes | MIT |

`ca-certificates` for reaching the snapshot service over TLS comes from Ubuntu's current archive in a throwaway build stage; the images get it from the snapshot like every other Ubuntu package.

The services' wheels are built by `uv build` with the packages' build backend, hatchling, which uv takes from PyPI (or its cache) as for any build of the repository's packages. It is not pinned, but it only assembles the packages' own files and metadata into the wheels.

Versions in the orchestrator image: Python 3.14.11, aiohttp 3.14.5, pydantic 2.14.4 with pydantic-core 2.50.5, PyYAML 6.0.5 with LibYAML (`yaml` 0.2.7), google-re2 1.1.20261208, and the Markdown parser, markdown-it-py 4.2.0 with mdurl 0.1.2 and mdit-py-plugins 0.6.1. These are the versions in `uv.lock` too (a test holds the minor versions together). PyYAML before 6.0.5 has CVE-2026-142207, a quadratic parse of base-60 integer scalars in `safe_load`. conda-forge's multidict and frozenlist are built for each platform and Python (`linux-64` and `linux-aarch64`, `py314`), not as `noarch` packages.

Notable versions in crypto-base: Python 3.14.10, SageMath 10.9, PARI 2.17.3, fpylll 0.6.4, fplll 5.5.0, FLINT 3.3.1, Singular 4.4.1, GAP 4.15.1, Maxima 5.49.0, GCC 15.3, Cython 3.3.1, TeX Live 2023 (Ubuntu `2023.20240207-1`), poppler-utils 24.02.0, qpdf 11.9.0. The `sage` metapackage's dependencies, which the environment lists, bring R too; OpenJDK, which came with Jmol, is gone ([prefix layout](#prefix-layout)).

TeX comes from Ubuntu (`images/crypto-base/apt-packages.txt`): the LaTeX base, recommended and extra collections, the science, pictures and publishers collections (so llncs, cryptocode, algorithm2e, algorithmicx, siunitx, thmtools, tikz-cd), the recommended fonts and cm-super, so that T1-encoded documents get Type 1 fonts rather than bitmaps. Ubuntu's TeX Live 2023 lacks the IACR classes (iacrtrans, iacrcc); a project can keep them in its own directory.

G6K has no conda-forge package. The build compiles it with the environment's compilers. Its configure script defaults to `-march=native`, which would tie the image to the build host's CPU, so the build disables that and targets a named CPU level instead: `x86-64-v3` (AVX2) on amd64 and `armv8.2-a` on arm64, set by the build arguments `G6K_MARCH_AMD64` and `G6K_MARCH_ARM64`. An amd64 host without AVX2 needs an image built with `x86-64-v2`. G6K's own optimisation flags are kept, the maximum sieving dimension is 128, and the record notes the level. The compilers stay in the image, since research code builds C and C++ too.

## Licensing

- **minimal.** The build checks every Conda package's license. Anything that is not permissive fails the build, except the runtime libraries that conda-forge's Python and ZeroMQ need, and the Ubuntu packages:
  - the GCC runtime (`libgcc`, `libgomp`, `libstdcxx`): GPL-3.0 with the GCC Runtime Library Exception, which leaves linked programs under any license;
  - `readline` (GPL-3.0-only), which only Python's optional `readline` module links;
  - `ld_impl` (GNU ld, GPL-3.0-only), a program that nothing links;
  - `keyutils` (LGPL-2.1-or-later), a library of Kerberos, which ZeroMQ links.

  Tier 2 admits the system libraries the base distribution requires ([licensing](LICENSING.md)); these are them.
- **crypto-base** contains GPL tools (SageMath, PARI, fpylll, G6K, GCC, …). The recipe and lockfiles are MIT; the image stays on the machines that build it and in a private registry. `build.sh` refuses to push.
  Its OCI metadata deliberately omits `org.opencontainers.image.source` so a new private GHCR
  package does not automatically inherit read permissions from this public source repository.
  The image's provenance report still records the source URL and revision. Verify package
  visibility and an unauthenticated pull denial after its first architecture upload and
  before adding further manifests or the shared index.
- **orchestrator** is checked like minimal, including the harness's two packages, which pip installs. Its only packages that are not permissive are the same runtime libraries of conda-forge's Python: the GCC runtime, `readline` and `ld_impl` (no `keyutils`, since it has no ZeroMQ). The harness's contracts are MIT and its orchestrator package `MIT AND Apache-2.0`, as their `pyproject.toml` declare them and the `record` check expects, and aiohttp, pydantic, the Markdown parser (markdown-it-py, mdit-py-plugins, mdurl), PyYAML and their dependencies are under Apache-2.0, MIT, BSD-3-Clause and PSF-2.0 (tier 1 in [licensing](LICENSING.md)).
- **The license label.** `images/<profile>/licenses.txt` lists the license expressions in the image: its Conda packages, the Python packages pip installed, the trees built from source, and `LicenseRef-Ubuntu-archive` for the Ubuntu packages. `build.sh` joins them into the `org.opencontainers.image.licenses` label. When a new lockfile changes them, the build fails and prints the new lines for the file. License names that are not SPDX identifiers become `LicenseRef-…` values.
  - **Checked before a build.** For the trusted images, `uv run python scripts/check_licenses.py --image trusted-app` (and `trusted-worker`) reproduces the Python part without building: it exports the locked requirements as `build_trusted.sh` does, reads each wheel's license as the build does (the synced environment's copy at the locked version, else the locked wheel fetched by hash) and normalizes it with the build's own `normalize`. It fails for a license the wheels carry that `licenses.txt` lacks (or a wheel whose license is undeclared or outside tier 1), and warns about entries no wheel carries. It cannot see the Conda bootstrap's licenses (read from the image's `conda-meta`; the warning names these entries), the Ubuntu packages (the label always adds `LicenseRef-Ubuntu-archive`), or Node and the OpenShell CLI (in the image record, not in the label), so the build remains the final check. CI and the pre-push list in the conventions run it.

## Building

```bash
images/build.sh minimal
images/build.sh crypto-base
images/build.sh orchestrator
```

- **Result.** The image is loaded into the local image store as `sandbox-science/<profile>:<short SHA>`, naming the last commit that changed what the profile's build reads, with `-dirty` for uncommitted changes there (`images/revision.sh`):
  - every profile: `Containerfile`, `.dockerignore` and `common/`, and the profile's directory, such as `minimal/`;
  - orchestrator: also `pyproject.toml` and `src/` of `packages/contracts` and `packages/orchestrator`, which its wheels are built from;

  `recipe_packages` in `revision.sh` lists each profile's packages, for the tag and for `build.sh`. Changes to the scripts, the tests, another profile or anything else leave the tag alone. The script prints the tag, the image digest, its size and the build time. It never pushes.
- **orchestrator** needs `uv`: `build.sh` first builds its wheels into a temporary directory, which it removes afterwards.
- **Options.** Further arguments go to `docker buildx build`, such as `--no-cache` or `--build-arg G6K_MARCH_AMD64=x86-64-v2`. `PLATFORM` selects `linux/amd64` or `linux/arm64` (by default the host architecture), and `BUILDER` selects a buildx builder. The Mac builds Linux ARM64 images, not native macOS images.
- **Rebuilds** install the same packages; they are not bit-for-bit identical.

Sizes, as built on babbage (Ryzen AI Max+ 395, 32 threads, Docker 29.1 with BuildKit's `docker` driver):

| Image | Compressed | Unpacked |
| --- | --- | --- |
| `minimal` | 135 MB | 374 MB |
| `crypto-base` | 2.34 GB | 6.2 GB |
| `orchestrator` | 127 MB | 364 MB |

Build times from empty caches depend mostly on snapshot.ubuntu.com, which served several MB/s for the first builds and 0.25 MB/s half an hour later:

| Step | Time |
| --- | --- |
| Ubuntu's package indexes and `ca-certificates` (every image) | 14 s to 200 s |
| minimal's 62 Conda packages (71 MB to download) | 3 s |
| crypto-base's 125 Ubuntu packages (264 MB, mostly TeX) | 2 min to 19 min |
| crypto-base's 393 Conda packages (1.44 GB) | 23 s |
| orchestrator's Conda packages (about 63 MB to download) | 2 s |
| G6K | 30 s |
| Writing crypto-base into the local image store | 2.5 min |
| **minimal in all** | 2.4 min measured at 0.25 MB/s; about 30 s at the faster rate |
| **crypto-base in all** | 25 min at 0.25 MB/s (22.6 min measured with the shared steps cached); about 6 min at the faster rate |
| **orchestrator in all** | 71 s with `--no-cache`, 54 s of it for Ubuntu's indexes and `ca-certificates`; 8 s with the shared base stage cached, including the two wheels |

In the orchestrator image the Conda prefix takes 239 MB, mostly Python itself; the harness and its contracts take 0.3 MB. In crypto-base the Conda prefix took 5.2 GB before its [trimming and frozen trees](#prefix-layout), of which the compilers took 0.76 GB, GAP's data 0.39 GB and OpenJDK 0.3 GB (for Jmol, which the `sage` package brought); TeX takes 0.57 GB. Now the base `/opt/sandbox-science-base` holds 2.65 GB, `/opt/sandbox-science-frozen` 1.64 GB and `/sandbox`, the layer, 3.3 MB.

## Lockfiles

`images/lock.sh [profile…]` solves `images/<profile>/environment.yml` again into `conda-lock.yml`, for linux-64 and linux-aarch64; without arguments, for every profile.

- It runs conda-lock 4.1.0 from a throwaway environment (`uvx`), or the executable `CONDA_LOCK` names.
- It solves with the micromamba release the Containerfile pins, checked against the same SHA-256.
- The solve assumes Ubuntu 24.04's glibc (2.39) and generic CPUs (`images/common/virtual-packages.yml`).

After locking, review the diff, build, and update `licenses.txt` if the build asks for it.

crypto-base's `pari-elldata` entries were added to its lockfile by hand, from conda-lock's solve of the amended `environment.yml`, because a fresh solve would also have moved about a hundred other packages; the lockfile's `content_hash` lines are the ones conda-lock computed for that environment file, and the next full `lock.sh` run replaces both. Nothing in the build or the tests reads `content_hash`.

tornado moved to 6.6.2 in both research lockfiles the same way, for its security fixes: it is now named in each `environment.yml` with that floor, `conda-lock lock --update tornado` solved over the existing lockfile, and only tornado's two entries and the `content_hash` lines were taken from that solve. A lockfile may therefore be older than its `environment.yml`; a test checks that every locked version still meets the file's constraints.

orchestrator's lockfile of 2026-12-25 was solved against conda-forge's repodata as it stood on 2026-12-11, so that nothing in it was younger than two weeks. `lock.sh` has no switch for such a date: a fresh solve the same day also moves multidict (7.3.0) and the GCC runtime libraries.

## Tests

`images/test.sh <profile> [image]` runs `images/checks/check_image.py` in the image twice. Each time it runs as uid 1000, with no capabilities, `no-new-privileges`, a read-only root filesystem, a populated workspace volume at `/sandbox` and tmpfs at `/tmp`, and for the research profiles a volume for the Conda prefix:

- **container**: as a container driver would run the image;
- **landlock**: the same, under a Landlock ruleset like OpenShell's: its baseline, the devices, the frozen trees' and the base's paths and `/sys/fs/cgroup` the compiler adds (none for `orchestrator`), and the paths above. A check confirms that the ruleset is in effect.

Both modes give the container a cgroup namespace of its own (`--cgroupns private`), as Kata and Kubernetes give a sandbox, so on a cgroup v2 host `/sys/fs/cgroup/cpu.max` is the container's. On a cgroup v1 host the file is absent, and the `cgroup-cpu` and `joblib-loky` checks below say so.

In the research profiles the checks start the worker's executor as the OpenShell backend does (`python -I /sandbox/.sandbox-science/executor.py --stdio --root /sandbox/project`), so kernels start through jupyter_client with the executor's environment. As the worker's first sync of an environment does, the check opens the executor's package admission after `hello` (`package_gate`, generation 0, `ready`): the executor holds it from its start and admits no shell or cell until then. Each shell and cell carries the check's own time limit:

| Check | What it shows |
| --- | --- |
| `identity`, `filesystem`, `record` | uid 1000 is `sandbox` with home `/sandbox`; only the declared paths are writable, not the base or the frozen trees; the image record names the profile, and there is no OpenShell image policy |
| `layer` | `/sandbox` holds only the layer (at most 5,000 entries): its marker names the base, its Conda records are the base's without their files, and `/opt/sandbox-science/bin/python` runs with the layer as its prefix and the base below |
| `layer-moves` | A rebuilt image under a kept workspace ([the environment outside the workspace](#the-environment-outside-the-workspace-b11)): the layer is given an older base's marker, a copy of a base record with an older version, a record and program of a package that base had, a changed script copy and a lost library link. Starting the executor moves the layer onto the image's base, which its `hello` reports with the half the layer read before; its records, scripts and links are the base's again, the lockfile is the packages there are, and a second start moves nothing. The checks after it run on the moved layer; should the start fail, however it fails, what this check forged is put back, so those checks run on the layer it found (a move that failed part way keeps its own writes: the copies' times and the pins) |
| `scheduler-shim`, `signal-shim` | The native shims under `/usr/local/lib/sandbox-science/shim/<source-sha256>/` load and return their source's SHA-256; the scheduler shim sets the calling thread's scheduling and refuses another thread's; the signal shim's `kill` ends a child. The executor is started naming the signal shim, as the worker names it, for the held runs below |
| `executor` | The executor's `hello` lists `python` and the `jobs` feature, and in crypto-base `sage` and the `pdf` feature too |
| `python-kernel`, `tools-on-path`, `multiprocessing` | A Python cell runs with the prefix's interpreter; the environment's programs are on `PATH`, and its `python`, the package-command wrappers' stand-in first on `PATH`, runs the prefix's; `multiprocessing` locks, pools and process pools work |
| `cgroup-cpu` | A Python cell reads `/sys/fs/cgroup/cpu.max` as joblib's loky does: where the file exists, opening it must succeed. Under the Landlock mode this fails without the compiler's `/sys/fs/cgroup`. Where the file is absent, the check passes and says it proved nothing |
| `held-run` | A delegated run's shell and Python cell, held to its write area as the worker holds them ([worker](WORKER.md#a-delegated-runs-processes)): they start in the area and write there and in `$TMPDIR`; an input file and the layer are refused; a Python pool works; the shell's `kill` ends its own `sleep` and `timeout` works (the signal shim), while its `kill -0` of the executor is refused; in crypto-base a held Sage kernel runs gp and Singular through pseudo-terminals, and libgap. Under the Landlock mode, this ruleset is nested in the OpenShell-like one |
| `sage-kernel`, `sage-interfaces` | A Sage cell computes in GF(17) and preparses `2^10`; gp and Singular start through pseudo-terminals, and libgap works |
| `frozen-trees` | crypto-base's [frozen trees](#prefix-layout) are behind the image's exact links, read-only and pinned; GAP, Maxima and Giac answer through Sage, and `gcc -lpari -lgmp` builds and runs a program with the frozen compilers |
| `fpylll`, `g6k`, `lattice-estimator` | LLL on a 60-dimensional q-ary lattice; a G6K sieve in dimension 50; the primal uSVP estimate for Kyber512 |
| `latexmk`, `pdftotext`, `pdf-oxide` | `latexmk -pdf` builds an llncs document with T1 fonts, amsmath, cryptocode, algorithmicx, TikZ and cleveref, with no bitmap fonts in the PDF; `pdftotext`, `qpdf --check` and pdf_oxide read the result |
| `pdf-tools` | The worker's PDF operations ([PDF sources](specs/pdf-sources.md)) through the executor and its helper, copied beside it: page facts, line anchors, search and a page render, with the image's pdf_oxide |
| `runtime-install` | micromamba and pip install packages into the layer, never the base, and a new kernel imports them; micromamba's `xz-tools` finds the base's `liblzma` through the layer and runs (needs conda-forge and PyPI; `NETWORK=0` skips it) |
| `runtime-upgrade` | micromamba replaces base packages in the layer: `pygments<2.19` (it has a command, which the layer's copy becomes) and, in crypto-base, `networkx<3.6.1`, which Sage depends on; Sage keeps its record, the replacements import and run, and the lockfile equals the layer's records and `importlib.metadata`. In crypto-base the dry run of `sympy<1.14` unlinks Sage without linking it, the JSON the provisioning tool refuses such a request by (needs conda-forge) |
| `joblib-loky` | pip installs joblib, which neither image has, and its dependency cloudpickle into the layer; a cell runs `Parallel` with its default backend, loky, and loky's `cpu_count()`, which reads the cgroup's CPU limit, and the count is between 1 and the machine's CPUs (needs PyPI; `NETWORK=0` skips it) |

In the orchestrator image they run the harness by its full path, with only `HOME` and a system `PATH` set, as an OpenShell sandbox runs it:

| Check | What it shows |
| --- | --- |
| `identity`, `filesystem`, `record` | As above, except that the prefix is readable but not writable, and the record lists the harness's two packages as MIT |
| `harness-cli` | `sandbox-science-harness` is in the prefix's `bin/`, starts the prefix's `python`, and prints its help and that of `run`, `project` and `session` |
| `harness-imports` | The harness, its contracts, aiohttp, pydantic and pydantic-core import from the prefix; the versions |
| `no-kernels` | No kernelspecs, and no ipykernel, jupyter_client or pyzmq |
| `harness-state` | `project create` and `project show` keep a project record under `/sandbox` (`--state-dir`) |
| `harness-run` | `run` with a scripted model, against a stub of the worker API on loopback: the stub speaks the worker protocol of the image's contracts package (its `X-Worker-Protocol` header), the harness sends its token, reads the capabilities and prints the model's answer |

`images/tests/test_images.py` runs the same checks from pytest, one test per check and mode. It runs only when `SS_IMAGE_TESTS` names images Docker can see, such as `SS_IMAGE_TESTS="sandbox-science/minimal:abc1234 sandbox-science/crypto-base:abc1234" uv run pytest images`; CI skips it. `images/tests/test_recipes.py` runs in CI. It checks:

- the pins and the lockfiles, and that the services' lockfiles have every requirement of the packages they install, in the minor versions `uv.lock` pins, and the same Python;
- that each profile's tag covers every file its build reads, and that the services' images install every repository package theirs depend on;
- the declared filesystem sections against the compiler's model and the example targets file;
- the license helpers.

What the checks show about the paths:

- Under the research ruleset without `/var/lib/texmf`, pdflatex cannot find its format file, so that path stays in the section. Nothing beyond OpenShell's baseline, the compiler's devices, image trees and cgroup, and the two declared paths is needed: Sage's pseudo-terminal interfaces, `multiprocessing`, joblib's loky, runtime installs and the PDF tools all work.
- Under the research ruleset without `/sys/fs/cgroup`, where the container has a cgroup namespace, reading `cpu.max` is refused, and loky's `cpu_count()` and joblib's `Parallel` fail with it.
- Under the orchestrator's ruleset without `/opt/sandbox-science`, Landlock refuses to start the prefix's interpreter. With it, the harness needs nothing else beyond OpenShell's baseline: no devices, and no `/dev/shm`.

## arm64

Native Linux ARM64 [qualification runs](https://github.com/regenscheid/sandbox-crypto/actions/runs/39331529252) built and tested all four profiles, including `crypto-base` with Sage and G6K, in container and Landlock modes with network disabled. This validates those images on that runner, not the Mac OpenShell runtime. The recipe has:

- the micromamba release and its SHA-256 for linux-aarch64;
- lockfiles that cover linux-aarch64: the same packages and versions as linux-64, apart from the compilers' architecture-named packages and two minor version differences (charset-normalizer, libglib) where a build was missing;
- pdf_oxide's aarch64 wheel hash;
- a G6K build for the target, compiled natively per architecture (D63) and aimed at the `armv8.2-a` CPU baseline. Pinned G6K includes the x86-only `immintrin.h` unconditionally even though it has a generic SIMD path, and gives its generic vectors explicit alignment that GCC 15's AArch64 argument ABI rejects. The ARM64 build applies the exact-match `patch-g6k-arm64.py` adjustment before configure; the AMD64 source is unchanged.

All four profiles now have published two-platform tags. `build.sh` loads one
platform into the local store for development and never pushes it.

The selected destination is GHCR under this repository's namespace:
`ghcr.io/regenscheid/sandbox-crypto/<profile>`. The manual image workflow's
`publish` mode uses native Linux AMD64 and ARM64 runners for every profile
(the research and service profiles by `images/test.sh`, the two trusted service
profiles `trusted-app` and `trusted-worker` by `images/test_trusted.sh`). Each
runner creates a `docker-container` Buildx builder and builds directly to a
run-specific GHCR architecture tag using BuildKit's registry exporter. It pulls
the resulting immutable digest and checks that exact image in container and
Landlock modes. The merge job starts only after all of the
build-and-check jobs pass. It resolves the run-specific tags to immutable digests,
checks platform, profile and recipe revision, and creates one two-platform tag per
profile in GitHub Actions. The manual `publish_scope=minimal` mode runs only the
two native minimal builds and their merge as a registry smoke test, and
`publish_scope=trusted` runs only the trusted service images (four builds, two
merges) without `crypto_base`. `all` covers all six profiles; selecting it
without confirming `crypto_base=true` fails input validation before any
publication job starts. Pull-request jobs remain read-only and cannot publish.

Every image package stays private (`.agents/handoff.md`, "Standing rules"); a
cluster reads them with the `ghcr-pull` Secret ([Kubernetes
prep](KUBERNETES-PREP.md#1-namespaces-and-the-pull-secret)). Before any build
pushes, a `check-visibility` job reads each package the run will push
(`gh api /users/{owner}/packages/container/sandbox-crypto%2F<name> --jq
.visibility`) and fails, naming each package that exists and is not private. A
package that does not exist yet is allowed; GitHub creates it on the first push,
and it may be created public, inheriting this public repository's visibility. So each platform job re-checks its
package after its push, and fails if GitHub created it public. The API cannot
change visibility: the owner sets the package private in its GitHub package
settings (Package settings, Danger Zone, Change visibility) and reruns. `crypto-base`
is stricter: its private package must already exist, so the workflow never creates it. The
`trusted-app` and `trusted-worker` packages were public from their first push
(2026-10-23) to 2026-10-26, which is why the check now covers every package. An architecture
digest may name an OCI index containing one image plus a provenance attestation.
`publish_index.py` resolves only its image leaf, accepts attestations bound to that
leaf, and verifies that the shared tag contains exactly the AMD64 and ARM64 images.
For manual recovery, with registry access configured, inspect a proposed index from
already-pushed digests:

```bash
python3 images/publish_index.py crypto-base ghcr.io/regenscheid/sandbox-crypto/crypto-base:REVISION \
  ghcr.io/regenscheid/sandbox-crypto/crypto-base@sha256:AMD64_DIGEST \
  ghcr.io/regenscheid/sandbox-crypto/crypto-base@sha256:ARM64_DIGEST \
  --private-registry-confirmed --dry-run
```

Run the same command without `--dry-run` to create the shared tag. The script
checks both source architectures, the profile and matching recipe revision labels,
then verifies the published index contains exactly those two digests. It refuses
`crypto-base` without an explicit confirmation that the destination package is
private. The operator must verify registry access before using this manual command;
Docker cannot infer privacy from a name. The prior `--load` then `docker push`
ARM64 path uploaded its layers but received `unknown blob` or HTTP 500 while
finalizing the manifest, even for an isolated minimal-image retry. The first
Actions publication attempt also returned HTTP 500 on both native architectures:
the default Buildx `docker` driver still used Docker's daemon push path. The
workflow now requires the `docker-container` driver for publication. The
[minimal smoke run](https://github.com/regenscheid/sandbox-crypto/actions/runs/39348114450)
verified its direct registry export; the [full publication run](https://github.com/regenscheid/sandbox-crypto/actions/runs/39348347538)
passed all eight pulled-digest container/Landlock checks and all four merges.
Each shared OCI index was independently inspected and contains exactly
`linux/amd64` and `linux/arm64`. All four GHCR packages are currently private;
`crypto-base` remains private as required by D46.

The `VM bootstrap mirror` workflow copies NVIDIA's
`nvcr.io/nvidia/base/ubuntu:24.04` index, pinned by digest, to
`ghcr.io/regenscheid/sandbox-crypto/vm-bootstrap:ubuntu-24.04` with
`skopeo copy --all --preserve-digests`, then checks that GHCR serves the same
digest and that the package is private. Its first run created the package as
public, inheriting this public repository's visibility, so the check failed after
the copy; set the package to private in its GitHub package settings before
relying on a rerun. It runs when its workflow file changes on
`dev` or `main`, or by manual dispatch. OpenShell's VM driver (v0.1.5 to v0.1.12) sends one
registry credential to both the bootstrap and sandbox pulls, and nvcr.io rejects
the GitHub token needed for `crypto-base`, so the Mac helper boots from this
mirror. To move to a newer NVIDIA image, change the digest in the workflow and in
`DEFAULT_BOOTSTRAP_IMAGE` in `scripts/mac_local.py`; a test keeps them equal.

## In OpenShell

Every image has run in OpenShell VM sandboxes on babbage, under the compiled policies:
- crypto-base for the M1 exit run ([lab 9](../.agents/docs/agent-reports/babbage-openshell-lab-9-2026-10-11.md)), so the VM driver handles its root filesystem;
- minimal, where runtime installs into the prefix work ([lab 11](../.agents/docs/agent-reports/babbage-openshell-lab-11-2026-10-11.md));
- both research images under the worker's external conformance suite, with Python kernels and the worker's file and publication semantics ([lab 23](../.agents/docs/agent-reports/babbage-openshell-lab-23-2026-10-12.md));
- the orchestrator image, running the harness ([lab 12](../.agents/docs/agent-reports/babbage-openshell-lab-12-2026-10-11.md));
- the retired mcp-proxy image, with its launcher as the sandbox's command ([lab 15](../.agents/docs/agent-reports/babbage-openshell-lab-15-2026-10-11.md)).

## Not yet done

- **Mac OpenShell acceptance.** The shared tags are published and verified on native Linux runners; a real Mac MicroVM lifecycle and Resume test remains open.
- **An SBOM** in a standard format (SPDX or CycloneDX) before a general release. The published `minimal` tag does not yet include one; the image record lists every package and license, but in its own format.
- **Restore and rebuild.** The record and lockfile are there; capturing an environment's changes and rebuilding it from the lockfile belong to the environment manager (W3, D48).

Research images also contain `/usr/share/sandbox-science/binding-inventory.json`, a
canonical static inventory generated after the final package installation by the
same scanner shipped to executors. Its version, extractor hash, package ownership,
source-built revisions, restriction provenance and coverage notes are recorded in
its content digest. No installed tool or skill helper is executed to discover
variable names. Runtime provisioning requires a new observation; the base image's
inventory is not treated as current after package changes. See the
[binding inventory contract](specs/skill-binding-inventory.md).
