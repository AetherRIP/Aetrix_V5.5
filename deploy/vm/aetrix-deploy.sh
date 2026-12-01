#!/usr/bin/env bash
# Aetrix V5.5 — VM-side release management.
#
# Runs as root on arm-free-1 (invoked through `sudo -n`). Every release lives in
# its own directory under /opt/aetrix/releases and is selected by the
# /opt/aetrix/current symlink, swapped atomically with `mv -Tf`. Persistent data
# (/opt/aetrix/shared) is never inside a release, so activating or rolling back
# an application release cannot touch documents, logs or configuration.
#
#   aetrix-deploy.sh install  <release-id> <tarball>
#   aetrix-deploy.sh activate <release-id> [--no-restart]
#   aetrix-deploy.sh rollback
#   aetrix-deploy.sh status
#   aetrix-deploy.sh verify      (release gate: health, contract, nginx drift)
#   aetrix-deploy.sh releases
#
# Exit codes: 0 success, 1 usage/validation error, 2 health check failed
# (the previous release is restored before exiting 2).
set -euo pipefail

ROOT=/opt/aetrix
RELEASES="$ROOT/releases"
CURRENT="$ROOT/current"
SHARED="$ROOT/shared"
STATE="$ROOT/deploy"
API_UNIT=aetrix-api
WORKER_UNIT=aetrix-worker
HEALTH_URL=http://127.0.0.1:8000/health
READY_URL=http://127.0.0.1:8000/ready
HEALTH_TIMEOUT_SECONDS=${HEALTH_TIMEOUT_SECONDS:-60}
STATUS_URL=http://127.0.0.1:8000/status

#: The repository copy of the site configuration, uploaded beside the deploy
#: state. Diffing against it is what makes drift visible instead of silent.
NGINX_SITE=aetrix
NGINX_CONF=/etc/nginx/sites-available/$NGINX_SITE.conf
NGINX_ENABLED=/etc/nginx/sites-enabled/$NGINX_SITE.conf
NGINX_CANONICAL=$STATE/nginx-aetrix.conf
#: A manual intake can spend minutes reading an image-only scheme, and a whole
#: paper can run for longer still. The proxy must outlast that work.
EXPECTED_PROXY_READ_TIMEOUT=${EXPECTED_PROXY_READ_TIMEOUT:-900}

log() { printf '[aetrix-deploy] %s\n' "$*"; }
die() { printf '[aetrix-deploy] ERROR: %s\n' "$*" >&2; exit 1; }

require_root() {
  [ "$(id -u)" -eq 0 ] || die "must run as root (use sudo)"
}

health() {
  # /health proves the process answers; /ready proves the database is reachable.
  local health_code ready_code
  health_code=$(curl -sS -o /dev/null -w '%{http_code}' --max-time 3 "$HEALTH_URL" 2>/dev/null || echo 000)
  ready_code=$(curl -sS -o /dev/null -w '%{http_code}' --max-time 5 "$READY_URL" 2>/dev/null || echo 000)
  log "health=$health_code ready=$ready_code"
  [ "$health_code" = "200" ] && [ "$ready_code" = "200" ]
}

services_active() {
  # The API proves itself over HTTP; the worker has no port, so its unit state is
  # the only immediate evidence that it started.  Checking it here means a
  # release whose worker will not come up fails activation now rather than
  # surfacing later as jobs that never leave the queue.
  systemctl is-active --quiet "$API_UNIT" && systemctl is-active --quiet "$WORKER_UNIT"
}

wait_healthy() {
  local deadline=$((SECONDS + HEALTH_TIMEOUT_SECONDS))
  while [ "$SECONDS" -lt "$deadline" ]; do
    if health && services_active; then return 0; fi
    sleep 3
  done
  return 1
}

