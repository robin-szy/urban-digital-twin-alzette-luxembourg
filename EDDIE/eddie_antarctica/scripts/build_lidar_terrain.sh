#!/bin/bash

# Builds the 3D terrain of the map from the LiDAR DEM (data/terrain/dem_merged.tif), once, with
# ellipsoid heights (NG95 + EGM2008 geoid, see scripts/lidar_terrain_input.py), into
# data/terrain/lidar_egm2008/ (git-ignored):
#   terrain/              quantized-mesh tiles (Cesium Terrain Builder, ctb-tile -f Mesh -C -N),
#                         served by the backend at /terrain (TERRAIN_DATA_DIR)
#   geoid_egm2008.tif     the geoid undulation used, read by the backend (TERRAIN_GEOID_GRID)
#   terrain_input.json    geoid model and undulation range
#   build.stamp           the DEM it was built from, written last: the completion marker. A later run
#                         with the same DEM does nothing.
#
# Usage: scripts/build_lidar_terrain.sh [--force]
# Needs Docker and the backend image (docker compose build backend). The DEM is only read.
#
# Memory and disk (2026-12-03): every step works in a temporary Docker volume, not in the project
# folder, which on Windows is a slow WSL2 bind mount: the terrain input is computed there window by
# window (a few hundred MB), ctb-tile runs there with CTB_THREADS threads and CTB_WARP_MB of warp
# memory, and the finished tileset is copied next to the old one as terrain.partial, then swapped in.
# An interrupted run leaves the previous tileset (and its build.stamp) as it was. Each step prints
# its progress at least every 30 s and stops after TERRAIN_STEP_TIMEOUT_MIN minutes.

set -euo pipefail

PROJECT_DIR=$(cd "$(dirname "$0")/.." && pwd)
DEM="$PROJECT_DIR/data/terrain/dem_merged.tif"
OUT="$PROJECT_DIR/data/terrain/lidar_egm2008"
# The backend image (named after the Compose project); start.sh passes its own.
BACKEND_IMAGE=${BACKEND_IMAGE:-eddie_antarctica-backend}
CTB_IMAGE=tumgis/ctb-quantized-mesh
# ctb-tile: threads (each holds its own warp buffers), warp memory per thread and GDAL cache (MB).
CTB_THREADS=${CTB_THREADS:-2}
CTB_WARP_MB=${CTB_WARP_MB:-128}
CTB_CACHE_MB=${CTB_CACHE_MB:-128}
STEP_TIMEOUT_MIN=${TERRAIN_STEP_TIMEOUT_MIN:-240}
# Optional memory limit of every container, e.g. TERRAIN_DOCKER_MEMORY=2g (testing, or a shared computer).
LIMITS=()
[[ -z "${TERRAIN_DOCKER_MEMORY:-}" ]] || LIMITS=(--memory="$TERRAIN_DOCKER_MEMORY" --memory-swap="$TERRAIN_DOCKER_MEMORY")
HEARTBEAT_S=30
FORCE=0
[[ "${1:-}" == "--force" ]] && FORCE=1

if [[ ! -f "$DEM" ]]; then
  echo "Error: DEM not found: $DEM" >&2
  exit 1
fi

STAMP="$(basename "$DEM") $(stat -c '%s %Y' "$DEM") egm2008"
if [[ $FORCE == 0 && -f "$OUT/terrain/layer.json" && -f "$OUT/build.stamp" && "$(cat "$OUT/build.stamp")" == "$STAMP" ]]; then
  echo "==> Terrain already built from this DEM ($OUT); use --force to rebuild."
  exit 0
fi

mkdir -p "$OUT"
# Left by an interrupted run.
rm -rf "$OUT/terrain.partial" "$OUT/terrain.old" "$OUT/geoid_egm2008.tif.partial" "$OUT/terrain_input.json.partial"
DATA_DIR="$PROJECT_DIR/data/terrain"
SCRIPTS_DIR="$PROJECT_DIR/scripts"
OUT_HOST="$OUT"
# Docker Desktop on Windows needs C:/... style paths, and Git Bash must not rewrite container paths.
if command -v cygpath > /dev/null; then
  DATA_DIR=$(cygpath -m "$DATA_DIR")
  SCRIPTS_DIR=$(cygpath -m "$SCRIPTS_DIR")
  OUT_HOST=$(cygpath -m "$OUT")
fi
export MSYS_NO_PATHCONV=1

# The work volume, removed at the end whatever happens (with any container still using it). Work
# volumes of a run that was killed outright (window closed) are removed first.
for stale in $(docker volume ls -q --filter name=lidar_terrain_work_ 2> /dev/null); do
  docker volume rm -f "$stale" > /dev/null 2>&1 || true
done
WORK_VOLUME="lidar_terrain_work_$$_$RANDOM"
CONTAINER=""
cleanup() {
  [[ -z "$CONTAINER" ]] || docker rm -f "$CONTAINER" > /dev/null 2>&1 || true
  docker volume rm -f "$WORK_VOLUME" > /dev/null 2>&1 || true
}
trap cleanup EXIT
docker volume create "$WORK_VOLUME" > /dev/null

