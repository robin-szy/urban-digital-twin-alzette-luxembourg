#!/bin/bash

# Builds the 3D terrain of the map from the LiDAR DEM (data/terrain/dem_merged.tif), once, with
# ellipsoid heights (NG95 + EGM2008 geoid, see scripts/lidar_terrain_input.py):
#   Docker volume TILES_VOLUME (lidar_terrain), mounted read-only into the backend at /app/data/terrain_tiles:
#     terrain/              quantized-mesh tiles (Cesium Terrain Builder, ctb-tile -f Mesh -C -N),
#                           served by the backend at /terrain (TERRAIN_DATA_DIR)
#     terrain.stamp         the DEM the installed tiles were built from
#   data/terrain/lidar_egm2008/ (git-ignored):
#     geoid_egm2008.tif     the geoid undulation used, read by the backend (TERRAIN_GEOID_GRID)
#     terrain_input.json    geoid model and undulation range
#     build.stamp           the DEM it was built from, written last: the completion marker. A later run
#                           with the same DEM (and the same tiles in the volume) does nothing.
#
# Usage: scripts/build_lidar_terrain.sh [--force]
# Needs Docker and the backend image (docker compose build backend). The DEM is only read.
#
# Memory and disk (2026-12-03): every step works in Docker volumes, not in the project folder, which on
# Windows is a slow WSL2 bind mount: the terrain input is computed in WORK_VOLUME window by window, and
# ctb-tile writes the tiles with CTB_THREADS threads and CTB_WARP_MB of warp memory each into
# TILES_VOLUME as terrain.partial, which is then renamed to terrain. An interrupted run leaves the
# installed tileset as it was. Each step prints its progress at least every 30 s and stops after
# TERRAIN_STEP_TIMEOUT_MIN minutes (default 24 hours).
#
# Tiles in a volume (2026-12-05): the national DEM gives 6.7 million tiles (26 GB). They used to be
# copied into data/terrain/lidar_egm2008/terrain/ on the host, but on Windows that copy through the
# bind mount took most of a day and was interrupted, leaving no terrain at all. The tiles now stay in
# the TILES_VOLUME Docker volume, which the backend mounts; only the small files above are on the host.
# Tiles finished by the earlier scheme (WORK_VOLUME:/terrain with tiles.stamp) are moved over once.
#
# Resuming (2026-12-04): the work volume records the finished terrain input (input.stamp) and the
# tiles volume the DEM its partial tiles are of (partial.stamp) and whether they are complete
# (partial.done), so the next run picks up from there instead of starting over. The work volume is
# removed once the tileset is installed, or when the DEM changed. To discard it by hand:
#   docker volume rm lidar_terrain_work
#
# Tiling memory (2026-12-04): ctb-tile's memory grows over a long run (10 GB after 6.4 million tiles
# with 13 threads), and without a limit it filled Docker's whole VM: the kernel killed ctb-tile and
# Docker Desktop's own vpnkit-bridge, so `docker run` failed with "error waiting for container:
# unexpected EOF" (exit 125). The tiling container now has a memory limit (CTB_MEMORY_MB, by default
# Docker's memory less 3 GB), so only ctb-tile is stopped; it is then restarted with fewer threads and
# --resume, which keeps the tiles already written (each is written as .tmp and renamed when complete,
# so only the .tmp files are discarded). A run interrupted otherwise resumes the same way.

set -euo pipefail

PROJECT_DIR=$(cd "$(dirname "$0")/.." && pwd)
DEM="$PROJECT_DIR/data/terrain/dem_merged.tif"
OUT="$PROJECT_DIR/data/terrain/lidar_egm2008"
# The backend image (named after the Compose project); start.sh passes its own.
BACKEND_IMAGE=${BACKEND_IMAGE:-eddie_antarctica-backend}
CTB_IMAGE=tumgis/ctb-quantized-mesh
WORK_VOLUME=${TERRAIN_WORK_VOLUME:-lidar_terrain_work}
# Must match the volume docker-compose.override.yml mounts into the backend.
TILES_VOLUME=${TERRAIN_TILES_VOLUME:-lidar_terrain}
# ctb-tile: warp memory per thread and the GDAL block cache shared by its threads (MB). The cache holds
# a full row of the input's 512 px blocks, so each block is decompressed about once per zoom level.
CTB_WARP_MB=${CTB_WARP_MB:-128}
CTB_CACHE_MB=${CTB_CACHE_MB:-1024}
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

