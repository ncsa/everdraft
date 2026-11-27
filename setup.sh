#!/bin/bash
# Set up / enter the EverDraft environment. SOURCE this (don't execute it) so the
# key export and venv activation affect your shell:
#
#     source setup.sh
#     ./server.py
#
# On first run it creates a local .venv and installs requirements.txt; after that it
# just loads the key and activates the venv. The Lumen key lives only in the gitignored
# lumen_key.txt (which lumen.py also reads directly) — nothing secret is hardcoded here.
#
# Env knobs:
#   EVERDRAFT_SETUP_NO_VENV=1   load the key only; skip venv (Docker/CI)

_ED_DIR="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" && pwd)"

if [ -f "$_ED_DIR/lumen_key.txt" ]; then
  export LUMEN_API_KEY="$(tr -d '\r\n' < "$_ED_DIR/lumen_key.txt")"
elif [ -z "${LUMEN_API_KEY:-}" ]; then
  echo "setup.sh: lumen_key.txt not found — set LUMEN_API_KEY or create it, or generation will fail" >&2
fi

if [ -n "${EVERDRAFT_SETUP_NO_VENV:-}" ]; then
  echo "everdraft: key loaded (venv skipped)"
else
  _ED_VENV="$_ED_DIR/.venv"
  if [ ! -d "$_ED_VENV" ]; then
    echo "everdraft: creating .venv and installing requirements (first run)…"
    python3 -m venv "$_ED_VENV" \
      && "$_ED_VENV/bin/pip" install -q --upgrade pip \
      && "$_ED_VENV/bin/pip" install -q -r "$_ED_DIR/requirements.txt" \
      && echo "everdraft: .venv ready" \
      || echo "everdraft: venv setup failed — see errors above" >&2
  fi
  if [ -f "$_ED_VENV/bin/activate" ]; then
    source "$_ED_VENV/bin/activate"
    echo "everdraft: key loaded, venv active ($(python --version 2>&1))"
  else
    echo "everdraft: key loaded (no .venv active)"
  fi
  unset _ED_VENV
fi
unset _ED_DIR
