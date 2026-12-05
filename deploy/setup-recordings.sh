#!/usr/bin/env bash
# Give the production warehouse service (teva-delivery) a place for packing clips and package
# photos: an S3 bucket that only the service reaches (docs/recordings.md).
#
# By default it adds Garage, a small S3 server, as a container next to the service
# (deploy/compose.storage.yml): it makes the bucket's key, stores the settings and deploys;
# the deploy starts Garage and the script checks it from inside the service. With --existing
# it connects the service to an S3 server you already run instead, and checks it before it
# stores anything.
#
# Run it on the Docker server as a user that can run docker:
#
#     bash setup-recordings.sh             # Garage next to the service (recommended)
#     bash setup-recordings.sh --existing  # an S3 server that already runs (URL, bucket, keys)
#     bash setup-recordings.sh --check     # only check the storage the service has
#
# What it does:
#   1. Reads the service's current settings from its running container. If it already has
#      storage, it checks it and stops: there is nothing to set up.
#   2. Looks for S3 servers already running on this machine and shows the free disk space.
#   3. Makes Garage's key (or asks for your server's, typed and not shown, and checks it from
#      the service's container).
#   4. With the GitHub CLI (gh) signed in: stores the new settings as the RUNTIME_ENV secret of
#      the production environment and starts the deploy. Without it: tells you what to paste.
#   5. Waits for the new service and checks the storage from inside it: writes, reads back
#      and deletes one small test file, and says whether ffmpeg is there.
#   6. Says what to turn on in the warehouse settings screen.
#
# Recording and photos stay off until an admin turns them on, so nothing changes for the
# packers before then. Running it again is safe.
set -euo pipefail

REPO=weezard12/teva-delivery
SERVICE=teva-delivery-production-delivery-1
STORAGE_URL=http://teva-delivery-storage:3900
BUCKET=teva-packing

say() { printf '\n== %s\n' "$*"; }
fail() { printf '\nERROR: %s\n' "$*" >&2; exit 1; }

existing=false
check_only=false
while [[ $# -gt 0 ]]; do
  case $1 in
    --existing) existing=true ;;
    --check) check_only=true ;;
    *) fail "Unknown option $1. Options: --existing, --check." ;;
  esac
  shift
done

command -v docker >/dev/null || fail "docker is not installed or not on PATH."
docker info >/dev/null 2>&1 || fail "Cannot talk to Docker. Run as a user in the docker group, or with sudo."
[[ $(docker inspect --format '{{.State.Running}}' "$SERVICE" 2>/dev/null) == true ]] ||
  fail "The warehouse service container $SERVICE is not running. Deploy it once first."

# storage_check: the service checks its storage. Overrides to try come on standard input as
# TEVA_STORAGE_*=value lines, so a key never shows in a process list.
storage_check() {
  if ! docker exec "$SERVICE" python -c 'import teva_delivery.media_check' >/dev/null 2>&1; then
    echo "The running service is older than this script and cannot check storage yet."
    echo "Deploy the latest main first, then run: bash setup-recordings.sh --check"
    return 4
  fi
  docker exec -i "$SERVICE" python -m teva_delivery.media_check storage
}

if $check_only; then
  say "Checking the service's storage"
  storage_check </dev/null || fail "The storage check did not pass (see above)."
  exit 0
fi

# The service's settings, as the last deploy gave them (RUNTIME_ENV, TEVA_* lines); the image
# sets TEVA_DATA_DIR and Compose sets TEVA_MODE.
current=$(docker inspect --format '{{range .Config.Env}}{{println .}}{{end}}' "$SERVICE" |
  grep '^TEVA_' | grep -v -e '^TEVA_MODE=' -e '^TEVA_DATA_DIR=' || true)
setting() { printf '%s\n' "$current" | awk -v key="$1=" 'index($0, key) == 1 { print substr($0, length(key) + 1); exit }'; }
started_at() { docker inspect --format '{{.State.StartedAt}}' "$SERVICE" 2>/dev/null || true; }

