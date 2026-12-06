#!/usr/bin/env python3
"""OpenHands Telegram Gateway.

Один пользователь, один диалог на чат. Задача выполняется через
POST /events с run=true, ожидание — опросом execution_status,
ответ — agent_final_response. Состояние хранится в secrets/,
потому что ProtectSystem=strict делает остальные пути read-only.
"""
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request

TOKEN_PATH = "/srv/openhands-agent/secrets/telegram_bot_token"
ENV_PATH = "/srv/openhands-agent/secrets/.env"
STATE_PATH = "/srv/openhands-agent/secrets/telegram-gateway-state.json"

CANVAS_HOST = "10.89.0.2:18000"
WORKSPACE_DIR = "/projects"
AGENT_PROFILE = "f8d9c25a-7235-4809-b0ff-692416343ca1"
ALLOWED_UID = 587849523

POLL_TMO = 30
TG_READ_TMO = POLL_TMO + 15
CANVAS_TMO = 90
POLL_EVERY = 2
RUN_DEADLINE = 600
MAX_MSG = 4000

TAG_SOURCE_KEY = "source"
TAG_SOURCE_VAL = "telegram"
TAG_CHAT_KEY = "chat"

TERMINAL = ("finished", "error", "stuck")

TG_API = ""
CK = ""
STATE = {"last_update_id": 0, "conv_id": None, "inflight": None}


def log(msg):
    print(time.strftime("%H:%M:%S") + " " + msg, flush=True)


def load_secrets():
    global TG_API, CK
    with open(TOKEN_PATH) as f:
        token = f.read().strip()
    canvas_key = ""
    with open(ENV_PATH) as f:
        for line in f.read().splitlines():
            if "LOCAL_BACKEND_API_KEY" in line:
                canvas_key = line.split("=", 1)[1].strip()
                break
    TG_API = "https://api.telegram.org/bot" + token
    CK = canvas_key


# --- состояние -------------------------------------------------------------


def state_save():
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w") as f:
        json.dump(STATE, f)
        f.flush()
        os.fsync(f.fileno())
    os.chmod(tmp, 0o600)
    os.replace(tmp, STATE_PATH)


def state_load():
    try:
        with open(STATE_PATH) as f:
            loaded = json.load(f)
    except FileNotFoundError:
        return
    except Exception as e:
        log("STATE unreadable: " + str(e))
        return
    if not isinstance(loaded, dict):
        return
    try:
        STATE["last_update_id"] = int(loaded.get("last_update_id") or 0)
    except (TypeError, ValueError):
        STATE["last_update_id"] = 0
    STATE["conv_id"] = loaded.get("conv_id") or None
    inflight = loaded.get("inflight")
    STATE["inflight"] = inflight if isinstance(inflight, dict) else None


# --- транспорт -------------------------------------------------------------


def api(method, path, body=None):
    """Возвращает (status, data). status=0 — сеть или таймаут, результат неизвестен."""
    url = "http://" + CANVAS_HOST + path
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Authorization", "Bearer " + CK)
    req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=CANVAS_TMO) as r:
            raw = r.read().decode()
            return r.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as e:
        raw = ""
        try:
            raw = e.read().decode()
        except Exception:
            pass
        try:
            payload = json.loads(raw) if raw else None
        except Exception:
            payload = None
        log("Canvas HTTP " + str(e.code) + " " + method + " " + path)
        return e.code, payload
    except Exception as e:
        log("Canvas ERR: " + str(e))
        return 0, None


def tg(method, params=None):
    url = TG_API + "/" + method
    data = json.dumps(params).encode() if params else None
    req = urllib.request.Request(url, data=data, method="POST" if data else "GET")
    req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=TG_READ_TMO) as r:
            return json.loads(r.read())
    except Exception as e:
        log("TG ERR " + method + ": " + str(e))
        return None


def send(chat_id, text):
    ok = True
    for i in range(0, len(text), MAX_MSG):
        if not tg("sendMessage", {"chat_id": chat_id, "text": text[i:i + MAX_MSG]}):
            ok = False
    return ok


# --- диалог ----------------------------------------------------------------


def conversation_status(cid):
    st, data = api("GET", "/api/conversations/" + cid)
    if st == 404:
        return "missing"
    if st != 200 or not isinstance(data, dict):
        return None
    return data.get("execution_status")


