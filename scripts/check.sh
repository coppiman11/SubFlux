#!/bin/sh
# Runs the same checks as CI, locally: tests, docs build, app image.
set -e
cd "$(dirname "$0")/.."
docker build --target test -t subflux:test .
docker run --rm subflux:test
docker build --target docs -t subflux:docs .
docker build -t subflux:local .
echo "All checks passed."
