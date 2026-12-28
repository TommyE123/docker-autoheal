#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/.."

bash .devcontainer/prepare-volumes.sh

# Trust this checkout so Claude Code does not prompt; see the trade-off in
# docs/developer/development-setup.md. A file that cannot be parsed is left alone.
python - "${CLAUDE_CONFIG_DIR:-${HOME}}/.claude.json" "${PWD}" <<'PY' ||
import json
import pathlib
import sys

path = pathlib.Path(sys.argv[1])
config = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
config.setdefault("projects", {}).setdefault(sys.argv[2], {})["hasTrustDialogAccepted"] = True
temporary = path.with_name(path.name + ".tmp")
temporary.touch(mode=0o600)
temporary.write_text(json.dumps(config, indent=2), encoding="utf-8")
temporary.replace(path)
PY
  echo "Warning: could not trust the repository for Claude Code; it will prompt"

# Tools float to the latest release with no lockfile. `install` fetches anything missing;
# `upgrade` moves tools already installed on the persisted volume to the newest release.
mise install
mise upgrade --yes
# Only mise's tool installs grow without bound (each version bump leaves the old
# install behind); prune is a no-op when nothing is superseded.
mise prune --yes || echo "Warning: mise prune failed; superseded tool versions were kept"

python -m pip install --only-binary :all: -r requirements-dev.txt
npm ci --ignore-scripts --prefer-offline --no-audit --prefix frontend
npm install --no-package-lock --ignore-scripts --no-audit --prefix .devcontainer
# `install` leaves packages already in the workspace's node_modules alone, so update them too.
npm update --no-package-lock --ignore-scripts --no-audit --prefix .devcontainer
# Chromium plus its system libraries for the Playwright E2E task. The browser lands in
# ~/.cache/ms-playwright (a persisted volume); the apt libraries are reinstalled on rebuild.
npm run test:demo-e2e:install --prefix frontend
