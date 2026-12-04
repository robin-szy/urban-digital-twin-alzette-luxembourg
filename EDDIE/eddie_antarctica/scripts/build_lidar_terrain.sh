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
# Memory and disk (2026-12-03): every step works in a Docker volume (WORK_VOLUME), not in the project
# folder, which on Windows is a slow WSL2 bind mount: the terrain input is computed there window by
# window, ctb-tile runs there with CTB_THREADS threads and CTB_WARP_MB of warp memory each, and the
# finished tileset is copied next to the old one as terrain.partial, then swapped in. An interrupted
# run leaves the previous tileset (and its build.stamp) as it was. Each step prints its progress at
# least every 30 s and stops after TERRAIN_STEP_TIMEOUT_MIN minutes (default 24 hours).
#
# Resuming (2026-12-04): the national DEM gives millions of tiles and the build takes hours. The work
# volume records each finished stage (input.stamp, tiles.stamp, for this DEM) and is kept when a later
# stage fails or is interrupted, so the next run picks up from there instead of starting over; the
# copy into the project folder skips the tile columns it already copied. The volume is removed once
# the tileset is installed, or when the DEM changed. To discard it by hand:
#   docker volume rm lidar_terrain_work

set -euo pipefail

PROJECT_DIR=$(cd "$(dirname "$0")/.." && pwd)
DEM="$PROJECT_DIR/data/terrain/dem_merged.tif"
OUT="$PROJECT_DIR/data/terrain/lidar_egm2008"
# The backend image (named after the Compose project); start.sh passes its own.
BACKEND_IMAGE=${BACKEND_IMAGE:-eddie_antarctica-backend}
CTB_IMAGE=tumgis/ctb-quantized-mesh
WORK_VOLUME=${TERRAIN_WORK_VOLUME:-lidar_terrain_work}
# ctb-tile: warp memory per thread and the GDAL block cache shared by its threads (MB). The cache holds
# a full row of the input's 512 px blocks, so each block is decompressed about once per zoom level.
CTB_WARP_MB=${CTB_WARP_MB:-128}
CTB_CACHE_MB=${CTB_CACHE_MB:-1024}
# Parallel copies into the project folder (a bind mount, where each file costs a round trip).
COPY_JOBS=${TERRAIN_COPY_JOBS:-8}
STEP_TIMEOUT_MIN=${TERRAIN_STEP_TIMEOUT_MIN:-1440}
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

# ctb-tile threads: Docker's CPUs, as far as its memory allows (about 512 MB per thread, after 4 GB for
# the twin's own services and the shared cache). The earlier fixed 2 threads left most CPUs idle.
if [[ -z "${CTB_THREADS:-}" ]]; then
  CTB_THREADS=2
  if [[ -z "${TERRAIN_DOCKER_MEMORY:-}" ]]; then
    cpus=$(docker info --format '{{.NCPU}}' 2> /dev/null | tr -d '\r[:space:]') || cpus=""
    memory=$(docker info --format '{{.MemTotal}}' 2> /dev/null | tr -d '\r[:space:]') || memory=""
    if [[ "$cpus" =~ ^[0-9]+$ && "$memory" =~ ^[0-9]+$ ]]; then
      by_memory=$(( (memory / 1048576 - 4096 - CTB_CACHE_MB) / 512 ))
      CTB_THREADS=$(( cpus < by_memory ? cpus : by_memory ))
      (( CTB_THREADS >= 1 )) || CTB_THREADS=1
    fi
  fi
fi

CONTAINER=""
KEEP_VOLUME=0
cleanup() {
  [[ -z "$CONTAINER" ]] || docker rm -f "$CONTAINER" > /dev/null 2>&1 || true
  if [[ $KEEP_VOLUME == 1 ]]; then
    echo "    The finished stages are kept in the Docker volume $WORK_VOLUME: the next run continues from" \
      "there (docker volume rm $WORK_VOLUME discards them)." >&2
  else
    docker volume rm -f "$WORK_VOLUME" > /dev/null 2>&1 || true
  fi
}
trap cleanup EXIT

