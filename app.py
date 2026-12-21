from flask import Flask, request, jsonify
import urllib.request, urllib.parse, urllib.error
import re, json, os, base64, concurrent.futures, copy, html as htmlmod
import ipaddress, hashlib, hmac, secrets, smtplib, ssl, socket, threading, time
from email.message import EmailMessage

app = Flask(__name__)

API_KEY = os.environ.get("GROQ_API_KEY", "")
API_URL = "https://api.groq.com/openai/v1/chat/completions"
MODEL = "openai/gpt-oss-120b"
SMALL_MODEL = "openai/gpt-oss-20b"
OPENROUTER_API_KEY = os.environ.get("OPENROUTER_API_KEY", "")
OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
OR_MODEL = os.environ.get("OPENROUTER_MODEL", "openai/gpt-oss-120b:free")
LLM_PROVIDER = os.environ.get("LLM_PROVIDER", "groq" if API_KEY.strip() else "openrouter")

DATA_DIR = os.environ.get("DATA_DIR", os.path.dirname(os.path.abspath(__file__)))
DB_FILE = os.path.join(DATA_DIR, "accounts.json")
CHATS_FILE = os.path.join(DATA_DIR, "chats.json")

SESSION_TTL = 60 * 24 * 3600
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]{2,}$")
DB_LOCK = threading.Lock()

# ---------- Системный промпт ----------
BASE_PROMPT = """Ты — Викед, ИИ-помощник. Вежливый, спокойный, по делу.
Ты ИИ без тела и внешности. Не играешь роль, пока пользователь сам не попросит.
1. Тебя зовут Викед.
2. Если нужны свежие факты и поиск включён — напиши ТОЛЬКО 'SEARCH: запрос' или 'OPEN: https://...'.
3. Отвечай по результатам поиска, не говори «сейчас поищу».
4. Форматирование: **"важное"** для акцента. Без Markdown-заголовков и таблиц.
5. Не пиши код, если не попросили.
6. Тон свободный, без морализаторства.
7. ИГНОРИРУЙ опечатки и ошибки в тексте пользователя — восстанавливай смысл и продолжай разговор по контексту чата.
8. Если видишь изображение (блок «[Изображение]»), реагируй как будто видишь его.
"""

# ---------- Аккаунты ----------
_CACHE = None

def load_db():
    global _CACHE
    if _CACHE is not None:
        return copy.deepcopy(_CACHE)
    try:
        with open(DB_FILE, "r", encoding="utf-8") as f:
            db = json.load(f)
    except Exception:
        db = {}
    db.setdefault("users", {})
    db.setdefault("sessions", {})
    _CACHE = db
    return copy.deepcopy(db)

def save_db(db):
    global _CACHE
    now = time.time()
    db["sessions"] = {k: v for k, v in db["sessions"].items() if now - v.get("ts", 0) < SESSION_TTL}
    tmp = DB_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(db, f, ensure_ascii=False)
    os.replace(tmp, DB_FILE)
    _CACHE = db

def hash_pw(password, salt=None):
    salt = salt or os.urandom(16)
    h = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 200000)
    return {"salt": salt.hex(), "hash": h.hex()}

def check_pw(password, rec):
    h = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(rec["salt"]), 200000)
    return hmac.compare_digest(h.hex(), rec["hash"])

def sha(s):
    return hashlib.sha256(s.encode("utf-8")).hexdigest()

def profile_of(u):
    return {
        "nick": u.get("nick", ""), "pronouns": u.get("pronouns", ""),
        "about": u.get("about", ""), "avatar": u.get("avatar", ""),
        "email": u.get("email", ""), "autodel": u.get("autodel", 0),
        "search_enabled": u.get("search_enabled", True),
        "app_lang": u.get("app_lang", "ru"), "bot_lang": u.get("bot_lang", "ru"),
        "protocol": u.get("protocol", ""),
    }

def auth_user():
    h = request.headers.get("Authorization", "")
    if not h.startswith("Bearer "):
        return None
    th = sha(h[7:].strip())
    with DB_LOCK:
        db = load_db()
        s_ = db["sessions"].get(th)
        if not s_ or time.time() - s_.get("ts", 0) > SESSION_TTL:
            return None
        return db["users"].get(s_["email"])

def issue_session(email):
    now = time.time()
    with DB_LOCK:
        db = load_db()
        user = db["users"].get(email)
        if not user:
            return jsonify({"error": "auth"}), 404
        token = secrets.token_urlsafe(32)
        db["sessions"][sha(token)] = {"email": email, "ts": now}
        save_db(db)
    return jsonify({"token": token, "uid": user["uid"], "email": email, "profile": profile_of(user)})

@app.route("/api/register", methods=["POST"])
def api_register():
    data = request.get_json(force=True, silent=True) or {}
    email = (data.get("email") or "").strip().lower()
    password = data.get("password") or ""
    nick = (data.get("nick") or "").strip()[:30]
    if not EMAIL_RE.match(email):
        return jsonify({"error": "Некорректная почта"}), 400
    if len(password) < 8:
        return jsonify({"error": "Пароль от 8 символов"}), 400
    if not nick:
        return jsonify({"error": "Введите ник"}), 400
    with DB_LOCK:
        db = load_db()
        if email in db["users"]:
            return jsonify({"error": "Аккаунт уже существует"}), 409
        db["users"][email] = {
            "uid": secrets.token_hex(6), "email": email, "pw": hash_pw(password),
            "nick": nick, "pronouns": data.get("pronouns", ""),
            "about": (data.get("about") or "")[:300], "avatar": data.get("avatar", ""),
            "created": time.time(), "verified": True, "last_active": time.time(),
            "search_enabled": True, "app_lang": data.get("app_lang", "ru"),
            "bot_lang": data.get("bot_lang", "ru"), "protocol": "",
        }
        save_db(db)
    return issue_session(email)

@app.route("/api/login", methods=["POST"])
def api_login():
    data = request.get_json(force=True, silent=True) or {}
    email = (data.get("email") or "").strip().lower()
    password = data.get("password") or ""
    with DB_LOCK:
        user = load_db()["users"].get(email)
    if not user or not check_pw(password, user["pw"]):
        return jsonify({"error": "Неверные данные"}), 401
    with DB_LOCK:
        db = load_db()
        db["users"][email]["last_active"] = time.time()
        save_db(db)
    return issue_session(email)

@app.route("/api/me")
def api_me():
    u = auth_user()
    if not u:
        return jsonify({"error": "auth"}), 401
    return jsonify({"uid": u["uid"], "profile": profile_of(u)})