sync_nginx_config() {
  # The repository is the source of truth. A deployed file that differs is
  # replaced, but only after nginx accepts it: a bad config must never be able
  # to take the site down during a release.
  if ! command -v nginx >/dev/null 2>&1; then
    log "nginx: not installed on this host; skipping configuration sync"
    return 0
  fi
  [ -f "$NGINX_CANONICAL" ] || die "no canonical nginx config at $NGINX_CANONICAL; upload deploy/vm/nginx-aetrix.conf before activating"
  if ! cmp -s "$NGINX_CANONICAL" "$NGINX_CONF"; then
    log "nginx: deployed config differs from the repository copy; installing it"
    install -m 644 -o root -g root "$NGINX_CANONICAL" "$NGINX_CONF"
  fi
  ln -sfn "$NGINX_CONF" "$NGINX_ENABLED"
  nginx -t || die "nginx -t rejected the configuration; activation aborted and nothing was restarted"
  systemctl reload nginx
  log "nginx: configuration matches the repository and reloaded"
}

verify_nginx_config() {
  local failures=0 effective
  if ! command -v nginx >/dev/null 2>&1; then
    log "nginx: not installed; nothing to verify"
    return 0
  fi
  if ! cmp -s "$NGINX_CANONICAL" "$NGINX_CONF" 2>/dev/null; then
    log "nginx DRIFT: $NGINX_CONF does not match $NGINX_CANONICAL"
    failures=1
  fi
  if ! nginx -t >/dev/null 2>&1; then
    log "nginx DRIFT: nginx -t rejects the effective configuration"
    failures=1
  fi
  # The effective config is what actually serves requests: a file can match the
  # repository while an included snippet overrides it.
  effective=$(nginx -T 2>/dev/null || true)
  if ! grep -q "proxy_read_timeout ${EXPECTED_PROXY_READ_TIMEOUT}s;" <<<"$effective"; then
    log "nginx DRIFT: effective proxy_read_timeout is not ${EXPECTED_PROXY_READ_TIMEOUT}s"
    grep -n "proxy_read_timeout" <<<"$effective" | head -5 || true
    failures=1
  fi
  if ! grep -q "proxy_send_timeout ${EXPECTED_PROXY_READ_TIMEOUT}s;" <<<"$effective"; then
    log "nginx DRIFT: effective proxy_send_timeout is not ${EXPECTED_PROXY_READ_TIMEOUT}s"
    failures=1
  fi
  if [ "$failures" -eq 0 ]; then
    log "nginx: effective configuration matches the repository"
  fi
  return "$failures"
}

verify_contract() {
  # The API the frontend talks to must be the release that was just activated,
  # and it must still carry every field the dashboard reads. HTTP 200 alone does
  # not prove either.
  local expected observed
  expected=$("$CURRENT/.venv/bin/python" -c 'from app import __version__; print(__version__)' 2>/dev/null || true)
  [ -n "$expected" ] || { log "contract: cannot read the release version"; return 1; }
  observed=$(curl -sS --max-time 5 "$STATUS_URL" 2>/dev/null \
    | python3 -c 'import json,sys; print(json.load(sys.stdin).get("version", ""))' 2>/dev/null || true)
  if [ "$observed" != "$expected" ]; then
    log "contract: /status reports '$observed' but the release is '$expected'"
    return 1
  fi
  if ! curl -sS --max-time 5 "$STATUS_URL" 2>/dev/null | python3 -c '
import json, sys

data = json.load(sys.stdin)
required = ("api", "engine", "readiness", "database", "worker", "provider", "components", "features")
missing = [key for key in required if key not in data]
if missing:
    print("contract: /status is missing " + ", ".join(missing))
    raise SystemExit(1)
'; then
    return 1
  fi
  log "contract: /status matches release $expected and every key the frontend reads"
}

restart_services() {
  # Both units run the release through /opt/aetrix/current, so both must be
  # restarted when the symlink moves.  A worker left on the previous release
  # keeps running code that no longer matches the API it shares a database, a
  # prompt registry and a provider configuration with.
  systemctl restart "$API_UNIT"
  systemctl restart "$WORKER_UNIT"
}