say "1. The service's current settings"
[[ -n $(setting TEVA_POSTGRES_USER) ]] || fail "The service has no TEVA_POSTGRES_USER setting; is it in live mode?"
echo "Read $(printf '%s\n' "$current" | grep -c .) settings."
have_url=$(setting TEVA_STORAGE_URL)
if [[ -n $have_url ]]; then
  echo "The service already has storage at $have_url (bucket $(setting TEVA_STORAGE_BUCKET))."
  echo "Checking it; nothing is changed."
  storage_check </dev/null || fail "The storage check did not pass (see above)."
  echo "To move to other storage, remove the TEVA_STORAGE_* lines from RUNTIME_ENV first."
  exit 0
fi

say "2. What this machine already has"
others=$(docker ps --format '{{.Names}}\t{{.Image}}' |
  grep -Ei 'minio|garage|seaweed|rustfs|versity|localstack|ceph|s3' || true)
if [[ -n $others ]]; then
  echo "These running containers look like S3 servers:"
  printf '%s\n' "$others" | sed 's/^/  /'
  if ! $existing; then
    echo "To use one of them instead of a new Garage container, stop here (Ctrl+C) and run:"
    echo "  bash setup-recordings.sh --existing"
  fi
else
  echo "No running S3 server found."
fi
root=$(docker info --format '{{.DockerRootDir}}' 2>/dev/null || true)
free_gb=$(df --output=avail --block-size=1G "${root:-/}" 2>/dev/null | tail -n 1 | tr -d ' ' || true)
if [[ $free_gb =~ ^[0-9]+$ ]]; then
  echo "Free disk where Docker keeps its volumes (${root:-/}): ${free_gb} GB."
  echo "Clips take about 450 MB per recorded hour: at 4 hours a day, about 110 GB for the"
  echo "default 60 days. Photos are about 0.3 MB each."
  if (( free_gb < 150 )); then
    echo "That is tight: set a disk cap (מגבלת נפח) on the settings screen, or keep clips fewer"
    echo "days. The cap deletes the oldest clips first."
  fi
fi

