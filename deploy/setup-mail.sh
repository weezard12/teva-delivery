#!/usr/bin/env bash
# Connect the production warehouse service (teva-delivery) to a mail server, for the email
# that sends the customer the photo of their package (docs/recordings.md).
#
# Any provider that offers SMTP works: Google Workspace, Microsoft 365, Brevo, SendGrid,
# Amazon SES, or the domain's own mail server. Another provider's API can replace SMTP later
# without changing anything else (providers/mail.py).
#
# Run it on the Docker server as a user that can run docker:
#
#     bash setup-mail.sh                       # the SMTP details, a test email, then deploy
#     bash setup-mail.sh --test you@example.com  # only send a test email with the service's
#                                              # current settings; changes nothing
#     bash setup-mail.sh --off                 # stop sending: emails are kept as not sent
#
# What it does:
#   1. Reads the service's current settings from its running container.
#   2. Asks for the SMTP server, port, security, user name, password (typed, not shown, never
#      written to a file that stays), the sender address and name, and an optional reply-to.
#   3. Sends a test email to an address you give, from inside the service's container, with
#      the new details. If the mail server refuses, it stops and stores nothing.
#   4. With the GitHub CLI (gh) signed in: stores the new settings as the RUNTIME_ENV secret of
#      the production environment and starts the deploy. Without it: tells you what to paste.
#   5. Says what to turn on in the warehouse settings screen.
#
# The service sends a customer email only from normal mode, only after an admin turned
# "שליחת תמונה ללקוח" on, and at most once per order. Running it again is safe.
set -euo pipefail

REPO=weezard12/teva-delivery
SERVICE=teva-delivery-production-delivery-1
EMAIL='^[^@[:space:]<>",;]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,24}$'

say() { printf '\n== %s\n' "$*"; }
fail() { printf '\nERROR: %s\n' "$*" >&2; exit 1; }

