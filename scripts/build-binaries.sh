#!/bin/bash
# Build the MinIO server and mc client from pinned source releases.
# Upstream no longer publishes community binaries and both repos are archived.
#
#   scripts/build-binaries.sh                 # build in artifacts/build
#   BUILD_DIR=/data/build scripts/build-binaries.sh
#
# Needs git, Go >= 1.24, and about 3 GB free in BUILD_DIR.
set -euo pipefail

MINIO_RELEASE_TAG=RELEASE.2025-10-15T17-29-55Z
MINIO_COMMIT=9e49d5e7a648f00e26f2246f4dc28e6b07f8c84a
MC_RELEASE_TAG=RELEASE.2025-08-13T08-35-41Z

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
OUT="${OUT_DIR:-$ROOT/artifacts/bin}"
BUILD="${BUILD_DIR:-$ROOT/artifacts/build}"
MIN_FREE_MB="${MIN_FREE_MB:-3000}"

mkdir -p "$OUT" "$BUILD"/{src,mod,cache,tmp}
BUILD="$(cd "$BUILD" && pwd)"
free_mb=$(df -Pm "$BUILD" | awk 'NR==2 {print $4}')
if (( free_mb < MIN_FREE_MB )); then
  echo "ERROR: $BUILD has ${free_mb} MB free, need ${MIN_FREE_MB} MB. Set BUILD_DIR to a larger filesystem." >&2
  exit 1
fi

export GOMODCACHE="$BUILD/mod" GOCACHE="$BUILD/cache" GOTMPDIR="$BUILD/tmp"
export CGO_ENABLED=0 GOOS=linux GOARCH="${GOARCH:-amd64}"

build() { # name tag
  local name=$1 tag=$2 src="$BUILD/src/$1" version ldflags
  # 2025-10-15T17-29-55Z -> 2025-10-15T17:29:55Z
  version=$(sed -E 's/^RELEASE\.(.*T[0-9]+)-([0-9]+)-([0-9]+Z)$/\1:\2:\3/' <<<"$tag")
  [ -d "$src/.git" ] || git -c advice.detachedHead=false clone -q --depth 1 --branch "$tag" "https://github.com/minio/$name.git" "$src"
  if [ "$name" = minio ] && [ "$(git -C "$src" rev-parse HEAD)" != "$MINIO_COMMIT" ]; then
    echo "ERROR: minio $tag is not at the pinned commit $MINIO_COMMIT" >&2; exit 1
  fi
  cd "$src"
  ldflags=$(GOOS= GOARCH= MINIO_RELEASE=RELEASE MC_RELEASE=RELEASE go run buildscripts/gen-ldflags.go "$version")
  echo "Building $name $tag ..."
  go build -tags kqueue -trimpath -ldflags "$ldflags" -o "$OUT/$name.new" .
  mv -f "$OUT/$name.new" "$OUT/$name"
}

build minio "$MINIO_RELEASE_TAG"
build mc "$MC_RELEASE_TAG"
cd "$OUT" && sha256sum minio mc | tee SHA256SUMS