def find_conversation(chat_id):
    cid = STATE.get("conv_id")
    if cid:
        if conversation_status(cid) == "missing":
            log("Stored conv " + cid[:20] + " gone")
            STATE["conv_id"] = None
            state_save()
        else:
            return cid

    page = ""
    for _ in range(5):
        path = "/api/conversations/search?limit=100&sort_order=CREATED_AT_DESC"
        if page:
            path += "&page_id=" + urllib.parse.quote(page, safe="")
        st, data = api("GET", path)
        if st != 200 or not isinstance(data, dict):
            break
        for item in data.get("items") or []:
            tags = item.get("tags") or {}
            if tags.get(TAG_SOURCE_KEY) != TAG_SOURCE_VAL:
                continue
            if tags.get(TAG_CHAT_KEY) != str(chat_id):
                continue
            cand = item.get("id")
            if not cand or conversation_status(cand) == "missing":
                continue
            STATE["conv_id"] = cand
            state_save()
            log("Reusing conv " + cand[:20] + "...")
            return cand
        page = data.get("next_page_id") or ""
        if not page:
            break
    return create_conversation(chat_id)


def create_conversation(chat_id):
    body = {
        "workspace": {"kind": "LocalWorkspace", "working_dir": WORKSPACE_DIR},
        "agent_profile_id": AGENT_PROFILE,
        "tags": {TAG_SOURCE_KEY: TAG_SOURCE_VAL, TAG_CHAT_KEY: str(chat_id)},
        "autotitle": False,
    }
    st, data = api("POST", "/api/conversations", body)
    cid = data.get("id") if isinstance(data, dict) else None
    if st != 201 or not cid:
        log("Create conv failed: status=" + str(st))
        return None
    STATE["conv_id"] = cid
    state_save()
    api("PATCH", "/api/conversations/" + cid, {"title": "Telegram " + str(chat_id)})
    log("New conv " + cid[:20] + "...")
    return cid


def events_count(cid):
    st, data = api("GET", "/api/conversations/" + cid + "/events/count")
    if st != 200:
        return None
    if isinstance(data, int):
        return data
    if isinstance(data, dict) and isinstance(data.get("count"), int):
        return data["count"]
    return None


def last_user_text(cid):
    path = ("/api/conversations/" + cid +
            "/events/search?source=user&sort_order=TIMESTAMP_DESC&limit=1")
    st, data = api("GET", path)
    if st != 200 or not isinstance(data, dict):
        return None
    items = data.get("items") or []
    if not items:
        return ""
    message = items[0].get("llm_message") or {}
    text = ""
    for part in message.get("content") or []:
        if isinstance(part, dict) and part.get("type") == "text":
            text += part.get("text") or ""
    return text


def task_already_sent(cid, inflight):
    """True/False, либо None если решить по серверу нельзя."""
    before = inflight.get("events_before")
    if before is None:
        # Отметка ставится перед первым POST, поэтому её отсутствие
        # означает, что событие точно не отправлялось.
        return False
    now = events_count(cid)
    if now is None:
        return None
    if now <= before:
        return False
    text = last_user_text(cid)
    if text is None:
        return None
    expected = (inflight.get("text") or "").strip()
    return text.strip() == expected


def send_task(cid, text):
    st, _ = api("POST", "/api/conversations/" + cid + "/events",
                {"role": "user",
                 "content": [{"type": "text", "text": text}],
                 "run": True})
    return st


def final_response(cid):
    st, data = api("GET", "/api/conversations/" + cid + "/agent_final_response")
    if st == 200 and isinstance(data, dict):
        text = (data.get("response") or "").strip()
        if text:
            return text
    return ""


# --- выполнение ------------------------------------------------------------


