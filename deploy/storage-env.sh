# Sourced, not run: `source deploy/storage-env.sh deploy/runtime.env`. The deploy (and CI)
# call it when runtime.env points the service at the storage container next to it
# (TEVA_STORAGE_URL=http://teva-delivery-storage:3900, deploy/compose.storage.yml).
#
# It exports what Garage starts with, under Garage's names: the service's bucket and key, and
# an RPC secret derived from the key. Garage gets nothing else from runtime.env, and
# runtime.env holds nothing the warehouse service does not use, so the setup scripts that
# rebuild RUNTIME_ENV from the running service keep every storage value.
#
# A bad value returns 1 before anything is started.

storage_env_value() {
  awk -v key="$1=" 'index($0, key) == 1 { print substr($0, length(key) + 1); exit }' "$2"
}

GARAGE_DEFAULT_ACCESS_KEY=$(storage_env_value TEVA_STORAGE_ACCESS_KEY "$1")
GARAGE_DEFAULT_SECRET_KEY=$(storage_env_value TEVA_STORAGE_SECRET_KEY "$1")
GARAGE_DEFAULT_BUCKET=$(storage_env_value TEVA_STORAGE_BUCKET "$1")
GARAGE_DEFAULT_BUCKET=${GARAGE_DEFAULT_BUCKET:-teva-packing}

# Garage's own formats: a key ID is GK and 24 hex digits, a secret 64 hex digits.
if [[ ! $GARAGE_DEFAULT_ACCESS_KEY =~ ^GK[0-9a-f]{24}$ ]]; then
  echo 'The storage container needs TEVA_STORAGE_ACCESS_KEY (GK and 24 hex digits) in RUNTIME_ENV. deploy/setup-recordings.sh makes one.' >&2
  return 1
fi
if [[ ! $GARAGE_DEFAULT_SECRET_KEY =~ ^[0-9a-f]{64}$ ]]; then
  echo 'The storage container needs TEVA_STORAGE_SECRET_KEY (64 hex digits) in RUNTIME_ENV. deploy/setup-recordings.sh makes one.' >&2
  return 1
fi
if [[ ! $GARAGE_DEFAULT_BUCKET =~ ^[a-z0-9][a-z0-9.-]{2,62}$ ]]; then
  echo 'TEVA_STORAGE_BUCKET must be 3 to 63 lower-case letters, digits, dots or dashes.' >&2
  return 1
fi

# 32 bytes in hex, as Garage asks. Derived, so it never changes while the key stays.
GARAGE_RPC_SECRET=$(printf 'teva-delivery-storage-rpc:%s' "$GARAGE_DEFAULT_SECRET_KEY" | sha256sum | cut -c1-64)
export GARAGE_DEFAULT_ACCESS_KEY GARAGE_DEFAULT_SECRET_KEY GARAGE_DEFAULT_BUCKET GARAGE_RPC_SECRET
unset -f storage_env_value
