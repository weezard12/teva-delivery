#!/usr/bin/env bash
# Points pip, npm or Playwright at the folder that every Zoomies runner mounts from its host (/opt/zoomies-cache). The
# runners are thrown away after each job, the folder is not, so downloads made by one job serve the next without a round
# trip to GitHub's cache service. When the folder is missing or not writable (GitHub's own runners, forks, a runner
# without the mount), nothing changes and the job uses GitHub's cache as before.
#
#   bash .github/shared-cache.sh pip npm    before actions/setup-python and actions/setup-node
#   bash .github/shared-cache.sh playwright after npm ci, before npx playwright install
#
# For pip and npm it writes a step output of the same name: empty when the shared folder serves the tool, else the tool's
# name, which is what setup-python and setup-node take as their `cache` input. Playwright gets a folder per version:
# Playwright deletes the browsers of versions it no longer sees, which would remove them under a job that still uses
# them, and it locks a folder while it installs into it, so two jobs installing the same version take turns.
set -u

root=${ZOOMIES_CACHE:-/opt/zoomies-cache}

# Whether the shared folder can hold $1. Only on a self-hosted runner: a GitHub runner has no such mount.
usable() {
  [[ ${RUNNER_KIND:-} == self-hosted ]] && mkdir -p "$1" 2>/dev/null && [[ -w $1 ]]
}

for tool in "$@"; do
  case $tool in
    pip | npm)
      variable=PIP_CACHE_DIR
      [[ $tool == npm ]] && variable=npm_config_cache
      if usable "$root/$tool"; then
        echo "$variable=$root/$tool" >> "$GITHUB_ENV"
        echo "$tool=" >> "$GITHUB_OUTPUT"
        echo "$tool: the runner's shared cache, $root/$tool"
      else
        echo "$tool=$tool" >> "$GITHUB_OUTPUT"
        echo "$tool: GitHub's cache"
      fi
      ;;
    playwright)
      if ! version=$(node -p "require('playwright-core/package.json').version" 2>/dev/null); then
        echo "playwright: no playwright-core in node_modules, the browsers go to the default folder"
      elif usable "$root/ms-playwright/$version"; then
        echo "PLAYWRIGHT_BROWSERS_PATH=$root/ms-playwright/$version" >> "$GITHUB_ENV"
        echo "playwright: the runner's shared cache, $root/ms-playwright/$version"
      else
        echo "playwright: the default folder"
      fi
      ;;
    *)
      echo "::error::shared-cache.sh knows pip, npm and playwright, not '$tool'."
      exit 1
      ;;
  esac
done
