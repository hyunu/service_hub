#!/usr/bin/env bash
# Launch the read-only Service Hub MCP server over stdio.
# Prefers the project venv; falls back to uv when the venv is missing.
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

if [ -x "$DIR/.venv/bin/python" ] && "$DIR/.venv/bin/python" -c "import service_hub_mcp" >/dev/null 2>&1; then
  exec "$DIR/.venv/bin/python" -m service_hub_mcp
fi

for candidate in uv "$HOME/.local/bin/uv" "$HOME/Library/Python/3.9/bin/uv" "$HOME/.cargo/bin/uv"; do
  if command -v "$candidate" >/dev/null 2>&1; then
    exec "$candidate" run --project "$DIR" service-hub-mcp
  fi
done

echo "uv를 찾을 수 없습니다. 'cd mcp && uv sync'로 환경을 준비하세요." >&2
exit 1