test_only=""
off=false
while [[ $# -gt 0 ]]; do
  case $1 in
    --test)
      [[ $# -ge 2 ]] || fail "--test needs an email address."
      test_only=$2
      shift
      ;;
    --off) off=true ;;
    *) fail "Unknown option $1. Options: --test <address>, --off." ;;
  esac
  shift
done

command -v docker >/dev/null || fail "docker is not installed or not on PATH."
docker info >/dev/null 2>&1 || fail "Cannot talk to Docker. Run as a user in the docker group, or with sudo."
[[ $(docker inspect --format '{{.State.Running}}' "$SERVICE" 2>/dev/null) == true ]] ||
  fail "The warehouse service container $SERVICE is not running. Deploy it once first."

# mail_test ADDRESS: the service sends a test email. Settings to try come on standard input as
# TEVA_MAIL_*=value lines, so a password never shows in a process list.
mail_test() {
  if ! docker exec "$SERVICE" python -c 'import teva_delivery.media_check' >/dev/null 2>&1; then
    echo "The running service is older than this script and cannot send a test email yet."
    echo "Deploy the latest main first, then run: bash setup-mail.sh --test $1"
    return 4
  fi
  docker exec -i "$SERVICE" python -m teva_delivery.media_check mail "$1"
}

if [[ -n $test_only ]]; then
  [[ $test_only =~ $EMAIL ]] || fail "That is not an email address."
  say "Sending a test email to $test_only with the service's settings"
  mail_test "$test_only" </dev/null || fail "The test email was not sent (see above)."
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
echo "Mail provider now: $(setting TEVA_MAIL_PROVIDER | sed 's/^$/none/')."

# ask NAME "question" [pattern] [optional] [default]: keeps the service's value (or the
# default) when Enter is pressed.
declare -A values=()
ask() {
  local name=$1 question=$2 pattern=${3:-} optional=${4:-} fallback=${5:-} have answer
  have=$(setting "$name")
  have=${have:-$fallback}
  if [[ -n $have ]]; then
    read -rp "$question [$have]: " answer || answer=""
  else
    read -rp "$question: " answer || answer=""
  fi
  answer=${answer//$'\r'/}
  answer=${answer:-$have}
  if [[ -z $answer ]]; then
    [[ -n $optional ]] && { values[$name]=""; return; }
    fail "$name is needed."
  fi
  if [[ -n $pattern && ! $answer =~ $pattern ]]; then
    fail "$name does not look right ($answer)."
  fi
  values[$name]=$answer
}

if $off; then
  values[TEVA_MAIL_PROVIDER]=none
  echo "Turning sending off: each customer email is kept on its order as not sent."
else
  say "2. The mail server (from your mail provider's SMTP settings)"
  echo "Enter keeps the value in brackets."
  ask TEVA_MAIL_SMTP_HOST "SMTP server (for example smtp.gmail.com or smtp-relay.brevo.com)" '^[A-Za-z0-9.-]+$'
  ask TEVA_MAIL_SMTP_PORT "Port (587 for STARTTLS, 465 for SSL)" '^[0-9]{1,5}$' "" 587
  default_security=starttls
  [[ ${values[TEVA_MAIL_SMTP_PORT]} == 465 ]] && default_security=ssl
  ask TEVA_MAIL_SMTP_SECURITY "Security: starttls, ssl, or none (only for a relay on this server)" \
    '^(starttls|ssl|none)$' "" "$default_security"
  ask TEVA_MAIL_SMTP_USERNAME "User name (often the sender address; Enter for none)" '^[^[:space:]]+$' optional
  password=""
  if [[ -n ${values[TEVA_MAIL_SMTP_USERNAME]} ]]; then
    if [[ -n $(setting TEVA_MAIL_SMTP_PASSWORD) ]]; then
      read -rsp "Password or app password (not shown; Enter keeps the current one): " password || password=""
    else
      read -rsp "Password or app password (not shown): " password || password=""
    fi
    echo
    password=${password//$'\r'/}
    password=${password:-$(setting TEVA_MAIL_SMTP_PASSWORD)}
    [[ -n $password ]] || fail "A user name needs its password."
  fi
  values[TEVA_MAIL_SMTP_PASSWORD]=$password
  ask TEVA_MAIL_FROM "Sender address (the provider must allow sending from it)" "$EMAIL"
  ask TEVA_MAIL_FROM_NAME "Sender name" '' "" "לוין טבע"
  ask TEVA_MAIL_REPLY_TO "Reply-to address, where customers' answers go (Enter for none)" "$EMAIL" optional
  values[TEVA_MAIL_PROVIDER]=smtp

  say "3. A test email"
  read -rp "Send a test email to (your own address): " address || address=""
  address=${address//$'\r'/}
  [[ $address =~ $EMAIL ]] || fail "That is not an email address."
  status=0
  for name in "${!values[@]}"; do
    printf '%s=%s\n' "$name" "${values[$name]}"
  done | mail_test "$address" || status=$?
  case $status in
    0) ;;
    4) echo "Storing the details unchecked; send a test after the deploy with --test." ;;
    *) fail "The test email was not sent (see above). Nothing was stored." ;;
  esac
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
    # An emptied optional value leaves the line out.
    [[ -n ${values[$name]} ]] && printf '%s=%s\n' "$name" "${values[$name]}"
  done
} > "$env_file"

if command -v gh >/dev/null && gh auth status >/dev/null 2>&1; then
  before=$(started_at)
  gh secret set RUNTIME_ENV --env production --repo "$REPO" < "$env_file"
  echo "Stored $(grep -c . "$env_file") settings as RUNTIME_ENV in the production environment."
  gh workflow run checks.yml --repo "$REPO" --ref main -f deploy=true
  echo "Started the deploy: https://github.com/$REPO/actions"
  say "Waiting for the deploy to restart the service (about 5 to 10 minutes)"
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
  echo "The service is running with the new mail settings."
else
  cat <<EOF
The GitHub CLI (gh) is not installed or not signed in, so do this part by hand:

  a) Open https://github.com/$REPO/settings/environments, choose "production", edit the
     RUNTIME_ENV secret and replace its whole value with everything between the lines below.
     It holds the API keys and the mail password: do not paste it anywhere else.
  b) Open https://github.com/$REPO/actions/workflows/checks.yml, press "Run workflow",
     keep branch main, tick "Deploy" and run it.

----------------------------------------------------------------------
EOF
  cat "$env_file"
  echo "----------------------------------------------------------------------"
fi

$off && exit 0
cat <<'EOF'

Last, on the warehouse settings screen (admins only), with normal mode (מצב רגיל) chosen:
  - צילום החבילה must be on; then turn on שליחת תמונה ללקוח.
  - Edit the subject and the text; {שם} and {מספר הזמנה} are filled in for each order.
  - During a trial of normal mode, only the trial's orders get an email: try it on one.
The email goes out once per order, when its packing is finished with a confirmed photo.
Safe mode and the mock store never send; their emails show as "would be sent".
EOF