STAMP="$(basename "$DEM") $(stat -c '%s %Y' "$DEM") egm2008"

docker volume create "$TILES_VOLUME" > /dev/null

volume_file() {
  # volume_file <volume> <file>: a small file in a volume (empty if none).
  docker run --rm -v "$1:/v:ro" "$CTB_IMAGE" cat "/v/$2" 2> /dev/null | tr -d '\r' || true
}

write_volume_file() {
  # write_volume_file <volume> <file>: STAMP into a file of a volume.
  docker run --rm -e STAMP="$STAMP" -v "$1:/v" "$CTB_IMAGE" sh -c "printf '%s\n' \"\$STAMP\" > /v/$2"
}

installed() {
  # The tiles of this DEM are installed in the tiles volume.
  [[ "$(volume_file "$TILES_VOLUME" terrain.stamp)" == "$STAMP" ]] &&
    docker run --rm -v "$TILES_VOLUME:/v:ro" "$CTB_IMAGE" test -f /v/terrain/layer.json
}

if [[ $FORCE == 0 && -f "$OUT/build.stamp" && "$(cat "$OUT/build.stamp")" == "$STAMP" ]] && installed; then
  echo "==> Terrain already built from this DEM (Docker volume $TILES_VOLUME); use --force to rebuild."
  exit 0
fi

cpus=$(docker info --format '{{.NCPU}}' 2> /dev/null | tr -d '\r[:space:]') || cpus=""
memory=$(docker info --format '{{.MemTotal}}' 2> /dev/null | tr -d '\r[:space:]') || memory=""
[[ "$cpus" =~ ^[0-9]+$ && "$memory" =~ ^[0-9]+$ ]] || { cpus=""; memory=""; }

# ctb-tile threads: Docker's CPUs, as far as its memory allows (about 512 MB per thread, after 4 GB for
# the twin's own services and the shared cache). The earlier fixed 2 threads left most CPUs idle.
if [[ -z "${CTB_THREADS:-}" ]]; then
  CTB_THREADS=2
  if [[ -z "${TERRAIN_DOCKER_MEMORY:-}" && -n "$memory" ]]; then
    by_memory=$(( (memory / 1048576 - 4096 - CTB_CACHE_MB) / 512 ))
    CTB_THREADS=$(( cpus < by_memory ? cpus : by_memory ))
    (( CTB_THREADS >= 1 )) || CTB_THREADS=1
  fi
fi

# Memory limit of the tiling container: Docker's memory less 3 GB for the twin's services and Docker's
# own processes, so that ctb-tile running out of memory stops only ctb-tile (see the header).
# TERRAIN_DOCKER_MEMORY, when set, limits every container instead.
TILE_LIMITS=()
if [[ -z "${TERRAIN_DOCKER_MEMORY:-}" ]]; then
  if [[ -z "${CTB_MEMORY_MB:-}" && -n "$memory" ]]; then
    CTB_MEMORY_MB=$(( memory / 1048576 - 3072 ))
    (( CTB_MEMORY_MB >= 2048 )) || CTB_MEMORY_MB=2048
  fi
  [[ -z "${CTB_MEMORY_MB:-}" ]] || TILE_LIMITS=(--memory="${CTB_MEMORY_MB}m" --memory-swap="${CTB_MEMORY_MB}m")
fi
# Attempts of the tiling when ctb-tile runs out of memory (each resumes with fewer threads).
CTB_ATTEMPTS=${CTB_ATTEMPTS:-6}

CONTAINER=""
KEEP_VOLUME=0
cleanup() {
  [[ -z "$CONTAINER" ]] || docker rm -f "$CONTAINER" > /dev/null 2>&1 || true
  if [[ $KEEP_VOLUME == 1 ]]; then
    echo "    The finished stages are kept in the Docker volumes $WORK_VOLUME and $TILES_VOLUME: the next run" \
      "continues from there (docker volume rm $WORK_VOLUME discards the terrain input)." >&2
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
  # A failed `docker run` can leave its container running (e.g. when its connection to Docker broke).
  (( status == 0 )) || docker rm -f "$CONTAINER" > /dev/null 2>&1 || true
  CONTAINER=""
  return $status
}

