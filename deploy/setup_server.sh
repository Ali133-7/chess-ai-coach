#!/usr/bin/env bash
# Chess Studio server entry point. Never pipe this file from curl into a shell.
set -Eeuo pipefail
umask 077
SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
export PYTHONUTF8=1
die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

host_dependencies() {
  [[ ${EUID} -eq 0 ]] || die 'Use sudo for host-deps.'
  [[ -f /etc/os-release && -d /run/systemd/system ]] || die 'A Linux host with systemd is required.'
  # System-owned metadata, never a configuration supplied by a caller.
  # shellcheck disable=SC1091
  . /etc/os-release
  case "${ID:-}:${VERSION_ID:-}" in
    ubuntu:22.04|ubuntu:24.04|ubuntu:26.04|debian:12|debian:13) ;;
    *) die 'Automatic host preparation supports Ubuntu 22.04/24.04/26.04 and Debian 12/13 only.' ;;
  esac
  local arch pkg tmp fingerprint installed_docker=0
  arch=$(dpkg --print-architecture)
  [[ $arch == amd64 || $arch == arm64 ]] || die 'Only amd64 and arm64 are supported.'
  command -v flock >/dev/null || die 'Install util-linux (flock) first.'
  exec 9>/run/lock/chess-studio-host-setup.lock
  flock -n 9 || die 'Another host setup is running.'
  if command -v docker >/dev/null; then
    docker info >/dev/null 2>&1 || die 'Existing Docker is unavailable; repair it first. No daemon restart was attempted.'
    docker compose version >/dev/null 2>&1 || die 'Existing Docker needs Compose V2; install its matching plugin first.'
    installed_docker=1
  else
    for pkg in docker.io docker-compose docker-compose-v2 podman-docker containerd runc; do
      if dpkg-query -W -f='${Status}' "$pkg" 2>/dev/null | grep -q 'install ok installed'; then
        die "Conflicting package $pkg exists. Review it manually; no packages were removed."
      fi
    done
    if grep -Rqs 'download.docker.com' /etc/apt/sources.list /etc/apt/sources.list.d 2>/dev/null; then
      die 'A Docker apt repository already exists. Complete that installation manually first.'
    fi
  fi
  export DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=l
  apt-get update
  apt-get install -y --no-install-recommends ca-certificates curl gnupg git python3 python3-venv util-linux
  if [[ $installed_docker == 0 ]]; then
    tmp=$(mktemp -d /run/chess-docker-key.XXXXXXXX)
    curl --proto '=https' --tlsv1.2 --fail --silent --show-error --location \
      "https://download.docker.com/linux/$ID/gpg" -o "$tmp/docker.asc"
    fingerprint=$(gpg --batch --show-keys --with-colons "$tmp/docker.asc" | awk -F: '$1=="fpr" {print $10; exit}')
    [[ $fingerprint == 9DC858229FC7DD38854AE2D88D81803C0EBFCD88 ]] || die 'Docker signing key fingerprint mismatch.'
    install -d -m 0755 /etc/apt/keyrings
    install -m 0644 "$tmp/docker.asc" /etc/apt/keyrings/chess-docker.asc
    [[ ! -e /etc/apt/sources.list.d/chess-docker.sources ]] || die 'Refusing to overwrite an apt source.'
    cat > /etc/apt/sources.list.d/chess-docker.sources <<EOF
Types: deb
URIs: https://download.docker.com/linux/$ID
Suites: $VERSION_CODENAME
Components: stable
Architectures: $arch
Signed-By: /etc/apt/keyrings/chess-docker.asc
EOF
    chmod 0644 /etc/apt/sources.list.d/chess-docker.sources
    apt-get update
    apt-get install -y --no-install-recommends docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
    systemctl enable --now docker
    rm -f -- "$tmp/docker.asc"
    rmdir -- "$tmp"
  fi
  docker info >/dev/null
  docker compose version
  printf 'Host dependencies ready. SSH, firewall rules and Docker daemon configuration were preserved.\n'
}

if [[ ${1:-} == host-deps ]]; then
  [[ $# == 2 && ${2:-} == --apply ]] || die 'Usage: sudo bash deploy/setup_server.sh host-deps --apply'
  host_dependencies
  exit 0
fi
args=()
prepare=0
for arg in "$@"; do
  if [[ $arg == --install-deps ]]; then prepare=1; else args+=("$arg"); fi
done
if [[ $prepare == 1 ]]; then
  [[ ${args[0]:-} == install ]] || die '--install-deps is only allowed with install --apply.'
  [[ " ${args[*]} " == *' --apply '* ]] || die '--install-deps requires --apply.'
  # Validate the entire command before any host mutation.
  command -v python3 >/dev/null || die 'Install python3 first, or run host-deps --apply separately.'
  python3 "$SCRIPT_DIR/server_setup.py" "${args[@]}" --validate-only
  host_dependencies
fi
command -v python3 >/dev/null || die 'Python 3.10+ is required. Run host-deps --apply on a supported fresh host.'
exec python3 "$SCRIPT_DIR/server_setup.py" "${args[@]}"
