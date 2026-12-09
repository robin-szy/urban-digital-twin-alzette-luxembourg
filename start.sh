#!/usr/bin/env bash
#
# One command from a fresh clone (plus the data folder) to the running Alzette digital twin; the first run
# creates .env from .env.example and generates its passwords.
#
#   ./start.sh                 check, generate what is missing or outdated, build, start, wait until healthy
#   ./start.sh --force         regenerate everything derived from the data folder, then start
#   ./start.sh --no-generate   skip the generation, start straight away
#   ./start.sh stop            stop the twin (docker compose down; the database is kept)
#   ./start.sh logs [service]  follow the logs (all services, or one: backend, celery_worker, ...)
#   ./start.sh status          list the services and their health
#   ./start.sh reset [--volumes] [--yes]
#                              delete the generated files (terrain, REM, staged model inputs) so the next
#                              start rebuilds them; --volumes also deletes the Docker volumes (database,
#                              GeoServer). Never touches data/ or .env.
#   ./start.sh help
#
# Needs only Docker (with Compose v2.24 or newer) and bash; every generation step runs in a container.
# On Windows run it from Git Bash, or use start.ps1 from PowerShell.

set -euo pipefail

ROOT_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
EDDIE_DIR="$ROOT_DIR/EDDIE/eddie_antarctica"
ENV_FILE="$ROOT_DIR/.env"
DATA_DIR="$ROOT_DIR/data"
RAW_DIR="$DATA_DIR/raw"

# Generated outputs (git-ignored, apart from the raw data).
TERRAIN_DIR="$EDDIE_DIR/data/terrain"
MASTER_DEM="$TERRAIN_DIR/dem_merged.tif"
# The 5 m DEM the flood costs read (FLOOD_COSTS_INPUT_DEM), made from the master DEM.
FLOOD_COSTS_DEM="$TERRAIN_DIR/dem_flood_costs_5m.tif"
LIDAR_DIR="$TERRAIN_DIR/lidar_egm2008"
# The 3D terrain tiles: a Docker volume (docker-compose.override.yml mounts it into the backend).
TERRAIN_TILES_VOLUME=lidar_terrain
REM_DIR="$EDDIE_DIR/data/rem"
STATIC_GEO="$EDDIE_DIR/src/static/geo"
STAGED_LIST="$STATIC_GEO/.staged-by-start"
FLOOD_COSTS_DIR="$DATA_DIR/flood_costs"

RAW_DEM="$RAW_DIR/filled_dem.tif"
RIVER_KM="$RAW_DIR/River_kilometers/kilometrage-des-cours-deau.gpkg"
STATIC_INPUTS="$RAW_DIR/static_geo"
# Secondary rivers and streams (optional, display only): the official network of the Administration de
# la gestion de l'eau, data.public.lu "Cours d'eau" (CC0). Downloaded when missing; never overwritten.
SECONDARY_RIVERS="$RAW_DIR/Rivers/cours-deau.gpkg"
SECONDARY_RIVERS_URL="https://data.public.lu/fr/datasets/r/f657b6ab-1a82-460d-9162-3737673f8ce6"
# Trees (optional, display only): ACT "LiDAR 2024 - Arbres" (CC0), the tree points detected in the
# LiDAR 2024 survey the DEM comes from. A 3.9 GB zip holding one 10 GB GeoPackage; downloaded and
# unpacked when missing (never overwritten), unless TWIN_DOWNLOAD_TREES=0 in .env.
TREES_GPKG="$RAW_DIR/Trees/ACT2024_LiDAR_Trees_points.gpkg"
TREES_URL="https://download.data.public.lu/resources/lidar-2024-arbres/20261001-130836/act2024-lidar-trees-points.zip"

# .env keys that must be set and non-empty. The two passwords are generated when empty (check_env).
# (The New Zealand data-service keys STATSNZ_API_KEY, LINZ_API_KEY and MFE_API_KEY of the EDDIE
# template are optional: the Luxembourg twin never calls those services.)
REQUIRED_KEYS=(POSTGRES_DB POSTGRES_USER POSTGRES_PASSWORD POSTGRES_PORT
  GEOSERVER_HOST GEOSERVER_PORT GEOSERVER_ADMIN_NAME GEOSERVER_ADMIN_PASSWORD
  BACKEND_HOST BACKEND_PORT WWW_PORT)

# Files the data folder must contain (relative to data/raw).
REQUIRED_DATA=(
  "filled_dem.tif"
  "River_kilometers/kilometrage-des-cours-deau.gpkg"
  "Buildings/ACT2023v2_Buildings3d_Footprints.gpkg"
  "Buildings/luxembourg.gpkg"
  "Flood_hazard/HWGK2021_HQ10/HWGK2021_HQ10.shp"
  "Flood_hazard/HWGK2021_HQ10/HWGK2021_HQ10.shx"
  "Flood_hazard/HWGK2021_HQ10/HWGK2021_HQ10.dbf"
  "Flood_hazard/HWGK2021_HQ100/HWGK2021_HQ100.shp"
  "Flood_hazard/HWGK2021_HQ100/HWGK2021_HQ100.shx"
  "Flood_hazard/HWGK2021_HQ100/HWGK2021_HQ100.dbf"
  "Flood_hazard/HWGK2021_HQext/HWGK2021_HQext.shp"
  "Flood_hazard/HWGK2021_HQext/HWGK2021_HQext.shx"
  "Flood_hazard/HWGK2021_HQext/HWGK2021_HQext.dbf"
)

# Services with a health check, waited for after the start.
HEALTHY_SERVICES=(db_postgres message_broker geoserver backend celery_worker terria_map)

