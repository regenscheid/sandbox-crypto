#!/usr/bin/env bash
# SPDX-License-Identifier: MIT
# Check a profile image as a sandbox sees it: images/test.sh PROFILE [IMAGE]
# PROFILE is minimal, crypto-base or orchestrator.
#
# Runs images/checks/check_image.py in the image as uid 1000, with no capabilities, a read-only
# root filesystem and only the declared paths writable (docs/IMAGES.md, "Tests"):
#   container  a populated workspace volume at /sandbox for research, tmpfs at /tmp;
#              services use an empty tmpfs home and their read-only image prefix;
#   landlock   the same under a Landlock ruleset like OpenShell's: its baseline, the devices,
#              the frozen trees' and the base's paths and the cgroup the policy compiler adds to
#              research sandboxes, and the image's filesystem section
#              (images/common/sandbox-filesystem.yml, or images/<profile>/filesystem.yml for the
#              orchestrator's sandbox, which gets no devices).
# IMAGE defaults to the tag build.sh gives. MODES picks the modes (default
# "container landlock"); NETWORK=0 skips the runtime installs, which need conda-forge and PyPI;
# FILESYSTEM names another filesystem section to try. Prints one JSON line per check and exits 1
# if any failed.
set -euo pipefail

profile=${1:-}
case $profile in
  minimal | crypto-base | orchestrator) ;;
  *) echo "usage: images/test.sh minimal|crypto-base|orchestrator [IMAGE]" >&2; exit 2 ;;
esac
here=$(cd "$(dirname "$0")" && pwd)
worker="$here/../packages/worker/src/sandbox_science/worker"   # its in-sandbox files
image=${2:-}
if [ -z "$image" ]; then  # the tag build.sh gives
  # shellcheck source=revision.sh
  . "$here/revision.sh"
  recipe_revision "$profile"
  image="sandbox-science/$profile:$short"
fi
docker image inspect "$image" >/dev/null

# OpenShell's baseline (v0.1.12 and v0.1.14) for a sandbox whose policy has network rules, and
# its workdir.
baseline_ro=(/usr /lib /etc /app /var/log /proc /dev/urandom)
baseline_rw=(/tmp /dev/null /sandbox)
# The devices the policy compiler adds (sandbox_science.policy.openshell.SANDBOX_DEVICES_*).
devices_ro=(/dev/random)
devices_rw=(/dev/full /dev/ptmx /dev/pts /dev/shm /dev/tty /dev/zero)
# The research images' frozen trees and base, read-only (...policy.openshell.RESEARCH_IMAGE_READ_ONLY).
frozen_ro=(/opt/sandbox-science-frozen /opt/sandbox-science-base)
# The kernel interfaces research code reads (...policy.openshell.KERNEL_INTERFACES_READ_ONLY).
kernel_ro=(/sys/fs/cgroup)
# The image's own paths, as the targets file lists them.
filesystem=${FILESYSTEM:-$here/common/sandbox-filesystem.yml}
# Empty Docker volumes copy the image workspace, matching OpenShell workspace seeding.
workspace=(--mount type=volume,target=/sandbox)
case $profile in
  orchestrator)
    # compile_orchestrator() adds no devices, and the service's prefix stays read-only.
    devices_ro=()
    devices_rw=()
    frozen_ro=()
    kernel_ro=()
    filesystem=${FILESYSTEM:-$here/$profile/filesystem.yml}
    workspace=(--tmpfs /sandbox:rw,exec,uid=1000,gid=1000,mode=0755,size=8g)
    ;;
esac
list() { sed -n "s/^$1: \[\(.*\)\]\$/\1/p" "$filesystem" | tr -d ' ' | tr ',' ' '; }
read -r -a image_ro <<<"$(list read_only)"
read -r -a image_rw <<<"$(list read_write)"

checks=$(mktemp -d)
trap 'rm -rf "$checks"' EXIT
# The worker's in-sandbox files (SANDBOX_FILES in backends.py; a worker test keeps this in step).
cp "$here/checks/check_image.py" "$here/checks/landlock.py" "$checks/"
for name in binding_inventory executor executor_lifecycle executor_admission provisioning pdfhelper daemon request_frames capture sandbox_confine sandbox_files sandbox_processes sandbox_search sandbox_setup workspace_prefix; do
  cp "$worker/$name.py" "$checks/"
done
cp "$worker/shim/sched_self.c" "$worker/shim/signal_self.c" "$checks/"
chmod -R a+rX "$checks"

check_args=(--profile "$profile" --worker-files /checks)
network=(--network none)
if [ "${NETWORK:-1}" != 0 ]; then
  check_args+=(--network)
  network=()
fi

landlock=(python -I /checks/landlock.py)
for path in "${baseline_ro[@]}" "${devices_ro[@]}" "${frozen_ro[@]}" "${kernel_ro[@]}" "${image_ro[@]}" /checks; do
  landlock+=(--ro "$path")
done
for path in "${baseline_rw[@]}" "${devices_rw[@]}" "${image_rw[@]}"; do landlock+=(--rw "$path"); done
landlock+=(--)

status=0
for mode in ${MODES:-container landlock}; do
  case $mode in
    container) wrapper=() mode_args=() ;;
    landlock) wrapper=("${landlock[@]}") mode_args=(--landlock) ;;
    *) echo "test.sh: unknown mode $mode" >&2; exit 2 ;;
  esac
  echo "== $image ($mode)" >&2
  # A cgroup namespace of its own, as Kata and Kubernetes give a sandbox: /sys/fs/cgroup is the
  # container's cgroup, with its cpu.max (cgroup v2 hosts only).
  docker run --rm --name "ss-image-test-$profile-$mode-$$" \
    --user 1000:1000 --cap-drop ALL --security-opt no-new-privileges \
    --read-only --cgroupns private \
    --tmpfs /tmp:rw,exec,mode=1777,size=4g \
    --shm-size 1g \
    "${workspace[@]}" \
    --mount "type=bind,source=$checks,target=/checks,readonly" \
    "${network[@]}" \
    "$image" \
    "${wrapper[@]}" python -I /checks/check_image.py "${check_args[@]}" "${mode_args[@]}" |
    sed "s/^{/{\"mode\": \"$mode\", /" || status=1
done
exit $status
