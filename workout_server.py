# -*- coding: utf-8 -*-
"""
Сервер синхронизации «Трекера тренировок» (Flask + SQLite).

Запуск на арендованном Linux-сервере:
  pip install flask flask-cors gunicorn requests
  ACCESS_KEY="твой-секретный-ключ" TG_TOKEN="токен-бота" TG_CHAT="твой_id" \
      gunicorn -b 0.0.0.0:8000 workout_server:app

Переменные окружения:
  ACCESS_KEY — секретный ключ доступа (придумай длинную строку)
  TG_TOKEN   — токен Telegram-бота (необязательно, для уведомлений)
  TG_CHAT    — твой Telegram ID (необязательно)
  WDB        — путь к базе (по умолчанию ./workouts.db)
  PORT       — порт для встроенного запуска (по умолчанию 8000)

API:
  GET  /api/health            — проверка живости
  GET  /api/pull?user=имя     — забрать сохранённую копию базы
  POST /api/push              — отправить копию базы {user, payload}
  POST /api/notify            — отправить сообщение в Telegram {text}
"""
from flask import Flask, request, jsonify
from flask_cors import CORS
import datetime
import os
import sqlite3
import requests

ACCESS_KEY = os.environ.get("ACCESS_KEY", "")
TG_TOKEN = os.environ.get("TG_TOKEN", "")
TG_CHAT = os.environ.get("TG_CHAT", "")
DB_PATH = os.environ.get("WDB", "workouts.db")

app = Flask(__name__)
CORS(app)


def conn():
    c = sqlite3.connect(DB_PATH)
    c.execute(
        "CREATE TABLE IF NOT EXISTS syncs ("
        "user TEXT PRIMARY KEY, payload TEXT NOT NULL, updated TEXT NOT NULL)"
    )
    return c


def now():
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def ok_key(req):
    if not ACCESS_KEY:
        return False
    k = req.headers.get("X-Access-Key", "") or req.args.get("key", "")
    return k == ACCESS_KEY


@app.route("/api/health")
def health():
    return jsonify({"status": "ok", "time": now()})


@app.route("/api/pull")
def pull():
    if not ok_key(request):
        return jsonify({"status": "error", "message": "Ключ неверный"}), 401
    user = request.args.get("user", "").strip()
    if not user:
        return jsonify({"status": "error", "message": "user обязателен"}), 400
    c = conn()
    row = c.execute(
        "SELECT payload, updated FROM syncs WHERE user=?", (user,)
    ).fetchone()
    c.close()
    if not row:
        return jsonify({"status": "empty", "payload": None})
    return jsonify({"status": "ok", "payload": row[0], "updated": row[1]})


@app.route("/api/push", methods=["POST"])
def push():
    if not ok_key(request):
        return jsonify({"status": "error", "message": "Ключ неверный"}), 401
    d = request.get_json(silent=True) or {}
    user = str(d.get("user", "")).strip()
    payload = d.get("payload", "")
    if not user or payload == "":
        return jsonify({"status": "error", "message": "user и payload обязательны"}), 400
    c = conn()
    c.execute(
        "INSERT INTO syncs(user, payload, updated) VALUES(?,?,?) "
        "ON CONFLICT(user) DO UPDATE SET payload=excluded.payload, updated=excluded.updated",
        (user, payload, now()),
    )
    c.commit()
    c.close()
    return jsonify({"status": "ok", "updated": now()})


@app.route("/api/notify", methods=["POST"])
def notify():
    if not ok_key(request):
        return jsonify({"status": "error", "message": "Ключ неверный"}), 401
    d = request.get_json(silent=True) or {}
    text = str(d.get("text", "")).strip()
    if not text:
        return jsonify({"status": "error", "message": "text обязателен"}), 400
    if not TG_TOKEN or not TG_CHAT:
        return jsonify({"status": "error", "message": "Telegram не настроен"}), 400
    try:
        r = requests.post(
            "https://api.telegram.org/bot%s/sendMessage" % TG_TOKEN,
            json={"chat_id": TG_CHAT, "text": text},
            timeout=5,
        )
        return jsonify({"status": "sent" if r.status_code == 200 else "error"})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 8000)))