declare -A values=()
if $existing; then
  say "3. Your S3 server"
  echo "The service's container must reach this address (another container: put both on one"
  echo "Docker network; a cloud bucket: its https address). Path-style requests are used."
  read -rp "S3 address (for example http://minio:9000): " url || url=""
  url=${url//$'\r'/}
  [[ $url =~ ^https?://[A-Za-z0-9.-]+(:[0-9]{1,5})?/?$ ]] ||
    fail "Give only the scheme, host and port, with no user, path or query."
  read -rp "Bucket (it must exist already) [$BUCKET]: " bucket || bucket=""
  bucket=${bucket//$'\r'/}
  bucket=${bucket:-$BUCKET}
  [[ $bucket =~ ^[a-z0-9][a-z0-9.-]{2,62}$ ]] || fail "That is not a valid bucket name."
  read -rp "Region [garage]: " region || region=""
  region=${region//$'\r'/}
  region=${region:-garage}
  read -rp "Access key ID: " access || access=""
  access=${access//$'\r'/}
  read -rsp "Secret key (not shown): " secret || secret=""
  echo
  secret=${secret//$'\r'/}
  [[ -n $access && -n $secret ]] || fail "Both keys are needed."
  [[ $access != *[[:space:]]* && $secret != *[[:space:]]* ]] || fail "A key has spaces in it."
  echo "Checking it from the service's container (nothing is stored yet)."
  status=0
  printf '%s\n' "TEVA_STORAGE_URL=$url" "TEVA_STORAGE_BUCKET=$bucket" \
    "TEVA_STORAGE_REGION=$region" "TEVA_STORAGE_ACCESS_KEY=$access" \
    "TEVA_STORAGE_SECRET_KEY=$secret" | storage_check || status=$?
  case $status in
    0) ;;
    4) echo "Storing it unchecked; the check runs after the deploy." ;;
    *) fail "The service could not use that storage (see above). Nothing was stored." ;;
  esac
  values[TEVA_STORAGE_URL]=$url
  values[TEVA_STORAGE_BUCKET]=$bucket
  values[TEVA_STORAGE_REGION]=$region
  values[TEVA_STORAGE_ACCESS_KEY]=$access
  values[TEVA_STORAGE_SECRET_KEY]=$secret
else
  say "3. Garage's bucket and key"
  command -v openssl >/dev/null || fail "openssl is needed to make the key."
  # Garage's own formats: a key ID is GK and 24 hex digits, a secret 64 hex digits. The
  # deploy creates the bucket and the key from them when Garage first starts.
  values[TEVA_STORAGE_URL]=$STORAGE_URL
  values[TEVA_STORAGE_BUCKET]=$BUCKET
  values[TEVA_STORAGE_ACCESS_KEY]="GK$(openssl rand -hex 12)"
  values[TEVA_STORAGE_SECRET_KEY]=$(openssl rand -hex 32)
  echo "Made a new key for bucket $BUCKET. Garage starts with the next deploy, next to the"
  echo "service, on a network only the two share; its files stay in Docker volumes."
fi

say "4. RUNTIME_ENV and the deploy"
umask 077
env_file=$(mktemp)
trap 'rm -f "$env_file"' EXIT
{
  printf '%s\n' "$current" | while IFS= read -r line; do
    [[ -z $line ]] && continue
    [[ -n ${values[${line%%=*}]+set} ]] && continue
    printf '%s\n' "$line"
  done
  for name in "${!values[@]}"; do
    printf '%s=%s\n' "$name" "${values[$name]}"
  done
} > "$env_file"

if command -v gh >/dev/null && gh auth status >/dev/null 2>&1; then
  before=$(started_at)
  gh secret set RUNTIME_ENV --env production --repo "$REPO" < "$env_file"
  echo "Stored $(grep -c . "$env_file") settings as RUNTIME_ENV in the production environment."
  gh workflow run checks.yml --repo "$REPO" --ref main -f deploy=true
  echo "Started the deploy: https://github.com/$REPO/actions"
  say "5. Waiting for the deploy to restart the service (about 5 to 10 minutes)"
  for _ in $(seq 120); do
    [[ $(started_at) != "$before" ]] && break
    sleep 10
  done
  [[ $(started_at) != "$before" ]] ||
    fail "The service was not restarted within 20 minutes. Check the deploy run: https://github.com/$REPO/actions"
  health=""
  for _ in $(seq 30); do
    health=$(docker inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{end}}' "$SERVICE" 2>/dev/null || true)
    [[ $health == healthy ]] && break
    sleep 5
  done
  [[ $health == healthy ]] || fail "The service is not healthy. Look at: docker logs --tail 50 $SERVICE"
  storage_check </dev/null || fail "The service restarted, but the storage check did not pass (see above)."
else
  cat <<EOF
The GitHub CLI (gh) is not installed or not signed in, so do this part by hand:

  a) Open https://github.com/$REPO/settings/environments, choose "production", edit the
     RUNTIME_ENV secret and replace its whole value with everything between the lines below.
     It holds the API keys: do not paste it anywhere else.
  b) Open https://github.com/$REPO/actions/workflows/checks.yml, press "Run workflow",
     keep branch main, tick "Deploy" and run it.
  c) When it finished, check the storage: bash setup-recordings.sh --check

----------------------------------------------------------------------
EOF
  cat "$env_file"
  echo "----------------------------------------------------------------------"
fi

cat <<'EOF'

Last, on the warehouse settings screen (admins only). Each switch is off until you turn it
on, and each mode (the mock store, safe mode, normal mode) keeps its own clips and photos:
  - הקלטת אריזה: films each order while it is packed, one clip per order. Each packing
    station chooses its camera once on the packing screen.
  - צילום החבילה: a photo of the open box before "סיום הזמנה".
  - חובה לצלם: "סיום הזמנה" waits for the photo ("ללא תמונה" with a reason still finishes).
  - שליחת תמונה ללקוח: emails the photo to the customer, only from normal mode. It needs a
    mail server first: bash setup-mail.sh
  - ימי שמירה ומגבלת נפח: how long clips and photos are kept, and the most they may take.
Try it on the mock store first, then watch the clip on "תיעוד אריזה".
EOF