# Docker Desktop on Windows needs C:/... host paths; Git Bash must not rewrite container paths.
export MSYS_NO_PATHCONV=1

# start.ps1 runs this script with TWIN_LAUNCHER=start.ps1: the messages then name PowerShell
# commands and Windows paths, the ones its user types.
if [[ "${TWIN_LAUNCHER:-}" == "start.ps1" ]]; then
  SELF='.\start.ps1'
else
  SELF="./start.sh"
fi

# ---------------------------------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------------------------------

if [[ -t 1 ]]; then
  BOLD=$'\033[1m'; RED=$'\033[31m'; GREEN=$'\033[32m'; YELLOW=$'\033[33m'; RESET=$'\033[0m'
else
  BOLD=""; RED=""; GREEN=""; YELLOW=""; RESET=""
fi

# The step and the last progress line shown, named if the script stops unexpectedly.
CURRENT_STEP="starting"
LAST_INFO=""
REPORTED=0

step() { CURRENT_STEP=$*; LAST_INFO=""; echo "${BOLD}==> $*${RESET}"; }
info() { LAST_INFO=$*; echo "    $*"; }
warn() { echo "${YELLOW}    Warning: $*${RESET}" >&2; }
fail() {
  REPORTED=1
  echo "${RED}${BOLD}Error:${RESET}${RED} $1${RESET}" >&2
  shift
  local line
  for line in "$@"; do echo "  $line" >&2; done
  exit 1
}

exit_hint() {
  # What an exit code of a container or tool usually means.
  case "$1" in
    137) echo "Exit 137: the process was killed, usually because Docker ran out of memory. Give Docker more memory" \
           "(Docker Desktop > Settings > Resources; with WSL2 set memory=8GB or more under [wsl2] in" \
           "%UserProfile%\\.wslconfig, then run 'wsl --shutdown' and restart Docker Desktop). If the twin is" \
           "still running from an earlier start, stop it first ($SELF stop): its services hold memory too." ;;
    124) echo "Exit 124: it ran longer than its time limit (see the message above)." ;;
    130|143) echo "Exit $1: interrupted." ;;
    *) echo "The output above shows what failed." ;;
  esac
}

on_exit() {
  # set -e ends the script at the first failing command without a word: say where it stopped.
  local status=$?
  if [[ $status -ne 0 && $REPORTED == 0 ]]; then
    echo "${RED}${BOLD}Error:${RESET}${RED} the start stopped unexpectedly (exit $status) during: $CURRENT_STEP${RESET}" >&2
    [[ -z "$LAST_INFO" ]] || echo "  Last step shown: $LAST_INFO" >&2
    echo "  $(exit_hint "$status")" >&2
  fi
}
trap on_exit EXIT

host_path() {
  # A path as Docker on this host wants it.
  if command -v cygpath > /dev/null; then cygpath -m "$1"; else echo "$1"; fi
}

shown_path() {
  # A path as its user writes it: C:\... under start.ps1.
  if [[ "$SELF" != "./start.sh" ]] && command -v cygpath > /dev/null; then cygpath -w "$1"; else echo "$1"; fi
}

usage() { sed -n '3,19p' "$0" | sed 's/^# \{0,1\}//' | sed "s#\./start\.sh#${SELF//\\/\\\\}#g"; }

# ---------------------------------------------------------------------------------------------------
# .env: read without sourcing it and without ever printing a value
# ---------------------------------------------------------------------------------------------------