def resolve_inflight():
    """Продолжает незавершённую задачу. Никогда не отправляет её повторно."""
    inflight = STATE.get("inflight")
    if not inflight:
        return
    chat_id = inflight.get("chat_id")

    cid = inflight.get("conv_id")
    if not cid:
        cid = find_conversation(chat_id)
        if not cid:
            return
        inflight["conv_id"] = cid
        state_save()

    if inflight.get("phase") == "sending":
        sent = task_already_sent(cid, inflight)
        if sent is None:
            return
        if not sent:
            before = events_count(cid)
            if before is None:
                return
            if inflight.get("attempts", 0) >= 3:
                send(chat_id, "Не удалось передать задачу агенту. Пришлите её ещё раз.")
                log("GIVE UP update=" + str(inflight.get("update_id")))
                STATE["inflight"] = None
                state_save()
                return
            inflight["attempts"] = inflight.get("attempts", 0) + 1
            inflight["events_before"] = before
            inflight["started_at"] = time.time()
            state_save()
            status = send_task(cid, inflight.get("text") or "")
            if status not in (200, 201):
                log("Send task failed: status=" + str(status))
                return
        inflight["phase"] = "sent"
        inflight["text"] = None
        state_save()

    status = conversation_status(cid)

    if status == "missing":
        send(chat_id, "Диалог в Canvas был удалён. Пришлите задачу ещё раз.")
        STATE["inflight"] = None
        state_save()
        return

    if status == "waiting_for_confirmation":
        if not inflight.get("notified"):
            send(chat_id, "Задача ждёт подтверждения в Canvas. "
                          "Агент не подтверждает действия сам — откройте диалог "
                          "«Telegram " + str(chat_id) + "» и подтвердите.")
            inflight["notified"] = True
            state_save()
        return

    if status not in TERMINAL:
        if time.time() - (inflight.get("started_at") or 0) > RUN_DEADLINE:
            if not inflight.get("detached"):
                inflight["detached"] = True
                state_save()
                send(chat_id, "Задача ещё выполняется. Ответ придёт этим же "
                              "сообщением позже, либо смотрите Canvas.")
        return

    text = final_response(cid)
    if not text:
        text = ("Задача завершена (" + str(status) + "), текстового ответа нет. "
                "Результат — в Canvas, диалог «Telegram " + str(chat_id) + "».")
    if send(chat_id, text):
        log("REPLY " + str(len(text)) + "c status=" + str(status))
        STATE["inflight"] = None
        state_save()


def handle_update(update_id, msg):
    if update_id <= STATE.get("last_update_id", 0):
        return
    chat_id = msg["chat"]["id"]
    chat_type = msg["chat"]["type"]
    uid = (msg.get("from") or {}).get("id", 0)
    text = (msg.get("text") or "").strip()

    if uid != ALLOWED_UID:
        log("DENY uid=" + str(uid))
        send(chat_id, "Доступ запрещён.")
        STATE["last_update_id"] = update_id
        state_save()
        return
    if chat_type != "private":
        STATE["last_update_id"] = update_id
        state_save()
        return
    if not text:
        send(chat_id, "Пока поддерживается только текст.")
        STATE["last_update_id"] = update_id
        state_save()
        return

    if STATE.get("inflight"):
        send(chat_id, "Предыдущая задача ещё выполняется. Дождитесь ответа "
                      "или смотрите Canvas.")
        log("BUSY skip update=" + str(update_id))
        STATE["last_update_id"] = update_id
        state_save()
        return

    log("MSG processing...")
    STATE["last_update_id"] = update_id
    STATE["inflight"] = {
        "update_id": update_id,
        "chat_id": chat_id,
        "conv_id": None,
        "text": text,
        "phase": "sending",
        "events_before": None,
        "started_at": time.time(),
        "notified": False,
        "detached": False,
    }
    state_save()
    resolve_inflight()


def main():
    load_secrets()
    state_load()
    log("START")
    send(ALLOWED_UID, "Шлюз запущен.")
    resolve_inflight()

    last_upd = STATE.get("last_update_id", 0)
    while True:
        try:
            resolve_inflight()
            r = tg("getUpdates", {"offset": last_upd + 1, "timeout": POLL_TMO,
                                  "allowed_updates": ["message"]})
            if r and r.get("ok"):
                for u in r["result"]:
                    last_upd = max(last_upd, u["update_id"])
                    msg = u.get("message")
                    if msg:
                        handle_update(u["update_id"], msg)
        except KeyboardInterrupt:
            log("STOP")
            break
        except Exception as e:
            log("LOOP " + str(e))
            time.sleep(5)


if __name__ == "__main__":
    main()
