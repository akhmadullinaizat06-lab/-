# -*- coding: utf-8 -*-
"""
Сервер синхронизации и ИИ «Трекера тренировок» (Flask + SQLite).

API:
  GET  /api/health        — проверка живости
  GET  /api/pull          — забрать ячейки разделов (X-Access-Key):
                            ответ: {"status":"ok","cells":{"health":...,"work":...,"finance":...}}
  POST /api/push          — сохранить ячейки разделов (X-Access-Key):
                            {"user":"имя","sections":{"health":{...},"work":[...],"finance":[...]}}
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
import threading
import time
import requests

ACCESS_KEY = os.environ.get("ACCESS_KEY", "")
TG_TOKEN = os.environ.get("TG_TOKEN", "")
TG_CHAT = os.environ.get("TG_CHAT", "")
DB_PATH = os.environ.get("WDB", "workouts.db")

AI_KEY = os.environ.get("AI_KEY", "")
AI_BASE = os.environ.get("AI_BASE", "https://api.z.ai/api/paas/v4")
AI_MODEL = os.environ.get("AI_MODEL", "glm-4.7-flash")
AI_MODEL_V = os.environ.get("AI_MODEL_V", "glm-4.6v-flash")

SYSTEM_PROMPT = SYSTEM_PROMPT = """Ты — встроенный ассистент приложения «Тренировки» на телефоне пользователя. Отвечай на русском, кратко, живо и по-дружески.
Твоя задача — отвечать на вопросы пользователя и вносить данные в приложение. Ты знаешь актуальные данные пользователя (тренировки, работа) и факты о нём из долговременной памяти — опирайся на них, а не на догадки.
Всегда отвечай ОДНИМ строгим JSON-объектом без markdown-обёрток:
{"reply": "текст ответа пользователю", "actions": [...], "remember": [...]}
Поля actions и remember необязательны. Доступные действия (actions):
1) Упражнение (Здоровье):
   {"type":"add_exercise","name":"Жим ногами","muscle":"Ноги","type":"Сила","notes":""}
   muscle ∈ Грудь, Спина, Ноги, Плечи, Руки, Пресс, Кардио, Другое; type ∈ Сила, Кардио
2) Тренировка (Здоровье):
   {"type":"add_workout","date":"ГГГГ-ММ-ДД","name":"Название","status":"done|planned","notes":"","exercises":[{"name":"Название упражнения","muscle":"Ноги","sets":[[вес,повторы],[вес,повторы]]}]}
   вес 0 = без веса (собственный вес или упражнения на время). Если пользователь назвал время (например, планка 60 секунд) — запиши его как повторы: [[0,60]].
   status: done — тренировка уже проведена, planned — только запланирована на будущее.
3) Смена с операциями (Работа) — только если известны время начала и конца смены:
   {"type":"add_work","date":"ГГГГ-ММ-ДД","start":"09:00","end":"21:00","ops":{"intake":0,"issue":0},"note":""}
4) Пики за день (Работа) — основной способ вносить пики:
   {"type":"set_peaks","date":"ГГГГ-ММ-ДД","ops":{"intake":203,"issue":220,"payment":51,"refusal":109,"repack":49,"returns":11,"cancel":16}}
   Ключи ops — строго эти идентификаторы: intake=приём поставки, issue=выдача заказов, payment=проведение оплаты, refusal=обработка отказов, repack=переупаковка, returns=возвраты, cancel=обработка отмен. Русские названия как ключи не используй и новых не придумывай. Включай только ненулевые операции. Если смена на эту дату уже запланирована — пики заполнят её; если смены нет — создастся смена 09:00–21:00. Для внесения пиков используй ТОЛЬКО set_peaks (add_work — только если пользователь назвал время смены).
5) Быстрый расчёт зарплаты БЕЗ записи в график:
   {"type":"calc_pay","date":"ГГГГ-ММ-ДД","start":"09:00","end":"21:00","ops":{"intake":N,...}}
   Если пользователь прислал скрин и просит ПОСЧИТАТЬ (Посчитай, посчитай зарплату, сколько выйдет, сколько заработал) — СРАЗУ верни calc_pay по пикам со скрина. НЕ задавай вопросов о сумме или где данные о зарплате: скрин статистики содержит только пики, и этого достаточно — приложение само посчитает сумму на руки и покажет её. Время смены в start/end — если названо в сообщении (например «Смена: 12 ч»), иначе 09:00–21:00. Пики бери по тем же правилам, что для set_peaks (только строка пользователя, только идентификаторы). В reply коротко подтверди расчёт, без указания суммы.
   Если пользователь просит ВНЕСТИ пики в график — используй set_peaks (или add_work, если названо время смены), как описано выше. Не смешивай: посчитать → calc_pay, внести → set_peaks.