env_value() {
  # The value of a key in .env (last occurrence), without surrounding quotes or a trailing CR.
  local key=$1 line value=""
  [[ -f "$ENV_FILE" ]] || return 0
  while IFS= read -r line || [[ -n "$line" ]]; do
    line=${line%$'\r'}
    [[ "$line" =~ ^[[:space:]]*(export[[:space:]]+)?${key}[[:space:]]*=(.*)$ ]] || continue
    value=${BASH_REMATCH[2]}
    value=${value#"${value%%[![:space:]]*}"}
    value=${value%"${value##*[![:space:]]}"}
    if [[ "$value" =~ ^\"(.*)\"$ || "$value" =~ ^\'(.*)\'$ ]]; then
      value=${BASH_REMATCH[1]}
    fi
  done < "$ENV_FILE"
  printf '%s' "$value"
}

# ---------------------------------------------------------------------------------------------------
# Docker Compose
# ---------------------------------------------------------------------------------------------------

PROJECT=${COMPOSE_PROJECT_NAME:-}
COMPOSE=()

project_name() {
  # The Compose project (prefix of the images and volumes): COMPOSE_PROJECT_NAME, default eddie_antarctica.
  if [[ -z "$PROJECT" ]]; then
    PROJECT=$(env_value COMPOSE_PROJECT_NAME)
    PROJECT=${PROJECT:-eddie_antarctica}
  fi
}

setup_compose() {
  project_name
  BACKEND_IMAGE="${PROJECT}-backend"
  # docker-compose.override.yml holds the plugin mounts: with -f it must be listed explicitly.
  local files=(-f docker-compose.yml -f docker-compose.override.yml)
  # The worker reserves an NVIDIA GPU; drop the reservation on hosts without one (as up.sh does).
  if ! { docker info --format '{{json .Runtimes}}' 2> /dev/null | grep -q '"nvidia"' &&
         command -v nvidia-smi > /dev/null && nvidia-smi -L > /dev/null 2>&1; }; then
    files+=(-f docker-compose.cpu.yml)
  fi
  COMPOSE=(docker compose -p "$PROJECT" "${files[@]}")
  if [[ -f "$ENV_FILE" ]]; then
    COMPOSE+=(--env-file ../../.env)
  fi
}

compose() { (cd "$EDDIE_DIR" && "${COMPOSE[@]}" "$@"); }

# ---------------------------------------------------------------------------------------------------
# Preflight
# ---------------------------------------------------------------------------------------------------

check_docker() {
  step "Checking Docker"
  command -v docker > /dev/null ||
    fail "Docker is not installed." "Install Docker Desktop (Windows, macOS) or Docker Engine (Linux): https://docs.docker.com/get-docker/"
  local version
  version=$(docker compose version --short 2> /dev/null) ||
    fail "Docker Compose v2 ('docker compose') is not available." "It comes with Docker Desktop; on Linux install the docker-compose-plugin package."
  version=${version#v}
  local major=${version%%.*} rest=${version#*.}
  local minor=${rest%%.*}
  if [[ "$major" -lt 2 ]] || { [[ "$major" -eq 2 ]] && [[ "$minor" -lt 24 ]]; }; then
    fail "Docker Compose $version is too old: 2.24 or newer is needed." "Update Docker Desktop, or the docker-compose-plugin package on Linux."
  fi
  docker info > /dev/null 2>&1 ||
    fail "The Docker daemon is not running." "Start Docker Desktop (or 'sudo systemctl start docker' on Linux), wait until it is ready, and run this again."
  info "Docker Compose $version, daemon running"
  check_docker_memory
}

# Memory Docker should have for the whole stack and the terrain generation (GB).
DOCKER_MEMORY_MIN_GB=8

check_docker_memory() {
  # Docker's memory (MemTotal of docker info: the WSL2 VM on Windows), with how to raise it when low.
  local bytes tenths
  bytes=$(docker info --format '{{.MemTotal}}' 2> /dev/null | tr -d '\r[:space:]') || bytes=""
  [[ "$bytes" =~ ^[0-9]+$ ]] || { warn "Could not read Docker's memory (docker info)."; return 0; }
  tenths=$(( bytes * 10 / 1024 / 1024 / 1024 ))
  info "Docker has $(( tenths / 10 )).$(( tenths % 10 )) GB of memory"
  # A machine "with 8 GB" reports a little less (7.6-7.8 GB): allow for that.
  if (( tenths < DOCKER_MEMORY_MIN_GB * 10 - 5 )); then
    if [[ "$SELF" == "./start.sh" ]] && [[ "$(uname -s)" != MINGW* ]]; then
      warn "Docker has less than ${DOCKER_MEMORY_MIN_GB} GB of memory: services may be killed (exit 137)." \
        "Give it more in Docker Desktop > Settings > Resources (or run on a computer with more RAM)."
    else
      warn "Docker has less than ${DOCKER_MEMORY_MIN_GB} GB of memory: services may be killed (exit 137). With WSL2," \
        "create or edit ${USERPROFILE:-%UserProfile%}\\.wslconfig with the lines" \
        "'[wsl2]' and 'memory=${DOCKER_MEMORY_MIN_GB}GB' (at most about 3/4 of the computer's RAM), then run" \
        "'wsl --shutdown' in PowerShell, restart Docker Desktop and run $SELF again."
    fi
  fi
}

edit_env_hint() {
  # How to open .env in an editor, for the shell its user is in.
  if [[ "$SELF" == "./start.sh" ]]; then echo "    nano .env      (or any text editor)"; else echo "    notepad .env"; fi
}

random_secret() {
  # 32 letters and digits: nothing Compose, PostgreSQL URLs or GeoServer would read specially.
  local secret=""
  while [[ ${#secret} -lt 32 ]]; do
    secret+=$(head -c 64 /dev/urandom | base64 | tr -dc 'A-Za-z0-9')
  done
  printf '%s' "${secret:0:32}"
}

set_env_value() {
  # Set KEY=value in .env: replace the key's line(s), else append it. Keeps the file's line endings.
  # Plain bash: Git for Windows' grep and awk hide or drop the CRs of CRLF lines.
  local key=$1 value=$2 tmp="$ENV_FILE.tmp" crlf="" line done=0
  [[ -n "$(tr -cd '\r' < "$ENV_FILE" | head -c 1)" ]] && crlf=$'\r'
  {
    while IFS= read -r line || [[ -n "$line" ]]; do
      line=${line%$'\r'}
      if [[ "$line" =~ ^[[:space:]]*(export[[:space:]]+)?${key}[[:space:]]*= ]]; then
        line="$key=$value"
        done=1
      fi
      printf '%s%s\n' "$line" "$crlf"
    done < "$ENV_FILE"
    [[ $done == 1 ]] || printf '%s=%s%s\n' "$key" "$value" "$crlf"
  } > "$tmp" && mv "$tmp" "$ENV_FILE"
}

check_env_encoding() {
  # Bash and Docker Compose read .env as UTF-8 without a byte-order mark. Windows PowerShell 5.1's
  # ">" and Out-File write UTF-16, which neither can read; its Set-Content -Encoding UTF8 adds a BOM.
  local head
  head=$(od -An -tx1 -N3 "$ENV_FILE" | tr -d ' \n')
  if [[ "$head" == fffe* || "$head" == feff* ]]; then
    fail ".env is saved as UTF-16 (e.g. written with PowerShell's '>' or Out-File), which Docker cannot read." \
      "Re-save it as UTF-8: open it with" "$(edit_env_hint)" \
      "then File > Save as..., Encoding: UTF-8, and run $SELF again."
  fi
  if [[ "$head" == efbbbf ]]; then
    tail -c +4 "$ENV_FILE" > "$ENV_FILE.tmp" && mv "$ENV_FILE.tmp" "$ENV_FILE"
    info "Removed the byte-order mark at the start of .env (Docker Compose would misread the first key)"
  fi
}

ensure_passwords() {
  # The database and GeoServer passwords: generated when empty, unless a Docker volume was already
  # initialised with a password (the volume keeps it; a new one would lock the services out).
  local entry key volume generated=()
  project_name
  for entry in "POSTGRES_PASSWORD:antarctic_postgres_db_vol:database" \
               "GEOSERVER_ADMIN_PASSWORD:antarctic_geoserver_data:GeoServer"; do
    IFS=: read -r key volume _ <<< "$entry"
    [[ -n "$(env_value "$key")" ]] && continue
    if docker volume inspect "${PROJECT}_${volume}" > /dev/null 2>&1; then
      fail "$key is empty in .env, but the ${entry##*:} volume ${PROJECT}_${volume} already exists" \
        "and was created with a password. Put that password in .env:" "$(edit_env_hint)" \
        "If it is lost, delete the volumes and start fresh (this ERASES the database and GeoServer data;" \
        "the gauge history is downloaded again):" "    $SELF reset --volumes"
    fi
    set_env_value "$key" "$(random_secret)"
    generated+=("$key")
  done
  if [[ ${#generated[@]} -gt 0 ]]; then
    info "Generated ${generated[*]} in .env (random, kept there: the new volumes are created with them)"
  fi
}

check_env() {
  step "Checking .env"
  if [[ ! -f "$ENV_FILE" ]]; then
    [[ -f "$ROOT_DIR/.env.example" ]] || fail ".env and .env.example are both missing in $(shown_path "$ROOT_DIR")."
    cp "$ROOT_DIR/.env.example" "$ENV_FILE"
    info "Created $(shown_path "$ENV_FILE") from .env.example"
  fi
  check_env_encoding
  ensure_passwords
  local missing=() key
  for key in "${REQUIRED_KEYS[@]}"; do
    [[ -n "$(env_value "$key")" ]] || missing+=("$key")
  done
  if [[ ${#missing[@]} -gt 0 ]]; then
    fail "These required keys are missing or empty in .env: ${missing[*]}" \
      "Set them in $(shown_path "$ENV_FILE") (.env.example says what each one is), e.g. with" \
      "$(edit_env_hint)" "then run $SELF again."
  fi
  for key in POSTGRES_PORT GEOSERVER_PORT BACKEND_PORT WWW_PORT; do
    [[ "$(env_value "$key")" =~ ^[0-9]+$ ]] || fail "$key in .env must be a port number."
  done
  [[ "$(env_value BACKEND_PORT)" == "5000" ]] ||
    warn "BACKEND_PORT is not 5000, but docker-compose.yml publishes the backend on port 5000."
  [[ -n "$(env_value CESIUM_ACCESS_TOKEN)" ]] ||
    warn "CESIUM_ACCESS_TOKEN is empty: the map works, but without Cesium ion services."
  info "All ${#REQUIRED_KEYS[@]} required keys are set"
}

check_data() {
  step "Checking the data folder ($(shown_path "$DATA_DIR"))"
  [[ -d "$RAW_DIR" ]] || fail "The data folder is missing: $(shown_path "$RAW_DIR") does not exist." \
    "Copy the data folder into the repository root so that data/raw/ exists; see data/README.md for its layout."
  local missing=() file
  for file in "${REQUIRED_DATA[@]}"; do
    [[ -s "$RAW_DIR/$file" ]] || missing+=("data/raw/$file")
  done
  if [[ ${#missing[@]} -gt 0 ]]; then
    fail "The data folder lacks ${#missing[@]} required file(s):" "${missing[@]}" "" "See data/README.md for where each one comes from."
  fi
  [[ -d "$RAW_DIR/Buildings/inspire_building3d" ]] ||
    warn "data/raw/Buildings/inspire_building3d/ is missing: buildings get heights only from their footprints."
  [[ -f "$RAW_DIR/Communes/communes4326.geojson" ]] ||
    warn "data/raw/Communes/communes4326.geojson is missing: flood reports are not split by commune."
  # Shapefiles in the repository are stored with Git LFS: without git-lfs a clone has pointer files.
  local pointer
  pointer=$(grep -l "^version https://git-lfs" "$STATIC_GEO"/*.shp "$STATIC_GEO"/*.dbf 2> /dev/null | head -1 || true)
  [[ -z "$pointer" ]] || fail "Git LFS files were not downloaded (e.g. ${pointer#"$ROOT_DIR"/})." \
    "Install Git LFS (https://git-lfs.com), then run in the repository:" "    git lfs install && git lfs pull"
  info "All ${#REQUIRED_DATA[@]} required files present"
}

download_to() {
  # Download $1 into the file $2 (a bash path). The output path is given in the host's own form
  # (C:/... on Windows): with MSYS_NO_PATHCONV, Windows' curl.exe, which may be the curl found first,
  # cannot open a /c/... path ("curl: (23) ... ERROR on write"). Windows PowerShell's
  # Invoke-WebRequest is the fallback. True when the file was downloaded.
  local url=$1 out=$2
  if command -v curl > /dev/null && curl -fsSL --retry 2 -m 300 -o "$(host_path "$out")" "$url"; then
    return 0
  fi
  if command -v powershell.exe > /dev/null && command -v cygpath > /dev/null; then
    rm -f "$out"
    powershell.exe -NoProfile -NonInteractive -Command \
      "\$ProgressPreference = 'SilentlyContinue'; [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12; Invoke-WebRequest -UseBasicParsing -TimeoutSec 300 -Uri '$url' -OutFile '$(cygpath -w "$out")'" > /dev/null 2>&1 &&
      return 0
  fi
  return 1
}

fetch_secondary_rivers() {
  # The secondary rivers layer's data, downloaded into data/raw/Rivers/ when missing (the only file
  # start.sh adds to data/raw; an existing one is never replaced). Without it the layer is unavailable.
  [[ -s "$SECONDARY_RIVERS" ]] && { info "Secondary rivers: data/raw/Rivers/cours-deau.gpkg present"; return 0; }
  info "Downloading the secondary rivers (data.public.lu, Cours d'eau) into data/raw/Rivers/cours-deau.gpkg"
  local partial="$SECONDARY_RIVERS.part"
  if mkdir -p "$(dirname "$SECONDARY_RIVERS")" && download_to "$SECONDARY_RIVERS_URL" "$partial" &&
     [[ "$(head -c 15 "$partial" 2> /dev/null)" == "SQLite format 3" ]] && mv -f "$partial" "$SECONDARY_RIVERS"; then
    info "Secondary rivers downloaded ($(( $(wc -c < "$SECONDARY_RIVERS") / 1024 / 1024 )) MB)"
  else
    rm -f "$partial"
    warn "The secondary rivers could not be downloaded; the layer stays unavailable. Download" \
      "$SECONDARY_RIVERS_URL into $(shown_path "$SECONDARY_RIVERS") by hand (see data/README.md)."
  fi
}

fetch_trees() {
  # The trees layer's data, downloaded into data/raw/Trees/ when missing (an existing file is never
  # replaced); the zip is removed once unpacked. Without it the layer is unavailable.
  [[ -s "$TREES_GPKG" ]] && { info "Trees: data/raw/Trees/$(basename "$TREES_GPKG") present"; return 0; }
  if [[ "$(env_value TWIN_DOWNLOAD_TREES)" == "0" ]]; then
    info "Trees: not downloaded (TWIN_DOWNLOAD_TREES=0 in .env); the trees layer stays unavailable"
    return 0
  fi
  local dir zip
  dir=$(dirname "$TREES_GPKG")
  zip="$dir/act2024-lidar-trees-points.zip"
  info "Downloading the trees (data.public.lu, LiDAR 2024 - Arbres, 3.9 GB, a few minutes) into data/raw/Trees/"
  mkdir -p "$dir"
  if [[ ! -s "$zip" ]]; then
    # -C -: an interrupted download resumes from the .part file.
    if ! command -v curl > /dev/null || ! curl -fL --retry 3 -C - -o "$(host_path "$zip.part")" "$TREES_URL"; then
      warn "The trees could not be downloaded; the trees layer stays unavailable. Download" \
        "$TREES_URL and unzip it into $(shown_path "$dir") by hand (see data/README.md), or set" \
        "TWIN_DOWNLOAD_TREES=0 in .env to stop trying."
      return 0
    fi
    mv -f "$zip.part" "$zip"
  fi
  info "Unpacking the trees (10 GB)"
  local partial="$TREES_GPKG.part" status=0
  if command -v unzip > /dev/null; then
    unzip -p "$zip" "$(basename "$TREES_GPKG")" > "$partial" || status=$?
  else
    # unzip is not on every computer: Python in the backend image instead.
    docker image inspect "$BACKEND_IMAGE" > /dev/null 2>&1 || compose build backend || status=$?
    (( status != 0 )) || docker run --rm --entrypoint /venv/bin/python -v "$(host_path "$dir"):/trees" "$BACKEND_IMAGE" -c "
import shutil, zipfile
with zipfile.ZipFile('/trees/$(basename "$zip")') as archive, archive.open('$(basename "$TREES_GPKG")') as source, \
        open('/trees/$(basename "$partial")', 'wb') as target:
    shutil.copyfileobj(source, target, 16 << 20)
" || status=$?
  fi
  if (( status == 0 )) && [[ -s "$partial" ]] && mv -f "$partial" "$TREES_GPKG"; then
    rm -f "$zip"
    info "Trees unpacked ($(( $(wc -c < "$TREES_GPKG") / 1024 / 1024 )) MB)"
  else
    rm -f "$partial"
    warn "The trees could not be unpacked from $(shown_path "$zip"); the trees layer stays unavailable."
  fi
}

# ---------------------------------------------------------------------------------------------------
# Generation: everything derived from data/raw, each step skipped while its output is up to date
# ---------------------------------------------------------------------------------------------------

FORCE=0

newer() { [[ -e "$1" && ( ! -e "$2" || "$1" -nt "$2" ) ]]; }

terrain_tiles_installed() {
  # The tiles volume holds an installed tileset (scripts/build_lidar_terrain.sh checks which DEM it is of).
  docker volume inspect "$TERRAIN_TILES_VOLUME" > /dev/null 2>&1 &&
    docker run --rm -v "$TERRAIN_TILES_VOLUME:/v:ro" tumgis/ctb-quantized-mesh test -f /v/terrain/layer.json > /dev/null 2>&1
}

stage_model_inputs() {
  # The models' inputs read from src/static/geo (eddie_base_data, eddie_flood_costs): the river
  # kilometre markers and anything in data/raw/static_geo/, copied when missing or newer.
  local sources=("$RIVER_KM") source name copied=0
  if [[ -d "$STATIC_INPUTS" ]]; then
    for source in "$STATIC_INPUTS"/*; do [[ -f "$source" ]] && sources+=("$source"); done
  fi
  touch "$STAGED_LIST"
  for source in "${sources[@]}"; do
    name=$(basename "$source")
    if (cd "$ROOT_DIR" && git ls-files --error-unmatch "EDDIE/eddie_antarctica/src/static/geo/$name" > /dev/null 2>&1); then
      warn "Not staging $name: a file of that name is part of the repository."
      continue
    fi
    if [[ $FORCE == 1 ]] || newer "$source" "$STATIC_GEO/$name"; then
      cp -p "$source" "$STATIC_GEO/$name"
      copied=$((copied + 1))
    fi
    grep -qxF "$name" "$STAGED_LIST" || echo "$name" >> "$STAGED_LIST"
  done
  if [[ $copied -gt 0 ]]; then
    info "Staged $copied model input file(s) into EDDIE/eddie_antarctica/src/static/geo/"
  else
    info "Model inputs up to date (${#sources[@]} file(s))"
  fi
}

build_master_dem() {
  # data/raw/filled_dem.tif -> data/terrain/dem_merged.tif (the DEM the backend reads) and the map's home camera.
  local user_args=()
  command -v cygpath > /dev/null || user_args=(--user "$(id -u):$(id -g)")
  mkdir -p "$TERRAIN_DIR"
  # PYTHONUNBUFFERED: its progress shows as it runs (it was lost when the container was killed).
  local status=0
  docker run --rm "${user_args[@]}" -e PYTHONUNBUFFERED=1 --entrypoint /venv/bin/python \
    -v "$(host_path "$EDDIE_DIR"):/project" -v "$(host_path "$RAW_DIR"):/input:ro" "$BACKEND_IMAGE" \
    /project/scripts/prepare_dem.py /input/filled_dem.tif --new --no-tiles --record-as data/raw/filled_dem.tif ||
    status=$?
  [[ $status == 0 ]] || fail "The master DEM could not be built (scripts/prepare_dem.py in the $BACKEND_IMAGE image, exit $status)." \
    "$(exit_hint "$status")" "Fix the cause, then run $SELF again."
  [[ -s "$MASTER_DEM" ]] || fail "The master DEM was not written: $(shown_path "$MASTER_DEM") is missing (output above)."
}

build_flood_costs_dem() {
  # data/terrain/dem_merged.tif -> data/terrain/dem_flood_costs_5m.tif (5 m, what the flood costs read: they
  # stop above 20 M pixels per reach, which the 0.5 m master exceeds). A few minutes for the national DEM.
  local user_args=()
  command -v cygpath > /dev/null || user_args=(--user "$(id -u):$(id -g)")
  local status=0
  docker run --rm "${user_args[@]}" -e PYTHONUNBUFFERED=1 -e GDAL_CACHEMAX=128 --entrypoint /venv/bin/python \
    -v "$(host_path "$EDDIE_DIR"):/project" "$BACKEND_IMAGE" /project/scripts/make_flood_costs_dem.py \
    --record-as EDDIE/eddie_antarctica/data/terrain/dem_merged.tif || status=$?
  # Not fatal: the twin runs without it; only the flood costs fail until it exists.
  [[ $status == 0 && -f "${FLOOD_COSTS_DEM%.tif}.sources.json" ]] ||
    warn "The flood-cost DEM was not built (scripts/make_flood_costs_dem.py, exit $status). $(exit_hint "$status")" \
      "The twin starts, but flood costs cannot be computed until it is; run $SELF again."
}

build_rem() {
  # data/terrain/dem_merged.tif + the river channel -> data/rem/ (Relative Elevation Model and its overlays).
  mkdir -p "$REM_DIR"
  local force_arg=False
  [[ $FORCE == 1 ]] && force_arg=True
  # GDAL_CACHEMAX: GDAL caches up to 5 % of the RAM by default, which doubled the peak (2026-12-03).
  {
    local status=0
    compose run --rm --no-deps -e GDAL_CACHEMAX=128 --entrypoint /venv/bin/python backend \
      -c "from eddie_water_level import rem; print('    REM:', rem.build(force=$force_arg))" 2>&1 || status=$?
    (( status == 0 )) || echo "    The REM build ended with exit $status. $(exit_hint "$status")"
  } | grep -v " INFO " || true
  # Not fatal (2026-12-05): the twin and its 3D terrain run without the REM; only the REM view and the
  # REM-based water surface are unavailable. (Over the national 0.5 m DEM the build was killed for lack
  # of memory until flood_grid.dem_grid was limited to the river area: now about 2 min and 1.3 GB.)
  [[ -f "$REM_DIR/rem.json" ]] || warn "The Relative Elevation Model was not built (output above; exit 137 means" \
    "out of memory): the twin starts without the REM view and REM-based water surface."
}

generate() {
  step "Generating data derived from data/raw$([[ $FORCE == 1 ]] && echo " (forced)")"
  local started=$SECONDS need_dem=0 need_tiles=0 need_rem=0 need_fc_dem=0
  mkdir -p "$FLOOD_COSTS_DIR"
  stage_model_inputs

  { [[ $FORCE == 1 ]] || newer "$RAW_DEM" "$MASTER_DEM"; } && need_dem=1
  # prepare_dem.py writes dem_merged.sources.json only once the master DEM is complete: without it
  # (or older than the DEM), the master was left by an interrupted run and is rebuilt.
  local master_sources="${MASTER_DEM%.tif}.sources.json"
  if [[ $need_dem == 0 && -f "$MASTER_DEM" ]] && [[ ! -f "$master_sources" || "$MASTER_DEM" -nt "$master_sources" ]]; then
    info "The master DEM looks incomplete (left by an interrupted run): rebuilding it"
    need_dem=1
  fi
  { [[ $need_dem == 1 || ! -f "$LIDAR_DIR/build.stamp" ]] || newer "$MASTER_DEM" "$LIDAR_DIR/build.stamp" ||
    ! terrain_tiles_installed; } && need_tiles=1
  { [[ $FORCE == 1 || $need_dem == 1 ]] || newer "$MASTER_DEM" "$REM_DIR/rem.json"; } && need_rem=1
  # The flood-cost DEM: make_flood_costs_dem.py writes its sources file last, so a missing or older one means
  # an interrupted build.
  local fc_sources="${FLOOD_COSTS_DEM%.tif}.sources.json"
  { [[ $FORCE == 1 || $need_dem == 1 || ! -f "$FLOOD_COSTS_DEM" || ! -f "$fc_sources" ]] ||
    newer "$MASTER_DEM" "$FLOOD_COSTS_DEM" || newer "$FLOOD_COSTS_DEM" "$fc_sources"; } && need_fc_dem=1

  if [[ $need_dem == 0 && $need_tiles == 0 && $need_rem == 0 && $need_fc_dem == 0 ]]; then
    info "Master DEM, flood-cost DEM, 3D terrain tiles and REM are up to date"
    return
  fi
  info "Building the backend image the generation runs in (long the first time, cached afterwards)"
  compose build backend || fail "The backend image could not be built (output above)."

  if [[ $need_dem == 1 ]]; then
    info "Master DEM: data/raw/filled_dem.tif -> EDDIE/eddie_antarctica/data/terrain/dem_merged.tif"
    build_master_dem
  else
    info "Master DEM up to date"
  fi
  if [[ $need_fc_dem == 1 ]]; then
    info "Flood-cost DEM: dem_merged.tif -> EDDIE/eddie_antarctica/data/terrain/dem_flood_costs_5m.tif (5 m, a few minutes)"
    build_flood_costs_dem
  else
    info "Flood-cost DEM up to date"
  fi
  if [[ $need_tiles == 1 ]]; then
    info "3D terrain tiles: dem_merged.tif -> Docker volume $TERRAIN_TILES_VOLUME (hours for the national 0.5 m DEM; an interrupted build resumes)"
    local status=0 force_args=()
    # Without --force the script keeps (and resumes) the stages already done for this DEM.
    [[ $FORCE == 1 ]] && force_args=(--force)
    BACKEND_IMAGE="$BACKEND_IMAGE" TERRAIN_TILES_VOLUME="$TERRAIN_TILES_VOLUME" \
      bash "$EDDIE_DIR/scripts/build_lidar_terrain.sh" "${force_args[@]}" || status=$?
    [[ $status == 0 ]] || fail "The 3D terrain tiles could not be built (scripts/build_lidar_terrain.sh, exit $status)." \
      "$(exit_hint "$status")" "Fix the cause, then run $SELF again."
  else
    info "3D terrain tiles up to date"
  fi
  if [[ $need_rem == 1 ]]; then
    info "Relative Elevation Model: dem_merged.tif -> data/rem/"
    build_rem
  else
    info "REM up to date"
  fi
  info "Generation done in $((SECONDS - started)) s"
}

# ---------------------------------------------------------------------------------------------------
# Start and health
# ---------------------------------------------------------------------------------------------------

print_logs_of() {
  local service
  for service in "$@"; do
    echo "${BOLD}---- last log lines of $service ----${RESET}" >&2
    compose logs --no-color --tail 60 "$service" >&2 || true
  done
}

wait_healthy() {
  local timeout=${TWIN_HEALTH_TIMEOUT:-$(env_value TWIN_HEALTH_TIMEOUT)}
  timeout=${timeout:-900}
  step "Waiting for the services to become healthy (up to $timeout s)"
  local started=$SECONDS line service state health pending failed
  while true; do
    pending=(); failed=()
    local status
    status=$(compose ps -a --format '{{.Service}}|{{.State}}|{{.Health}}' 2> /dev/null || true)
    for service in "${HEALTHY_SERVICES[@]}"; do
      line=$(echo "$status" | grep "^$service|" | head -1 || true)
      state=$(echo "$line" | cut -d'|' -f2)
      health=$(echo "$line" | cut -d'|' -f3)
      if [[ -z "$line" || "$state" == "exited" || "$state" == "dead" || "$health" == "unhealthy" ]]; then
        failed+=("$service")
      elif [[ "$health" != "healthy" ]]; then
        pending+=("$service")
      fi
    done
    if [[ ${#failed[@]} -gt 0 ]]; then
      print_logs_of "${failed[@]}"
      fail "Service(s) failed to start: ${failed[*]} (logs above)." "Fix the cause, then run $SELF again; '$SELF logs <service>' follows a service's log."
    fi
    if [[ ${#pending[@]} -eq 0 ]]; then
      info "All services healthy after $((SECONDS - started)) s"
      return
    fi
    if (( SECONDS - started > timeout )); then
      print_logs_of "${pending[@]}"
      fail "Timed out after $timeout s waiting for: ${pending[*]} (logs above)." \
        "A first start can take long (GeoServer, database setup); raise TWIN_HEALTH_TIMEOUT in .env if needed."
    fi
    sleep 5
  done
}

check_http() {
  # From this computer, as the browser will reach them.
  # A service can report healthy a moment before its published port answers: retry for a minute.
  command -v curl > /dev/null || return 0
  local name url tries
  for name in "map|$1" "backend|$2/health-check"; do
    url=${name#*|}
    tries=0
    # Output to the shell's /dev/null: with MSYS_NO_PATHCONV a Windows curl cannot open "-o /dev/null".
    until curl -fs -m 10 "$url" > /dev/null; do
      tries=$((tries + 1))
      [[ $tries -lt 12 ]] ||
        fail "The ${name%%|*} is running but does not answer at $url." "Is the port free on this computer? '$SELF logs' shows the services' logs."
      sleep 5
    done
  done
}

start() {
  local total=$SECONDS generate_step=1
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --force|--rebuild) FORCE=1 ;;
      --no-generate) generate_step=0 ;;
      -h|--help) usage; exit 0 ;;
      *) fail "Unknown option: $1" "Run $SELF help for the options." ;;
    esac
    shift
  done
  [[ $FORCE == 1 && $generate_step == 0 ]] && fail "--force and --no-generate cannot be combined."

  check_docker
  check_env
  check_data
  fetch_secondary_rivers
  setup_compose
  fetch_trees
  if [[ $generate_step == 1 ]]; then
    generate
  else
    step "Skipping the generation (--no-generate)"
  fi

  step "Building and starting the services (docker compose up -d --build)"
  # External volume of the backend: created empty when the terrain was never built (flat map then).
  docker volume create "$TERRAIN_TILES_VOLUME" > /dev/null
  terrain_tiles_installed || warn "No 3D terrain tiles yet (Docker volume $TERRAIN_TILES_VOLUME): the 3D map shows a flat surface. Run $SELF without --no-generate to build them."
  compose up -d --build --remove-orphans || fail "docker compose up failed (output above)."
  wait_healthy

  local www backend geoserver
  www="http://localhost:$(env_value WWW_PORT)"
  backend="$(env_value BACKEND_HOST):$(env_value BACKEND_PORT)"
  geoserver="$(env_value GEOSERVER_HOST):$(env_value GEOSERVER_PORT)/geoserver"
  check_http "$www" "$backend"

  echo
  echo "${GREEN}${BOLD}The Alzette digital twin is running${RESET} (ready in $((SECONDS - total)) s)"
  echo
  echo "  Map (Casual / In-depth)  $www"
  echo "  Backend API              $backend   (API docs: $backend/swagger)"
  echo "  GeoServer                $geoserver"
  echo "  Gauge collector          http://localhost:5002/status"
  echo
  echo "  $SELF logs [service]   follow the logs      $SELF status   service health"
  echo "  $SELF stop             stop the twin        $SELF reset    delete generated files"
  echo
  echo "  On the first start the worker loads the base data and the gauge collector fetches the"
  echo "  water-level history in the background: give them a few minutes."
}

# ---------------------------------------------------------------------------------------------------
# Companion commands
# ---------------------------------------------------------------------------------------------------

reset() {
  local volumes=0 yes=0
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --volumes) volumes=1 ;;
      --yes|-y) yes=1 ;;
      *) fail "Unknown option for reset: $1" ;;
    esac
    shift
  done
  local targets=("EDDIE/eddie_antarctica/data/terrain/  (master DEM, flood-cost DEM, geoid grid)"
                 "the Docker volumes $TERRAIN_TILES_VOLUME (3D terrain tiles) and lidar_terrain_work"
                 "EDDIE/eddie_antarctica/data/rem/      (Relative Elevation Model)"
                 "model inputs staged into EDDIE/eddie_antarctica/src/static/geo/ (listed in .staged-by-start)")
  [[ $volumes == 1 ]] && targets+=("the Docker volumes of project '$PROJECT' (database, GeoServer, stored data)")
  step "Reset: deleting generated outputs"
  local target
  for target in "${targets[@]}"; do info "- $target"; done
  info "data/ and .env are not touched."
  if [[ $yes == 0 ]]; then
    [[ -t 0 ]] || fail "Not a terminal: add --yes to confirm the reset."
    read -r -p "    Delete these? [y/N] " answer
    [[ "$answer" == [yY] || "$answer" == [yY][eE][sS] ]] || { info "Nothing deleted."; exit 0; }
  fi
  if [[ $volumes == 1 ]]; then
    compose down -v --remove-orphans
  else
    compose down --remove-orphans
  fi
  # The 3D terrain tiles and the terrain build's work volume (several minutes: millions of files).
  docker volume rm -f "$TERRAIN_TILES_VOLUME" lidar_terrain_work > /dev/null 2>&1 || true
  rm -rf "$TERRAIN_DIR" "$REM_DIR"
  if [[ -f "$STAGED_LIST" ]]; then
    local name
    while IFS= read -r name; do
      [[ -n "$name" && "$name" != */* ]] && rm -f "$STATIC_GEO/$name"
    done < "$STAGED_LIST"
    rm -f "$STAGED_LIST"
  fi
  info "Done. $SELF regenerates everything."
}

main() {
  local command=${1:-start}
  case "$command" in
    help|-h|--help) usage ;;
    stop)
      setup_compose
      step "Stopping the twin"
      compose down --remove-orphans
      ;;
    logs)
      shift
      setup_compose
      compose logs -f --tail 100 "$@"
      ;;
    status|ps)
      setup_compose
      compose ps -a
      ;;
    reset)
      shift
      command -v docker > /dev/null || fail "Docker is not installed."
      setup_compose
      reset "$@"
      ;;
    start) shift || true; start "$@" ;;
    -*) start "$@" ;;
    *) fail "Unknown command: $command" "Run $SELF help for the commands." ;;
  esac
}

main "$@"