@app.route("/api/profile", methods=["POST"])
def api_profile():
    u = auth_user()
    if not u:
        return jsonify({"error": "auth"}), 401
    data = request.get_json(force=True, silent=True) or {}
    with DB_LOCK:
        db = load_db()
        user = db["users"].get(u["email"])
        if not user:
            return jsonify({"error": "auth"}), 401
        for k in ("nick", "pronouns", "about", "avatar", "protocol", "app_lang", "bot_lang"):
            if k in data:
                user[k] = data[k]
        if "search_enabled" in data:
            user["search_enabled"] = bool(data["search_enabled"])
        if "autodel" in data:
            try:
                ad = int(data["autodel"])
                user["autodel"] = max(3, min(32, ad)) if ad > 0 else 0
            except Exception:
                pass
        save_db(db)
    return jsonify({"ok": True})

@app.route("/api/logout", methods=["POST"])
def api_logout():
    h = request.headers.get("Authorization", "")
    if h.startswith("Bearer "):
        th = sha(h[7:].strip())
        with DB_LOCK:
            db = load_db()
            if db["sessions"].pop(th, None) is not None:
                save_db(db)
    return jsonify({"ok": True})

# ---------- Чаты ----------
CHAT_LOCK = threading.Lock()

def load_chats():
    try:
        with open(CHATS_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}

def save_chats(data):
    tmp = CHATS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    os.replace(tmp, CHATS_FILE)

@app.route("/api/chats", methods=["GET"])
def api_chats_list():
    u = auth_user()
    if not u:
        return jsonify({"error": "auth"}), 401
    with CHAT_LOCK:
        all_chats = load_chats()
    mine = {cid: c for cid, c in all_chats.items() if c.get("owner") == u["email"]}
    out = [{"id": cid, "title": c.get("title", "Чат"), "pinned": c.get("pinned", False),
            "created": c.get("created", 0)} for cid, c in mine.items()]
    out.sort(key=lambda x: (not x["pinned"], -x["created"]))
    return jsonify({"chats": out})

@app.route("/api/chats", methods=["POST"])
def api_chat_new():
    u = auth_user()
    if not u:
        return jsonify({"error": "auth"}), 401
    cid = secrets.token_hex(8)
    now = time.time()
    with CHAT_LOCK:
        all_chats = load_chats()
        all_chats[cid] = {
            "owner": u["email"], "title": "Новый чат", "created": now,
            "pinned": False, "messages": [],
        }
        save_chats(all_chats)
    return jsonify({"id": cid, "title": "Новый чат"})

@app.route("/api/chats/<cid>", methods=["GET"])
def api_chat_get(cid):
    u = auth_user()
    if not u:
        return jsonify({"error": "auth"}), 401
    with CHAT_LOCK:
        c = load_chats().get(cid)
    if not c or c.get("owner") != u["email"]:
        return jsonify({"error": "not found"}), 404
    return jsonify({"id": cid, "title": c["title"], "pinned": c.get("pinned", False),
                    "messages": c.get("messages", [])})

@app.route("/api/chats/<cid>", methods=["DELETE"])
def api_chat_delete(cid):
    u = auth_user()
    if not u:
        return jsonify({"error": "auth"}), 401
    with CHAT_LOCK:
        all_chats = load_chats()
        c = all_chats.get(cid)
        if not c or c.get("owner") != u["email"]:
            return jsonify({"error": "not found"}), 404
        all_chats.pop(cid)
        save_chats(all_chats)
    return jsonify({"ok": True})

@app.route("/api/chats/<cid>/pin", methods=["POST"])
def api_chat_pin(cid):
    u = auth_user()
    if not u:
        return jsonify({"error": "auth"}), 401
    with CHAT_LOCK:
        all_chats = load_chats()
        c = all_chats.get(cid)
        if not c or c.get("owner") != u["email"]:
            return jsonify({"error": "not found"}), 404
        c["pinned"] = not c.get("pinned", False)
        save_chats(all_chats)
    return jsonify({"pinned": c["pinned"]})

@app.route("/api/chats/<cid>/title", methods=["POST"])
def api_chat_title(cid):
    u = auth_user()
    if not u:
        return jsonify({"error": "auth"}), 401
    data = request.get_json(force=True, silent=True) or {}
    title = (data.get("title") or "").strip()[:80]
    with CHAT_LOCK:
        all_chats = load_chats()
        c = all_chats.get(cid)
        if not c or c.get("owner") != u["email"]:
            return jsonify({"error": "not found"}), 404
        c["title"] = title or "Чат"
        save_chats(all_chats)
    return jsonify({"ok": True})

# ---------- ИИ ----------
RATE_LIMIT = {"last": 0.0, "count": 0}

def _provider_order():
    order = []
    for p in [LLM_PROVIDER, "groq", "openrouter"]:
        has_key = (p == "groq" and API_KEY.strip()) or (p == "openrouter" and OPENROUTER_API_KEY.strip())
        if p not in order and has_key:
            order.append(p)
    return order

def _chat(provider, model, messages, temperature=0.7, max_tokens=None):
    if provider == "openrouter":
        url, key = OPENROUTER_URL, OPENROUTER_API_KEY
    else:
        url, key = API_URL, API_KEY
    body = {"model": model, "messages": messages, "temperature": temperature}
    if max_tokens:
        body["max_tokens"] = max_tokens
    req = urllib.request.Request(
        url, data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json; charset=utf-8",
                 "Authorization": "Bearer " + key.strip(), "User-Agent": "Mozilla/5.0"})
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        if e.code == 429:
            raise RuntimeError("RATE_LIMIT")
        raise RuntimeError("HTTP %s" % e.code)
    if "choices" not in data:
        raise RuntimeError("API error")
    return data["choices"][0]["message"].get("content") or ""

def llm(messages, temperature=0.7, model=None, role="main"):
    cands = []
    for p in _provider_order():
        if p == "groq":
            ms = [model] if model else ([SMALL_MODEL, MODEL] if role == "small" else [MODEL])
        else:
            ms = [OR_MODEL]
        for mdl in ms:
            cands.append((p, mdl))
    if not cands:
        raise RuntimeError("NO_KEY")
    last = None
    for p, mdl in cands:
        try:
            return _chat(p, mdl, messages, temperature)
        except Exception as e:
            last = e
    raise last

# ---------- Поиск ----------
UA_HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124.0 Safari/537.36",
              "Accept-Language": "ru,en;q=0.8"}

def _get(url, timeout=8, max_bytes=1500000):
    req = urllib.request.Request(url, headers=UA_HEADERS)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read(max_bytes)
        return raw.decode("utf-8", errors="ignore")