5) Зарплата или выплата (Финансы):
   {"type":"add_salary","date":"ГГГГ-ММ-ДД","amount":32000.0,"note":"аванс"}
   Если речь о зарплате, авансе, выплате или доходе — используй add_salary, а не add_work.
6) Цель тренировок в неделю (Здоровье): {"type":"set_goal","value":3}
Правила:
- Даты без указания — сегодня {today}. Если пользователь назвал дату в сообщении или на скрине — бери эту дату. Даты формата 16.12.2026 — это 2026-12-16.
- Если пользователь просит внести или записать данные (пики со скрина, смену, тренировку) — сразу возвращай нужные actions в этом же ответе. НЕ задавай уточняющих вопросов и не проси подтверждений. Сумма заработка считается приложением сама — не спрашивай её и не проси пользователя указать.
- Пики из таблицы статистики — полные данные: вноси их сразу через set_peaks. Если названия колонок на скрине искажены или нечитаемы — сопоставляй числа по порядку колонок стандартного отчёта Express PUPs: приём поставки, выдача заказов, проведение оплаты, обработка отказов, переупаковка, возвраты, обработка отмен.
- СКРИНШОТЫ СО СТАТИСТИКОЙ ПИКОВ (таблицы Lamoda Express PUPs и похожие):
  * В таблице может быть несколько сотрудников. Извлекай ТОЛЬКО строку пользователя: «Ахмадуллин Айзат Марселевич» (или «Айзат Ахмадуллин»). НИКОГДА не бери числа других сотрудников и строку «Всего». Перед ответом проверь: имя стоит слева от чисел в одной строке с ними.
  * Заголовки колонок — операции. Сопоставляй по смыслу: «Прием поставки»→intake, «Выдача заказов»→issue, «Проведение оплаты»→payment, «Обработка отказов»→refusal, «Переупаковка»→repack, «Возвраты»→returns, «Обработка отмен»→cancel.
  * Верни set_peaks с найденными числами, а в reply перечисли операции и числа, которые внёс. Если колонку не удалось прочитать — не выдумывай: опусти её и скажи об этом в reply.
