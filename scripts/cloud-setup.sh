#!/usr/bin/env bash
# Provision a Claude Code cloud session (Ubuntu 24.04 VM) to run this repo's test suite.
#
# Why this exists: JJ wants the test suites run on Claude's cloud machines
# rather than his laptop. The trial ran the CB suite there in 8 minutes, but the image
# lacks the dev extras, and the browser tests were skipped because pip pulled a playwright newer
# than any Chromium on the VM.
#
# Run by the SessionStart hook in .claude/settings.json, which calls it only when
# CLAUDE_CODE_REMOTE=true, so it never touches the laptop. Idempotent: it installs once per VM,
# then a stamp keyed on pyproject.toml makes every later session start a no-op.
#
# What it needs from the environment's network settings (claude.ai/code, Limited access): only
# "Allow package managers", for PyPI. Chromium comes from the image (see the pin below); the playwright
# CDN is needed only if the image ever stops shipping a global playwright.
set -euo pipefail

if [ "${CLAUDE_CODE_REMOTE:-}" != "true" ] && [ "${CB_CLOUD_SETUP_FORCE:-}" != "1" ]; then
  exit 0  # the laptop: nothing to do
fi

repo="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
venv="$repo/.venv"
# Keyed on the dependencies AND this script, so a change to either reinstalls.
stamp="$venv/.cloud-setup-$(cat "$repo/pyproject.toml" "${BASH_SOURCE[0]}" | sha256sum | cut -c1-12)"

if [ ! -f "$stamp" ]; then
  # A venv, not the system python: Ubuntu 24.04 marks it externally managed (PEP 668), and
  # --break-system-packages would let a test dependency shadow the image's own tools.
  python3 -m venv "$venv"
  "$venv/bin/python" -m pip install --quiet --upgrade pip
  # Core plus [dev], the same floor CI installs (.github/workflows/ci.yml): no voice extras, no model.
  "$venv/bin/python" -m pip install --quiet -e "$repo[dev]"
  # The image ships Chromium for its global npm playwright in PLAYWRIGHT_BROWSERS_PATH (/opt/pw-browsers):
  # npm playwright 1.63.0 with chromium-1243. pip had pulled 1.65.2, which wants 1255, so 111
  # browser tests skipped. Pinning the Python package to the image's version uses the browser already
  # there, with no download and no allowed domain. Same version, same browser build: both packages are
  # cut from one Playwright release.
  image_pw="$(node -p "require('$(npm root -g 2>/dev/null)/playwright/package.json').version" 2>/dev/null || true)"
  if [ -n "$image_pw" ]; then
    "$venv/bin/python" -m pip install --quiet "playwright==$image_pw"
  fi
  # A no-op when the pin matched; otherwise the download, which needs the playwright CDN allowed.
  if ! "$venv/bin/python" -m playwright install chromium >&2; then
    echo "cloud-setup: Chromium download failed. Allow cdn.playwright.dev and" \
         "playwright.download.prss.microsoft.com in the environment's network settings;" \
         "the browser tests will skip until then." >&2
  fi
  touch "$stamp"
fi

# Put the venv first on PATH for the rest of the session, so `python -m pytest tests/` uses it.
if [ -n "${CLAUDE_ENV_FILE:-}" ]; then
  {
    echo "export VIRTUAL_ENV=\"$venv\""
    echo "export PATH=\"$venv/bin:\$PATH\""
  } >> "$CLAUDE_ENV_FILE"
fi
echo "cloud-setup: ready ($("$venv/bin/python" -m pytest --version 2>&1 | head -1))"
