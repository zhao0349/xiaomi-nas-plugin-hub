#!/bin/sh
set -u

PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
export PATH

MODE=boot
case "${1:-}" in
  --probe)
    MODE=probe
    ;;
  --pool-mounted)
    MODE=pool-mounted
    ;;
esac

LOCK_DIR=/run/lock/xiaomi-plugin-hub-boot-restore.lock
PID_FILE="$LOCK_DIR/pid"
POOL_RESTORED_MARKER=/run/xiaomi-plugin-hub-pool-restored
SYSTEMCTL=/usr/bin/systemctl
[ -x "$SYSTEMCTL" ] || SYSTEMCTL=systemctl

log_msg() {
  if command -v logger >/dev/null 2>&1; then
    logger -t xiaomi-plugin-hub-restore -- "$1" 2>/dev/null || printf 'xiaomi-plugin-hub-restore: %s\n' "$1" >&2
  else
    printf 'xiaomi-plugin-hub-restore: %s\n' "$1" >&2
  fi
  if [ -d /data/plugin/plugin-hub ] && [ ! -L /data/plugin ] && [ ! -L /data/plugin/plugin-hub ]; then
    LOG_DIR=/data/plugin/plugin-hub/logs
    LOG_FILE="$LOG_DIR/boot-restore.log"
    LOG_BAK="$LOG_DIR/boot-restore.log.1"
    if [ ! -L "$LOG_DIR" ]; then
      if [ ! -d "$LOG_DIR" ]; then
        mkdir -p "$LOG_DIR" 2>/dev/null || true
      fi
      if [ -d "$LOG_DIR" ] && [ ! -L "$LOG_DIR" ]; then
        chmod 700 "$LOG_DIR" 2>/dev/null || true
        if [ -f "$LOG_FILE" ] && [ ! -L "$LOG_FILE" ]; then
          LOG_BYTES=$(wc -c < "$LOG_FILE" 2>/dev/null | tr -dc '0-9')
          if [ -n "$LOG_BYTES" ] && [ "$LOG_BYTES" -gt 262144 ] 2>/dev/null; then
            if [ ! -L "$LOG_BAK" ]; then
              mv -f "$LOG_FILE" "$LOG_BAK" 2>/dev/null || true
              chmod 600 "$LOG_BAK" 2>/dev/null || true
            fi
          fi
        fi
        if [ ! -L "$LOG_FILE" ]; then
          LOG_TS=$(date -u '+%Y-%m-%dT%H:%M:%SZ' 2>/dev/null || printf '1970-01-01T00:00:00Z')
          (umask 077 && printf '%s [INFO] [boot-restore] %s\n' "$LOG_TS" "$1" >> "$LOG_FILE" 2>/dev/null) || true
          chmod 600 "$LOG_FILE" 2>/dev/null || true
        fi
      fi
    fi
  fi
}

is_pool_mounted() {
  if command -v mountpoint >/dev/null 2>&1; then
    mountpoint -q /nas/pool0 2>/dev/null
    return $?
  fi
  awk '$5 == "/nas/pool0" {mounted=1} END {exit !mounted}' /proc/self/mountinfo 2>/dev/null
}

acquire_lock_once() {
  if mkdir "$LOCK_DIR" 2>/dev/null; then
    return 0
  fi
  if [ -f "$PID_FILE" ]; then
    OLD_PID=$(cat "$PID_FILE" 2>/dev/null || true)
    if [ -n "$OLD_PID" ] && kill -0 "$OLD_PID" 2>/dev/null; then
      return 1
    fi
  fi
  rm -rf "$LOCK_DIR" 2>/dev/null || true
  mkdir "$LOCK_DIR" 2>/dev/null
}

mkdir -p /run/lock 2>/dev/null || true
lock_acquired=0
if acquire_lock_once; then
  lock_acquired=1
elif [ "$MODE" = "pool-mounted" ]; then
  lock_wait=0
  while [ "$lock_wait" -lt 30 ]; do
    sleep 2
    lock_wait=$((lock_wait + 2))
    if acquire_lock_once; then
      lock_acquired=1
      break
    fi
  done
fi

if [ "$lock_acquired" -ne 1 ]; then
  log_msg "boot-restore already running or lock unavailable; skipping ($MODE)"
  exit 0
