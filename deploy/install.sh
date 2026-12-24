#!/usr/bin/env bash
# Put Butler on an Ubuntu server: own user, /opt/butler, /var/lib/butler, /etc/butler. Docker is not touched.
# Running it again updates the program and keeps the settings and the data.
set -euo pipefail

SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
APP=/opt/butler
DATA=/var/lib/butler
CONF=/etc/butler
UNITS=(butler.service butler-backup.service butler-backup.timer butler-ollama.service)
DRY=0

case "${1:-}" in
  "") ;;
  --dry-run) DRY=1 ;;
  *) echo "用法：sudo bash deploy/install.sh [--dry-run]" >&2; exit 2 ;;
esac

run() {
  if [ "$DRY" = 1 ]; then
    printf '+'; printf ' %q' "$@"; printf '\n'
  else
    "$@"
  fi
}

echo "将要做这些事（不动 Docker，也不动别的服务）："
echo "  建用户 butler；程序放 $APP；数据放 $DATA；设置放 $CONF"
echo "  装 Python 虚拟环境；装 systemd 服务：${UNITS[*]}"

if [ "$DRY" = 0 ]; then
  if [ "$(id -u)" != 0 ]; then echo "要用 sudo 运行。" >&2; exit 1; fi
  if ! python3 -c 'import sys, venv, ensurepip; sys.exit(sys.version_info < (3, 12))'; then
    echo "需要 Python 3.12 以上和 python3-venv：sudo apt install python3-venv" >&2; exit 1
  fi
  read -r -p "继续吗？输入 yes 才会动手：" answer
  if [ "$answer" != yes ]; then echo "没有做任何改动。"; exit 0; fi
fi

if ! id butler >/dev/null 2>&1; then
  run useradd --system --user-group --home-dir "$DATA" --shell /usr/sbin/nologin butler
fi
run install -d -m 0755 "$APP" "$APP/butler" "$APP/waha" "$APP/deploy"
run install -d -m 0700 -o butler -g butler "$DATA"
run install -d -m 0750 -o root -g butler "$CONF"

for file in "$SRC"/butler/*.py; do run install -m 0644 "$file" "$APP/butler/"; done
run install -m 0644 "$SRC/requirements.txt" "$APP/"
run install -m 0644 "$SRC/waha/docker-compose.yml" "$SRC/waha/.env.example" "$APP/waha/"
run install -m 0644 "$SRC/deploy/README.md" "$SRC/deploy/butler.env.example" "$APP/deploy/"

if [ ! -x "$APP/.venv/bin/python" ]; then run python3 -m venv "$APP/.venv"; fi
run "$APP/.venv/bin/pip" install -r "$APP/requirements.txt"

# never over the owner's settings
if [ ! -e "$CONF/butler.env" ]; then
  run install -m 0640 -o root -g butler "$SRC/deploy/butler.env.example" "$CONF/butler.env"
fi

for unit in "${UNITS[@]}"; do run install -m 0644 "$SRC/deploy/$unit" /etc/systemd/system/; done
run systemctl daemon-reload

echo "装好了。服务还没有启动：请照 $APP/deploy/README.md 填设置、搬数据，再启动。"
