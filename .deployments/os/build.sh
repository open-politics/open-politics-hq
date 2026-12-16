#!/usr/bin/env bash
# build.sh: builds the image to .store/os/hq.raw, with nix when installed, in a container otherwise
#
#   .deployments/os/build.sh               the image
#   .deployments/os/build.sh backend.env   one attribute of default.nix
#
# container store in the hq-nix docker volume, .env is not mounted
set -euo pipefail

repo="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
attr="${1:-image}"
out="$repo/.store/os"
mkdir -p "$out"

if command -v nix-build > /dev/null; then
  path=$(nix-build "$repo/.deployments/os" -A "$attr" --no-out-link)
  echo "$path"
  if [ "$attr" = image ] && [ "$(cat "$out/hq.raw.from" 2> /dev/null)" != "$path" ]; then
    cp "$path" "$out/hq.raw.new"
    chmod 0644 "$out/hq.raw.new"
    mv "$out/hq.raw.new" "$out/hq.raw"
    echo "$path" > "$out/hq.raw.from"
  fi
  exit
fi

command -v docker > /dev/null || { echo "build.sh: needs nix or docker" >&2; exit 1; }
exec docker run --rm --name hq-nix-build \
  -v hq-nix:/nix \
  -v "$repo/.deployments/os:/src/.deployments/os:ro" \
  -v "$repo/backend:/src/backend:ro" \
  -v "$repo/frontend:/src/frontend:ro" \
  -v "$repo/HQ.example.yml:/src/HQ.example.yml:ro" \
  -v "$out:/out" \
  -e ATTR="$attr" -e OWNER="$(id -u):$(id -g)" \
  nixos/nix:2.36.0 sh -euc '
    path=$(nix-build /src/.deployments/os -A "$ATTR" --no-out-link --max-jobs 2 --cores 2)
    echo "$path"
    if [ "$ATTR" = image ] && [ "$(cat /out/hq.raw.from 2> /dev/null)" != "$path" ]; then
      cp "$path" /out/hq.raw.new
      chmod 0644 /out/hq.raw.new
      mv /out/hq.raw.new /out/hq.raw
      echo "$path" > /out/hq.raw.from
      chown "$OWNER" /out/hq.raw /out/hq.raw.from
    fi
  '
