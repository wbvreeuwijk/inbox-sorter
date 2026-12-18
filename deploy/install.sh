#!/usr/bin/env bash
# Installs inbox-sorter on a Raspberry Pi (or any Linux box with Docker).
#
# Run it as your normal user (it uses sudo where needed):
#   bash install.sh
#
# It is safe to run again: existing config, passwords and learned rules are
# kept, and the latest image is pulled.
#
# Every question can be answered ahead of time with an environment variable
# (shown in brackets), which also makes it possible to run without prompts.
set -euo pipefail

INSTALL_DIR="${INSTALL_DIR:-/opt/inbox-sorter}"
IMAGE="${IMAGE:-ghcr.io/wbvreeuwijk/inbox-sorter:latest}"
TZ_NAME="${TZ_NAME:-$(cat /etc/timezone 2>/dev/null || echo Europe/Amsterdam)}"

bold() { printf '\033[1m%s\033[0m\n' "$*"; }
info() { printf '  %s\n' "$*"; }
fail() { printf '\033[31mError:\033[0m %s\n' "$*" >&2; exit 1; }

# ask VAR "Question" "default" [secret]
ask() {
  local var=$1 prompt=$2 default=${3:-} secret=${4:-} value
  if [[ -n "${!var+set}" ]]; then return; fi  # already given as an environment variable
  if [[ -n "$default" ]]; then prompt="$prompt [$default]"; fi
  if [[ -n "$secret" ]]; then
    read -r -s -p "  $prompt: " value || true; echo
  else
    read -r -p "  $prompt: " value || true
  fi
  printf -v "$var" '%s' "${value:-$default}"
}

bold "inbox-sorter installer"
info "Install folder: $INSTALL_DIR"
info "Image:          $IMAGE"
echo

# --- 1. Docker ----------------------------------------------------------
bold "1. Checking Docker"
if ! command -v docker >/dev/null 2>&1; then
  ask INSTALL_DOCKER "Docker is not installed. Install it now with Docker's official script? (y/n)" "y"
  [[ "$INSTALL_DOCKER" =~ ^[Yy] ]] || fail "Docker is required. Install it and run this again."
  curl -fsSL https://get.docker.com | sudo sh
  sudo usermod -aG docker "$USER"
  info "Docker installed. You were added to the docker group; this script uses sudo for now."
fi
DOCKER="docker"
if ! docker info >/dev/null 2>&1; then DOCKER="sudo docker"; fi
$DOCKER compose version >/dev/null 2>&1 || fail "The Docker Compose plugin is missing. Install docker-compose-plugin and run this again."
info "$($DOCKER --version)"
case "$(uname -m)" in
  aarch64|arm64|armv7l|x86_64) info "Architecture: $(uname -m)" ;;
  *) fail "Unsupported architecture $(uname -m). Use 64-bit or 32-bit Raspberry Pi OS." ;;
esac

# --- 2. Registry login --------------------------------------------------
bold "2. Checking access to the image"
if [[ "${SKIP_LOGIN:-}" == "1" ]]; then
  info "Skipped (SKIP_LOGIN=1)"
elif $DOCKER pull -q "$IMAGE" >/dev/null 2>&1; then
  info "The image is available (it's public, no login needed)"
else
  info "Couldn't pull the image without logging in. If it's private, use a GitHub token (classic) with the read:packages scope."
  ask GHCR_USER "GitHub username" "wbvreeuwijk"
  ask GHCR_TOKEN "GitHub token" "" secret
  printf '%s' "$GHCR_TOKEN" | $DOCKER login ghcr.io -u "$GHCR_USER" --password-stdin >/dev/null \
    || fail "Login to ghcr.io failed. Check the username and token."
  info "Logged in"
fi

# --- 3. Files -----------------------------------------------------------
bold "3. Writing files to $INSTALL_DIR"
if [[ ! -d "$INSTALL_DIR" ]]; then
  sudo mkdir -p "$INSTALL_DIR"
  sudo chown "$(id -u):$(id -g)" "$INSTALL_DIR"
fi
mkdir -p "$INSTALL_DIR/data" 2>/dev/null || sudo mkdir -p "$INSTALL_DIR/data"
cd "$INSTALL_DIR"