# Work volumes of the earlier scheme (one per run, lidar_terrain_work_<pid>_<n>), left by a run that was
# killed outright.
for stale in $(docker volume ls -q --filter name=lidar_terrain_work_ 2> /dev/null); do
  docker volume rm -f "$stale" > /dev/null 2>&1 || true
done

volume_stamp() {
  # The stamp a finished stage left in the work volume (empty if none).
  docker run --rm -v "$WORK_VOLUME:/work:ro" "$CTB_IMAGE" cat "/work/$1.stamp" 2> /dev/null | tr -d '\r' || true
}

write_volume_stamp() {
  docker run --rm -e STAMP="$STAMP" -v "$WORK_VOLUME:/work" "$CTB_IMAGE" sh -c "printf '%s\n' \"\$STAMP\" > /work/$1.stamp"
}

INPUT_DONE=0
TILES_DONE=0
if docker volume inspect "$WORK_VOLUME" > /dev/null 2>&1; then
  if [[ "$(volume_stamp input)" == "$STAMP" ]]; then
    INPUT_DONE=1
    [[ "$(volume_stamp tiles)" == "$STAMP" ]] && TILES_DONE=1
  else
    # Left by a run on another DEM (or one that stopped before its first stage finished).
    docker volume rm -f "$WORK_VOLUME" > /dev/null
  fi
fi
docker volume create "$WORK_VOLUME" > /dev/null
(( INPUT_DONE == 0 )) || KEEP_VOLUME=1