fi

cleanup_lock() {
  rm -rf "$LOCK_DIR" 2>/dev/null || true
}
trap cleanup_lock EXIT INT TERM HUP
printf '%s\n' "$$" > "$PID_FILE" 2>/dev/null || true

if [ "$MODE" = "probe" ] && "$SYSTEMCTL" is-active --quiet xiaomi-plugin-hub-restore.service 2>/dev/null; then
  if [ -f "$POOL_RESTORED_MARKER" ] || ! is_pool_mounted; then
    exit 0
  fi
fi

if [ "$MODE" = "pool-mounted" ] && "$SYSTEMCTL" is-active --quiet xiaomi-plugin-hub-restore.service 2>/dev/null && [ -f "$POOL_RESTORED_MARKER" ]; then
  log_msg "pool-mounted restore already completed; skipping"
  exit 0
fi

log_msg "boot-restore started (mode=$MODE); waiting for system readiness"

# 1. Bounded wait for /data/plugin/plugin-hub/current and multi-user.target
max_ready_wait=120
if [ "$MODE" = "probe" ]; then
  max_ready_wait=20
fi
waited=0
while [ "$waited" -lt "$max_ready_wait" ]; do
  if [ -d /data/plugin/plugin-hub/current ] && "$SYSTEMCTL" is-active --quiet multi-user.target 2>/dev/null; then
    break
  fi
  sleep 2
  waited=$((waited + 2))
done

if [ ! -d /data/plugin/plugin-hub/current ]; then
  log_msg "plugin-hub current runtime directory not present after bounded wait; aborting"
  exit 1
fi

# 2. Bounded wait for /nas/pool0 mountpoint (mode-specific; non-fatal so hub market still boots)
pool_ready=0
max_pool_wait=60
if [ "$MODE" = "pool-mounted" ]; then
  max_pool_wait=10
elif [ "$MODE" = "probe" ]; then
  max_pool_wait=0
fi
pool_wait=0
while :; do
  if is_pool_mounted; then
    pool_ready=1
    break
  fi
  if [ "$pool_wait" -ge "$max_pool_wait" ]; then
    break
  fi
  sleep 2
  pool_wait=$((pool_wait + 2))
done

# 3. Bounded wait for nginx.service and (if installed) docker.service
max_svc_wait=60
if [ "$MODE" = "probe" ]; then
  max_svc_wait=15
fi
svc_wait=0
has_docker_unit=0
if "$SYSTEMCTL" cat docker.service >/dev/null 2>&1; then
  has_docker_unit=1
fi
while [ "$svc_wait" -lt "$max_svc_wait" ]; do
  nginx_ok=0
  docker_ok=1
  if "$SYSTEMCTL" is-active --quiet nginx.service 2>/dev/null; then
    nginx_ok=1
  fi
  if [ "$has_docker_unit" -eq 1 ]; then
    if ! "$SYSTEMCTL" is-active --quiet docker.service 2>/dev/null; then
      docker_ok=0
    fi
  fi
  if [ "$nginx_ok" -eq 1 ] && [ "$docker_ok" -eq 1 ]; then
    break
  fi
  sleep 2
  svc_wait=$((svc_wait + 2))
done

# 4. Reload systemd after /etc overlay mount and run restore unit
if ! "$SYSTEMCTL" daemon-reload 2>/dev/null; then
  log_msg "systemctl daemon-reload failed"
  exit 1
fi

restore_action=start
if [ "$pool_ready" -eq 1 ] && [ ! -f "$POOL_RESTORED_MARKER" ] && "$SYSTEMCTL" is-active --quiet xiaomi-plugin-hub-restore.service 2>/dev/null; then
  restore_action=restart
fi

if ! "$SYSTEMCTL" "$restore_action" xiaomi-plugin-hub-restore.service 2>/dev/null; then
  log_msg "systemctl $restore_action xiaomi-plugin-hub-restore.service failed"
  exit 1
fi

if [ "$pool_ready" -eq 1 ]; then
  printf '%s\n' "$$" > "$POOL_RESTORED_MARKER" 2>/dev/null || true
fi

log_msg "boot-restore completed successfully (mode=$MODE action=$restore_action)"
exit 0