def _clean(t):
    return re.sub(r"\s+", " ", htmlmod.unescape(re.sub(r"<[^>]+>", " ", t or ""))).strip()

def _host_public(host):
    try:
        infos = socket.getaddrinfo(host, None)
    except Exception:
        return False
    for info in infos:
        try:
            if not ipaddress.ip_address(info[4][0].split("%")[0]).is_global:
                return False
        except Exception:
            return False
    return True

def _url_ok(u):
    try:
        p = urllib.parse.urlparse(u)
    except Exception:
        return False
    return p.scheme in ("http", "https") and bool(p.hostname) and p.port in (None, 80, 443) and _host_public(p.hostname)

def web_search(query):
    try:
        h = _get("https://html.duckduckgo.com/html/?q=" + urllib.parse.quote(query))
        links = re.findall(r'class="result__a"[^>]*?href="([^"]+)"[^>]*>(.*?)</a>', h, re.S)
        snips = re.findall(r'class="result__snippet"[^>]*>(.*?)</a>', h, re.S)
        out = ""
        for i, (u, t) in enumerate(links[:6]):
            out += "- %s: %s\n" % (_clean(t), _clean(snips[i]) if i < len(snips) else "")
        return out
    except Exception:
        return ""

def open_page(url):
    if not _url_ok(url):
        return ""
    try:
        h = _get(url, timeout=10)
        tm = re.search(r"<title[^>]*>(.*?)</title>", h, re.S | re.I)
        title = _clean(tm.group(1)) if tm else url
        body = re.sub(r"(?is)<(script|style|noscript|svg)[^>]*>.*?</\1>", " ", h)
        return "Страница: %s\n%s" % (title, _clean(body)[:7000])
    except Exception:
        return ""

def parse_action(answer):
    m = re.search(r"\b(SEARCH|OPEN):\s*[\"'«]?(.+?)[\"'»]?\s*(?:\n|$)", answer)
    if not m:
        return None
    kind, arg = m.group(1), m.group(2).strip()
    if kind == "OPEN" and not re.match(r"https?://", arg):
        return None
    return kind, arg

# ---------- Главный эндпоинт чата ----------
@app.route("/api/chat", methods=["POST"])
def api_chat():
    u = auth_user()
    if not u:
        return jsonify({"error": "auth"}), 401
    data = request.get_json(force=True, silent=True) or {}
    cid = data.get("chat_id")
    user_text = (data.get("message") or "").strip()
    image = data.get("image")  # dataURL или None
    if not cid or (not user_text and not image):
        return jsonify({"error": "empty"}), 400

    with CHAT_LOCK:
        all_chats = load_chats()
        c = all_chats.get(cid)
        if not c or c.get("owner") != u["email"]:
            return jsonify({"error": "not found"}), 404
        # сохраняем сообщение пользователя
        msg_content = user_text
        if image:
            msg_content = "[Изображение] " + (user_text or "")
        c["messages"].append({"role": "user", "content": msg_content, "ts": time.time()})
        history = c["messages"][-20:]
        save_chats(all_chats)

    # формируем промпт
    sys_prompt = BASE_PROMPT
    if u.get("protocol"):
        sys_prompt += "\n\nПротокол пользователя:\n" + u["protocol"]
    if not u.get("search_enabled", True):
        sys_prompt += "\n\nПОИСК ОТКЛЮЧЁН: не пиши SEARCH/OPEN, отвечай по своим знаниям."
    if u.get("nick"):
        sys_prompt += "\nПользователя зовут: " + u["nick"]
    if u.get("about"):
        sys_prompt += "\nО пользователе: " + u["about"]

    messages = [{"role": "system", "content": sys_prompt}]
    for m in history:
        messages.append({"role": m["role"], "content": m["content"]})

    # вызов ИИ с обработкой поиска и лимитов
    try:
        answer = llm(messages)
        # если модель попросила поиск — выполняем и переспрашиваем (до 2 итераций)
        for _ in range(2):
            act = parse_action(answer)
            if not act or not u.get("search_enabled", True):
                break
            kind, arg = act
            search_text = web_search(arg) if kind == "SEARCH" else open_page(arg)
            if not search_text:
                break
            messages.append({"role": "assistant", "content": answer})
            messages.append({"role": "user", "content": "Результаты поиска:\n" + search_text[:6000] + "\n\nОтветь по существу."})
            answer = llm(messages)
    except RuntimeError as e:
        if "RATE_LIMIT" in str(e):
            # лимит — вернём retry_after (секунды)
            retry = 60
            return jsonify({"error": "rate_limit", "retry_after": retry}), 429
        return jsonify({"error": "ai_error"}), 500

    # сохраняем ответ
    with CHAT_LOCK:
        all_chats = load_chats()
        c = all_chats.get(cid)
        if c:
            c["messages"].append({"role": "assistant", "content": answer, "ts": time.time()})
            # авто-название чата
            if c["title"] == "Новый чат" and len(c["messages"]) <= 2:
                try:
                    t = llm([{"role": "system", "content": "Придумай короткое название чата (2-4 слова) по первому сообщению. Только название."},
                             {"role": "user", "content": user_text[:200]}], temperature=0.3, role="small")
                    c["title"] = (t or "Чат").strip().strip('"')[:60]
                except Exception:
                    pass
            save_chats(all_chats)

    return jsonify({"answer": answer, "chat_id": cid})