run_step() {
  # run_step <label> <progress command, "" or -> <docker run arguments...>
  # Runs a container, printing its output, a progress line every HEARTBEAT_S (the progress command's
  # output, run on the host; "-": the step prints its own progress, so no second line), and stopping
  # it after STEP_TIMEOUT_MIN. Returns the container's exit code.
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
      if [[ "$progress" != "-" ]]; then
        local done=""
        [[ -z "$progress" ]] || done=$(eval "$progress" 2> /dev/null || true)
        echo "    ... $label${done:+: $done} ($(( elapsed / 60 )) min $(( elapsed % 60 )) s elapsed)"
      fi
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

if (( INPUT_DONE == 1 )); then
  echo "==> Terrain input already computed for this DEM (kept from an earlier run)"
else
  echo "==> Reprojecting to EPSG:4326 and adding the EGM2008 geoid"
  # As root: a fresh work volume belongs to root, and the backend image runs as an unprivileged user.
  # The script prints its own progress every 30 s; its time limit is this script's.
  run_step "terrain input" - --user root -e PROJ_NETWORK=ON -e PYTHONUNBUFFERED=1 \
    -e TERRAIN_INPUT_TIMEOUT_MIN="$STEP_TIMEOUT_MIN" --entrypoint /venv/bin/python \
    -v "$DATA_DIR:/data:ro" -v "$SCRIPTS_DIR:/scripts:ro" -v "$WORK_VOLUME:/work" "$BACKEND_IMAGE" \
    /scripts/lidar_terrain_input.py /data/dem_merged.tif /work
  write_volume_stamp input
  KEEP_VOLUME=1
fi

if (( TILES_DONE == 1 )); then
  echo "==> Tiles already built for this DEM (kept from an earlier run)"
else
  echo "==> Tiling (ctb-tile, $CTB_THREADS thread(s), ${CTB_WARP_MB} MB warp memory each, ${CTB_CACHE_MB} MB GDAL cache)"
  run_step "tiling" 'echo "$(count_tiles) tiles"' -e GDAL_CACHEMAX="$CTB_CACHE_MB" -v "$WORK_VOLUME:/work" "$CTB_IMAGE" \
    bash -c "
      set -e
      rm -rf /work/terrain
      mkdir -p /work/terrain
      ctb-tile -q -c $CTB_THREADS -m $(( CTB_WARP_MB * 1024 * 1024 )) -f Mesh -C -N -o /work/terrain /work/dem_4326_ellipsoid.tif
      ctb-tile -q -c $CTB_THREADS -m $(( CTB_WARP_MB * 1024 * 1024 )) -f Mesh -C -N -l -o /work/terrain /work/dem_4326_ellipsoid.tif
      chmod -R a+rX /work/terrain
      echo \"    Tiles: \$(find /work/terrain -name '*.terrain' | wc -l), size: \$(du -sh /work/terrain | cut -f1)\"
      peak=\$(cat /sys/fs/cgroup/memory.peak 2> /dev/null || cat /sys/fs/cgroup/memory/memory.max_usage_in_bytes 2> /dev/null || true)
      [ -z \"\$peak\" ] || echo \"    Peak memory of the tiling: \$(( peak / 1048576 )) MB\"
    "
  write_volume_stamp tiles
fi

# Copy into terrain.partial: tile column by tile column (zoom/x), COPY_JOBS at a time, each marked as
# copied in terrain.partial/.copied once complete. A copy of the same tiles (.copy.stamp) that was
# interrupted is resumed; anything else in terrain.partial is first removed. layer.json comes last.
echo "==> Copying the tiles into $OUT ($COPY_JOBS at a time)"
run_step "copying the tiles" 'docker exec "$CONTAINER" cat /tmp/progress' \
  -e STAMP="$STAMP" -e JOBS="$COPY_JOBS" -v "$WORK_VOLUME:/work:ro" -v "$OUT_HOST:/out" "$CTB_IMAGE" bash -c '
    set -e
    dst=/out/terrain.partial
    echo "checking an earlier copy" > /tmp/progress
    if [ -d "$dst" ] && [ "$(cat "$dst/.copy.stamp" 2> /dev/null)" != "$STAMP" ]; then
      echo "removing an earlier incomplete copy" > /tmp/progress
      echo "    Removing an incomplete copy of other tiles (terrain.partial)"
      rm -rf "$dst"
    fi
    rm -rf /out/terrain.old /out/geoid_egm2008.tif.partial /out/terrain_input.json.partial
    mkdir -p "$dst/.copied"
    printf "%s\n" "$STAMP" > "$dst/.copy.stamp"
    cd /work/terrain
    find . -mindepth 2 -maxdepth 2 -type d | sed "s#^\./##" | sort > /tmp/columns
    total=$(wc -l < /tmp/columns)
    already=$(ls "$dst/.copied" | wc -l)
    [ "$already" = 0 ] || echo "    Resuming the copy: $already of $total tile columns already copied"
    copy_column() {
      marker="$dst/.copied/${1//\//_}"
      [ -e "$marker" ] && return 0
      mkdir -p "$dst/$1"
      cp -r "$1/." "$dst/$1/"
      : > "$marker"
    }
    export -f copy_column
    export dst
    ( while sleep 5; do echo "$(ls "$dst/.copied" | wc -l) of $total tile columns copied" > /tmp/progress; done ) &
    xargs -a /tmp/columns -P "$JOBS" -I{} bash -c "copy_column \"\$1\"" _ {}
    cp /work/geoid_egm2008.tif /out/geoid_egm2008.tif.partial
    cp /work/terrain_input.json /out/terrain_input.json.partial
    cp layer.json "$dst/layer.json"
    rm -rf "$dst/.copied" "$dst/.copy.stamp"
  '

# Swap the finished tileset in, then write the completion marker.
[[ -f "$OUT/terrain.partial/layer.json" ]] || { echo "Error: the copied tileset has no layer.json" >&2; exit 1; }
rm -f "$OUT/build.stamp"
[[ ! -d "$OUT/terrain" ]] || mv "$OUT/terrain" "$OUT/terrain.old"
mv "$OUT/terrain.partial" "$OUT/terrain"
mv -f "$OUT/geoid_egm2008.tif.partial" "$OUT/geoid_egm2008.tif"
mv -f "$OUT/terrain_input.json.partial" "$OUT/terrain_input.json"
echo "$STAMP" > "$OUT/build.stamp"
KEEP_VOLUME=0
# The previous tileset (millions of files on a slow mount): removed in a container, after the swap.
if [[ -d "$OUT/terrain.old" ]]; then
  echo "==> Removing the previous tileset"
  run_step "removing the previous tileset" "" -v "$OUT_HOST:/out" "$CTB_IMAGE" rm -rf /out/terrain.old ||
    echo "    Warning: could not remove $OUT/terrain.old; delete it by hand." >&2
fi
echo "==> Done: $OUT/terrain"