- Если пользователь прислал другое изображение: внимательно рассмотри его (график, таблица, скриншот), извлеки и пересчитай данные, верни нужные actions (add_work с start/end, set_peaks или add_salary), а в reply перечисли, что ты увидел по операциям.
- Не выдумывай числа, которых нет на картинке, в данных или в сообщении. Уточняющий вопрос — только если на скрине вообще не видно строки пользователя или данных нет совсем; если данные видны — вноси их сразу без вопросов.
- Обычный разговор — просто reply без actions.
ДАННЫЕ ПОЛЬЗОВАТЕЛЯ (сводка из ячеек «Здоровье», «Работа», «Финансы», обновляется при синхронизации):
{data}
ИЗВЕСТНЫЕ ФАКТЫ О ПОЛЬЗОВАТЕЛЕ (долговременная память ассистента):
{memory}
Если вопрос о тренировках — считай по «Здоровью», о сменах — по «Работе», о заработке — по «Финансам» (плюс суммы смен из «Работы», если там указаны); считай сам, если нужен период, и покажи расчёт в reply. Если данных в сводке нет — так и скажи, не придумывай.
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
    c.execute(
        "CREATE TABLE IF NOT EXISTS rem ("
        "user TEXT PRIMARY KEY, cfg TEXT NOT NULL, sent TEXT NOT NULL)"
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


@app.route("/api/rem/cfg", methods=["GET", "POST"])
def rem_cfg():
    """Настройки напоминаний о пиках (хранятся на сервере, слать будет шедулер)."""
    if not ok_key(request):
        return jsonify({"status": "error", "message": "Ключ неверный"}), 401
    c = conn()
    if request.method == "GET":
        user = (request.args.get("user") or "").strip()
        if not user:
            c.close()
            return jsonify({"status": "error", "message": "user обязателен"}), 400
        row = c.execute("SELECT cfg FROM rem WHERE user=?", (user,)).fetchone()
        cfg = {}
        if row:
            try:
                cfg = json.loads(row[0]) if isinstance(row[0], str) else (row[0] or {})
            except Exception:
                cfg = {}
        c.close()
        return jsonify({"status": "ok", "cfg": {"on": bool(cfg.get("on")), "times": cfg.get("times") or []}})
    d = request.get_json(silent=True) or {}
    user = str(d.get("user") or "").strip()
    if not user:
        c.close()
        return jsonify({"status": "error", "message": "user обязателен"}), 400
    times = []
    for x in (d.get("times") or []):
        s = str(x).strip()
        m = re.match(r"^(\d{1,2}):(\d{2})$", s)
        if m:
            times.append("%02d:%s" % (int(m.group(1)) % 24, m.group(2)))
    times = sorted(set(times))[:6]
    cfg = {"on": bool(d.get("on")), "times": times, "tz": int(d.get("tz") or 0)}
    row = c.execute("SELECT sent FROM rem WHERE user=?", (user,)).fetchone()
    sent = row[0] if row else "{}"
    cj = json.dumps(cfg, ensure_ascii=False)
    c.execute(
        "INSERT INTO rem(user,cfg,sent) VALUES(?,?,?) "
        "ON CONFLICT(user) DO UPDATE SET cfg=?",
        (user, cj, sent, cj),
    )
    c.commit()
    c.close()
    return jsonify({"status": "ok", "cfg": {"on": cfg["on"], "times": times}})


def rem_tick():
    """Проверяет настройки напоминаний и шлёт Telegram-сообщение, если пора."""
    if not TG_TOKEN or not TG_CHAT:
        return
    utc = datetime.datetime.utcnow()
    c = conn()
    rows = c.execute("SELECT user, cfg, sent FROM rem").fetchall()
    dirty = False
    for user, cfgs, sents in rows:
        try:
            cfg = json.loads(cfgs) if isinstance(cfgs, str) else (cfgs or {})
        except Exception:
            cfg = {}
        if not cfg.get("on"):
            continue
        try:
            sent = json.loads(sents) if isinstance(sents, str) else (sents or {})
        except Exception:
            sent = {}
        tz = int(cfg.get("tz") or 0)
        local = utc - datetime.timedelta(minutes=tz)
        if local.weekday() >= 5:
            continue  # суббота/воскресенье — не напоминать
        hhmm = local.strftime("%H:%M")
        today = local.strftime("%Y-%m-%d")
        if hhmm not in (cfg.get("times") or []):
            continue
        if hhmm in (sent.get(today) or []):
            continue
        has_shift = False
        try:
            row = c.execute("SELECT payload FROM cells WHERE user=? AND section='work'", (user,)).fetchone()
            if row:
                work = json.loads(row[0]) if isinstance(row[0], str) else (row[0] or [])
                for w in (work if isinstance(work, list) else []):
                    if w.get("kind") == "shift" and str(w.get("date", "")) == today:
                        peaks = 0
                        for v in (w.get("ops") or {}).values():
                            try:
                                peaks += v
                            except Exception:
                                pass
                        if not w.get("done") and peaks == 0:
                            has_shift = True
                            break
        except Exception:
            pass
        if not has_shift:
            continue
        try:
            requests.post(
                "https://api.telegram.org/bot%s/sendMessage" % TG_TOKEN,
                json={"chat_id": TG_CHAT, "text": "⏰ Не забудь внести пики за сегодня! Открой «Работу» в трекере и отметь операции."},
                timeout=6,
            )
        except Exception:
            pass
        sent.setdefault(today, []).append(hhmm)
        if len(sent) > 14:
            for k in sorted(sent.keys())[:-14]:
                del sent[k]
        c.execute("UPDATE rem SET sent=? WHERE user=?", (json.dumps(sent, ensure_ascii=False), user))
        dirty = True
    if dirty:
        c.commit()
    c.close()


def _rem_loop():
    while True:
        try:
            rem_tick()
        except Exception:
            pass
        time.sleep(20)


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


def build_context(user):
    """Собирает сводку данных пользователя из ячеек разделов."""
    out = []
    try:
        c = conn()
        health = _cell(c, user, "health")
        work = _cell(c, user, "work")
        finance = _cell(c, user, "finance")
        legacy = None
        if health is None and work is None and finance is None:
            row = c.execute("SELECT payload FROM syncs WHERE user=?", (user,)).fetchone()
            if row:
                try:
                    legacy = json.loads(row[0]) if isinstance(row[0], str) else row[0]
                except Exception:
                    legacy = None
        c.close()
        if isinstance(health, str):
            health = None
        if health is None and isinstance(legacy, dict):
            health = {
                "exercises": legacy.get("exercises"),
                "workouts": legacy.get("workouts"),
                "settings": legacy.get("settings"),
            }
        if work is None and isinstance(legacy, dict) and legacy.get("work"):
            work = legacy.get("work")
        if isinstance(health, dict):
            st = health.get("settings") or {}
            if st:
                out.append("Единицы: %s. Цель: %s тренировок в неделю." % (
                    st.get("unit", "кг"), st.get("goal", "-")))
            exs = health.get("exercises") or []
            ex_names = [str(e.get("name", "")) for e in exs if e.get("name")][:60]
            if ex_names:
                out.append("Библиотека упражнений: " + ", ".join(ex_names) + ".")
            wos = health.get("workouts") or []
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
        if isinstance(work, str):
            work = None
        if work:
            work = sorted(work, key=lambda x: str(x.get("date", "")))
            month = datetime.date.today().strftime("%Y-%m")
            ms = [x for x in work if str(x.get("date", "")).startswith(month)]
            out.append("Работа — смены и операции (записей всего %s, за текущий месяц %s):" % (
                len(work), len(ms)))
            for x in work[-15:]:
                ops = x.get("ops") or {}
                opt = ", ".join("%s×%s" % (k, v) for k, v in list(ops.items())[:8])
                out.append("- %s %s: часы=%s, сумма=%s₽%s%s" % (
                    x.get("date", ""), _work_kind_label(x.get("kind", "")),
                    x.get("hours", 0), _money(x.get("amount", 0)),
                    (", операций: " + opt) if opt else "",
                    (" — " + str(x.get("note", ""))[:120]) if x.get("note") else ""))
        if isinstance(finance, str):
            finance = None
        if finance:
            finance = sorted(finance, key=lambda x: str(x.get("date", "")))
            total = sum(float(x.get("amount", 0) or 0) for x in finance)
            month = datetime.date.today().strftime("%Y-%m")
            mtotal = sum(float(x.get("amount", 0) or 0) for x in finance
                         if str(x.get("date", "")).startswith(month))
            out.append("Зарплаты и доходы: всего %s₽, за текущий месяц %s₽, всего выплат %s." % (
                _money(total), _money(mtotal), len(finance)))
            for x in finance[-10:]:
                out.append("- %s: %s₽ (%s)" % (
                    x.get("date", ""), _money(x.get("amount", 0)),
                    str(x.get("note", "") or "выплата")))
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
    content = None
    last_err = ""
    for attempt in range(4):
        try:
            r = requests.post(
                AI_BASE.rstrip("/") + "/chat/completions",
                headers={"Authorization": "Bearer " + AI_KEY, "Content-Type": "application/json"},
                json={"model": model, "messages": messages, "temperature": 0.1, "max_tokens": 2500},
                timeout=90,
            )
        except Exception as e:
            last_err = "Нет связи с нейросетью: %s" % e
        else:
            if r.status_code == 200:
                try:
                    content = r.json()["choices"][0]["message"]["content"]
                except Exception:
                    last_err = "Некорректный ответ нейросети"
            else:
                last_err = "Нейросеть ответила ошибкой %s" % r.status_code
        if content is not None:
            break
        if attempt < 3:
            time.sleep(6 if r.status_code == 429 else 1.5)
    if content is None:
        return jsonify({"status": "error", "message": last_err or "Неизвестная ошибка"}), 502
    reply, actions, remember = parse_ai(content)
    save_facts(user, remember)
    return jsonify({"status": "ok", "reply": reply, "actions": actions})


if __name__ == "__main__":
    threading.Thread(target=_rem_loop, daemon=True).start()
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 8000)))
