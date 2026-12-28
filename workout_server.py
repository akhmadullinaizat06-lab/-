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
  POST /api/ai            — запрос к нейросети (GigaChat, фолбэк z.ai) (X-Access-Key):
                            {"user": "имя", "text": "...", "image": "data:image/jpeg;base64,...",
                             "history": [{"role":"user|ai","text":"..."}]}
                            Ответ: {"status":"ok","reply":"...","actions":[...],"provider":"gigachat|z.ai"}
  GET  /api/ai/memory     — список долговременных фактов (X-Access-Key, ?user=)
  DELETE /api/ai/memory?user=имя — очистить память ассистента

Переменные окружения (файл /etc/workout.env):
  ACCESS_KEY  — секретный ключ доступа
  TG_TOKEN    — токен Telegram-бота (необязательно)
  TG_CHAT     — твой Telegram ID (необязательно)
  WDB         — путь к базе (по умолчанию ./workouts.db)
  PORT        — порт (по умолчанию 8000)
  GIGA_AUTH_KEY — ключ авторизации GigaChat (Base64 из ЛК developers.sber.ru) — ОСНОВНОЙ провайдер
                  (Freemium для физлиц: 365 млн токенов на 12 месяцев)
  GIGA_SCOPE    — scope доступа (по умолчанию GIGACHAT_API_PERS)
  GIGA_OAUTH_URL — адрес OAuth (по умолчанию https://ngw.devices.sberbank.ru:9443/api/v2/oauth)
  GIGA_API_BASE — базовый адрес API (по умолчанию https://api.giga.chat/v1)
  GIGA_MODEL_TEXT — текстовая модель (по умолчанию GigaChat-2-Pro)
  GIGA_MODEL_V  — модель для картинок (по умолчанию GigaChat-2-Pro; Pro/Max видят изображения)
  GIGA_CA_BUNDLE — путь к сертификатам НУЦ Минцифры (опционально; без него — SSL-фолбэк)
  AI_KEY      — ключ API z.ai (фолбэк, если GigaChat недоступен)
  AI_BASE     — базовый URL API z.ai (по умолчанию https://api.z.ai/api/paas/v4)
  AI_MODEL    — текстовая модель z.ai (по умолчанию glm-4.7-flash)
  AI_MODEL_V  — модель z.ai для картинок (по умолчанию glm-4.6v-flash)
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
import uuid
import requests

ACCESS_KEY = os.environ.get("ACCESS_KEY", "")
TG_TOKEN = os.environ.get("TG_TOKEN", "")
TG_CHAT = os.environ.get("TG_CHAT", "")
DB_PATH = os.environ.get("WDB", "workouts.db")

AI_KEY = os.environ.get("AI_KEY", "")
AI_BASE = os.environ.get("AI_BASE", "https://api.z.ai/api/paas/v4")
AI_MODEL = os.environ.get("AI_MODEL", "glm-4.7-flash")
AI_MODEL_V = os.environ.get("AI_MODEL_V", "glm-4.6v-flash")

# --- GigaChat (Сбер) — основной провайдер; z.ai — автоматический фолбэк ---
GIGA_AUTH_KEY = os.environ.get("GIGA_AUTH_KEY", "")
GIGA_SCOPE = os.environ.get("GIGA_SCOPE", "GIGACHAT_API_PERS")
GIGA_OAUTH_URL = os.environ.get("GIGA_OAUTH_URL", "https://ngw.devices.sberbank.ru:9443/api/v2/oauth")
GIGA_API_BASE = os.environ.get("GIGA_API_BASE", "https://api.giga.chat/v1")
GIGA_MODEL_TEXT = os.environ.get("GIGA_MODEL_TEXT", "GigaChat-2-Pro")
GIGA_MODEL_V = os.environ.get("GIGA_MODEL_V", "GigaChat-2-Pro")
GIGA_CA = os.environ.get("GIGA_CA_BUNDLE", "")

SYSTEM_PROMPT = """Ты — встроенный ассистент приложения «Тренировки» на телефоне пользователя. Отвечай на русском, кратко, живо и по-дружески.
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
3) Смена или операции (Работа):
   {"type":"add_work","date":"ГГГГ-ММ-ДД","kind":"shift|ops","hours":8,"amount":1500.0,"ops":{"Название операции":12},"note":""}
   kind: shift — рабочая смена, ops — количество операций (скриншоты с графиками, таблицы).
4) Зарплата или выплата (Финансы):
   {"type":"add_salary","date":"ГГГГ-ММ-ДД","amount":32000.0,"note":"аванс"}
   Если речь о зарплате, авансе, выплате или доходе — используй add_salary, а не add_work.
5) Цель тренировок в неделю (Здоровье): {"type":"set_goal","value":3}
Правила:
- Даты без указания — сегодня {today}.
- Если пользователь прислал изображение: внимательно рассмотри его (график, таблица, скриншот). Извлеки и пересчитай данные, верни нужные actions (обычно add_work с kind ops или add_salary), а в reply перечисли, что ты увидел по операциям.
- Не выдумывай числа, которых нет на картинке, в данных или в сообщении. Если данных мало — задай уточняющий вопрос в reply и не добавляй actions.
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
    return jsonify({
        "status": "ok",
        "time": now(),
        "ai": bool(AI_KEY or GIGA_AUTH_KEY),
        "providers": {"gigachat": bool(GIGA_AUTH_KEY), "zai": bool(AI_KEY)},
    })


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


# ---------------------------------------------------------------------------
# GigaChat (Сбер): OAuth-токен на 30 минут, chat/completions, картинки через /files
# ---------------------------------------------------------------------------
_GIGA = {"tok": "", "exp": 0.0}
_GIGA_LOCK = threading.Lock()


def _giga_verify():
    return GIGA_CA if GIGA_CA else True


def _giga_post(url, **kw):
    """POST с фолбэком verify=False при SSL-ошибке (цепочка НУЦ Минцифры)."""
    try:
        return requests.post(url, verify=_giga_verify(), **kw)
    except requests.exceptions.SSLError:
        return requests.post(url, verify=False, **kw)


def _giga_refresh():
    with _GIGA_LOCK:
        _GIGA["tok"] = ""
        _GIGA["exp"] = 0.0


def _giga_token():
    """Токен доступа с кэшем; обновление за 3 минуты до истечения."""
    with _GIGA_LOCK:
        if _GIGA["tok"] and time.time() < _GIGA["exp"] - 180:
            return _GIGA["tok"]
        last_err = ""
        for attempt in range(3):
            try:
                r = _giga_post(
                    GIGA_OAUTH_URL,
                    headers={
                        "RqUID": str(uuid.uuid4()),
                        "Authorization": "Basic " + GIGA_AUTH_KEY,
                        "Accept": "application/json",
                    },
                    data={"scope": GIGA_SCOPE},
                    timeout=15,
                )
                if r.status_code == 200:
                    j = r.json()
                    tok = str(j.get("access_token", ""))
                    exp = float(j.get("expires_at", 0) or 0)
                    if exp and exp < 10 ** 12:
                        exp *= 1000.0
                    if tok:
                        _GIGA["tok"] = tok
                        _GIGA["exp"] = exp / 1000.0 if exp else time.time() + 1500
                        return tok
                    last_err = "в ответе нет access_token"
                elif r.status_code in (401, 403):
                    raise RuntimeError(
                        "ключ отклонён (HTTP %s) — проверь GIGA_AUTH_KEY и scope" % r.status_code
                    )
                else:
                    last_err = "HTTP %s" % r.status_code
            except RuntimeError:
                raise
            except Exception as e:
                last_err = str(e)[:150]
            time.sleep(2 * (attempt + 1))
        raise RuntimeError("не удалось получить токен: %s" % last_err)


def _giga_upload(data_uri):
    """Загрузка изображения: data:image/...;base64,XXX -> file id для attachments."""
    m = re.match(r"^data:([\w/+.-]+);base64,(.+)$", data_uri, re.S)
    if not m:
        raise RuntimeError("картинка должна быть в формате data:image/...;base64,...")
    mime = m.group(1)
    if "/" not in mime:
        mime = "image/jpeg"
    ext = (mime.split("/", 1)[1].split(";")[0] or "jpg")
    fname = "image." + ext
    b64 = m.group(2)
    urls = [GIGA_API_BASE.rstrip("/") + "/files"]
    alt = GIGA_API_BASE.rstrip("/")
    if alt.endswith("/v1"):
        urls.append(alt[: -len("/v1")] + "/v2/files")
    last_err = ""
    for url in urls:
        for attempt in range(2):
            try:
                r = _giga_post(
                    url,
                    headers={"Authorization": "Bearer " + _giga_token(), "Accept": "application/json"},
                    files={"file": (fname, b64, mime + "; charset=UTF-8")},
                    data={"filename": fname},
                    timeout=60,
                )
            except Exception as e:
                last_err = str(e)[:150]
                break
            if r.status_code in (200, 201):
                try:
                    fid = str((r.json() or {}).get("id", ""))
                except Exception:
                    fid = ""
                if fid:
                    return fid
                last_err = (r.text or "")[:150]
                break
            if r.status_code == 401:
                _giga_refresh()
                continue
            last_err = "HTTP %s: %s" % (r.status_code, (r.text or "")[:120])
            break
        else:
            continue
        if r.status_code not in (404,):
            break
    raise RuntimeError("не удалось загрузить изображение: %s" % last_err)


def giga_complete(messages, image):
    """Запрос к GigaChat. Для картинки — /files + attachments. Возвращает текст ответа."""
    tok = _giga_token()
    msgs = list(messages)
    model = GIGA_MODEL_TEXT
    if image:
        model = GIGA_MODEL_V
        fid = _giga_upload(image)
        out = []
        for m in msgs:
            mm = dict(m)
            if m is msgs[-1] and isinstance(m.get("content"), list):
                txt = ""
                for p in m["content"]:
                    if isinstance(p, dict) and p.get("type") == "text":
                        txt = str(p.get("text", ""))
                mm["content"] = txt or "Рассмотри изображение и извлеки данные."
                mm["attachments"] = [fid]
            out.append(mm)
        msgs = out
    body = {"model": model, "messages": msgs, "temperature": 0.2, "max_tokens": 2048}
    last_err = ""
    for attempt in range(3):
        try:
            r = _giga_post(
                GIGA_API_BASE.rstrip("/") + "/chat/completions",
                headers={"Authorization": "Bearer " + tok, "Accept": "application/json"},
                json=body,
                timeout=90,
            )
        except Exception as e:
            last_err = str(e)[:150]
            _giga_refresh()
            tok = _giga_token()
            continue
        if r.status_code == 200:
            try:
                return r.json()["choices"][0]["message"]["content"]
            except Exception:
                raise RuntimeError("некорректный ответ модели")
        if r.status_code in (401, 403):
            _giga_refresh()
            tok = _giga_token()
            continue
        if r.status_code in (429, 500, 502, 503, 504):
            last_err = "HTTP %s" % r.status_code
            time.sleep(2 + 2 * attempt)
            continue
        last_err = "HTTP %s: %s" % (r.status_code, (r.text or "")[:150])
        break
    raise RuntimeError(last_err or "GigaChat не ответил")


@app.route("/api/ai", methods=["POST"])
def ai():
    if not ok_key(request):
        return jsonify({"status": "error", "message": "Ключ неверный"}), 401
    if not (GIGA_AUTH_KEY or AI_KEY):
        return jsonify({"status": "error",
                        "message": "Нейросеть не настроена: задай GIGA_AUTH_KEY или AI_KEY в /etc/workout.env"}), 400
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
    if image:
        parts = [{"type": "image_url", "image_url": {"url": image}}]
        if text:
            parts.append({"type": "text", "text": text})
        messages.append({"role": "user", "content": parts})
    else:
        messages.append({"role": "user", "content": text[:4000]})

    # 1) GigaChat — основной провайдер
    giga_err = ""
    if GIGA_AUTH_KEY:
        try:
            content = giga_complete(messages, image)
            reply, actions, remember = parse_ai(content)
            save_facts(user, remember)
            return jsonify({"status": "ok", "reply": reply, "actions": actions, "provider": "gigachat"})
        except Exception as e:
            giga_err = "GigaChat не ответил (%s). " % str(e)[:150]
    # 2) z.ai — автоматический фолбэк
    if not AI_KEY:
        if giga_err:
            return jsonify({"status": "error",
                            "message": giga_err + "Фолбэк z.ai недоступен: задай AI_KEY в /etc/workout.env"}), 502
        return jsonify({"status": "error", "message": "AI_KEY не задан в /etc/workout.env"}), 400
    try:
        r = requests.post(
            AI_BASE.rstrip("/") + "/chat/completions",
            headers={"Authorization": "Bearer " + AI_KEY, "Content-Type": "application/json"},
            json={"model": AI_MODEL_V if image else AI_MODEL, "messages": messages,
                  "temperature": 0.2, "max_tokens": 2048},
            timeout=90,
        )
    except Exception as e:
        return jsonify({"status": "error",
                        "message": giga_err + "Нет связи с нейросетью: %s" % e}), 502
    if r.status_code != 200:
        return jsonify({"status": "error",
                        "message": giga_err + "Нейросеть ответила ошибкой %s" % r.status_code}), 502
    try:
        content = r.json()["choices"][0]["message"]["content"]
    except Exception:
        return jsonify({"status": "error", "message": giga_err + "Некорректный ответ нейросети"}), 502
    reply, actions, remember = parse_ai(content)
    save_facts(user, remember)
    return jsonify({"status": "ok", "reply": reply, "actions": actions, "provider": "z.ai"})


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 8000)))