run_step() {
  # run_step <label> <progress command or ""> <docker run arguments...>
  # Runs a container, printing its output, a progress line every HEARTBEAT_S (the progress command's
  # output, run on the host), and stopping it after STEP_TIMEOUT_MIN. Returns the container's exit code.
  local label=$1 progress=$2
  shift 2
  CONTAINER="lidar_terrain_${$}_$RANDOM"
  local started=$SECONDS next=$HEARTBEAT_S status=0
  docker run --rm --name "$CONTAINER" "${LIMITS[@]}" "$@" &
  local pid=$!
  while kill -0 "$pid" 2> /dev/null; do
    sleep 1
    if (( SECONDS - started >= next )); then
      next=$(( next + HEARTBEAT_S ))
      local elapsed=$(( SECONDS - started ))
      local done=""
      [[ -z "$progress" ]] || done=$(eval "$progress" 2> /dev/null || true)
      echo "    ... $label${done:+: $done} ($(( elapsed / 60 )) min $(( elapsed % 60 )) s elapsed)"
      if (( elapsed > STEP_TIMEOUT_MIN * 60 )); then
        echo "Error: $label took more than $STEP_TIMEOUT_MIN min; stopping it (raise TERRAIN_STEP_TIMEOUT_MIN if the DEM is very large)." >&2
        docker rm -f "$CONTAINER" > /dev/null 2>&1 || true
        wait "$pid" 2> /dev/null || true
        CONTAINER=""
        return 124
      fi
    fi
  done
  wait "$pid" || status=$?
  CONTAINER=""
  return $status
}

# Tiles written so far in the work volume (counted from a small container on the same volume).
count_tiles() {
  docker run --rm -v "$WORK_VOLUME:/work:ro" "$CTB_IMAGE" sh -c \
    "find /work/terrain -name '*.terrain' 2> /dev/null | wc -l" | tr -d '[:space:]'
}

echo "==> Reprojecting to EPSG:4326 and adding the EGM2008 geoid"
# As root: a fresh work volume belongs to root, and the backend image runs as an unprivileged user.
run_step "terrain input" "" --user root -e PROJ_NETWORK=ON -e PYTHONUNBUFFERED=1 --entrypoint /venv/bin/python \
  -v "$DATA_DIR:/data:ro" -v "$SCRIPTS_DIR:/scripts:ro" -v "$WORK_VOLUME:/work" "$BACKEND_IMAGE" \
  /scripts/lidar_terrain_input.py /data/dem_merged.tif /work

echo "==> Tiling (ctb-tile, $CTB_THREADS thread(s), ${CTB_WARP_MB} MB warp memory each)"
run_step "tiling" 'echo "$(count_tiles) tiles"' -e GDAL_CACHEMAX="$CTB_CACHE_MB" -v "$WORK_VOLUME:/work" "$CTB_IMAGE" \
  bash -c "
    set -e
    mkdir -p /work/terrain
    ctb-tile -q -c $CTB_THREADS -m $(( CTB_WARP_MB * 1024 * 1024 )) -f Mesh -C -N -o /work/terrain /work/dem_4326_ellipsoid.tif
    ctb-tile -q -c $CTB_THREADS -m $(( CTB_WARP_MB * 1024 * 1024 )) -f Mesh -C -N -l -o /work/terrain /work/dem_4326_ellipsoid.tif
    chmod -R a+rX /work/terrain
    echo \"    Tiles: \$(find /work/terrain -name '*.terrain' | wc -l), size: \$(du -sh /work/terrain | cut -f1)\"
    peak=\$(cat /sys/fs/cgroup/memory.peak 2> /dev/null || cat /sys/fs/cgroup/memory/memory.max_usage_in_bytes 2> /dev/null || true)
    [ -z \"\$peak\" ] || echo \"    Peak memory of the tiling: \$(( peak / 1048576 )) MB\"
  "

echo "==> Copying the tiles into $OUT"
run_step "copying the tiles" 'echo "$(find "$OUT/terrain.partial" -name "*.terrain" 2> /dev/null | wc -l | tr -d "[:space:]") tiles copied"' \
  -v "$WORK_VOLUME:/work:ro" -v "$OUT_HOST:/out" "$CTB_IMAGE" bash -c "
    set -e
    cp -r /work/terrain /out/terrain.partial
    cp /work/geoid_egm2008.tif /out/geoid_egm2008.tif.partial
    cp /work/terrain_input.json /out/terrain_input.json.partial
  "

# Swap the finished tileset in, then write the completion marker.
[[ -f "$OUT/terrain.partial/layer.json" ]] || { echo "Error: the copied tileset has no layer.json" >&2; exit 1; }
rm -f "$OUT/build.stamp"
[[ ! -d "$OUT/terrain" ]] || mv "$OUT/terrain" "$OUT/terrain.old"
mv "$OUT/terrain.partial" "$OUT/terrain"
mv -f "$OUT/geoid_egm2008.tif.partial" "$OUT/geoid_egm2008.tif"
mv -f "$OUT/terrain_input.json.partial" "$OUT/terrain_input.json"
rm -rf "$OUT/terrain.old"
echo "$STAMP" > "$OUT/build.stamp"
echo "==> Done: $OUT/terrain"
