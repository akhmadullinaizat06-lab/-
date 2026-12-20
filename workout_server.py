# -*- coding: utf-8 -*-
"""
Сервер синхронизации и ИИ «Трекера тренировок» (Flask + SQLite).

API:
  GET  /api/health        — проверка живости
  GET  /api/pull          — забрать копию базы (заголовок X-Access-Key)
  POST /api/push          — отправить копию базы (X-Access-Key)
  POST /api/notify        — Telegram-сообщение (X-Access-Key)
  POST /api/ai            — запрос к нейросети z.ai (X-Access-Key):
                            {"user": "имя", "text": "...", "image": "data:image/jpeg;base64,...",
                             "history": [{"role":"user|ai","text":"..."}]}
                            Ответ: {"status":"ok","reply":"...","actions":[...]}
  GET  /api/ai/memory     — список долговременных фактов (X-Access-Key, ?user=)
  DELETE /api/ai/memory?user=имя — очистить память ассистента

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

SYSTEM_PROMPT = """Ты — встроенный ассистент приложения «Тренировки» на телефоне пользователя. Отвечай на русском, кратко, живо и по-дружески.
Твоя задача — отвечать на вопросы пользователя и вносить данные в приложение. Ты знаешь актуальные данные пользователя (тренировки, работа) и факты о нём из долговременной памяти — опирайся на них, а не на догадки.
Всегда отвечай ОДНИМ строгим JSON-объектом без markdown-обёрток:
{"reply": "текст ответа пользователю", "actions": [...], "remember": [...]}
Поля actions и remember необязательны. Доступные действия (actions):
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
- Не выдумывай числа, которых нет на картинке, в данных или в сообщении. Если данных мало — задай уточняющий вопрос в reply и не добавляй actions.
- Обычный разговор — просто reply без actions.
ДАННЫЕ ПРИЛОЖЕНИЯ (актуальная сводка из базы пользователя, обновляется при синхронизации):
{data}
ИЗВЕСТНЫЕ ФАКТЫ О ПОЛЬЗОВАТЕЛЕ (долговременная память ассистента):
{memory}
Если вопрос о тренировках, сменах или заработке — считай по этим данным (посчитай сам, если нужен период) и покажи расчёт в reply. Если данных не хватает — честно скажи об этом.
remember — до 5 коротких фактов о пользователе, которые стоит запомнить надолго (график работы, цели, предпочтения, ограничения, привычки). Не добавляй в remember факты, которые уже есть в ИЗВЕСТНЫХ ФАКТАХ. Не запоминай сиюминутные события и содержимое записей — они и так в данных."""

app = Flask(__name__)
CORS(app)
app.config["MAX_CONTENT_LENGTH"] = 24 * 1024 * 1024


def conn():
    c = sqlite3.connect(DB_PATH)
    c.execute(
        "CREATE TABLE IF NOT EXISTS syncs ("
        "user TEXT PRIMARY KEY, payload TEXT NOT NULL, updated TEXT NOT NULL)"
    )
    c.execute(
        "CREATE TABLE IF NOT EXISTS ai_memory ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "user TEXT NOT NULL, fact TEXT NOT NULL, created TEXT NOT NULL)"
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


def get_memory(user):
    try:
        c = conn()
        rows = c.execute(
            "SELECT fact FROM ai_memory WHERE user=? ORDER BY id DESC LIMIT 20", (user,)
        ).fetchall()
        c.close()
        return [r[0] for r in rows]
    except Exception:
        return []


def save_facts(user, facts):
    if not facts:
        return
    try:
        c = conn()
        n = 0
        for f in facts:
            if not isinstance(f, str):
                continue
            f = f.strip()[:200]
            if not f:
                continue
            if c.execute(
                "SELECT id FROM ai_memory WHERE user=? AND fact=?", (user, f)
            ).fetchone():
                continue
            c.execute(
                "INSERT INTO ai_memory(user, fact, created) VALUES(?,?,?)",
                (user, f, now()),
            )
            n += 1
            if n >= 5:
                break
        c.commit()
        c.close()
    except Exception:
        pass


def _work_kind_label(k):
    return {"shift": "смена", "salary": "зарплата", "ops": "операции"}.get(k, str(k))


def build_context(user):
    """Собирает компактную сводку данных пользователя из последней синхронизации."""
    out = []
    try:
        c = conn()
        row = c.execute(
            "SELECT payload FROM syncs WHERE user=?", (user,)
        ).fetchone()
        c.close()
        if not row:
            return ""
        payload = row[0]
        if isinstance(payload, str):
            payload = json.loads(payload)
        if not isinstance(payload, dict):
            return ""
        st = payload.get("settings") or {}
        out.append("Единицы: %s. Цель: %s тренировок в неделю." % (
            st.get("unit", "кг"), st.get("goal", "-")))
        exs = payload.get("exercises") or []
        ex_names = [str(e.get("name", "")) for e in exs if e.get("name")][:60]
        if ex_names:
            out.append("Библиотека упражнений: " + ", ".join(ex_names) + ".")
        wos = payload.get("workouts") or []
        if wos:
            out.append("Тренировки (последние 12):")
            for w in wos[-12:]:
                det = []
                for e in (w.get("exercises") or []):
                    exn = ""
                    for ee in exs:
                        if ee.get("id") == e.get("exId"):
                            exn = str(ee.get("name", ""))
                            break
                    if not exn:
                        exn = str(e.get("name", "") or "упражнение")
                    sets = e.get("sets") or []
                    sd = ", ".join("%s×%s" % (s.get("w", 0), s.get("r", 0)) for s in sets[:6])
                    det.append("%s (%s)" % (exn, sd))
                out.append("- %s «%s» [%s]: %s" % (
                    w.get("date", ""), w.get("name", ""),
                    "выполнена" if w.get("status") == "done" else "план",
                    "; ".join(det)))
        work = payload.get("work") or []
        if work:
            work = sorted(work, key=lambda x: str(x.get("date", "")))
            out.append("Работа (последние записи, до 40):")
            for x in work[-40:]:
                ops = x.get("ops") or {}
                opt = ", ".join("%s×%s" % (k, v) for k, v in list(ops.items())[:8])
                out.append("- %s %s: часы=%s, сумма=%s₽%s%s" % (
                    x.get("date", ""), _work_kind_label(x.get("kind", "")),
                    x.get("hours", 0), x.get("amount", 0),
                    (", операции: " + opt) if opt else "",
                    (", примечание: " + str(x.get("note", ""))[:120]) if x.get("note") else ""))
            month = datetime.date.today().strftime("%Y-%m")
            msum = sum(float(x.get("amount") or 0) for x in work
                       if str(x.get("date", "")).startswith(month))
            out.append("Итого за %s: %.2f ₽." % (month, msum))
    except Exception:
        pass
    return "\n".join(out)[:6000]


def _acts(a):
    return a if isinstance(a, list) else []


def parse_ai(content):
    """Достаёт {reply, actions, remember} из ответа модели."""
    content = (content or "").strip()
    obj = None
    try:
        j = json.loads(content)
        if isinstance(j, dict):
            obj = j
    except Exception:
        pass
    if obj is None:
        m = re.search(r"\{[\s\S]*\}", content)
        if m:
            try:
                j = json.loads(m.group(0))
                if isinstance(j, dict) and ("reply" in j or "actions" in j):
                    obj = j
            except Exception:
                pass
    if obj is not None:
        return (str(obj.get("reply") or ""),
                _acts(obj.get("actions")),
                _acts(obj.get("remember")))
    return content, [], []


@app.route("/api/ai/memory", methods=["GET", "DELETE"])
def ai_memory_route():
    if not ok_key(request):
        return jsonify({"status": "error", "message": "Ключ неверный"}), 401
    user = request.args.get("user", "akhmad").strip() or "akhmad"
    c = conn()
    if request.method == "DELETE":
        c.execute("DELETE FROM ai_memory WHERE user=?", (user,))
        c.commit()
        c.close()
        return jsonify({"status": "cleared"})
    rows = c.execute(
        "SELECT fact, created FROM ai_memory WHERE user=? ORDER BY id DESC LIMIT 50",
        (user,),
    ).fetchall()
    c.close()
    return jsonify({"status": "ok", "facts": [{"fact": r[0], "created": r[1]} for r in rows]})


@app.route("/api/ai", methods=["POST"])
def ai():
    if not ok_key(request):
        return jsonify({"status": "error", "message": "Ключ неверный"}), 401
    if not AI_KEY:
        return jsonify({"status": "error", "message": "AI_KEY не задан в /etc/workout.env"}), 400
    d = request.get_json(silent=True) or {}
    text = str(d.get("text", "")).strip()
    image = str(d.get("image", "") or "").strip()
    user = str(d.get("user", "akhmad")).strip() or "akhmad"
    history = d.get("history") or []
    if not text and not image:
        return jsonify({"status": "error", "message": "text или image обязательны"}), 400
    today = datetime.date.today().isoformat()
    system = SYSTEM_PROMPT
    system = system.replace("{today}", today)
    ctx = build_context(user)
    system = system.replace("{data}", ctx if ctx else "(данные пока не синхронизированы)")
    mem = get_memory(user)
    system = system.replace("{memory}", ("\n".join("- " + f for f in mem)) if mem else "(пока ничего)")
    messages = [{"role": "system", "content": system}]
    count = 0
    for m in history:
        if count >= 24:
            break
        if not isinstance(m, dict):
            continue
        t = str(m.get("text", "") or "").strip()
        if not t:
            continue
        role = "assistant" if m.get("role") == "ai" else "user"
        messages.append({"role": role, "content": t[:1500]})
        count += 1
    model = AI_MODEL
    if image:
        model = AI_MODEL_V
        parts = [{"type": "image_url", "image_url": {"url": image}}]
        if text:
            parts.append({"type": "text", "text": text})
        messages.append({"role": "user", "content": parts})
    else:
        messages.append({"role": "user", "content": text[:4000]})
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
    reply, actions, remember = parse_ai(content)
    save_facts(user, remember)
    return jsonify({"status": "ok", "reply": reply, "actions": actions})


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 8000)))
