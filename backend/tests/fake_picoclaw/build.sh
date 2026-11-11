#!/usr/bin/env bash
# Builds the fake PicoClaw test image: agent-manager/fake-picoclaw:test
set -euo pipefail
cd "$(dirname "$0")"
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
CGO_ENABLED=0 GO111MODULE=off go build -ldflags="-s -w" -o "$tmp/picoclaw" main.go
cp Dockerfile "$tmp/"
docker build -q -t agent-manager/fake-picoclaw:test "$tmp"
# Extra tags for upgrade tests: a "newer" working version and a broken one.
docker tag agent-manager/fake-picoclaw:test agent-manager/fake-picoclaw:v2
printf 'FROM agent-manager/fake-picoclaw:test\nENTRYPOINT ["/usr/local/bin/picoclaw", "crash"]\n' \
  | docker build -q -t agent-manager/fake-picoclaw:broken - >/dev/null
