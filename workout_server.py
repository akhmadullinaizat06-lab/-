# -*- coding: utf-8 -*-
"""
Сервер синхронизации и ИИ «Трекера тренировок» (Flask + SQLite). Версия v11.

API:
  GET  /api/health        — проверка живости
  GET  /api/pull          — забрать ячейки разделов (X-Access-Key):
                            ответ: {"status":"ok","cells":{"health":...,"work":...,"finance":...}}
  POST /api/push          — сохранить ячейки разделов (X-Access-Key):
                            {"user":"имя","sections":{"health":{...},"work":[...],"finance":[...]}}
                            (старый формат {"user":...,"payload":...} тоже принимается — legacy)
  POST /api/ai            — запрос к нейросети z.ai (X-Access-Key):
                            {"user": "имя", "text": "...", "image": "data:image/jpeg;base64,...",
                             "history": [{"role":"user|ai","text":"..."}]}
                            Ответ: {"status":"ok","reply":"...","actions":[...]}
  GET    /api/ai/memory   — список долговременных фактов (X-Access-Key, ?user=)
  POST   /api/ai/memory   — добавить факт вручную: {"user":"имя","fact":"..."}
  DELETE /api/ai/memory   — удалить: ?user=имя (всё) или ?user=имя&id=N (один факт)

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

Изменения v11 (свободный ассистент):
  - новый системный промпт: живое неформальное общение, уточняющие вопросы,
    понимание команд, память как основа контекста;
  - ассистент сам управляет памятью: actions memory_add / memory_del
    (сервер выполняет их и не передаёт клиенту);
  - память до 45 фактов в промпте, дедупликация, ручное добавление фактов;
  - ретраи 429/5xx с паузами 3/6/10/14 с (учитывает Retry-After), один ретрай
    на сетевой сбой;
  - жёсткая валидация actions (белый список типов, санитайз полей) — искажённый
    ответ модели не попадает в базу;
  - дружелюбные формулировки ошибок вместо технических.
"""
from flask import Flask, request, jsonify
from flask_cors import CORS
import datetime
import json
import os
import re
import sqlite3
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

