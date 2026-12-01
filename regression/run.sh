#!/usr/bin/env bash
# Offline entry point for the GSB1109-PERSONAL-43888 inheritance regression.
# Uses the repository-pinned .gsb bundle and always runs from the repo root.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "${HERE}/.." && pwd)"

cd "${ROOT}"
BUNDLE_GEMFILE="${ROOT}/.gsb/Gemfile" bundle exec ruby regression/run_regression.rb "$@"
