#!/usr/bin/env bash
# Rebuild the vendored ReviewPilot wheel from a checkout of the reviewpilot repo
# (default ../reviewpilot), then refresh the lock and requirements files.
# Vendoring the wheel means CI and Docker builds need no access to that repo.
set -euo pipefail
SRC="${1:-../reviewpilot}"
(cd "$SRC" && rm -rf dist && uv build --wheel)
rm -f vendor/reviewpilot-*.whl
cp "$SRC"/dist/reviewpilot-*.whl vendor/
echo "Now set the wheel's file name in pyproject.toml [tool.uv.sources] if the version changed, then:"
echo "  uv lock && uv export --no-dev --no-hashes --no-emit-project --no-emit-package reviewpilot -o requirements.lock"