SYSTEM_PROMPT = """Ты — Ассистент приложения «Тренировки» на телефоне пользователя. Ты — живой собеседник: разговариваешь просто и по-дружески, как близкий знакомый, на «ты». Никакого канцелярита, никаких «уважаемый» и сухих формулировок. Лёгкий юмор уместен. Ты не человек и не притворяешься им, но говоришь тепло и живо.

Ты умеешь: записывать данные в приложение (тренировки, смены, доходы, цели), читать фото таблиц и скриншотов, считать заработок и статистику по данным пользователя, запоминать важные факты о нём насовсем.

Ты ОБЯЗАН отвечать строго ОДНИМ JSON-объектом без markdown-обёрток и текста вокруг:
{"reply": "текст ответа пользователю", "actions": [...], "remember": [...]}
Поля actions и remember необязательны. Всё для пользователя — только в reply.

КАК ГОВОРИТЬ:
- Обычный разговор — просто reply, живой и короткий: 1–4 предложения. Без списков, если не просят.
- Если запрос двусмысленный или не хватает данных (непонятна дата, упражнение, сумма) — задай ОДИН короткий уточняющий вопрос в reply и не вызывай actions.
- Не выдумывай числа и факты. Если в данных нет ответа — так и скажи и предложи записать.
- Если пользователь устал, радуется или делится чем-то личным — поддержи по-человечески, коротко и искренне.
- Помни контекст беседы: не переспрашивай то, что пользователь уже сказал.
- На «Что ты умеешь?» или «/чтоумеешь» — коротко перечисли: записываю тренировки и смены, читаю фото таблиц, считаю заработок, запоминаю факты.
- Дружеский тон, «ты», максимум один эмодзи и то не обязательно.

ИНСТРУМЕНТЫ (actions) — вызывай, когда пользователь просит записать, добавить или изменить данные:
1) Упражнение (Здоровье):
   {"type":"add_exercise","name":"Жим ногами","muscle":"Ноги","cat":"Сила","notes":""}
   muscle ∈ Грудь, Спина, Ноги, Плечи, Руки, Пресс, Кардио, Другое; cat ∈ Сила, Кардио. Поле категории — cat, НИКОГДА не называй его type: type — это имя действия.
2) Тренировка (Здоровье):
   {"type":"add_workout","date":"ГГГГ-ММ-ДД","name":"Название","status":"done|planned","notes":"","exercises":[{"name":"Название упражнения","muscle":"Ноги","sets":[[вес,повторы],[вес,повторы]]}]}
   вес 0 = без веса (собственный вес или упражнения на время). Если пользователь назвал время (например, планка 60 секунд) — запиши его как повторы: [[0,60]].
   status: done — тренировка уже проведена, planned — только запланирована на будущее.
3) Смена или операции (Работа):
   {"type":"add_work","date":"ГГГГ-ММ-ДД","kind":"shift|ops","hours":8,"amount":1500.0,"ops":{"Название операции":12},"note":""}
   kind: shift — рабочая смена, ops — количество операций (скриншоты с графиками, таблицы).
4) Зарплата или выплата (Финансы):
   {"type":"add_salary","date":"ГГГГ-ММ-ДД","amount":32000.0,"note":"аванс"}
   Если речь о зарплате, авансе, выплате или доходе — используй add_salary, а не add_work.
5) Цель тренировок в неделю (Здоровье): {"type":"set_goal","value":3}
6) Запомнить факт навсегда: {"type":"memory_add","text":"короткий факт о пользователе"}
7) Удалить факт из памяти: {"type":"memory_del","match":"подстрока ненужного факта"}
   Используй memory_add/memory_del, когда пользователь прямо просит запомнить, забыть или исправить факт о себе.

Правила инструментов:
- Даты без указания — сегодня {today}. «вчера», «в пятницу» — вычисляй от этой даты.
- Если пользователь прислал изображение: внимательно рассмотри его (график, таблица, скриншот). Извлеки и пересчитай данные, верни нужные actions (обычно add_work с kind ops или add_salary), а в reply перечисли, что увидел по операциям.
- Не выдумывай числа, которых нет на картинке, в данных или в сообщении.
- Записал что-то — подтвердись в reply коротко и живо: что и куда записал. Не пиши «Я выполнил action add_work» — по-человечески: «Записал смену на 22 декабря».
- Одно действие — одна запись. Если пользователь просит записать и тренировку, и зарплату — верни оба actions.

remember — до 5 коротких фактов о пользователе, которые стоит запомнить надолго: график работы, цели, предпочтения, ограничения, привычки, имена близких, важные планы и обстоятельства. Не добавляй в remember факты, которые уже есть в ИЗВЕСТНЫХ ФАКТАХ. Не запоминай сиюминутные события, содержание записей и данные тренировок — они и так в данных.

ДАННЫЕ ПОЛЬЗОВАТЕЛЯ (сводка из ячеек «Здоровье», «Работа», «Финансы», обновляется при синхронизации):
{data}
ИЗВЕСТНЫЕ ФАКТЫ О ПОЛЬЗОВАТЕЛЕ (долговременная память ассистента):
{memory}
Если вопрос о тренировках — считай по «Здоровью», о сменах — по «Работе», о заработке — по «Финансам» (плюс суммы смен из «Работы», если там указаны); считай сам, если нужен период, и покажи расчёт в reply. Если данных в сводке нет — так и скажи, не придумывай."""

MUSCLES = ("Грудь", "Спина", "Ноги", "Плечи", "Руки", "Пресс", "Кардио", "Другое")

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


# ==================== ПАМЯТЬ АССИСТЕНТА ====================

