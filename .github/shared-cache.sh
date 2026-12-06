#!/usr/bin/env bash
# Points pip, npm or Playwright at the folder that every Zoomies runner mounts from its host (/opt/zoomies-cache). The
# runners are thrown away after each job, the folder is not, so downloads made by one job serve the next without a round
# trip to GitHub's cache service. When the folder is missing or not writable (GitHub's own runners, forks, a runner
# without the mount), nothing changes and the job uses GitHub's cache as before.
#
#   bash .github/shared-cache.sh pip npm apt  before actions/setup-python, actions/setup-node and any apt-get
#   bash .github/shared-cache.sh playwright   after npm ci, before npx playwright install
#   bash .github/shared-cache.sh apt-save     after the apt-get installs (Playwright's --with-deps included)
#
# For pip and npm it writes a step output of the same name: empty when the shared folder serves the tool, else the tool's
# name, which is what setup-python and setup-node take as their `cache` input. Playwright gets a folder per version:
# Playwright deletes the browsers of versions it no longer sees, which would remove them under a job that still uses
# them, and it locks a folder while it installs into it, so two jobs installing the same version take turns.
# System packages: apt keeps its downloads in a folder of this job, which starts with a link to every package of
# $root/apt (a file of the job, not the shared folder itself, since apt locks its folder and would refuse a second job);
# apt-save copies what apt downloaded back. dpkg also skips its fsyncs on the workspace's runners, which on a busy host
# made one install take minutes; the runner is thrown away after the job anyway.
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
    apt)
      if [[ ${RUNNER_KIND:-} == self-hosted ]] && command -v sudo >/dev/null; then
        echo force-unsafe-io | sudo tee /etc/dpkg/dpkg.cfg.d/zoomies-unsafe-io >/dev/null
      fi
      if usable "$root/apt" && command -v sudo >/dev/null; then
        archives=${ZOOMIES_APT_DIR:-/tmp/zoomies-apt-archives}
        sudo mkdir -p "$archives/partial"
        if id _apt >/dev/null 2>&1; then sudo chown _apt "$archives/partial"; fi
        # Packages nobody downloaded for a month, and copies a stopped job left half written.
        find "$root/apt" -maxdepth 1 \( -name '*.deb' -mtime +30 -o -name '.*.deb.*' -mmin +120 \) -delete 2>/dev/null || true
        count=0
        for deb in "$root/apt"/*.deb; do
          [[ -f $deb ]] || continue
          sudo ln -sf "$deb" "$archives/"
          count=$((count + 1))
        done
        printf 'Dir::Cache::Archives "%s/";\n' "$archives" | sudo tee /etc/apt/apt.conf.d/90zoomies-cache >/dev/null
        echo "ZOOMIES_APT_ARCHIVES=$archives" >> "$GITHUB_ENV"
        echo "apt: the runner's shared cache, $root/apt ($count packages)"
      else
        echo "apt: no shared cache"
      fi
      ;;
    apt-save)
      archives=${ZOOMIES_APT_ARCHIVES:-}
      if [[ -n $archives && -d $archives && -w $root/apt ]]; then
        saved=0
        for deb in "$archives"/*.deb; do
          [[ -f $deb && ! -L $deb && ! -e $root/apt/${deb##*/} ]] || continue
          staging=$root/apt/.${deb##*/}.$$
          if cp "$deb" "$staging" && mv -f "$staging" "$root/apt/${deb##*/}"; then
            saved=$((saved + 1))
          else
            rm -f "$staging"
          fi
        done
        echo "apt: $saved new packages saved to the shared cache"
      fi
      ;;
    *)
      echo "::error::shared-cache.sh knows pip, npm, apt, apt-save and playwright, not '$tool'."
      exit 1
      ;;
  esac
done