INPUT_DONE=0
if docker volume inspect "$WORK_VOLUME" > /dev/null 2>&1; then
  if [[ "$(volume_file "$WORK_VOLUME" input.stamp)" == "$STAMP" ]]; then
    INPUT_DONE=1
  else
    # Left by a run on another DEM (or one that stopped before its first stage finished).
    docker volume rm -f "$WORK_VOLUME" > /dev/null
  fi
fi
docker volume create "$WORK_VOLUME" > /dev/null
(( INPUT_DONE == 0 )) || KEEP_VOLUME=1

INSTALLED=0
TILES_DONE=0
if [[ $FORCE == 0 ]] && installed; then
  INSTALLED=1
  TILES_DONE=1
elif [[ "$(volume_file "$TILES_VOLUME" partial.done)" == "$STAMP" ]]; then
  TILES_DONE=1
elif (( INPUT_DONE == 1 )) && [[ "$(volume_file "$WORK_VOLUME" tiles.stamp)" == "$STAMP" ]]; then
  # Tiles finished by the earlier scheme, in the work volume: moved into the tiles volume once (inside
  # Docker's VM, minutes rather than the hours of a copy to the project folder).
  echo "==> Moving the tiles built earlier into the Docker volume $TILES_VOLUME"
  run_step "moving the tiles" 'docker exec "$CONTAINER" du -sh /tiles/terrain.partial 2> /dev/null | cut -f1' \
    -v "$WORK_VOLUME:/work" -v "$TILES_VOLUME:/tiles" "$CTB_IMAGE" bash -c '
      set -e
      rm -rf /tiles/terrain.partial /tiles/partial.done
      cp -a /work/terrain /tiles/terrain.partial
      chmod -R a+rX /tiles/terrain.partial
      echo "    Tiles: $(find /tiles/terrain.partial -name "*.terrain" | wc -l), size: $(du -sh /tiles/terrain.partial | cut -f1)"
    '
  write_volume_file "$TILES_VOLUME" partial.stamp
  write_volume_file "$TILES_VOLUME" partial.done
  # The 26 GB in the work volume are no longer needed.
  docker run --rm -v "$WORK_VOLUME:/work" "$CTB_IMAGE" rm -rf /work/terrain /work/tiles.stamp
  TILES_DONE=1
fi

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
  write_volume_file "$WORK_VOLUME" input.stamp
  KEEP_VOLUME=1
fi

if (( TILES_DONE == 1 )); then
  echo "==> Tiles already built for this DEM (kept from an earlier run)"
