#!/bin/bash
# Publishes oak's image with a prebuilt EROFS root, as Capsem's own catalog images are, so each
# VM mounts the root read-only instead of unpacking the image, which Capsem 0.7.2 gives 90
# seconds. See docs/capsem.md.
#
#  1. exports the image's filesystem and packs it as EROFS with the settings of Capsem's own
#     images (lz4hc level 12, 64 KiB clusters), owners shifted by 100000, where the workload's
#     user namespace maps them;
#  2. attaches it to the image as an `application/vnd.capsem.rootfs.erofs.v2` artifact whose
#     subject is the image's manifest, with its BLAKE3 as `org.capsem.rootfs.blake3`;
#  3. pushes the catalog `REGISTRY/oak/catalog:stable`, which binds the image's digest to it.
#
# Needs docker, python3, mkfs.erofs (erofs-utils 1.7 or later, for --tar), b3sum and oras.
# REGISTRY_CA names the registry's CA when it has a private one.
#
#   publish-rootfs.sh registry.example:5000/oak/agent:2026-12-16
set -euo pipefail
IMAGE="${1:?usage: publish-rootfs.sh REGISTRY/oak/agent:TAG}"
REGISTRY="${IMAGE%%/*}"
REPO="${IMAGE%:*}"
CA=()
[ -n "${REGISTRY_CA:-}" ] && CA=(--ca-file "$REGISTRY_CA")
WORK="$(mktemp -d "${TMPDIR:-/tmp}/oak-rootfs.XXXXXX")"
trap 'rm -rf "$WORK"' EXIT
cd "$WORK"

DIGEST="$(oras manifest fetch "${CA[@]}" --descriptor "$IMAGE" \
  | python3 -c 'import json, sys; print(json.load(sys.stdin)["digest"])')"

container="$(docker create "$IMAGE" sleep infinity)"
docker export -o rootfs.tar "$container"
docker rm -f "$container" >/dev/null
# mkfs.erofs takes the owners from the tar headers, so it keeps them without root.
mkfs.erofs --quiet --tar=f -Enosbcrc -zlz4hc,level=12 -C65536 \
  --uid-offset=100000 --gid-offset=100000 rootfs.erofs rootfs.tar
rm rootfs.tar
size="$(stat -c %s rootfs.erofs)"
[ "$size" -le $((4 * 1024 ** 3)) ] || { echo "the root is $size bytes, over Capsem's 4 GiB" >&2; exit 1; }

ROOT="$(oras attach "${CA[@]}" --artifact-type application/vnd.capsem.rootfs.erofs.v2 \
  --annotation "org.capsem.rootfs.blake3=blake3:$(b3sum --no-names rootfs.erofs)" \
  --format json "$REPO@$DIGEST" rootfs.erofs:application/vnd.capsem.rootfs.erofs.v2 \
  | python3 -c 'import json, sys; print(json.load(sys.stdin)["digest"])')"

python3 - "$REPO@$DIGEST" "$ROOT" > catalog.json <<'EOF'
import datetime, json, sys
image, root = sys.argv[1:]
now = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
version = {"image": image, "platforms": ["linux/amd64"], "contract": 1, "erofs": {"amd64": root}}
entry = {"description": "oak's session image.", "versions": [version]}
print(json.dumps({"schema_version": 1, "channel": "stable", "generated_at": now,
                  "entries": {"oak-agent": entry}}))
EOF
oras push "${CA[@]}" "$REGISTRY/oak/catalog:stable" \
  catalog.json:application/vnd.capsem.catalog.v1+json >/dev/null
echo "$REGISTRY/oak/catalog:stable binds $DIGEST to $REPO@$ROOT"
