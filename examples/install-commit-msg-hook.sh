#!/bin/bash
# Install a lightweight local commit-msg hook calling autopilot-hub/rules/commit_format.py (standard F1).
# Usage: bash examples/install-commit-msg-hook.sh [<target-repo>] [--force]
set -eu

HUB_DIR="$(cd "$(dirname "$0")/.." && pwd)"
TARGET="."
FORCE=0
for arg in "$@"; do
  case "${arg}" in
    --force) FORCE=1 ;;
    *) TARGET="${arg}" ;;
  esac
done

HOOK_PATH="$(git -C "${TARGET}" rev-parse --git-path hooks/commit-msg)"
case "${HOOK_PATH}" in
  /*) ;;
  *) HOOK_PATH="${TARGET%/}/${HOOK_PATH}" ;;
esac

MARKER="installed-by: autopilot-hub/install-commit-msg-hook"
if [ -e "${HOOK_PATH}" ] && [ "${FORCE}" -eq 0 ]; then
  if ! grep -q "${MARKER}" "${HOOK_PATH}" 2>/dev/null; then
    echo "Refusing to overwrite existing commit-msg hook without --force: ${HOOK_PATH}" >&2
    exit 1
  fi
fi

mkdir -p "$(dirname "${HOOK_PATH}")"
cat > "${HOOK_PATH}" <<EOF
#!/bin/sh
# ${MARKER}
exec python3 -B "${HUB_DIR}/rules/commit_format.py" --message-file "\$1"
EOF
chmod 0755 "${HOOK_PATH}"
echo "Installed commit-msg hook at ${HOOK_PATH}"
