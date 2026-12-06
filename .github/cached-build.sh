#!/usr/bin/env bash
# Builds a Docker image that CI only has to build (the speech image) with BuildKit's layer cache kept in the folder every
# Zoomies runner mounts from its host (/opt/zoomies-cache/buildkit/<name>). Each runner starts with an empty Docker, so
# without it every job installs the same packages again. The result stays in the builder's cache; nothing is loaded.
# Without the folder (GitHub's runners), or without buildx, it is the plain `docker build --pull` it replaced.
#
#   bash .github/cached-build.sh <name> <context>
#
# The folder holds complete caches only, each named after what the build depends on: the files of the context and the
# digest of each base image. A build whose inputs already have a cache reads it and writes nothing. A new one reads the
# newest cache, writes its own into a temporary folder and renames it into place, so two jobs never write the same
# folder and no job reads a half-written one. A cache that no build used for a week is deleted.
# CACHED_BUILD_BUILDER names a buildx builder to use instead of a new docker-container one (a local run behind a proxy).
set -euo pipefail

name=$1
context=$2
root=${ZOOMIES_CACHE:-/opt/zoomies-cache}/buildkit/$name

if [[ ${RUNNER_KIND:-} != self-hosted ]] || ! mkdir -p "$root" 2>/dev/null || [[ ! -w $root ]] ||
  ! docker buildx version >/dev/null 2>&1; then
  echo "$name: no shared cache, a plain build"
  exec docker build --pull "$context"
fi

# Leftovers of a job that was stopped mid-write, and caches nobody used for a week.
find "$root" -mindepth 1 -maxdepth 1 \( -name 'tmp-*' -mmin +120 -o -name 'cache-*' -mtime +7 \) \
  -exec rm -rf {} + 2>/dev/null || true

# What the build depends on: the content of every tracked file of the context and the digest of each base image.
inputs=$(git ls-files --stage -- "$context")
# The image of each FROM line, leaving out the stages the Dockerfile builds itself and `scratch`.
bases=$(awk '
  toupper($1) == "FROM" {
    image = ""
    for (i = 2; i <= NF; i++) {
      if (image == "" && $i !~ /^--/) image = $i
      else if (toupper($i) == "AS" && i < NF) stages[tolower($(i + 1))] = 1
    }
    if (image != "" && !(tolower(image) in stages) && image != "scratch") print image
  }' "$context/Dockerfile")
for image in $bases; do
  if ! digest=$(docker buildx imagetools inspect --format '{{.Manifest.Digest}}' "$image" 2>/dev/null); then
    inputs=""
    break
  fi
  inputs+=$'\n'"$image@$digest"
done

args=(--pull --progress plain)
if [[ -n ${CACHED_BUILD_BUILDER:-} ]]; then
  args+=(--builder "$CACHED_BUILD_BUILDER")
else
  builder=$(docker buildx create --driver docker-container)
  args+=(--builder "$builder")
fi

newest=$(find "$root" -mindepth 1 -maxdepth 1 -name 'cache-*' -printf '%T@ %p\n' | sort -rn | sed -n '1s/^[^ ]* //p')
target=""
if [[ -z $inputs ]]; then
  # A base image could not be looked up: read what there is and write nothing, since the name would be wrong.
  echo "$name: a base image could not be looked up, reading the newest cache only"
  [[ -n $newest ]] && args+=(--cache-from "type=local,src=$newest")
else
  target=$root/cache-$(printf '%s' "$inputs" | sha256sum | cut -c1-32)
  if [[ -d $target ]]; then
    echo "$name: the shared cache of these inputs, ${target##*/}"
    touch "$target"
    args+=(--cache-from "type=local,src=$target")
    target=""
  else
    echo "$name: new inputs, the cache will be ${target##*/}"
    if [[ -n $newest ]]; then
      touch "$newest"
      args+=(--cache-from "type=local,src=$newest")
    fi
    staging=$(mktemp -d "$root/tmp-XXXXXX")
    chmod 755 "$staging"
    trap 'rm -rf "$staging"' EXIT
    args+=(--cache-to "type=local,dest=$staging,mode=max,ignore-error=true")
  fi
fi

docker buildx build "${args[@]}" "$context"

if [[ -n $target ]]; then
  # A rename onto a folder that another job published meanwhile fails, and that job's cache stays.
  if [[ -f $staging/index.json ]] && mv -T "$staging" "$target" 2>/dev/null; then
    echo "$name: wrote ${target##*/}"
  fi
fi
