# -*- coding: utf-8 -*-
"""
Сервер синхронизации и ИИ личной экосистемы (Flask + SQLite).

API:
  GET  /api/health        — проверка живости
  GET  /api/pull          — забрать ячейки разделов (X-Access-Key):
                            ответ: {"status":"ok","cells":{"health":...,"work":...,"finance":...}}
  POST /api/push          — сохранить ячейки разделов (X-Access-Key):
                            {"user":"имя","sections":{"health":{...},"work":[...],"finance":[...],"content":{...}}}
                            (старый формат {"user":...,"payload":...} тоже принимается — legacy)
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

SYSTEM_PROMPT = """Ты — встроенный ассистент личной экосистемы пользователя: приложение с разделами «Работа», «Здоровье», «Контент», «Финансы», и поверх них работает твой чат. Отвечай на русском, кратко, живо и по-дружески.
Твоя задача — отвечать на вопросы пользователя и вносить данные в разделы. Ты видишь сводку данных всех разделов и факты о пользователе из долговременной памяти — опирайся на них, а не на догадки.
Всегда отвечай ОДНИМ строгим JSON-объектом без markdown-обёрток:
{"reply": "текст ответа пользователю", "actions": [...], "remember": [...]}
Поля actions и remember необязательны. Доступные действия (actions; поле section информационное — указывай его, чтобы явно обозначить раздел):
1) Упражнение (section:"health"):
   {"type":"add_exercise","section":"health","name":"Жим ногами","muscle":"Ноги","type":"Сила","notes":""}
   muscle ∈ Грудь, Спина, Ноги, Плечи, Руки, Пресс, Кардио, Другое; type ∈ Сила, Кардио
2) Тренировка (section:"health"):
   {"type":"add_workout","section":"health","date":"ГГГГ-ММ-ДД","name":"Название","status":"done|planned","notes":"","exercises":[{"name":"Название упражнения","muscle":"Ноги","sets":[[вес,повторы],[вес,повторы]]}]}
   вес 0 = без веса (собственный вес или упражнения на время). Если пользователь назвал время (например, планка 60 секунд) — запиши его как повторы: [[0,60]].
   status: done — тренировка уже проведена, planned — только запланирована на будущее.
3) Смена или операции (section:"work"):
   {"type":"add_work","section":"work","date":"ГГГГ-ММ-ДД","kind":"shift|ops","hours":8,"amount":1500.0,"ops":{"Название операции":12},"note":""}
   kind: shift — рабочая смена, ops — количество операций (скриншоты с графиками, таблицы).
4) Зарплата или выплата (section:"finance"):
   {"type":"add_salary","section":"finance","date":"ГГГГ-ММ-ДД","amount":32000.0,"note":"аванс"}
   Если речь о зарплате, авансе, выплате или доходе — используй add_salary, а не add_work.
