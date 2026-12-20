#!/usr/bin/env bash
# ============================================================
#  Деплой сервера «Трекера тренировок» на арендованный VPS
#  ОС: Ubuntu/Debian. Запуск:  sudo bash deploy.sh [домен]
#  домен (необязательно) — включает HTTPS через Caddy
#  Без домена сервер слушает порт 8000 по HTTP.
# ============================================================
set -e
if [ "$EUID" -ne 0 ]; then echo "Запусти через sudo: sudo bash deploy.sh"; exit 1; fi
DIR=/opt/workout-server
echo "==> 1/5 Копирую сервер"
mkdir -p "$DIR"
if [ -f "$(dirname "$0")/workout_server.py" ]; then
  cp "$(dirname "$0")/workout_server.py" "$DIR/"
elif [ -f ./workout_server.py ]; then
  cp ./workout_server.py "$DIR/"
else
  echo "Положи workout_server.py рядом со скриптом и повтори."; exit 1
fi

echo "==> 2/5 Устанавливаю зависимости"
apt-get update -qq
apt-get install -y -qq python3-venv python3-pip curl >/dev/null
python3 -m venv "$DIR/venv"
"$DIR/venv/bin/pip" install -q flask flask-cors gunicorn requests

echo "==> 3/5 Создаю ключ доступа"
if [ ! -f /etc/workout.env ]; then
  KEY=$(openssl rand -hex 24)
  cat > /etc/workout.env <<ENV
ACCESS_KEY=$KEY
TG_TOKEN=
TG_CHAT=
WDB=$DIR/workouts.db
ENV
  chmod 600 /etc/workout.env
  echo "    Ключ сохранён в /etc/workout.env (он понадобится в приложении: cat /etc/workout.env)"
else
  echo "    /etc/workout.env уже существует — не трогаю"
fi

echo "==> 4/5 Настраиваю автозапуск"
cat > /etc/systemd/system/workout.service <<SVC
[Unit]
Description=Workout Tracker Sync Server
After=network.target

[Service]
WorkingDirectory=$DIR
EnvironmentFile=/etc/workout.env
ExecStart=$DIR/venv/bin/gunicorn -b 127.0.0.1:8000 workout_server:app
Restart=always

[Install]
WantedBy=multi-user.target
SVC
systemctl daemon-reload
systemctl enable --now workout
sleep 2
systemctl --no-pager -l status workout | head -n 4 || true

echo "==> 5/5 Проверка"
if [ -n "$1" ]; then
  curl -1sLf 'https://dl.cloudflare.com/apt/pubkey.gpg' | gpg --dearmor -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg 2>/dev/null || true
  curl -1sLf 'https://dl.cloudflare.com/apt/caddy-stable.list' | tee /etc/apt/sources.list.d/caddy-stable.list >/dev/null 2>&1 || true
  apt-get update -qq && apt-get install -y -qq caddy >/dev/null
  mkdir -p /etc/caddy
  cat > /etc/caddy/Caddyfile <<CADDY
$1 {
  reverse_proxy 127.0.0.1:8000
}
CADDY
  systemctl restart caddy
  echo "    Готово: https://$1/api/health (сертификат выпустится автоматически)"
else
  echo "    Сервер жив: curl http://127.0.0.1:8000/api/health"
  echo "    Снаружi: http://<IP-сервера>:8000/api/health (открой порт 8000 в файрволе)"
  echo "    Для HTTPS запусти ещё раз: sudo bash deploy.sh твой-домен"
fi
echo "Готово."
