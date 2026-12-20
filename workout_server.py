# -*- coding: utf-8 -*-
"""
Сервер синхронизации и ИИ «Трекера тренировок» (Flask + SQLite).

API:
  GET  /api/health   — проверка живости
  GET  /api/pull     — забрать копию базы (заголовок X-Access-Key)
  POST /api/push     — отправить копию базы (X-Access-Key)
  POST /api/notify   — Telegram-сообщение (X-Access-Key)
  POST /api/ai       — запрос к нейросети z.ai (X-Access-Key): {"text": "...", "image": "data:image/jpeg;base64,..."}
                       Ответ: {"status":"ok","reply":"...","actions":[...]}

Переменные окружения (файл /etc/workout.env):
  ACCESS_KEY  — секретный ключ доступа
  TG_TOKEN    — токен Telegram-бота (необязательно)
  TG_CHAT     — твой Telegram ID (необязательно)
  WDB         — путь к базе (по умолчанию ./workouts.db)
  PORT        — порт (по умолчанию 8000)
  AI_KEY      — ключ API z.ai (обязателен для /api/ai)
  AI_BASE     — базовый URL API z.ai (по умолчанию https://api.z.ai/api/paas/v4)
  AI_MODEL    — текстовая модель (по умолчанию glm-4.7-flash)
  AI_MODEL_V  — модель для картинок (по умолчанию glm-4.6v-flash)
"""
from flask import Flask, request, jsonify
from flask_cors import CORS
import datetime
import json
import os
import re
import sqlite3
import requests

ACCESS_KEY = os.environ.get("ACCESS_KEY", "")
TG_TOKEN = os.environ.get("TG_TOKEN", "")
TG_CHAT = os.environ.get("TG_CHAT", "")
DB_PATH = os.environ.get("WDB", "workouts.db")

AI_KEY = os.environ.get("AI_KEY", "")
AI_BASE = os.environ.get("AI_BASE", "https://api.z.ai/api/paas/v4")
AI_MODEL = os.environ.get("AI_MODEL", "glm-4.7-flash")
AI_MODEL_V = os.environ.get("AI_MODEL_V", "glm-4.6v-flash")

SYSTEM_PROMPT = """Ты — встроенный ассистент приложения «Тренировки» на телефоне пользователя. Отвечай на русском, кратко и по-дружески.
Твоя задача — не только отвечать, но и вносить данные в приложение. Всегда отвечай ОДНИМ строгим JSON-объектом без markdown-обёрток:
{"reply": "текст ответа пользователю", "actions": [...]}
Доступные действия (actions):
1) Добавить упражнение в библиотеку:
   {"type":"add_exercise","name":"Жим ногами","muscle":"Ноги","type":"Сила","notes":""}
   muscle ∈ Грудь, Спина, Ноги, Плечи, Руки, Пресс, Кардио, Другое; type ∈ Сила, Кардио
2) Добавить тренировку в журнал:
   {"type":"add_workout","date":"ГГГГ-ММ-ДД","name":"Название","status":"done|planned","notes":"","exercises":[{"name":"Название упражнения","muscle":"Ноги","sets":[[вес,повторы],[вес,повторы]]}]}
   вес 0 = без веса (собственный вес или упражнения на время). Если пользователь назвал время (например, планка 60 секунд) — запиши его как повторы: [[0,60]].
   status: done — тренировка уже проведена, planned — только запланирована на будущее.
3) Запись о работе:
   {"type":"add_work","date":"ГГГГ-ММ-ДД","kind":"shift|salary|ops","hours":8,"amount":1500.0,"ops":{"Название операции":12},"note":""}
   kind: shift — рабочая смена, salary — зарплата или выплата, ops — количество операций (скриншоты с графиками, таблицы).
4) Цель тренировок в неделю: {"type":"set_goal","value":3}
Правила:
- Даты без указания — сегодня {today}.
- Если пользователь прислал изображение: внимательно рассмотри его (график, таблица, скриншот). Извлеки и пересчитай данные, верни нужные actions (обычно add_work с kind ops или salary), а в reply перечисли, что ты увидел по операциям.
- Не выдумывай числа, которых нет на картинке или в сообщении. Если данных мало — задай уточняющий вопрос в reply и не добавляй actions.
- Обычный разговор — просто reply без actions."""

app = Flask(__name__)
CORS(app)
app.config["MAX_CONTENT_LENGTH"] = 24 * 1024 * 1024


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
    return jsonify({"status": "ok", "time": now(), "ai": bool(AI_KEY)})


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


def _acts(a):
    return a if isinstance(a, list) else []


def parse_ai(content):
    """Достаёт {reply, actions} из ответа модели (JSON целиком или блок в тексте)."""
    content = (content or "").strip()
    try:
        j = json.loads(content)
        if isinstance(j, dict):
            return str(j.get("reply") or ""), _acts(j.get("actions"))
    except Exception:
        pass
    m = re.search(r"\{[\s\S]*\}", content)
    if m:
        try:
            j = json.loads(m.group(0))
            if isinstance(j, dict) and ("reply" in j or "actions" in j):
                return str(j.get("reply") or ""), _acts(j.get("actions"))
        except Exception:
            pass
    return content, []


@app.route("/api/ai", methods=["POST"])
def ai():
    if not ok_key(request):
        return jsonify({"status": "error", "message": "Ключ неверный"}), 401
    if not AI_KEY:
        return jsonify({"status": "error", "message": "AI_KEY не задан в /etc/workout.env"}), 400
    d = request.get_json(silent=True) or {}
    text = str(d.get("text", "")).strip()
    image = str(d.get("image", "") or "").strip()
    if not text and not image:
        return jsonify({"status": "error", "message": "text или image обязательны"}), 400
    today = datetime.date.today().isoformat()
    messages = [{"role": "system", "content": SYSTEM_PROMPT.replace("{today}", today)}]
    model = AI_MODEL
    if image:
        model = AI_MODEL_V
        parts = [{"type": "image_url", "image_url": {"url": image}}]
        if text:
            parts.append({"type": "text", "text": text})
        messages.append({"role": "user", "content": parts})
    else:
        messages.append({"role": "user", "content": text})
    try:
        r = requests.post(
            AI_BASE.rstrip("/") + "/chat/completions",
            headers={"Authorization": "Bearer " + AI_KEY, "Content-Type": "application/json"},
            json={"model": model, "messages": messages, "temperature": 0.2, "max_tokens": 2048},
            timeout=90,
        )
    except Exception as e:
        return jsonify({"status": "error", "message": "Нет связи с нейросетью: %s" % e}), 502
    if r.status_code != 200:
        return jsonify({"status": "error", "message": "Нейросеть ответила ошибкой %s" % r.status_code}), 502
    try:
        content = r.json()["choices"][0]["message"]["content"]
    except Exception:
        return jsonify({"status": "error", "message": "Некорректный ответ нейросети"}), 502
    reply, actions = parse_ai(content)
    return jsonify({"status": "ok", "reply": reply, "actions": actions, "model": model})


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 8000)))
