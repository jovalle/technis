#!/usr/bin/env bash
set -euo pipefail

image=${1:?image required}
config=$(mktemp -d)
container=
cleanup() {
    if [[ -n $container ]]; then docker rm -f "$container" >/dev/null; fi
    rm -rf "$config"
}
trap cleanup EXIT

cat > "$config/configuration.yml" <<'YAML'
authentication_backend:
  file:
    path: /config/users.yml
  password_reset:
    disable: true
access_control:
  default_policy: one_factor
session:
  cookies:
    - domain: example.test
      authelia_url: https://auth.example.test
storage:
  local:
    path: /config/db.sqlite3
notifier:
  filesystem:
    filename: /config/notifications.txt
webauthn:
  enable_passkey_login: true
YAML
password_hash=$(docker run --rm "$image" authelia crypto hash generate argon2 \
    --password "$(openssl rand -hex 24)" | sed -n 's/^Digest: //p')
[[ -n $password_hash ]]
printf 'users:\n  test:\n    displayname: Smoke Test\n    password: "%s"\n' "$password_hash" > "$config/users.yml"
container=$(docker create --publish 127.0.0.1::9091 \
    --env "AUTHELIA_SESSION_SECRET=$(openssl rand -hex 32)" \
    --env "AUTHELIA_STORAGE_ENCRYPTION_KEY=$(openssl rand -hex 32)" \
    "$image" --config /config/configuration.yml)
docker cp "$config/." "$container:/config"
docker start "$container" >/dev/null
if ! port=$(docker port "$container" 9091/tcp); then
    docker logs "$container"
    exit 1
fi
origin="http://$port"
request=(curl --silent --show-error --max-time 5 --header 'Host: auth.example.test'
    --header 'X-Forwarded-Proto: https')

for ((attempt = 0; attempt < 30; attempt++)); do
    if "${request[@]}" --fail "$origin/api/health" >/dev/null 2>&1; then break; fi
    sleep 1
done
if ! "${request[@]}" --fail "$origin/api/health" >/dev/null; then
    docker logs "$container"
    exit 1
fi
"${request[@]}" --fail "$origin/api/firstfactor/passkey" |
    jq -e '.. | objects | .challenge? | strings | length > 0' >/dev/null
status=$("${request[@]}" --output /dev/null --write-out '%{http_code}' \
    --header 'Content-Type: application/json' --data '{}' "$origin/api/firstfactor")
if [[ $status != 404 ]]; then
    printf 'Expected the password sign-in route to be absent, got HTTP %s\n' "$status" >&2
    exit 1
fi
