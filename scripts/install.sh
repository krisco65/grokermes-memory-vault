#!/usr/bin/env bash
set -euo pipefail

profile=""
hermes_home=""

usage() {
  cat <<'USAGE'
Install Grokermes Memory Vault into a Hermes profile.

Usage:
  scripts/install.sh --profile myprofile
  scripts/install.sh --hermes-home /path/to/HERMES_HOME

Options:
  --profile NAME       Install into ~/.hermes/profiles/NAME
  --hermes-home PATH   Install into an explicit Hermes home/profile directory
USAGE
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --profile)
      profile="${2:-}"
      shift 2
      ;;
    --hermes-home)
      hermes_home="${2:-}"
      shift 2
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Unknown argument: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

if [[ -n "$profile" && -n "$hermes_home" ]]; then
  echo "Use either --profile or --hermes-home, not both." >&2
  exit 2
fi

if [[ -n "$profile" ]]; then
  hermes_home="$HOME/.hermes/profiles/$profile"
fi

if [[ -z "$hermes_home" ]]; then
  echo "Missing --profile or --hermes-home." >&2
  usage >&2
  exit 2
fi

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
plugin_src="$repo_root/grokermes-memory-vault"
plugin_dest="$hermes_home/plugins/grokermes-memory-vault"

if [[ ! -d "$plugin_src" ]]; then
  echo "Plugin source not found: $plugin_src" >&2
  exit 1
fi

mkdir -p "$hermes_home/plugins"
rm -rf "$plugin_dest"
cp -R "$plugin_src" "$plugin_dest"

chmod -R go-rwx "$plugin_dest" || true

echo "Installed Grokermes Memory Vault to:"
echo "  $plugin_dest"
echo
echo "Now enable it:"
echo "  hermes -p ${profile:-PROFILE_NAME} config set memory.provider grokermes-memory-vault"
echo
echo "Optional config:"
echo "  hermes -p ${profile:-PROFILE_NAME} config set plugins.grokermes-memory-vault.vault_dir memory-vault"
echo
echo "Then restart your Hermes gateway."