else
  # Resumable: the tiles of this DEM already in terrain.partial are kept (ctb-tile --resume skips them);
  # only the .tmp files of tiles that were being written are removed. Partial tiles of another DEM are
  # discarded. The tiles are counted inside the container every 5 min (millions of files: too slow to
  # count at every progress line).
  if [[ "$(volume_file "$TILES_VOLUME" partial.stamp)" != "$STAMP" ]]; then
    docker run --rm -v "$TILES_VOLUME:/tiles" "$CTB_IMAGE" rm -rf /tiles/terrain.partial /tiles/partial.done
    write_volume_file "$TILES_VOLUME" partial.stamp
  fi
  threads=$CTB_THREADS
  attempt=1
  while :; do
    echo "==> Tiling (ctb-tile, $threads thread(s), ${CTB_WARP_MB} MB warp memory each, ${CTB_CACHE_MB} MB GDAL cache${CTB_MEMORY_MB:+, ${CTB_MEMORY_MB} MB memory limit})"
    status=0
    run_step "tiling" 'docker exec "$CONTAINER" cat /tmp/progress' "${TILE_LIMITS[@]}" \
      -e GDAL_CACHEMAX="$CTB_CACHE_MB" -v "$WORK_VOLUME:/work" -v "$TILES_VOLUME:/tiles" "$CTB_IMAGE" bash -c "
        set -e
        out=/tiles/terrain.partial
        echo 'starting' > /tmp/progress
        mkdir -p \$out
        find \$out -name '*.tmp' -delete
        already=\$(find \$out -name '*.terrain' | wc -l)
        [ \"\$already\" = 0 ] || echo \"    Resuming: \$already tiles already built\"
        ( while :; do echo \"\$(find \$out -name '*.terrain' | wc -l) tiles\" > /tmp/progress.new
            mv /tmp/progress.new /tmp/progress; sleep 300; done ) &
        ctb-tile -q -R -c $threads -m $(( CTB_WARP_MB * 1024 * 1024 )) -f Mesh -C -N -o \$out /work/dem_4326_ellipsoid.tif
        ctb-tile -q -c $threads -m $(( CTB_WARP_MB * 1024 * 1024 )) -f Mesh -C -N -l -o \$out /work/dem_4326_ellipsoid.tif
        chmod -R a+rX \$out
        echo \"    Tiles: \$(find \$out -name '*.terrain' | wc -l), size: \$(du -sh \$out | cut -f1)\"
        peak=\$(cat /sys/fs/cgroup/memory.peak 2> /dev/null || cat /sys/fs/cgroup/memory/memory.max_usage_in_bytes 2> /dev/null || true)
        [ -z \"\$peak\" ] || echo \"    Peak memory of the tiling (page cache included): \$(( peak / 1048576 )) MB\"
      " || status=$?
    (( status != 0 )) || break
    if (( status == 137 && attempt < CTB_ATTEMPTS )); then
      threads=$(( threads * 2 / 3 ))
      (( threads >= 1 )) || threads=1
      attempt=$(( attempt + 1 ))
      echo "    ctb-tile ran out of memory${CTB_MEMORY_MB:+ (limit ${CTB_MEMORY_MB} MB)}; resuming (attempt $attempt of $CTB_ATTEMPTS)." >&2
      continue
    fi
    (( status != 137 )) || echo "Error: ctb-tile ran out of memory $CTB_ATTEMPTS times; set CTB_THREADS lower or give Docker more memory." >&2
    exit "$status"
  done
  write_volume_file "$TILES_VOLUME" partial.done
fi

# Install: in the tiles volume, terrain.partial replaces terrain (a rename: instant); the geoid grid and
# terrain_input.json go to the project folder; build.stamp is written last.
rm -f "$OUT/build.stamp"
if (( INSTALLED == 0 )); then
  echo "==> Installing the tiles in the Docker volume $TILES_VOLUME"
  docker run --rm -e STAMP="$STAMP" -v "$TILES_VOLUME:/tiles" "$CTB_IMAGE" sh -c '
    set -e
    cd /tiles
    test -f terrain.partial/layer.json || { echo "Error: the tiles have no layer.json" >&2; exit 1; }
    rm -f terrain.stamp
    rm -rf terrain.old
    [ ! -d terrain ] || mv terrain terrain.old
    mv terrain.partial terrain
    printf "%s\n" "$STAMP" > terrain.stamp
    rm -f partial.stamp partial.done
  '
fi
docker run --rm -v "$WORK_VOLUME:/work:ro" -v "$OUT_HOST:/out" "$CTB_IMAGE" sh -c '
  set -e
  cp /work/geoid_egm2008.tif /out/geoid_egm2008.tif.partial
  cp /work/terrain_input.json /out/terrain_input.json.partial
'
mv -f "$OUT/geoid_egm2008.tif.partial" "$OUT/geoid_egm2008.tif"
mv -f "$OUT/terrain_input.json.partial" "$OUT/terrain_input.json"
echo "$STAMP" > "$OUT/build.stamp"
KEEP_VOLUME=0

# The previous tileset in the volume, and tiles the earlier scheme left in the project folder (millions
# of files on a slow mount): removed in a container, after the install.
echo "==> Removing previous tilesets"
run_step "removing previous tilesets" "" -v "$TILES_VOLUME:/tiles" -v "$OUT_HOST:/out" "$CTB_IMAGE" \
  rm -rf /tiles/terrain.old /out/terrain /out/terrain.partial /out/terrain.old ||
  echo "    Warning: could not remove the previous tilesets (terrain.old in $TILES_VOLUME, terrain* in $OUT)." >&2
echo "==> Done: Docker volume $TILES_VOLUME (served by the backend at /terrain), $OUT"