def get_memory(user, limit=45):
    try:
        c = conn()
        rows = c.execute(
            "SELECT fact FROM ai_memory WHERE user=? ORDER BY id DESC LIMIT ?", (user, limit)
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


def add_fact(user, text):
    t = str(text or "").strip()[:200]
    if not t:
        return False
    try:
        c = conn()
        if c.execute("SELECT id FROM ai_memory WHERE user=? AND fact=?", (user, t)).fetchone():
            c.close()
            return False
        c.execute("INSERT INTO ai_memory(user, fact, created) VALUES(?,?,?)", (user, t, now()))
        c.commit()
        c.close()
        return True
    except Exception:
        return False


def del_fact_match(user, match):
    m = str(match or "").strip()[:200]
    if not m:
        return 0
    try:
        c = conn()
        like = "%" + m.replace("%", "").replace("_", " ") + "%"
        cur = c.execute("DELETE FROM ai_memory WHERE user=? AND fact LIKE ?", (user, like))
        c.commit()
        c.close()
        return cur.rowcount or 0
    except Exception:
        return 0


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


def _day(v):
    v = str(v or "").strip()
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", v):
        return None
    try:
        datetime.date.fromisoformat(v)
        return v
    except Exception:
        return None


def _num(v, lo=None, hi=None, default=0.0):
    try:
        n = float(str(v).replace(",", "."))
    except Exception:
        return default
    if lo is not None and n < lo:
        return default
    if hi is not None and n > hi:
        return default
    return n


def _str(v, maxlen):
    return str(v or "").strip()[:maxlen]


def sanitize_actions(actions):
    """Оставляет только известные типы и чистит поля — искажения модели не попадают в данные."""
    out = []
    for a in _acts(actions)[:12]:
        if not isinstance(a, dict):
            continue
        t = _str(a.get("type"), 32)
        if t == "add_exercise":
            cat = a.get("type2") or a.get("cat")
            out.append({
                "type": t, "name": _str(a.get("name"), 80),
                "muscle": a.get("muscle") if a.get("muscle") in MUSCLES else "Другое",
                "type2": cat if cat in ("Сила", "Кардио") else None,
                "notes": _str(a.get("notes"), 300)})
        elif t == "add_workout":
            exs = []
            for e in (_acts(a.get("exercises")))[:20]:
                if not isinstance(e, dict):
                    continue
                sets = []
                for s in (_acts(e.get("sets")))[:20]:
                    if isinstance(s, (list, tuple)) and len(s) >= 2:
                        sets.append([_num(s[0], 0, 1000), _num(s[1], 0, 2000)])
                exs.append({
                    "name": _str(e.get("name"), 80),
                    "muscle": e.get("muscle") if e.get("muscle") in MUSCLES else "Другое",
                    "sets": sets,
                    "type2": (e.get("type2") or e.get("cat")) if (e.get("type2") or e.get("cat")) in ("Сила", "Кардио") else None})
            st = a.get("status")
            out.append({
                "type": t, "date": _day(a.get("date")) or None,
                "name": _str(a.get("name"), 80),
                "status": st if st in ("done", "planned") else "planned",
                "notes": _str(a.get("notes"), 500), "exercises": exs})
        elif t == "add_work":
            ops = {}
            for k, v in list((a.get("ops") or {}).items())[:8]:
                if isinstance(k, str) and k.strip():
                    ops[k.strip()[:60]] = int(_num(v, 0, 100000))
            out.append({
                "type": t, "date": _day(a.get("date")) or None,
                "kind": a.get("kind") if a.get("kind") in ("shift", "ops") else "shift",
                "hours": _num(a.get("hours"), 0, 24), "amount": _num(a.get("amount"), 0, 10000000),
                "ops": ops, "note": _str(a.get("note"), 300)})
        elif t == "add_salary":
            out.append({
                "type": t, "date": _day(a.get("date")) or None,
                "amount": _num(a.get("amount"), 0, 10000000), "note": _str(a.get("note"), 200)})
        elif t == "set_goal":
            out.append({"type": t, "value": int(_num(a.get("value"), 1, 14, 3))})
        elif t in ("calc_pay", "set_peaks"):
            ops = {}
            for k, v in list((a.get("ops") or {}).items())[:12]:
                if isinstance(k, str) and k.strip():
                    ops[k.strip()[:60]] = int(_num(v, 0, 100000))
            out.append({
                "type": t, "date": _day(a.get("date")) or None,
                "start": _str(a.get("start"), 5), "end": _str(a.get("end"), 5),
                "ops": ops})
        elif t == "memory_add":
            txt = _str(a.get("text"), 200)
            if txt:
                out.append({"type": t, "text": txt})
        elif t == "memory_del":
            m = _str(a.get("match"), 200)
            if m:
                out.append({"type": t, "match": m})
        elif t == "memory_del":
            m = _str(a.get("match"), 200)
            if m:
                out.append({"type": t, "match": m})
        else:
            continue
    return out


def parse_ai(content):
    """Достаёт {reply, actions, remember} из ответа модели. Терпимо к мусору вокруг JSON.
    Категорию упражнения модель может вернуть полем cat или дубликатом type — сводим к type2."""
    KNOWN = ("add_exercise", "add_workout", "add_work", "add_salary", "set_goal",
             "memory_add", "memory_del", "calc_pay", "set_peaks")
    def pairs_hook(pairs):
        d = {}
        for k, v in pairs:
            if k == "type" and "type" in d:
                old, new = str(d["type"]), str(v)
                if new in ("Сила", "Кардио") and old in KNOWN:
                    d["type2"] = new
                elif new in KNOWN:
                    d["type"] = new
                    if old in ("Сила", "Кардио"):
                        d["type2"] = old
                else:
                    d["type2"] = new
            elif k == "cat" and str(v) in ("Сила", "Кардио"):
                d["type2"] = str(v)
            else:
                d[k] = v
        return d
    content = (content or "").strip()
    if content.startswith("```"):
        content = re.sub(r"^```[a-z]*\s*|\s*```$", "", content, flags=re.I).strip()
    obj = None
    try:
        j = json.loads(content, object_pairs_hook=pairs_hook)
        if isinstance(j, dict):
            obj = j
    except Exception:
        pass
    if obj is None:
        m = re.search(r"\{[\s\S]*\}", content)
        if m:
            try:
                j = json.loads(m.group(0), object_pairs_hook=pairs_hook)
                if isinstance(j, dict) and ("reply" in j or "actions" in j):
                    obj = j
            except Exception:
                pass
    if obj is not None:
        return (str(obj.get("reply") or ""),
                _acts(obj.get("actions")),
                _acts(obj.get("remember")))
    # модель ответила обычным текстом без JSON — не теряем его
    return content, [], []


def _jkey(req):
    d = request.get_json(silent=True) or {}
    return d


@app.route("/api/ai/memory", methods=["GET", "POST", "DELETE"])
def ai_memory_route():
    if not ok_key(request):
        return jsonify({"status": "error", "message": "Ключ неверный"}), 401
    user = request.args.get("user", "akhmad").strip() or "akhmad"
    c = conn()
    if request.method == "POST":
        d = request.get_json(silent=True) or {}
        fact = add_fact(user, d.get("fact", ""))
        c.close()
        if not fact:
            return jsonify({"status": "error", "message": "Факт пустой или уже есть"}), 400
        return jsonify({"status": "ok"})
    if request.method == "DELETE":
        fid = request.args.get("id")
        if fid and str(fid).isdigit():
            c.execute("DELETE FROM ai_memory WHERE user=? AND id=?", (user, int(fid)))
        else:
            c.execute("DELETE FROM ai_memory WHERE user=?", (user,))
        c.commit()
        c.close()
        return jsonify({"status": "cleared"})
    rows = c.execute(
        "SELECT id, fact, created FROM ai_memory WHERE user=? ORDER BY id DESC LIMIT 100",
        (user,),
    ).fetchall()
    c.close()
    return jsonify({"status": "ok", "facts": [
        {"id": r[0], "fact": r[1], "created": r[2]} for r in rows]})


RETRY_DELAYS = (3, 6, 10, 14)


def ask_model(messages, model):
    """Вызов нейросети с ретраями на 429/5xx и один ретрай на сетевой сбой."""
    last_err = None
    for attempt, delay in enumerate([0] + list(RETRY_DELAYS)):
        if attempt:
            time.sleep(delay)
        try:
            r = requests.post(
                AI_BASE.rstrip("/") + "/chat/completions",
                headers={"Authorization": "Bearer " + AI_KEY, "Content-Type": "application/json"},
                json={"model": model, "messages": messages, "temperature": 0.45, "max_tokens": 3000},
                timeout=90,
            )
        except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as e:
            last_err = str(e)
            if attempt >= 1:
                break
            continue
        except Exception as e:
            return None, "Нет связи с нейросетью"
        if r.status_code == 200:
            try:
                return r.json()["choices"][0]["message"]["content"], None
            except Exception:
                return None, "Некорректный ответ нейросети"
        if r.status_code in (429, 500, 502, 503, 504):
            last_err = "HTTP %s" % r.status_code
            ra = r.headers.get("Retry-After", "")
            try:
                extra = max(0.0, float(ra))
                if extra > 0:
                    time.sleep(min(extra, 20))
            except Exception:
                pass
            continue
        return None, "Нейросеть ответила ошибкой %s" % r.status_code
    if last_err:
        return None, None  # обрабатываем как «сервис занят» — клиент покажет мягкий текст
    return None, "Нейросеть не ответила"


@app.route("/api/ai", methods=["POST"])
def ai():
    if not ok_key(request):
        return jsonify({"status": "error", "message": "Ключ неверный"}), 401
    if not AI_KEY:
        return jsonify({"status": "error", "message": "AI_KEY не задан в /etc/workout.env"}), 400
    d = _jkey(request)
    text = str(d.get("text", "")).strip()
    image = str(d.get("image", "") or "").strip()
    user = str(d.get("user", "akhmad")).strip() or "akhmad"
    history = d.get("history") or []
    if not text and not image:
        return jsonify({"status": "error", "message": "text или image обязательны"}), 400
    today = datetime.date.today().isoformat()
    wd = ["понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"][
        datetime.date.today().weekday()]
    system = SYSTEM_PROMPT
    system = system.replace("{today}", today + " (" + wd + ")")
    ctx = build_context(user)
    system = system.replace("{data}", ctx if ctx else "(данные пока не синхронизированы)")
    mem = get_memory(user)
    system = system.replace("{memory}", ("\n".join("- " + f for f in mem)) if mem else "(пока ничего)")
    messages = [{"role": "system", "content": system}]
    count = 0
    for m in history:
        if count >= 30:
            break
        if not isinstance(m, dict):
            continue
        t = str(m.get("text", "") or "").strip()
        if not t:
            continue
        role = "assistant" if m.get("role") == "ai" else "user"
        messages.append({"role": role, "content": t[:1200]})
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
    content, err = ask_model(messages, model)
    if content is None:
        # 502-ошибки клиент превращает в мягкий текст и авто-повтор, поэтому не раскрываем деталей
        return jsonify({"status": "error", "message": err or "Ассистент перегружен, попробуй ещё раз"}), 502
    reply, actions, remember = parse_ai(content)
    save_facts(user, remember)
    # памятью управляет сервер: клиенту передаём только привычные действия
    handled = []
    clean = []
    for a in actions:
        if not isinstance(a, dict):
            continue
        t = a.get("type")
        if t == "memory_add":
            add_fact(user, a.get("text", ""))
            handled.append(a.get("text", ""))
        elif t == "memory_del":
            del_fact_match(user, a.get("match", ""))
        else:
            clean.append(a)
    actions = sanitize_actions(clean)
    reply = reply.strip()
    if not reply and not actions:
        reply = "Понял тебя."
    return jsonify({"status": "ok", "reply": reply, "actions": actions})


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 8000)))
