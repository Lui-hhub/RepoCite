#!/usr/bin/env bash
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

if command -v uv >/dev/null 2>&1; then
  UV_BIN="$(command -v uv)"
elif [[ -x "${HOME}/.local/bin/uv" ]]; then
  UV_BIN="${HOME}/.local/bin/uv"
else
  echo "Error: uv not found. Install uv first: https://docs.astral.sh/uv/" >&2
  exit 1
fi

"${UV_BIN}" tool install -e "${REPO_DIR}" --force

REPOCITE_BIN="${HOME}/.local/bin/repocite"
if command -v repocite >/dev/null 2>&1; then
  REPOCITE_BIN="$(command -v repocite)"
fi

"${REPOCITE_BIN}" skill install --global --link --force

echo ""
echo "RepoCite installed in editable mode and global SKILL.md symlinked."
echo "Any edits to source or src/repocite/skill/SKILL.md take effect immediately."
echo "To uninstall completely later, run: repocite uninstall"

case ":${PATH}:" in
  *":${HOME}/.local/bin:"*) ;;
  *)
    echo ""
    echo "Note: ${HOME}/.local/bin is not currently in PATH."
    echo "Run: export PATH=\"\${HOME}/.local/bin:\$PATH\" (or '${UV_BIN} tool update-shell')."
    ;;
esac