cat > docker-compose.yml <<EOF
services:
  inbox-sorter:
    image: $IMAGE
    container_name: inbox-sorter
    restart: unless-stopped
    ports:
      - "8000:8000"   # web UI
    volumes:
      - ./data:/data  # config.yaml and the rules database
    env_file: .env    # IMAP and web UI passwords
    environment:
      TZ: $TZ_NAME
    logging:
      driver: json-file
      options:
        max-size: "5m"
        max-file: "3"

  # Optional local LLM for the AI model's second opinion. Starts only with
  #   docker compose --profile llm up -d
  # Needs a 64-bit Pi OS and ideally a Pi 5 with 8 GB. See DEPLOY.md in the repo.
  ollama:
    image: ollama/ollama:latest
    container_name: ollama
    restart: unless-stopped
    profiles: ["llm"]
    volumes:
      - ./ollama:/root/.ollama  # downloaded models
EOF
info "docker-compose.yml"

if [[ -f data/config.yaml && -f .env ]]; then
  info "data/config.yaml and .env already exist; keeping them"
  # Earlier versions put the web UI on port 8080.
  if grep -q '^  port: 8080$' data/config.yaml 2>/dev/null; then
    sudo sed -i 's/^  port: 8080$/  port: 8000/' data/config.yaml
    info "Moved the web UI from port 8080 to 8000 in data/config.yaml"
  fi
else
  echo
  info "Your mail account (use an app password if your provider offers one):"
  ask IMAP_HOST "IMAP server" ""
  [[ -n "$IMAP_HOST" ]] || fail "An IMAP server is required."
  ask IMAP_PORT "IMAP port" "993"
  ask IMAP_USER "IMAP username (usually your email address)" ""
  ask IMAP_PASSWORD "IMAP password" "" secret
  ask WEB_PASSWORD "Web UI password (leave empty to generate one)" "" secret
  if [[ -z "$WEB_PASSWORD" ]]; then
    WEB_PASSWORD=$(tr -dc 'A-Za-z0-9' </dev/urandom | head -c 16 || true)
    GENERATED_WEB_PASSWORD=1
  fi

  for pw in "$IMAP_PASSWORD" "$WEB_PASSWORD"; do
    [[ "$pw" != *"'"* ]] || fail "Passwords can't contain a single quote (') in this installer. Edit .env by hand instead."
  done
  umask 077
  # Single-quoted so Docker Compose takes the value literally.
  {
    printf "IMAP_PASSWORD='%s'\n" "$IMAP_PASSWORD"
    printf "WEB_PASSWORD='%s'\n" "$WEB_PASSWORD"
  } > .env
  umask 022
  info ".env (passwords, readable only by you)"

  cat > data/config.yaml <<EOF
# inbox-sorter configuration. Restart after editing:
#   cd $INSTALL_DIR && docker compose restart

# Dry run: log what would happen without moving mail or unsubscribing.
# When the logs look right, set this to false and restart.
dry_run: true

scan_interval: 120
log_level: INFO
data_dir: /data

web:
  enabled: true
  port: 8000
  username: admin
  password_env: WEB_PASSWORD

accounts:
  - name: main
    host: $IMAP_HOST
    port: $IMAP_PORT
    ssl: true
    username: $IMAP_USER
    password_env: IMAP_PASSWORD
    inbox: INBOX
    # Every folder whose name starts with "@" is used automatically.
    # Mail from senders without a rule: strict (like Sanebox), bulk or off.
    unknown_senders: strict
    bootstrap_limit: 1000
    blackhole_folder: "@SaneBlackHole"
    unsubscribe: true
    # trash_folder: Trash
EOF
  info "data/config.yaml (starts in dry-run mode)"
fi

# The container runs as uid 1000; make sure it can read the config and write its database.
sudo chown -R 1000:1000 data

# --- 4. Pull, check, start ----------------------------------------------
bold "4. Starting"
if [[ "${SKIP_PULL:-}" != "1" ]]; then $DOCKER compose pull -q; fi
info "Checking the mail login and listing folders:"
if ! $DOCKER compose run --rm --no-deps inbox-sorter folders; then
  fail "Could not log in to the mail server. Fix data/config.yaml or .env in $INSTALL_DIR and run this again."
fi
$DOCKER compose up -d
echo

ADDRESS=$(hostname -I 2>/dev/null | awk '{print $1}')
bold "Done. inbox-sorter is running in dry-run mode."
info "Web UI:  http://${ADDRESS:-<pi-address>}:8000  (user: admin)"
if [[ -n "${GENERATED_WEB_PASSWORD:-}" ]]; then
  info "Web UI password: $WEB_PASSWORD  (also stored in $INSTALL_DIR/.env)"
fi
info "Logs:    cd $INSTALL_DIR && docker compose logs -f"
info "Go live: cd $INSTALL_DIR && sed -i 's/^dry_run: true/dry_run: false/' data/config.yaml && docker compose restart"
info "Update:  cd $INSTALL_DIR && docker compose pull && docker compose up -d"