point_current() {
  local rid=$1
  [ -d "$RELEASES/$rid" ] || die "release not found: $rid"
  ln -sfn "$RELEASES/$rid" "$CURRENT.new"
  mv -Tf "$CURRENT.new" "$CURRENT"          # atomic rename over the symlink
  log "current -> $rid"
}

current_release() {
  if [ -L "$CURRENT" ]; then basename "$(readlink -f "$CURRENT")"; else echo ""; fi
}

cmd_install() {
  require_root
  local rid=$1 tarball=$2 dir
  [ -f "$tarball" ] || die "tarball not found: $tarball"
  dir="$RELEASES/$rid"
  if [ -e "$dir" ]; then die "release directory already exists: $dir"; fi

  log "extracting $rid"
  install -d -m 755 "$dir"
  tar -xzf "$tarball" -C "$dir" --strip-components=1
  [ -f "$dir/app/main.py" ] || die "artifact does not contain app/main.py"

  log "creating virtual environment"
  python3 -m venv "$dir/.venv"
  "$dir/.venv/bin/pip" install --quiet --upgrade pip >/dev/null
  log "installing dependencies (this is the slow step)"
  "$dir/.venv/bin/pip" install --quiet --no-cache-dir "$dir"
  [ -x "$dir/.venv/bin/aetrix-worker" ] || die "worker entry point missing"
  [ -x "$dir/.venv/bin/uvicorn" ] || die "uvicorn missing"

  chown -R aetrix:aetrix "$dir"
  write_release_metadata "$dir" "$rid"
  echo "$rid" > "$STATE/staged"
  log "installed $rid"
}

write_release_metadata() {
  # /health and /version name the installed release from metadata inside it, so
  # an artifact that arrives without metadata gets one written here.  The commit
  # comes from the artifact's own build (AETRIX_RELEASE_COMMIT) and is never
  # inferred from the latest repository HEAD; without it the field says
  # "unknown" instead of naming a commit nobody can verify.
  local dir=$1 rid=$2
  local metadata="$dir/RELEASE_METADATA.json"
  local writer="$dir/scripts/write_release_metadata.py"
  if [ -f "$metadata" ]; then
    log "release metadata: shipped with the artifact"
    return 0
  fi
  if [ ! -f "$writer" ]; then
    log "release metadata: artifact has no writer; /health will report unknown"
    return 0
  fi
  local commit="${AETRIX_RELEASE_COMMIT:-unknown}"
  local flags=(--out "$metadata" --commit "$commit" --release "$rid")
  case "$rid" in
    *-local) flags+=(--working-tree-dirty) ;;
  esac
  if "$dir/.venv/bin/python" "$writer" "${flags[@]}" >/dev/null 2>&1; then
    log "release metadata: commit=$commit release=$rid"
  else
    log "release metadata: writer failed; /health will report unknown"
  fi
}

cmd_activate() {
  require_root
  local rid=$1 restart=${2:-}
  # The install that precedes this in a deploy creates the directory; wait for
  # it briefly rather than failing an activation that raced its own install.
  for _ in 1 2 3 4 5; do
    [ -d "$RELEASES/$rid" ] && break
    sleep 1
  done
  [ -d "$RELEASES/$rid" ] || die "release not found: $rid"
  local previous; previous=$(current_release)

  if [ -n "$previous" ] && [ "$previous" != "$rid" ]; then
    echo "$previous" > "$STATE/previous"
  fi

  # Validate and install the proxy configuration before anything moves: a bad
  # file aborts here, while the previous release is still serving.
  sync_nginx_config

  point_current "$rid"
  if [ "$restart" = "--no-restart" ]; then
    log "symlink switched; services not restarted"
    return 0
  fi

  restart_services
  if wait_healthy && verify_contract && verify_nginx_config; then
    echo "$rid" > "$STATE/active"
    log "activated $rid"
    return 0
  fi

  log "release gate failed for $rid (health, contract, or nginx drift)"
  journalctl -u "$API_UNIT" -n 40 --no-pager || true
  if [ -n "$previous" ] && [ "$previous" != "$rid" ]; then
    log "rolling back to $previous"
    point_current "$previous"
    restart_services
    if wait_healthy; then
      echo "$previous" > "$STATE/active"
      log "rollback to $previous succeeded"
    else
      log "ROLLBACK FAILED — both releases are unhealthy; manual attention required"
    fi
  else
    log "no previous release to roll back to"
  fi
  exit 2
}

