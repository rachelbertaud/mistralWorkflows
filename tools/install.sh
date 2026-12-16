#!/usr/bin/env bash
# Bootstrap the workspace: install the uv (Python) and Bun (JS) halves, plus any configured hooks,
# then regenerate the web API client when the app has one.
# The command is deterministic and non-interactive and does not run checks or application services.
set -euo pipefail

# Bun does not self-enforce package.json `packageManager` the way corepack does, so a mismatched
# local bun can rewrite `bun.lock` in a way the pinned `oven/bun` Docker image rejects under
# `--frozen-lockfile`. So when the bun on PATH is missing or another version, the pinned release is
# downloaded from GitHub, checked against the release's SHASUMS256.txt as .buildkite/job-setup.sh
# does, and unpacked into a per-version cache, leaving the developer's own bun and shell profile
# alone. That cache goes first on PATH for the rest of this script. Nothing downloaded is run
# before it is verified, and no installer script runs at all.
BUN_INSTALL_DOCS="https://bun.com/docs/installation"

bun_target() {
  local os arch
  case "$(uname -s)" in
    Darwin) os=darwin ;;
    Linux) os=linux ;;
    *) return 1 ;;
  esac
  case "$(uname -m)" in
    x86_64 | amd64) arch=x64 ;;
    arm64 | aarch64) arch=aarch64 ;;
    *) return 1 ;;
  esac
  if [ "$os-$arch" = darwin-x64 ] && [ "$(sysctl -n sysctl.proc_translated 2>/dev/null)" = 1 ]; then
    arch=aarch64
  fi
  if [ "$os" = linux ] && [ -f /etc/alpine-release ]; then
    arch="$arch-musl"
  fi
  if [ "${arch%-musl}" = x64 ] && ! cpu_has_avx2 "$os"; then
    arch="$arch-baseline"
  fi
  echo "bun-$os-$arch"
}

cpu_has_avx2() { # <os>
  if [ "$1" = darwin ]; then
    grep -qi avx2 <<<"$(sysctl -n machdep.cpu.features machdep.cpu.leaf7_features 2>/dev/null)"
  else
    grep -qi avx2 /proc/cpuinfo 2>/dev/null
  fi
}

sha256_check() {
  if command -v sha256sum >/dev/null; then
    sha256sum -c - >/dev/null
  else
    shasum -a 256 -c - >/dev/null
  fi
}

download_bun() ( # <version> <target> <bin dir>
  base="https://github.com/oven-sh/bun/releases/download/bun-v$1"
  work="$(mktemp -d)" || exit 1
  trap 'rm -rf "$work"' EXIT
  cd "$work" &&
    curl -fsSL --retry 3 -O "$base/$2.zip" -O "$base/SHASUMS256.txt" &&
    checksum="$(grep -E " \*?$2\.zip\$" SHASUMS256.txt)" &&
    printf '%s\n' "$checksum" | sha256_check &&
    unzip -oq "$2.zip" &&
    mkdir -p "$3" &&
    install -m 0755 "$2/bun" "$3/bun" &&
    ln -sf bun "$3/bunx"
)

use_pinned_bun() {
  local manager required installed found cache home target
  manager="$(sed -n 's/.*"packageManager"[[:space:]]*:[[:space:]]*"\(bun@[0-9][0-9.]*\)".*/\1/p' package.json | head -n1)"
  required="${manager#bun@}"
  if [ -z "$required" ]; then
    echo "package.json packageManager is not a pinned bun version: '${manager}'" >&2
    exit 1
  fi
  installed="$(bun --version 2>/dev/null || true)"
  [ "$installed" = "$required" ] && return
  found="${installed:+bun ${installed} is on PATH}"
  found="${found:-no bun is on PATH}"
  cache="${XDG_CACHE_HOME:-${HOME:+$HOME/.cache}}"
  if [ -z "$cache" ]; then
    echo "bun ${required} is required (package.json packageManager), ${found}, and neither" \
      "XDG_CACHE_HOME nor HOME is set to cache it. Install bun ${required} and retry:" \
      "${BUN_INSTALL_DOCS}" >&2
    exit 1
  fi
  home="${cache}/mistral/bun/${required}"
  if [ "$("$home/bin/bun" --version 2>/dev/null)" != "$required" ]; then
    if ! target="$(bun_target)" || ! download_bun "$required" "$target" "$home/bin" ||
      [ "$("$home/bin/bun" --version 2>/dev/null)" != "$required" ]; then
      echo "bun ${required} is required (package.json packageManager), ${found}, and bun" \
        "${required} could not be downloaded, verified and unpacked into ${home}. Install bun" \
        "${required} and retry: ${BUN_INSTALL_DOCS}" >&2
      exit 1
    fi
  fi
  export PATH="$home/bin:$PATH"
  echo "Using bun ${required} from ${home} (package.json packageManager; ${found})." \
    "To make it your default, install bun ${required}: ${BUN_INSTALL_DOCS}" >&2
}

use_pinned_bun
# Source uv.sh (it does not exec when sourced) so both package managers inherit the deterministic
# index environment and any audience-specific authentication prepared for this generated app.
. "${0%/*}/uv.sh"
uv sync --all-packages
bun install
# Install hooks only when their configuration is present in this composition, and only into the
# app's own repository: in a monorepo, they would land in the shared .git/hooks and run on every
# commit of the whole repository.
if [ -f .pre-commit-config.yaml ]; then
  if [ "$(git rev-parse --show-toplevel 2>/dev/null)" = "$(pwd -P)" ]; then
    uv run --no-sync pre-commit install --install-hooks
  else
    echo "Skipping pre-commit hooks: $(pwd -P) is not the root of its own git repository." >&2
  fi
fi
# The optional `fastapi-tanstack-start` integration ships the web API client's generator but no
# client: generate it for the capabilities this app selected, or the web app cannot build. A no-op
# diff once the client is committed.
if [ -f tools/gen-types.sh ]; then
  bash tools/gen-types.sh
fi