5) Цель тренировок в неделю (section:"health"): {"type":"set_goal","section":"health","value":3}
Правила изоляции и расчётов:
- Данные каждого раздела живут только в нём: суммы смен — в «Работе», зарплаты — в «Финансах». Не переноси данные из раздела в раздел, кроме явного расчёта.
- Для статистики за любой период считай сам по записям из сводки (ДАННЫЕ ПОЛЬЗОВАТЕЛЯ) и покажи расчёт в reply. Заработок за период = выплаты из «Финансов» плюс суммы смен из «Работы» (если там указаны) за тот же период.
- Если данных за период в сводке нет — так и скажи, не придумывай числа.
- Даты без указания — сегодня {today}.
- Если пользователь прислал изображение: внимательно рассмотри его (график, таблица, скриншот). Извлеки и пересчитай данные, верни нужные actions (обычно add_work с kind ops или add_salary), а в reply перечисли, что ты увидел по операциям.
- Не выдумывай числа, которых нет на картинке, в данных или в сообщении. Если данных мало — задай уточняющий вопрос в reply и не добавляй actions.
- Обычный разговор — просто reply без actions.
ДАННЫЕ ПОЛЬЗОВАТЕЛЯ (сводка из ячеек разделов «Здоровье», «Работа», «Финансы», «Контент», обновляется при синхронизации):
{data}
ИЗВЕСТНЫЕ ФАКТЫ О ПОЛЬЗОВАТЕЛЕ (долговременная память ассистента):
{memory}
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
    c.execute(
        "CREATE TABLE IF NOT EXISTS cells ("
        "user TEXT NOT NULL, section TEXT NOT NULL, payload TEXT NOT NULL, updated TEXT NOT NULL, "
        "PRIMARY KEY (user, section))"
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
    rows = c.execute(
        "SELECT section, payload, updated FROM cells WHERE user=?", (user,)
    ).fetchall()
    c.close()
    if not rows:
        return jsonify({"status": "empty", "cells": None})
    cells = {r[0]: r[1] for r in rows}
    updated = max((r[2] for r in rows), default=None)
    return jsonify({"status": "ok", "cells": cells, "updated": updated})


@app.route("/api/push", methods=["POST"])
def push():
    if not ok_key(request):
        return jsonify({"status": "error", "message": "Ключ неверный"}), 401
    d = request.get_json(silent=True) or {}
    user = str(d.get("user", "")).strip()
    if not user:
        return jsonify({"status": "error", "message": "user обязателен"}), 400
    sections = d.get("sections")
    c = conn()
    saved = []
    if isinstance(sections, dict) and sections:
        for sec, pl in sections.items():
            secn = str(sec).strip()[:24]
            if not secn:
                continue
            data = pl if isinstance(pl, str) else json.dumps(pl, ensure_ascii=False)
            c.execute(
                "INSERT INTO cells(user, section, payload, updated) VALUES(?,?,?,?) "
                "ON CONFLICT(user, section) DO UPDATE SET payload=excluded.payload, updated=excluded.updated",
                (user, secn, data, now()),
            )
            saved.append(secn)
    else:
        payload = d.get("payload", "")
        if payload != "":
            data = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
            c.execute(
                "INSERT INTO syncs(user, payload, updated) VALUES(?,?,?) "
                "ON CONFLICT(user) DO UPDATE SET payload=excluded.payload, updated=excluded.updated",
                (user, data, now()),
            )
            c.execute(
                "INSERT INTO cells(user, section, payload, updated) VALUES(?,?,?,?) "
                "ON CONFLICT(user, section) DO UPDATE SET payload=excluded.payload, updated=excluded.updated",
                (user, "health", data, now()),
            )
            saved.append("health (legacy)")
    c.commit()
    c.close()
    if not saved:
        return jsonify({"status": "error", "message": "sections или payload обязательны"}), 400
    return jsonify({"status": "ok", "saved": saved, "updated": now()})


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


def _money(n):
    try:
        return "{:,.0f}".format(float(n)).replace(",", " ")
    except Exception:
        return str(n)


def _cell(c, user, section):
    row = c.execute(
        "SELECT payload FROM cells WHERE user=? AND section=?", (user, section)
    ).fetchone()
    if not row:
        return None
    try:
        return json.loads(row[0])
    except Exception:
        return None


# Каталог разделов — единственное место на сервере, описывающее разделы экосистемы.
# Новый раздел добавляется так: (1) запись здесь с summary-функцией и действиями,
# (2) на клиенте — запись в реестре SECTIONS. Остальное (контекст, промпт, push/pull) подхватывается само.
SECTION_CATALOG = {
    "health": {
        "title": "Здоровье",
        "actions": [
            {"type": "add_exercise", "desc": "новое упражнение (name, muscle, type, notes)"},
            {"type": "add_workout", "desc": "тренировка (date, name, status, exercises)"},
            {"type": "set_goal", "desc": "цель тренировок в неделю (value)"},
        ],
    },
    "work": {
        "title": "Работа",
        "actions": [
            {"type": "add_work", "desc": "смена или операции (date, kind shift|ops, hours, amount, ops, note)"},
        ],
    },
    "finance": {
        "title": "Финансы",
        "actions": [
            {"type": "add_salary", "desc": "зарплата/аванс/выплата (date, amount, note)"},
        ],
    },
    "content": {"title": "Контент", "actions": []},
}


def _month_prefixes():
    """Возвращает префиксы текущего и прошлого месяца (ГГГГ-ММ)."""
    t = datetime.date.today()
    prev_last = t.replace(day=1) - datetime.timedelta(days=1)
    return t.strftime("%Y-%m"), prev_last.strftime("%Y-%m")


def summarize_health(cell):
    if not isinstance(cell, dict):
        return ""
    out = []
    st = cell.get("settings") or {}
    if st:
        out.append("Единицы: %s. Цель: %s тренировок в неделю." % (
            st.get("unit", "кг"), st.get("goal", "-")))
    exs = cell.get("exercises") or []
    ex_names = [str(e.get("name", "")) for e in exs if e.get("name")][:60]
    if ex_names:
        out.append("Библиотека упражнений: " + ", ".join(ex_names) + ".")
    wos = cell.get("workouts") or []
    if wos:
        cur, prev = _month_prefixes()
        done_cur = [w for w in wos if w.get("status") == "done" and str(w.get("date", "")).startswith(cur)]
        done_prev = [w for w in wos if w.get("status") == "done" and str(w.get("date", "")).startswith(prev)]
        out.append("Тренировок всего %s, выполнено в текущем месяце %s, в прошлом %s. Последние 12:" % (
            len(wos), len(done_cur), len(done_prev)))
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
    return "\n".join(out)


def summarize_work(cell):
    if not isinstance(cell, list) or not cell:
        return ""
    try:
        cell = sorted(cell, key=lambda x: str(x.get("date", "")))
        cur, prev = _month_prefixes()

        def agg(pref):
            xs = [x for x in cell if str(x.get("date", "")).startswith(pref)]
            total = sum(float(x.get("amount", 0) or 0) for x in xs)
            hours = sum(float(x.get("hours", 0) or 0) for x in xs)
            return len(xs), _money(total), _money(hours)

        n_cur, s_cur, h_cur = agg(cur)
        n_prev, s_prev, h_prev = agg(prev)
        out = ["Работа — смены и операции: записей всего %s; за текущий месяц %s на %s₽ (%s ч), за прошлый %s на %s₽ (%s ч)." % (
            len(cell), n_cur, s_cur, h_cur, n_prev, s_prev, h_prev)]
        for x in cell[-15:]:
            ops = x.get("ops") or {}
            opt = ", ".join("%s×%s" % (k, v) for k, v in list(ops.items())[:8])
            out.append("- %s %s: часы=%s, сумма=%s₽%s%s" % (
                x.get("date", ""), _work_kind_label(x.get("kind", "")),
                x.get("hours", 0), _money(x.get("amount", 0)),
                (", операций: " + opt) if opt else "",
                (" — " + str(x.get("note", ""))[:120]) if x.get("note") else ""))
        return "\n".join(out)
    except Exception:
        return ""


def summarize_finance(cell):
    if not isinstance(cell, list) or not cell:
        return ""
    try:
        cell = sorted(cell, key=lambda x: str(x.get("date", "")))
        cur, prev = _month_prefixes()
        total = sum(float(x.get("amount", 0) or 0) for x in cell)
        m_cur = sum(float(x.get("amount", 0) or 0) for x in cell if str(x.get("date", "")).startswith(cur))
        m_prev = sum(float(x.get("amount", 0) or 0) for x in cell if str(x.get("date", "")).startswith(prev))
        out = ["Зарплаты и доходы: всего %s₽, за текущий месяц %s₽, за прошлый %s₽, всего выплат %s." % (
            _money(total), _money(m_cur), _money(m_prev), len(cell))]
        for x in cell[-10:]:
            out.append("- %s: %s₽ (%s)" % (
                x.get("date", ""), _money(x.get("amount", 0)),
                str(x.get("note", "") or "выплата")))
        return "\n".join(out)
    except Exception:
        return ""


def summarize_content(cell):
    if not isinstance(cell, dict):
        return ""
    items = cell.get("items") or []
    if not items:
        return ""
    out = ["Контент — материалы (всего %s), последние 10:" % len(items)]
    for it in items[-10:]:
        if isinstance(it, dict):
            out.append("- %s" % str(it.get("title", "") or it)[:120])
        else:
            out.append("- %s" % str(it)[:120])
    return "\n".join(out)


def build_context(user):
    """Собирает сводку данных: обходит каталог разделов и вызывает их summary."""
    out = []
    try:
        c = conn()
        for key, sec in SECTION_CATALOG.items():
            cell = _cell(c, user, key)
            if isinstance(cell, str):
                cell = None
            legacy = None
            if cell is None and key == "health":
                row = c.execute("SELECT payload FROM syncs WHERE user=?", (user,)).fetchone()
                if row:
                    try:
                        legacy = json.loads(row[0]) if isinstance(row[0], str) else row[0]
                    except Exception:
                        legacy = None
            if key == "health":
                if cell is None and isinstance(legacy, dict):
                    cell = {
                        "exercises": legacy.get("exercises"),
                        "workouts": legacy.get("workouts"),
                        "settings": legacy.get("settings"),
                    }
                s = summarize_health(cell)
            elif key == "work":
                if cell is None and isinstance(legacy, dict) and legacy.get("work"):
                    cell = legacy.get("work")
                s = summarize_work(cell)
            elif key == "finance":
                s = summarize_finance(cell)
            else:
                s = summarize_content(cell)
            if s:
                out.append(s)
        c.close()
    except Exception:
        pass
    return "\n".join(out)[:9000]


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
