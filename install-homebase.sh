#!/usr/bin/env bash
# install-homebase.sh: download homebase and set it up on this Linux machine, in one go.
#
#   bash install-homebase.sh [--dir DIR] [--version vX.Y.Z] [--yes] [./setup options]
#
# It installs uv for your user if it's missing, clones the newest homebase release into ~/homebase,
# runs ./setup (the same questions: data folder, model, owner name and password), keeps homebase
# running in the background, turns on the daily update check (it never installs by itself) and
# opens homebase in your browser. The only command that can need sudo is installing git or curl if
# they're missing, and it is shown and asked about first. Run it as your own user, not as root.
set -euo pipefail

usage() {
  cat <<'EOF'
Usage: bash install-homebase.sh [--dir DIR] [--version vX.Y.Z] [--yes] [./setup options]
Download homebase and set it up on this Linux machine.

  --dir DIR          where to put homebase (default: ~/homebase, or HOMEBASE_DIR)
  --version vX.Y.Z   a specific release (default: the newest)
  -y, --yes          no questions (with --password-file; see ./setup --help)

Any other option goes to ./setup, for example --service off or --autoupdate on.
EOF
}

main() {
  local repo=${HOMEBASE_INSTALL_REPO:-https://github.com/Jak-Kolb/homebase-public}
  local dir=${HOMEBASE_DIR:-$HOME/homebase} version="" yes=0
  local setup_args=()
  while [[ $# -gt 0 ]]; do
    case "$1" in
      -h|--help) usage; return 0 ;;
      --dir) [[ -n ${2:-} ]] || { echo "--dir needs a folder" >&2; return 2; }; dir=$2; shift ;;
      --version) [[ -n ${2:-} ]] || { echo "--version needs a tag" >&2; return 2; }; version=$2; shift ;;
      -y|--yes) yes=1; setup_args+=("$1") ;;
      *) setup_args+=("$1") ;;
    esac
    shift
  done

  say() { printf '\n== %s\n' "$*"; }
  if [[ $(uname -s) != Linux ]]; then
    echo "homebase installs on Linux. Run this inside your Linux environment." >&2
    return 1
  fi
  if [[ $(id -u) -eq 0 ]]; then
    echo "Run this as your own user, not as root (it asks before anything needs sudo)." >&2
    return 1
  fi
  # Run through a pipe (curl ... | bash), questions still come from the terminal.
  if [[ ! -t 0 ]] && { : </dev/tty; } 2>/dev/null; then exec </dev/tty; fi

  # 1. git and curl ------------------------------------------------------------------------------
  local missing=() tool
  for tool in git curl; do command -v "$tool" >/dev/null 2>&1 || missing+=("$tool"); done
  if (( ${#missing[@]} )); then
    local cmd=""
    if command -v apt-get >/dev/null 2>&1; then cmd="sudo apt-get install -y ${missing[*]}"
    elif command -v dnf >/dev/null 2>&1; then cmd="sudo dnf install -y ${missing[*]}"
    elif command -v pacman >/dev/null 2>&1; then cmd="sudo pacman -S --needed --noconfirm ${missing[*]}"
    elif command -v zypper >/dev/null 2>&1; then cmd="sudo zypper install -y ${missing[*]}"
    elif command -v apk >/dev/null 2>&1; then cmd="sudo apk add ${missing[*]}"
    fi
    say "homebase needs ${missing[*]}"
    if [[ -z $cmd ]]; then
      echo "Install ${missing[*]} with your package manager, then run this again."
      return 1
    fi
    echo "This installs them (it asks for your password):"
    echo "  $cmd"
    local reply=n
    [[ -t 0 ]] && read -r -p "Run it now? [y/N] " reply
    if [[ ! $reply =~ ^[Yy] ]]; then
      echo "Run that command yourself, then run this installer again."
      return 1
    fi
    $cmd
  fi

  # 2. uv -------------------------------------------------------------------------------------------
  export PATH="$HOME/.local/bin:$PATH"
  if ! command -v uv >/dev/null 2>&1; then
    say "Installing uv (a Python tool manager) for your user, in ~/.local/bin"
    curl -LsSf https://astral.sh/uv/install.sh | sh
    hash -r
    command -v uv >/dev/null 2>&1 || { echo "uv didn't install; see https://docs.astral.sh/uv/" >&2; return 1; }
  fi

  # 3. homebase, at the newest release -----------------------------------------------------------------
  if [[ -e $dir ]]; then
    if [[ -x $dir/setup && -d $dir/hub && -d $dir/.git ]]; then
      say "homebase is already in $dir; setting it up again (homebase update brings new releases)"
    else
      echo "$dir already exists and isn't a homebase clone. Choose another folder with --dir." >&2
      return 1
    fi
  else
    if [[ -z $version ]]; then
      version=$(git ls-remote --tags --refs "$repo" 'v*' | sed 's#.*refs/tags/##' | sort -V | tail -n1)
    fi
    say "Downloading homebase ${version:-(newest commit)} into $dir"
    if [[ -n $version ]]; then
      git -c advice.detachedHead=false clone --quiet --branch "$version" "$repo" "$dir"
    else
      git clone --quiet "$repo" "$dir"
    fi
  fi
  if ! grep -q -- '--no-start' "$dir/setup"; then
    echo "The homebase in $dir is older than this installer. Pick a newer one with --version, or run $dir/setup." >&2
    return 1
  fi

  # 4. Set up: background service and daily update check by default; ./setup options override -----------
  "$dir/setup" --service on --autoupdate notify "${setup_args[@]}" --no-start

  # 5. Open it ---------------------------------------------------------------------------------------------
  local port url
  port=$(sed -n 's/^HOMEBASE_PORT=//p' "$dir/.env" 2>/dev/null | tail -n1)
  url="http://127.0.0.1:${port:-8080}/"
  local up=0 i
  for i in $(seq 20); do
    if curl -fs --max-time 2 "${url}health" >/dev/null 2>&1; then up=1; break; fi
    sleep 1
  done
  if (( up )); then
    open_browser "$url" && echo "Opened $url in your browser."
    return 0
  fi
  say "Starting homebase in this terminal: open $url (Ctrl+C stops it)"
  ( for i in $(seq 30); do curl -fs --max-time 2 "${url}health" >/dev/null 2>&1 && { open_browser "$url"; break; }
      sleep 1; done ) &
  cd "$dir/hub" && HOMEBASE_ENV_FILE="$dir/.env" exec uv run homebase
}

open_browser() {  # true when a browser was asked to open the URL
  [[ -n ${DISPLAY:-}${WAYLAND_DISPLAY:-} ]] && command -v xdg-open >/dev/null 2>&1 &&
    xdg-open "$1" >/dev/null 2>&1
}

main "$@"; exit $?
