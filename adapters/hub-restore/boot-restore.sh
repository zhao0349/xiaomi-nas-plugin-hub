#!/bin/sh
set -u

PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
export PATH

LOCK_DIR=/run/lock/xiaomi-plugin-hub-boot-restore.lock
PID_FILE="$LOCK_DIR/pid"
SYSTEMCTL=/usr/bin/systemctl
[ -x "$SYSTEMCTL" ] || SYSTEMCTL=systemctl

log_msg() {
  if command -v logger >/dev/null 2>&1; then
    logger -t xiaomi-plugin-hub-restore -- "$1" 2>/dev/null || printf 'xiaomi-plugin-hub-restore: %s
' "$1" >&2
  else
    printf 'xiaomi-plugin-hub-restore: %s
' "$1" >&2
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

mkdir -p /run/lock 2>/dev/null || true
if ! mkdir "$LOCK_DIR" 2>/dev/null; then
  if [ -f "$PID_FILE" ]; then
    OLD_PID=$(cat "$PID_FILE" 2>/dev/null || true)
    if [ -n "$OLD_PID" ] && kill -0 "$OLD_PID" 2>/dev/null; then
      log_msg "boot-restore already running; skipping duplicate invocation"
      exit 0
    fi
  fi
  rm -rf "$LOCK_DIR" 2>/dev/null || true
  if ! mkdir "$LOCK_DIR" 2>/dev/null; then
    log_msg "unable to acquire boot-restore lock; exiting"
    exit 0
  fi
fi

cleanup_lock() {
  rm -rf "$LOCK_DIR" 2>/dev/null || true
}
trap cleanup_lock EXIT INT TERM HUP
printf '%s
' "$$" > "$PID_FILE" 2>/dev/null || true

log_msg "boot-restore started; waiting for system readiness"

# 1. Bounded wait for /data/plugin/plugin-hub/current and multi-user.target (up to 120s)
waited=0
while [ "$waited" -lt 120 ]; do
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

# 2. Bounded wait for /nas/pool0 mountpoint (up to 60s; non-fatal so hub market still boots)
pool_wait=0
while [ "$pool_wait" -lt 60 ]; do
  if command -v mountpoint >/dev/null 2>&1; then
    if mountpoint -q /nas/pool0 2>/dev/null; then
      break
    fi
  elif [ -d /nas/pool0 ]; then
    break
  fi
  sleep 2
  pool_wait=$((pool_wait + 2))
done

# 3. Bounded wait for nginx.service and (if installed) docker.service (up to 60s)
svc_wait=0
has_docker_unit=0
if "$SYSTEMCTL" cat docker.service >/dev/null 2>&1; then
  has_docker_unit=1
fi
while [ "$svc_wait" -lt 60 ]; do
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

# 4. Reload systemd after /etc overlay mount and start restore unit
if ! "$SYSTEMCTL" daemon-reload 2>/dev/null; then
  log_msg "systemctl daemon-reload failed"
  exit 1
fi

if ! "$SYSTEMCTL" start xiaomi-plugin-hub-restore.service 2>/dev/null; then
  log_msg "systemctl start xiaomi-plugin-hub-restore.service failed"
  exit 1
fi

log_msg "boot-restore completed successfully"
exit 0