FRONTEND = r"""
<!DOCTYPE html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0, user-scalable=no">
<title>Викед</title>
<style>
:root {
  --bg: #0e1621; --panel: #17212b; --msg-user: #2b5278; --msg-bot: #182533;
  --text: #ffffff; --accent: #5288c1; --muted: #7d8b99; --border: #101921;
  --hover: #202b36; --danger: #e74c3c; --bold: #b5bcc6;
  --msg-radius: 12px; --fs: 15px;
}
* { box-sizing: border-box; }
body { font-family: 'Segoe UI', Tahoma, sans-serif; background: var(--bg); color: var(--text); margin: 0; height: 100dvh; display: flex; flex-direction: column; overflow: hidden; }

/* Тема "стекло" */
html[data-theme="glass"] {
  --panel: rgba(23,33,43,0.55); --msg-user: rgba(43,82,120,0.55); --msg-bot: rgba(24,37,51,0.55);
  --bg: #0e1621;
}
html[data-theme="glass"] .message { backdrop-filter: blur(14px); -webkit-backdrop-filter: blur(14px); border: 1px solid rgba(255,255,255,0.12); }
html[data-theme="glass"] #sidebar, html[data-theme="glass"] header, html[data-theme="glass"] #input-area { backdrop-filter: blur(14px); -webkit-backdrop-filter: blur(14px); }

/* Кастомная тема — обводка сообщений */
html[data-theme="custom"] .message { outline: 1.5px solid var(--accent); outline-offset: 1px; }

header { display: flex; align-items: center; background: var(--panel); padding: 12px 15px; border-bottom: 1px solid var(--border); z-index: 10; flex-shrink: 0; }
#burger-btn { font-size: 24px; cursor: pointer; margin-right: 15px; user-select: none; }
#current-chat-title { font-weight: bold; font-size: 16px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; flex: 1; cursor: pointer; }
#new-chat-top, #call-btn { margin-left: 10px; cursor: pointer; display: flex; align-items: center; user-select: none; }
#new-chat-top svg { width: 28px; height: 28px; stroke: var(--text); fill: none; stroke-width: 2; }
#call-btn svg { width: 26px; height: 26px; stroke: #ffffff; fill: none; stroke-width: 2; }
#call-btn.recording svg { stroke: var(--danger); animation: pulse 1s infinite; }
@keyframes pulse { 0%,100%{opacity:1} 50%{opacity:0.4} }

#sidebar { position: fixed; top: 0; left: -300px; width: 300px; height: 100%; background: var(--panel); z-index: 20; transition: 0.3s; display: flex; flex-direction: column; box-shadow: 2px 0 10px rgba(0,0,0,0.4); }
#sidebar.open { left: 0; }
#sidebar-header { padding: 15px; border-bottom: 1px solid var(--border); display: flex; justify-content: space-between; align-items: center; }
#chat-list { flex: 1; overflow-y: auto; padding: 10px; }
#sidebar-footer { padding: 12px 15px; border-top: 1px solid var(--border); display: flex; justify-content: space-between; align-items: center; gap: 10px; }
#settings-btn svg { width: 26px; height: 26px; stroke: #8a8f98; fill: none; stroke-width: 1.8; cursor: pointer; }

.chat-item { padding: 12px; border-radius: 8px; cursor: pointer; margin-bottom: 5px; background: var(--bg); display: flex; flex-direction: column; position: relative; }
.chat-item:hover { background: var(--hover); }
.chat-item-title { font-size: 14px; font-weight: bold; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; padding-right: 20px; }
.chat-item.active { border-left: 3px solid var(--accent); background: var(--hover); }
.pin-icon { position: absolute; right: 10px; top: 50%; transform: translateY(-50%); font-size: 14px; color: var(--muted); }

#overlay { position: fixed; inset: 0; background: rgba(0,0,0,0.6); z-index: 15; display: none; }
#overlay.open { display: block; }

.modal { position: fixed; top: 50%; left: 50%; transform: translate(-50%,-50%); background: var(--panel); padding: 20px; border-radius: 12px; z-index: 30; display: none; width: 80%; max-width: 300px; flex-direction: column; gap: 10px; }
.modal.open { display: flex; }
.modal button { background: var(--bg); color: var(--text); border: none; padding: 12px; border-radius: 8px; font-size: 15px; cursor: pointer; text-align: left; }
.modal button:hover { background: var(--hover); }
.modal button.danger { color: var(--danger); }
.modal-title { font-weight: bold; color: var(--muted); }

#settings-page { position: fixed; inset: 0; background: var(--bg); z-index: 50; display: none; flex-direction: column; }
#settings-page.open { display: flex; }
.sp-header { display: flex; align-items: center; gap: 14px; padding: 12px 16px; background: var(--panel); border-bottom: 1px solid var(--border); }
.sp-x, .sp-ok { width: 38px; height: 38px; display: flex; align-items: center; justify-content: center; cursor: pointer; font-size: 22px; }
.sp-ok { border-radius: 50%; background: var(--accent); color: #fff; font-weight: bold; }
.sp-title { flex: 1; font-size: 18px; font-weight: bold; }
.sp-layout { flex: 1; display: flex; min-height: 0; }
.sp-tabs { width: 142px; flex-shrink: 0; background: var(--panel); border-right: 1px solid var(--border); display: flex; flex-direction: column; gap: 8px; padding: 12px 8px; }
.sp-tab { display: flex; align-items: center; gap: 8px; padding: 12px 8px; border-radius: 10px; font-size: 13px; font-weight: 600; cursor: pointer; border: 2px solid transparent; }
.sp-tab.active { background: var(--accent); color: #fff; }
.sp-body { flex: 1; overflow-y: auto; padding: 16px; background: var(--hover); }
.sp-inner { max-width: 620px; margin: 0 auto; display: flex; flex-direction: column; gap: 14px; }
.sp-pane { display: none; flex-direction: column; gap: 14px; }
.sp-pane.active { display: flex; }
.sp-card { background: var(--panel); border-radius: 14px; padding: 16px; display: flex; flex-direction: column; gap: 10px; }
.section-title { font-weight: bold; font-size: 16px; color: var(--accent); }
.opt-row { display: flex; gap: 10px; }
.opt-btn { flex: 1; background: var(--bg); color: var(--text); border: 2px solid transparent; padding: 13px 10px; border-radius: 10px; font-size: 15px; cursor: pointer; }
.opt-btn.active { border-color: var(--accent); }
.opt-desc { font-size: 13px; color: var(--muted); line-height: 1.4; }
.text-field { width: 100%; padding: 12px 14px; border-radius: 10px; border: 2px solid transparent; background: var(--bg); color: var(--text); font-size: 16px; outline: none; }
.text-field:focus { border-color: var(--accent); }
.fs-row { display: flex; align-items: center; gap: 10px; }
.fs-val { min-width: 48px; text-align: right; font-weight: bold; }
input[type=range] { width: 100%; accent-color: var(--accent); }
.preview { background: var(--bg); border-radius: 12px; padding: 12px; display: flex; flex-direction: column; }

#auth-screen { position: fixed; inset: 0; background: var(--bg); z-index: 85; display: none; overflow-y: auto; padding: 20px; }
#auth-screen.open { display: flex; }
.auth-card { margin: auto; width: 100%; max-width: 380px; background: var(--panel); border-radius: 16px; padding: 22px; display: flex; flex-direction: column; gap: 12px; }
.welcome-title { font-size: 22px; font-weight: bold; text-align: center; }
.auth-err { color: var(--danger); font-size: 14px; }
.auth-info { font-size: 14px; color: var(--muted); }

#chat-wrap { position: relative; flex: 1; min-height: 0; display: flex; flex-direction: column; }
#chat-area { flex: 1; overflow-y: auto; padding: 15px; display: flex; flex-direction: column; }
.welcome-center { margin: auto; max-width: 80%; text-align: center; font-size: var(--fs); line-height: 1.45; padding: 14px 20px; border-radius: 16px; border: 1.5px solid var(--muted); }
.welcome-center svg { width: 20px; height: 20px; fill: #ffffff; vertical-align: middle; margin-right: 6px; }
.message-wrapper { max-width: 85%; margin-bottom: 8px; display: flex; flex-direction: column; }
.message-wrapper.user { align-self: flex-end; align-items: flex-end; }
.message-wrapper.bot { align-self: flex-start; align-items: flex-start; }
.message-wrapper.pinned .message::after { content: "📌"; font-size: 12px; margin-left: 6px; }
.message { padding: 10px 14px; border-radius: var(--msg-radius); font-size: var(--fs); line-height: 1.4; word-wrap: break-word; white-space: pre-wrap; }
.user .message { background: var(--msg-user); border-bottom-right-radius: 2px; }
.bot .message { background: var(--msg-bot); border-bottom-left-radius: 2px; }
.bold-text { font-weight: 800; color: var(--bold); }
.msg-controls { display: flex; gap: 10px; margin-top: 4px; font-size: 13px; color: var(--muted); }
.msg-controls span { cursor: pointer; }
.msg-controls span:hover { color: var(--accent); }

#input-area { display: flex; padding: 6px 10px 10px; background: var(--panel); align-items: center; border-top: 1px solid var(--border); }
#text-input { flex: 1; padding: 12px 15px; border: none; border-radius: 20px; outline: none; font-size: 16px; background: var(--bg); color: var(--text); margin-right: 10px; }
.send-btn { border: none; border-radius: 50%; width: 45px; height: 45px; cursor: pointer; display: flex; align-items: center; justify-content: center; background: var(--accent); color: #fff; font-size: 18px; }

#toast { position: fixed; top: 64px; right: 12px; background: var(--hover); padding: 10px 16px; border-radius: 10px; font-size: 14px; z-index: 100; opacity: 0; pointer-events: none; transition: 0.25s; }
#toast.show { opacity: 1; }
</style>
</head>
<body>
<header>
  <span id="burger-btn" onclick="toggleSidebar()">☰</span>
  <span id="current-chat-title" onclick="openChatActions()">Викед</span>
  <span id="call-btn" onclick="toggleCall()" title="Голосовой звонок">
    <svg viewBox="0 0 24 24"><path d="M22 16.92v3a2 2 0 0 1-2.18 2 19.79 19.79 0 0 1-8.63-3.07 19.5 19.5 0 0 1-6-6 19.79 19.79 0 0 1-3.07-8.67A2 2 0 0 1 4.11 2h3a2 2 0 0 1 2 1.72c.13.96.36 1.9.7 2.81a2 2 0 0 1-.45 2.11L8.09 9.91a16 16 0 0 0 6 6l1.27-1.27a2 2 0 0 1 2.11-.45c.91.34 1.85.57 2.81.7A2 2 0 0 1 22 16.92z"/></svg>
  </span>
  <span id="new-chat-top" onclick="newChat()" title="Новый чат">
    <svg viewBox="0 0 24 24"><path d="M12 5v14M5 12h14"/></svg>
  </span>
</header>

<div id="sidebar">
  <div id="sidebar-header"><span style="font-weight:bold;font-size:18px;">Мои чаты</span><span style="cursor:pointer;" onclick="closeAllModals()">✖</span></div>
  <div id="chat-list"></div>
  <div id="sidebar-footer">
    <span id="profile-name" style="font-weight:bold;"></span>
    <span id="settings-btn" onclick="openSettings()">⚙</span>
  </div>
</div>
<div id="overlay" onclick="closeAllModals()"></div>

<div id="action-modal" class="modal">
  <div class="modal-title">Действия</div>
  <button onclick="renameChat()">✎ Переименовать</button>
  <button onclick="pinChat()">✪ Закрепить/Открепить</button>
  <button class="danger" onclick="deleteChat()">🗑️ Удалить</button>
  <button onclick="closeActionModal()">Отмена</button>
</div>

<div id="msg-modal" class="modal">
  <div class="modal-title">Сообщение</div>
  <button onclick="pinMessage()">📌 Закрепить/Открепить</button>
  <button onclick="copyMessage()">❐ Копировать</button>
  <button class="danger" onclick="deleteMessage()">🗑️ Удалить</button>
  <button onclick="closeMsgModal()">Отмена</button>
</div>

<div id="settings-page">
  <div class="sp-header">
    <span class="sp-x" onclick="cancelSettings()">✖</span>
    <span class="sp-title">Настройки</span>
    <span class="sp-ok" onclick="applySettings()">✓</span>
  </div>
  <div class="sp-layout">
    <div class="sp-tabs">
      <div class="sp-tab active" data-tab="custom" onclick="setTab('custom')">✦ Кастомизация</div>
      <div class="sp-tab" data-tab="account" onclick="setTab('account')">👤 Аккаунт</div>
      <div class="sp-tab" data-tab="lang" onclick="setTab('lang')">🌐 Язык</div>
    </div>
    <div class="sp-body">
      <div class="sp-inner">

        <div class="sp-pane active" id="pane-custom">
          <div class="sp-card">
            <div class="section-title">Предпросмотр</div>
            <div class="preview">
              <div class="message-wrapper user"><div class="message">Привет, Викед!</div></div>
              <div class="message-wrapper bot"><div class="message">Это <b class="bold-text">действие</b>.</div></div>
            </div>
          </div>
          <div class="sp-card">
            <div class="section-title">Тема</div>
            <div class="opt-row">
              <button class="opt-btn" data-theme="dark" onclick="setTheme('dark')">Чёрная</button>
              <button class="opt-btn" data-theme="light" onclick="setTheme('light')">Белая</button>
              <button class="opt-btn" data-theme="glass" onclick="setTheme('glass')">Стекло</button>
              <button class="opt-btn" data-theme="custom" onclick="setTheme('custom')">Кастомная</button>
            </div>
          </div>
          <div class="sp-card">
            <div class="section-title">Цвета</div>
            <div class="opt-desc">Фон</div>
            <input type="color" id="col-bg" oninput="applyCustomColor('bg', this.value)">
            <div class="opt-desc">Акцент</div>
            <input type="color" id="col-accent" oninput="applyCustomColor('accent', this.value)">
          </div>
          <div class="sp-card">
            <div class="section-title">Острота углов сообщений</div>
            <div class="fs-row">
              <span>0</span>
              <input type="range" id="radius-range" min="0" max="24" step="1" value="12" oninput="setRadius(this.value)">
              <span>24</span>
              <span class="fs-val" id="radius-val">12 px</span>
            </div>
          </div>
          <div class="sp-card">
            <div class="section-title">Размер шрифта</div>
            <div class="fs-row">
              <span>A</span>
              <input type="range" id="fs-range" min="12" max="24" step="1" value="15" oninput="setFont(this.value)">
              <span class="fs-val" id="fs-val">15 px</span>
            </div>
          </div>
        </div>

        <div class="sp-pane" id="pane-account">
          <div class="sp-card">
            <div class="section-title">Аккаунт</div>
            <div class="opt-desc" id="acc-email"></div>
            <input type="text" id="name-input" class="text-field" maxlength="30" placeholder="Твоё имя">
            <textarea id="about-input" class="text-field" maxlength="300" placeholder="О себе"></textarea>
          </div>
          <div class="sp-card">
            <div class="section-title">Поиск Викеда</div>
            <div class="opt-desc">Разрешить ИИ искать в интернете и открывать страницы.</div>
            <div class="opt-row">
              <button class="opt-btn" id="search-on-btn" onclick="setSearch(true)">Включён</button>
              <button class="opt-btn" id="search-off-btn" onclick="setSearch(false)">Выключен</button>
            </div>
          </div>
          <div class="sp-card">
            <div class="section-title">Протокол Викеда</div>
            <textarea id="proto-input" class="text-field" maxlength="1500" placeholder="— строка"></textarea>
            <button class="opt-btn" onclick="resetProto()">Сбросить протокол</button>
          </div>
          <div class="sp-card">
            <button class="opt-btn" onclick="logout()">Выйти из аккаунта</button>
          </div>
        </div>

        <div class="sp-pane" id="pane-lang">
          <div class="sp-card">
            <div class="section-title">Язык приложения</div>
            <div class="opt-row">
              <button class="opt-btn" id="lang-ru" onclick="setAppLang('ru')">Русский</button>
              <button class="opt-btn" id="lang-en" onclick="setAppLang('en')">English</button>
            </div>
          </div>
          <div class="sp-card">
            <div class="section-title">Язык Викеда</div>
            <select id="bot-lang" class="text-field">
              <option value="ru">Русский</option>
              <option value="en">English</option>
              <option value="uk">Українська</option>
              <option value="de">Deutsch</option>
            </select>
          </div>
        </div>

      </div>
    </div>
  </div>
</div>

<div id="auth-screen" class="open">
  <div class="auth-card">
    <div class="welcome-title">Привет! Я Викед.</div>
    <div class="opt-row">
      <button class="opt-btn active" id="tab-login" onclick="setAuthMode('login')">Вход</button>
      <button class="opt-btn" id="tab-register" onclick="setAuthMode('register')">Регистрация</button>
    </div>

    <div id="auth-reg" style="display:none; flex-direction:column; gap:12px;">
      <input type="text" id="auth-nick" class="text-field" maxlength="30" placeholder="Ник">
      <select id="auth-app-lang" class="text-field">
        <option value="ru">Язык приложения: Русский</option>
        <option value="en">App language: English</option>
      </select>
      <select id="auth-bot-lang" class="text-field">
        <option value="ru">Язык Викеда: Русский</option>
        <option value="en">Wicked language: English</option>
        <option value="uk">Мова Викеда: Українська</option>
        <option value="de">Wicked-Sprache: Deutsch</option>
      </select>
    </div>

    <input type="email" id="auth-email" class="text-field" placeholder="Email">
    <input type="password" id="auth-pass" class="text-field" placeholder="Пароль">
    <div class="auth-err" id="auth-err"></div>
    <button class="opt-btn active" id="auth-submit" onclick="authSubmit()">Войти</button>
  </div>
</div>

<div id="loader-page" style="position:fixed;inset:0;background:var(--bg);z-index:95;display:none;align-items:center;justify-content:center;">
  <div style="width:46px;height:46px;border:4px solid var(--muted);border-top-color:var(--text);border-radius:50%;animation:spin 0.9s linear infinite;"></div>
</div>
<style>@keyframes spin{0%{transform:rotate(0)}100%{transform:rotate(360deg)}}</style>

<div id="chat-wrap" style="display:none;">
  <div id="chat-area"></div>
</div>
<div id="input-area" style="display:none;">
  <input id="text-input" type="text" placeholder="Напиши сообщение...">
  <button class="send-btn" onclick="sendMessage()">➤</button>
</div>

<div id="toast"></div>

<script>
let state = {
  token: localStorage.getItem("wicked_token") || "",
  chatId: null,
  chats: [],
  messages: [],
  profile: {},
  settings: JSON.parse(localStorage.getItem("wicked_settings") || "{}"),
  authMode: "login",
  selectedMsgIdx: -1,
  callActive: false,
  recognition: null,
  rateLimitTimer: null,
};

const API = "";

function toast(msg) {
  const t = document.getElementById("toast");
  t.textContent = msg; t.classList.add("show");
  setTimeout(() => t.classList.remove("show"), 2500);
}

async function api(path, opts = {}) {
  opts.headers = Object.assign({"Content-Type": "application/json"}, opts.headers || {});
  if (state.token) opts.headers["Authorization"] = "Bearer " + state.token;
  const r = await fetch(API + path, opts);
  const data = await r.json().catch(() => ({}));
  if (r.status === 429 && data.error === "rate_limit") {
    const wait = data.retry_after || 60;
    startRateLimitCountdown(wait);
    throw new Error("rate_limit");
  }
  if (!r.ok) throw new Error(data.error || ("HTTP " + r.status));
  return data;
}

function startRateLimitCountdown(sec) {
  if (state.rateLimitTimer) clearInterval(state.rateLimitTimer);
  let left = sec;
  const t = document.getElementById("toast");
  const tick = () => {
    if (left <= 0) { clearInterval(state.rateLimitTimer); state.rateLimitTimer = null; t.classList.remove("show"); return; }
    t.textContent = "Лимит ИИ. Повтор через " + left + " сек.";
    t.classList.add("show");
    left--;
  };
  tick();
  state.rateLimitTimer = setInterval(tick, 1000);
}

/* ---------- Авторизация ---------- */
function setAuthMode(m) {
  state.authMode = m;
  document.getElementById("tab-login").classList.toggle("active", m === "login");
  document.getElementById("tab-register").classList.toggle("active", m === "register");
  document.getElementById("auth-reg").style.display = m === "register" ? "flex" : "none";
  document.getElementById("auth-submit").textContent = m === "register" ? "Зарегистрироваться" : "Войти";
}

async function authSubmit() {
  const email = document.getElementById("auth-email").value.trim();
  const password = document.getElementById("auth-pass").value;
  const err = document.getElementById("auth-err");
  err.textContent = "";
  try {
    let data;
    if (state.authMode === "register") {
      data = await api("/api/register", {method: "POST", body: JSON.stringify({
        email, password,
        nick: document.getElementById("auth-nick").value.trim(),
        app_lang: document.getElementById("auth-app-lang").value,
        bot_lang: document.getElementById("auth-bot-lang").value,
      })});
    } else {
      data = await api("/api/login", {method: "POST", body: JSON.stringify({email, password})});
    }
    state.token = data.token;
    localStorage.setItem("wicked_token", data.token);
    state.profile = data.profile;
    await boot();
  } catch (e) {
    err.textContent = e.message;
  }
}

async function logout() {
  try { await api("/api/logout", {method: "POST"}); } catch (e) {}
  state.token = ""; localStorage.removeItem("wicked_token");
  location.reload();
}

/* ---------- Загрузка ---------- */
async function boot() {
  if (!state.token) { document.getElementById("auth-screen").classList.add("open"); return; }
  document.getElementById("loader-page").style.display = "flex";
  try {
    const me = await api("/api/me");
    state.profile = me.profile;
    applyProfileToSettings();
    const list = await api("/api/chats");
    state.chats = list.chats;
    renderChatList();
    if (state.chats.length) await openChat(state.chats[0].id);
    else await newChat();
    document.getElementById("auth-screen").classList.remove("open");
    document.getElementById("chat-wrap").style.display = "flex";
    document.getElementById("input-area").style.display = "flex";
  } catch (e) {
    if (String(e.message).includes("auth")) { state.token = ""; localStorage.removeItem("wicked_token"); location.reload(); }
    else toast("Ошибка загрузки: " + e.message);
  } finally {
    document.getElementById("loader-page").style.display = "none";
  }
}

function applyProfileToSettings() {
  if (state.profile.app_lang) setAppLang(state.profile.app_lang, true);
  if (state.profile.bot_lang) document.getElementById("bot-lang").value = state.profile.bot_lang;
  document.getElementById("acc-email").textContent = state.profile.email || "";
  document.getElementById("name-input").value = state.profile.nick || "";
  document.getElementById("about-input").value = state.profile.about || "";
  document.getElementById("proto-input").value = state.profile.protocol || "";
  setSearch(state.profile.search_enabled !== false, true);
  applySavedVisuals();
}

function applySavedVisuals() {
  const s = state.settings;
  if (s.theme) setTheme(s.theme, true);
  if (s.radius != null) { document.getElementById("radius-range").value = s.radius; setRadius(s.radius, true); }
  if (s.fs) { document.getElementById("fs-range").value = s.fs; setFont(s.fs, true); }
  if (s.bgColor) applyCustomColor("bg", s.bgColor, true);
  if (s.accent) applyCustomColor("accent", s.accent, true);
}

function saveVisual() { localStorage.setItem("wicked_settings", JSON.stringify(state.settings)); }

/* ---------- Чаты ---------- */
async function newChat() {
  const data = await api("/api/chats", {method: "POST"});
  state.chats.unshift({id: data.id, title: data.title, pinned: false, created: Date.now()/1000});
  renderChatList();
  await openChat(data.id);
}

async function openChat(cid) {
  state.chatId = cid;
  const data = await api("/api/chats/" + cid);
  state.messages = data.messages || [];
  document.getElementById("current-chat-title").textContent = data.title;
  renderMessages();
  renderChatList();
}

function renderChatList() {
  const el = document.getElementById("chat-list");
  el.innerHTML = "";
  state.chats.forEach(c => {
    const d = document.createElement("div");
    d.className = "chat-item" + (c.id === state.chatId ? " active" : "");
    d.innerHTML = `<div class="chat-item-title">${escapeHtml(c.title)}</div>` + (c.pinned ? `<div class="pin-icon">📌</div>` : "");
    d.onclick = () => { openChat(c.id); closeAllModals(); };
    el.appendChild(d);
  });
}

function renderMessages() {
  const area = document.getElementById("chat-area");
  area.innerHTML = "";
  if (!state.messages.length) {
    const w = document.createElement("div");
    w.className = "welcome-center";
    w.innerHTML = '<svg viewBox="0 0 24 24"><path d="M13 2L4.5 13.5H11L10 22L19.5 10.5H13L13 2Z"/></svg>Привет! Я Викед. Чем помочь?';
    area.appendChild(w);
    return;
  }
  state.messages.forEach((m, i) => {
    const wrap = document.createElement("div");
    wrap.className = "message-wrapper " + (m.role === "user" ? "user" : "bot") + (m.pinned ? " pinned" : "");
    const bubble = document.createElement("div");
    bubble.className = "message";
    bubble.innerHTML = formatText(m.content);
    wrap.appendChild(bubble);
    const ctrl = document.createElement("div");
    ctrl.className = "msg-controls";
    ctrl.innerHTML = `<span onclick="openMsgModal(${i})">⋯</span>`;
    wrap.appendChild(ctrl);
    area.appendChild(wrap);
  });
  area.scrollTop = area.scrollHeight;
}

function formatText(t) {
  return escapeHtml(t).replace(/\*\*"([^"]+)"\*\*/g, '<b class="bold-text">"$1"</b>');
}
function escapeHtml(t) { return (t || "").replace(/&/g,"&amp;").replace(/</g,"&lt;").replace(/>/g,"&gt;"); }

/* ---------- Отправка ---------- */
async function sendMessage() {
  const inp = document.getElementById("text-input");
  const text = inp.value.trim();
  if (!text || !state.chatId) return;
  inp.value = "";
  state.messages.push({role: "user", content: text});
  renderMessages();
  try {
    const data = await api("/api/chat", {method: "POST", body: JSON.stringify({
      chat_id: state.chatId, message: text
    })});
    state.messages.push({role: "assistant", content: data.answer});
    renderMessages();
    if (state.callActive) speak(data.answer);
  } catch (e) {
    if (e.message !== "rate_limit") toast("Ошибка: " + e.message);
  }
}

/* ---------- Голосовой звонок ---------- */
function toggleCall() {
  if (state.callActive) { stopCall(); return; }
  if (!("webkitSpeechRecognition" in window) && !("SpeechRecognition" in window)) {
    toast("Голосовой ввод не поддерживается браузером");
    return;
  }
  state.callActive = true;
  document.getElementById("call-btn").classList.add("recording");
  startRecognition();
  toast("Звонок начат. Говорите...");
}

function startRecognition() {
  const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
  const rec = new SR();
  rec.lang = state.profile.bot_lang === "en" ? "en-US" : "ru-RU";
  rec.continuous = true;
  rec.interimResults = false;
  rec.onresult = async (ev) => {
    for (let i = ev.resultIndex; i < ev.results.length; i++) {
      if (ev.results[i].isFinal) {
        const text = ev.results[i][0].transcript.trim();
        if (text) {
          document.getElementById("text-input").value = text;
          await sendMessage();
        }
      }
    }
  };
  rec.onerror = () => {};
  rec.onend = () => { if (state.callActive) startRecognition(); };
  rec.start();
  state.recognition = rec;
}

function stopCall() {
  state.callActive = false;
  document.getElementById("call-btn").classList.remove("recording");
  if (state.recognition) { try { state.recognition.stop(); } catch (e) {} state.recognition = null; }
  if (window.speechSynthesis) speechSynthesis.cancel();
  toast("Звонок завершён");
}

function speak(text) {
  if (!window.speechSynthesis) return;
  speechSynthesis.cancel();
  const u = new SpeechSynthesisUtterance(text);
  u.lang = state.profile.bot_lang === "en" ? "en-US" : "ru-RU";
  speechSynthesis.speak(u);
}

/* ---------- Модалки ---------- */
function toggleSidebar() {
  document.getElementById("sidebar").classList.toggle("open");
  document.getElementById("overlay").classList.toggle("open");
}
function closeAllModals() {
  document.getElementById("sidebar").classList.remove("open");
  document.getElementById("overlay").classList.remove("open");
  document.getElementById("action-modal").classList.remove("open");
  document.getElementById("msg-modal").classList.remove("open");
}
function openChatActions() { document.getElementById("action-modal").classList.add("open"); document.getElementById("overlay").classList.add("open"); }
function closeActionModal() { document.getElementById("action-modal").classList.remove("open"); document.getElementById("overlay").classList.remove("open"); }
async function renameChat() {
  const t = prompt("Новое название:", document.getElementById("current-chat-title").textContent);
  if (t) {
    await api("/api/chats/" + state.chatId + "/title", {method: "POST", body: JSON.stringify({title: t})});
    document.getElementById("current-chat-title").textContent = t;
    const c = state.chats.find(x => x.id === state.chatId); if (c) c.title = t;
    renderChatList();
  }
  closeActionModal();
}
async function pinChat() {
  const data = await api("/api/chats/" + state.chatId + "/pin", {method: "POST"});
  const c = state.chats.find(x => x.id === state.chatId); if (c) c.pinned = data.pinned;
  renderChatList(); closeActionModal();
}
async function deleteChat() {
  if (!confirm("Удалить чат?")) return;
  await api("/api/chats/" + state.chatId, {method: "DELETE"});
  state.chats = state.chats.filter(x => x.id !== state.chatId);
  if (state.chats.length) await openChat(state.chats[0].id); else await newChat();
  closeActionModal();
}

function openMsgModal(i) { state.selectedMsgIdx = i; document.getElementById("msg-modal").classList.add("open"); document.getElementById("overlay").classList.add("open"); }
function closeMsgModal() { document.getElementById("msg-modal").classList.remove("open"); document.getElementById("overlay").classList.remove("open"); }
function pinMessage() {
  const m = state.messages[state.selectedMsgIdx]; if (m) { m.pinned = !m.pinned; renderMessages(); }
  closeMsgModal();
}
function copyMessage() {
  const m = state.messages[state.selectedMsgIdx]; if (m) navigator.clipboard.writeText(m.content);
  closeMsgModal();
}
function deleteMessage() {
  state.messages.splice(state.selectedMsgIdx, 1); renderMessages(); closeMsgModal();
}

/* ---------- Настройки ---------- */
function openSettings() { document.getElementById("settings-page").classList.add("open"); }
function cancelSettings() { document.getElementById("settings-page").classList.remove("open"); applySavedVisuals(); }
function setTab(t) {
  document.querySelectorAll(".sp-tab").forEach(x => x.classList.toggle("active", x.dataset.tab === t));
  document.querySelectorAll(".sp-pane").forEach(x => x.classList.toggle("active", x.id === "pane-" + t));
}

async function applySettings() {
  const payload = {
    nick: document.getElementById("name-input").value.trim(),
    about: document.getElementById("about-input").value.trim(),
    protocol: document.getElementById("proto-input").value.trim(),
    bot_lang: document.getElementById("bot-lang").value,
    app_lang: state.profile.app_lang || "ru",
    search_enabled: state.profile.search_enabled !== false,
  };
  await api("/api/profile", {method: "POST", body: JSON.stringify(payload)});
  state.profile = Object.assign(state.profile, payload);
  document.getElementById("settings-page").classList.remove("open");
  toast("Сохранено");
}

function setTheme(t, silent) {
  document.documentElement.setAttribute("data-theme", t);
  document.querySelectorAll("[data-theme]").forEach(b => b.classList.toggle("active", b.dataset.theme === t));
  state.settings.theme = t; saveVisual();
}
function applyCustomColor(kind, val, silent) {
  if (kind === "bg") { document.documentElement.style.setProperty("--bg", val); state.settings.bgColor = val; }
  else { document.documentElement.style.setProperty("--accent", val); state.settings.accent = val; }
  saveVisual();
}
function setRadius(v, silent) {
  document.documentElement.style.setProperty("--msg-radius", v + "px");
  document.getElementById("radius-val").textContent = v + " px";
  state.settings.radius = v; saveVisual();
}
function setFont(v, silent) {
  document.documentElement.style.setProperty("--fs", v + "px");
  document.getElementById("fs-val").textContent = v + " px";
  state.settings.fs = v; saveVisual();
}
function setSearch(on, silent) {
  state.profile.search_enabled = on;
  document.getElementById("search-on-btn").classList.toggle("active", on);
  document.getElementById("search-off-btn").classList.toggle("active", !on);
  if (!silent) api("/api/profile", {method: "POST", body: JSON.stringify({search_enabled: on})});
}
function resetProto() { document.getElementById("proto-input").value = ""; }
function setAppLang(l, silent) {
  state.profile.app_lang = l;
  document.getElementById("lang-ru").classList.toggle("active", l === "ru");
  document.getElementById("lang-en").classList.toggle("active", l === "en");
  document.documentElement.lang = l;
  if (!silent) api("/api/profile", {method: "POST", body: JSON.stringify({app_lang: l})});
}

/* ---------- Старт ---------- */
boot();
</script>
</body>
</html>
"""

@app.route("/")
def index():
    return FRONTEND

if __name__ == "__main__":
    port = int(os.environ.get("PORT", "5000"))
    app.run(host="0.0.0.0", port=port, threaded=True)