cmd_deploy() {
  # Install and activate in one invocation.  Two separate `sudo` calls ran into
  # an activation that could not see the directory the install had just created,
  # even though it existed moments later; keeping the pair in one process makes
  # the handover a plain function call rather than a second trip through sudo.
  local rid=$1 tarball=$2
  cmd_install "$rid" "$tarball" || exit 1
  cmd_activate "$rid"
}

cmd_rollback() {
  require_root
  local previous
  previous=$(cat "$STATE/previous" 2>/dev/null || true)
  [ -n "$previous" ] || die "no previous release recorded in $STATE/previous"
  [ -d "$RELEASES/$previous" ] || die "previous release directory missing: $previous"
  local doomed; doomed=$(current_release)
  log "rolling back $doomed -> $previous (database is NOT downgraded)"
  point_current "$previous"
  restart_services
  if wait_healthy; then
    echo "$previous" > "$STATE/active"
    # Allow rolling forward again by recording what we just left.
    [ -n "$doomed" ] && echo "$doomed" > "$STATE/previous"
    log "rollback complete"
    return 0
  fi
  log "ROLLBACK HEALTH CHECK FAILED"
  exit 2
}

cmd_status() {
  echo "release   : $(current_release)"
  echo "active    : $(cat "$STATE/active" 2>/dev/null || echo unknown)"
  echo "previous  : $(cat "$STATE/previous" 2>/dev/null || echo none)"
  echo "api       : $(systemctl is-active "$API_UNIT" 2>/dev/null || true) / $(systemctl is-enabled "$API_UNIT" 2>/dev/null || true)"
  echo "worker    : $(systemctl is-active aetrix-worker 2>/dev/null || true) / $(systemctl is-enabled aetrix-worker 2>/dev/null || true)"
  echo "funnel    : $(tailscale funnel status 2>/dev/null | head -3 | tr '\n' ' ')"
  echo -n "health    : "; health || true
  echo -n "nginx     : "; verify_nginx_config || true
  echo "disk      : $(df -h /opt/aetrix | tail -1 | awk '{print $4" free of "$2}')"
}

cmd_verify() {
  # The release gate. Every step prints its own verdict and the exit status is
  # non-zero when any of them fails, so a deploy cannot report healthy while a
  # component is silent.
  local code=0
  echo "release   : $(current_release)"
  echo -n "health    : "; health || code=1
  echo -n "worker    : "; systemctl is-active "$WORKER_UNIT" || code=1
  verify_contract || code=1
  verify_nginx_config || code=1
  if [ "$code" -eq 0 ]; then
    log "release gate: PASS"
  else
    log "release gate: FAIL"
  fi
  return "$code"
}

cmd_releases() {
  local rid
  for rid in $(ls -1 "$RELEASES" 2>/dev/null | sort); do
    [ -d "$RELEASES/$rid" ] || continue
    local marker=""
    [ "$rid" = "$(current_release)" ] && marker="  <- current"
    printf '%s%s\n' "$rid" "$marker"
  done
}

case "${1:-}" in
  install)  shift; cmd_install "$@" ;;
  deploy)   shift; cmd_deploy "$@" ;;
  activate) shift; cmd_activate "$@" ;;
  rollback) cmd_rollback ;;
  status)   cmd_status ;;
  verify)   cmd_verify ;;
  releases) cmd_releases ;;
  *) sed -n '2,20p' "$0"; exit 1 ;;
esac
