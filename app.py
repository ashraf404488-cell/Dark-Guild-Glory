# -*- coding: utf-8 -*-
# ==============================================================================
#  BD+IND GLORY — Full Web Control System (JXE UI Architecture + BD+IND Engine)
#  Routes: /login, /dashboard, /index, /admin-panel + full REST API
# ==============================================================================

import asyncio
import hashlib
import json
import os
import re
import secrets
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta
import aiohttp
import aiohttp.web

CURRENT_DIR = os.path.dirname(os.path.abspath(__file__))
WEB_HOST = os.environ.get("WEB_HOST", "0.0.0.0")
WEB_PORT = int(os.environ.get("WEB_PORT", "20000"))
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "dark")

MAIN_SCRIPT = os.path.join(CURRENT_DIR, "main.py")
TEMPLATES_DIR = os.path.join(CURRENT_DIR, "templates")
ASSETS_DIR = os.path.join(CURRENT_DIR, "assets")

USERS_FILE = os.path.join(CURRENT_DIR, "users.json")
COUPONS_FILE = os.path.join(CURRENT_DIR, "coupons.json")
NOTICES_FILE = os.path.join(CURRENT_DIR, "notices.json")
GLORY_FILE = os.path.join(CURRENT_DIR, "glory.json")
CLAN_STATE_FILE = os.path.join(CURRENT_DIR, "clan_state.json")
CLAN_HISTORY_FILE = os.path.join(CURRENT_DIR, "clan_history.json")
ACCOUNTS_FILE = os.path.join(CURRENT_DIR, "accounts.json")

os.makedirs(TEMPLATES_DIR, exist_ok=True)
os.makedirs(ASSETS_DIR, exist_ok=True)

ANSI_RE = re.compile(r"\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])")


def load_json(path, default):
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return default


def save_json(path, data):
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
    except Exception:
        pass


def hash_pw(pw: str) -> str:
    return hashlib.sha256(pw.encode("utf-8")).hexdigest()


# In-memory sessions & process state
SESSIONS = {}        # token -> username
ADMIN_SESSIONS = set()
LOGS = []
STATE_LOCK = threading.Lock()
RUNNING_PROC = None
PROC_START_TIME = None
ACTIVE_GUILDS = {}   # guild_id -> dict


def add_log(msg: str, level: str = "INFO"):
    ts = datetime.now().strftime("%H:%M:%S")
    clean = ANSI_RE.sub("", str(msg)).rstrip()
    if not clean:
        return
    with STATE_LOCK:
        LOGS.append({"time": ts, "level": level, "msg": clean, "text": f"[{ts}] {clean}"})
        if len(LOGS) > 500:
            LOGS.pop(0)


def reader_thread(proc):
    global RUNNING_PROC
    try:
        for line in iter(proc.stdout.readline, ""):
            add_log(line, "ENGINE")
    finally:
        rc = proc.wait()
        with STATE_LOCK:
            RUNNING_PROC = None
        add_log(f"BD+IND GLORY engine exited (code={rc})", "WARN")


def start_engine(stdin_payloads=None):
    global RUNNING_PROC, PROC_START_TIME
    with STATE_LOCK:
        if RUNNING_PROC is not None and RUNNING_PROC.poll() is None:
            if stdin_payloads:
                for p in stdin_payloads:
                    try:
                        RUNNING_PROC.stdin.write(str(p) + "\n")
                        RUNNING_PROC.stdin.flush()
                        add_log(f"Sent input to engine: {p}", "CMD")
                    except Exception as e:
                        add_log(f"Input write failed: {e}", "ERR")
            return True, RUNNING_PROC.pid, "already_running"

        if not os.path.exists(MAIN_SCRIPT):
            return False, None, "main.py not found"

        PROC_START_TIME = time.time()
        RUNNING_PROC = subprocess.Popen(
            [sys.executable, "-u", MAIN_SCRIPT],
            cwd=CURRENT_DIR,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
        pid = RUNNING_PROC.pid

    add_log(f"Started BD+IND GLORY main.py (PID {pid})", "OK")
    threading.Thread(target=reader_thread, args=(RUNNING_PROC,), daemon=True).start()

    if stdin_payloads:
        def delayed_feed():
            time.sleep(1.5)
            for p in stdin_payloads:
                try:
                    with STATE_LOCK:
                        if RUNNING_PROC and RUNNING_PROC.poll() is None:
                            RUNNING_PROC.stdin.write(str(p) + "\n")
                            RUNNING_PROC.stdin.flush()
                            add_log(f"Sent initial input: {p}", "CMD")
                    time.sleep(0.6)
                except Exception as e:
                    add_log(f"Initial input error: {e}", "ERR")
        threading.Thread(target=delayed_feed, daemon=True).start()

    return True, pid, "started"


def stop_engine():
    global RUNNING_PROC
    with STATE_LOCK:
        if RUNNING_PROC is None or RUNNING_PROC.poll() is not None:
            return False, "No running engine process"
        pid = RUNNING_PROC.pid
        RUNNING_PROC.terminate()
    add_log(f"Terminated engine PID {pid}", "WARN")
    return True, f"Stopped PID {pid}"


def get_session_user(request: aiohttp.web.Request):
    token = request.cookies.get("session_token") or request.headers.get("Authorization", "").replace("Bearer ", "").strip()
    if not token:
        return None, None
    uname = SESSIONS.get(token)
    if not uname:
        return None, None
    users = load_json(USERS_FILE, {})
    u = users.get(uname)
    if not u:
        return None, None
    return uname, u


def is_admin_req(request: aiohttp.web.Request) -> bool:
    atoken = request.cookies.get("admin_token") or request.headers.get("X-Admin-Token", "")
    return atoken in ADMIN_SESSIONS


def serve_template(filename: str):
    async def handler(request: aiohttp.web.Request):
        path = os.path.join(TEMPLATES_DIR, filename)
        if not os.path.exists(path):
            return aiohttp.web.Response(text=f"Missing template: {filename}", status=404)
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            html = f.read()
        return aiohttp.web.Response(text=html, content_type="text/html")
    return handler


# ==================== CORE & LOGS APIs ====================
async def api_ping(request):
    return aiohttp.web.json_response({"ok": True, "brand": "BD+IND GLORY", "time": time.time()})


async def api_stats(request):
    with STATE_LOCK:
        is_run = RUNNING_PROC is not None and RUNNING_PROC.poll() is None
        pid = RUNNING_PROC.pid if is_run else None
        logs_copy = list(LOGS[-150:])
    glory_data = load_json(GLORY_FILE, {"glory": 0})
    accounts = load_json(ACCOUNTS_FILE, [])
    uptime = str(timedelta(seconds=int(time.time() - PROC_START_TIME))) if (is_run and PROC_START_TIME) else "00:00:00"
    return aiohttp.web.json_response({
        "ok": True,
        "running": is_run,
        "pid": pid,
        "uptime": uptime,
        "glory": glory_data.get("glory", 0),
        "total_glory": glory_data.get("glory", 0),
        "active_accounts": len(accounts) if isinstance(accounts, list) else len(accounts.keys()),
        "total_accounts": len(accounts) if isinstance(accounts, list) else len(accounts.keys()),
        "active_teams": len(ACTIVE_GUILDS),
        "logs": [x["text"] for x in logs_copy],
        "log_entries": logs_copy,
    })


async def api_state(request):
    return await api_stats(request)


async def api_progress(request):
    with STATE_LOCK:
        is_run = RUNNING_PROC is not None and RUNNING_PROC.poll() is None
        logs_copy = [x["text"] for x in LOGS[-80:]]
    glory_data = load_json(GLORY_FILE, {"glory": 0})
    return aiohttp.web.json_response({
        "ok": True,
        "running": is_run,
        "glory": glory_data.get("glory", 0),
        "guilds": list(ACTIVE_GUILDS.values()),
        "logs": logs_copy,
    })


async def api_logs_clear(request):
    with STATE_LOCK:
        LOGS.clear()
    return aiohttp.web.json_response({"ok": True, "message": "Logs cleared"})


# ==================== ENGINE / ACCOUNT / SQUAD APIs ====================
async def api_create_team(request):
    data = await request.json() if request.can_read_body else {}
    clan_id = str(data.get("clan_id") or data.get("guild_id") or "").strip()
    region = str(data.get("region") or "BD").strip().upper()
    count = int(data.get("count") or 4)
    inputs = [x for x in [clan_id, region, str(count)] if x]
    ok, pid, status = start_engine(inputs if clan_id else None)
    if clan_id:
        ACTIVE_GUILDS[clan_id] = {
            "guild_id": clan_id,
            "clan_id": clan_id,
            "region": region,
            "count": count,
            "status": "running",
            "started_at": time.time(),
        }
    return aiohttp.web.json_response({"ok": ok, "pid": pid, "status": status, "message": f"Engine {status} (PID {pid})"})


async def api_account_add(request):
    data = await request.json() if request.can_read_body else {}
    uid = str(data.get("uid") or data.get("account") or data.get("input") or "").strip()
    accounts = load_json(ACCOUNTS_FILE, [])
    if not isinstance(accounts, list):
        accounts = []
    if uid:
        accounts.append({"uid": uid, "added_at": time.time(), "paused": False})
        save_json(ACCOUNTS_FILE, accounts)
        ok, pid, _ = start_engine([uid])
        return aiohttp.web.json_response({"ok": ok, "pid": pid, "message": f"Added & sent {uid}"})
    ok, pid, status = start_engine()
    return aiohttp.web.json_response({"ok": ok, "pid": pid, "message": f"Engine {status}"})


async def api_account_delete(request):
    data = await request.json() if request.can_read_body else {}
    uid = str(data.get("uid") or "").strip()
    accounts = load_json(ACCOUNTS_FILE, [])
    if isinstance(accounts, list) and uid:
        accounts = [a for a in accounts if str(a.get("uid")) != uid]
        save_json(ACCOUNTS_FILE, accounts)
    return aiohttp.web.json_response({"ok": True, "message": "Removed"})


async def api_account_refresh(request):
    return await api_stats(request)


async def api_account_pause(request):
    ok, msg = stop_engine()
    return aiohttp.web.json_response({"ok": ok, "message": msg})


async def api_account_pause_all(request):
    ok, msg = stop_engine()
    return aiohttp.web.json_response({"ok": ok, "message": msg})


async def api_account_restart(request):
    stop_engine()
    await asyncio.sleep(0.5)
    ok, pid, status = start_engine()
    return aiohttp.web.json_response({"ok": ok, "pid": pid, "message": f"Restarted ({status}, PID {pid})"})


async def api_teams(request):
    accounts = load_json(ACCOUNTS_FILE, [])
    return aiohttp.web.json_response({
        "ok": True,
        "teams": list(ACTIVE_GUILDS.values()),
        "accounts": accounts if isinstance(accounts, list) else [],
    })


async def api_team_delete(request):
    data = await request.json() if request.can_read_body else {}
    gid = str(data.get("guild_id") or data.get("clan_id") or "").strip()
    if gid in ACTIVE_GUILDS:
        del ACTIVE_GUILDS[gid]
    if not ACTIVE_GUILDS:
        stop_engine()
    return aiohttp.web.json_response({"ok": True, "message": "Guild task stopped"})


async def api_clan_info(request):
    cid = request.query.get("clan_id", "").strip()
    info = ACTIVE_GUILDS.get(cid, {"clan_id": cid, "status": "idle", "glory": load_json(GLORY_FILE, {}).get("glory", 0)})
    return aiohttp.web.json_response({"ok": True, "clan": info})


# ==================== AUTH & USER PORTAL APIs ====================
async def api_register(request):
    data = await request.json()
    username = str(data.get("username", "")).strip()
    password = str(data.get("password", "")).strip()
    if len(username) < 3 or len(password) < 4:
        return aiohttp.web.json_response({"ok": False, "error": "Username (3+) and password (4+) required"}, status=400)
    users = load_json(USERS_FILE, {})
    if username in users:
        return aiohttp.web.json_response({"ok": False, "error": "Username already exists"}, status=400)
    users[username] = {
        "password": hash_pw(password),
        "credits": 10,
        "created": time.time(),
        "guilds": [],
    }
    save_json(USERS_FILE, users)
    token = secrets.token_hex(24)
    SESSIONS[token] = username
    resp = aiohttp.web.json_response({"ok": True, "username": username, "credits": 10})
    resp.set_cookie("session_token", token, httponly=True, path="/")
    return resp


async def api_login(request):
    data = await request.json()
    username = str(data.get("username", "")).strip()
    password = str(data.get("password", "")).strip()
    users = load_json(USERS_FILE, {})
    u = users.get(username)
    if not u or u.get("password") != hash_pw(password):
        return aiohttp.web.json_response({"ok": False, "error": "Invalid username or password"}, status=401)
    token = secrets.token_hex(24)
    SESSIONS[token] = username
    resp = aiohttp.web.json_response({"ok": True, "username": username, "credits": u.get("credits", 0)})
    resp.set_cookie("session_token", token, httponly=True, path="/")
    return resp


async def api_logout(request):
    token = request.cookies.get("session_token")
    if token in SESSIONS:
        del SESSIONS[token]
    atoken = request.cookies.get("admin_token")
    if atoken in ADMIN_SESSIONS:
        ADMIN_SESSIONS.remove(atoken)
    resp = aiohttp.web.json_response({"ok": True})
    resp.del_cookie("session_token", path="/")
    resp.del_cookie("admin_token", path="/")
    return resp


async def api_me(request):
    uname, u = get_session_user(request)
    if not uname:
        return aiohttp.web.json_response({"ok": False, "authenticated": False}, status=401)
    return aiohttp.web.json_response({
        "ok": True,
        "authenticated": True,
        "username": uname,
        "credits": u.get("credits", 0),
        "guilds": u.get("guilds", []),
    })


async def api_redeem(request):
    uname, u = get_session_user(request)
    if not uname:
        return aiohttp.web.json_response({"ok": False, "error": "Unauthorized"}, status=401)
    data = await request.json()
    code = str(data.get("code", "")).strip().upper()
    coupons = load_json(COUPONS_FILE, {})
    c = coupons.get(code)
    if not c:
        return aiohttp.web.json_response({"ok": False, "error": "Invalid coupon code"}, status=400)
    if c.get("used_by"):
        return aiohttp.web.json_response({"ok": False, "error": "Coupon already used"}, status=400)
    c["used_by"] = uname
    c["used_at"] = time.time()
    save_json(COUPONS_FILE, coupons)

    users = load_json(USERS_FILE, {})
    users[uname]["credits"] = users[uname].get("credits", 0) + int(c.get("credits", 0))
    save_json(USERS_FILE, users)
    return aiohttp.web.json_response({"ok": True, "credits": users[uname]["credits"], "added": c.get("credits", 0)})


async def api_user_start_guild(request):
    uname, u = get_session_user(request)
    if not uname:
        return aiohttp.web.json_response({"ok": False, "error": "Unauthorized"}, status=401)
    data = await request.json()
    guild_id = str(data.get("guild_id") or data.get("clan_id") or "").strip()
    region = str(data.get("region") or "BD").strip().upper()
    count = int(data.get("count") or 4)
    if not guild_id:
        return aiohttp.web.json_response({"ok": False, "error": "Guild/Clan ID required"}, status=400)

    users = load_json(USERS_FILE, {})
    cur_credits = users[uname].get("credits", 0)
    if cur_credits < count:
        return aiohttp.web.json_response({"ok": False, "error": f"Insufficient credits ({cur_credits} < {count})"}, status=400)

    users[uname]["credits"] = cur_credits - count
    entry = {"guild_id": guild_id, "clan_id": guild_id, "count": count, "region": region, "at": time.time()}
    users[uname].setdefault("guilds", []).append(entry)
    save_json(USERS_FILE, users)

    hist = load_json(CLAN_HISTORY_FILE, [])
    if isinstance(hist, list):
        hist.append({"user": uname, **entry})
        save_json(CLAN_HISTORY_FILE, hist[-200:])

    ACTIVE_GUILDS[guild_id] = {**entry, "status": "running", "user": uname}
    ok, pid, status = start_engine([guild_id, region, str(count)])
    return aiohttp.web.json_response({
        "ok": ok,
        "pid": pid,
        "status": status,
        "credits": users[uname]["credits"],
        "message": f"Guild {guild_id} ({region}) started on BD+IND GLORY engine!",
    })


async def api_change_password(request):
    uname, _ = get_session_user(request)
    if not uname:
        return aiohttp.web.json_response({"ok": False, "error": "Unauthorized"}, status=401)
    data = await request.json()
    new_pw = str(data.get("new_password", "")).strip()
    if len(new_pw) < 4:
        return aiohttp.web.json_response({"ok": False, "error": "Password too short"}, status=400)
    users = load_json(USERS_FILE, {})
    users[uname]["password"] = hash_pw(new_pw)
    save_json(USERS_FILE, users)
    return aiohttp.web.json_response({"ok": True, "message": "Password updated"})


async def api_squad_info(request):
    cid = request.query.get("clan_id", "").strip()
    return aiohttp.web.json_response({
        "ok": True,
        "clan_id": cid,
        "active": cid in ACTIVE_GUILDS,
        "details": ACTIVE_GUILDS.get(cid, {}),
    })


async def api_history(request):
    uname, u = get_session_user(request)
    if not uname:
        return aiohttp.web.json_response({"ok": False, "error": "Unauthorized"}, status=401)
    return aiohttp.web.json_response({"ok": True, "history": u.get("guilds", [])})


async def api_notices(request):
    notices = load_json(NOTICES_FILE, [])
    active = [n for n in notices if n.get("active", True)]
    return aiohttp.web.json_response({"ok": True, "notices": active})


# ==================== ADMIN PANEL APIs ====================
async def api_admin_login(request):
    data = await request.json()
    pw = str(data.get("password", "")).strip()
    if pw != ADMIN_PASSWORD:
        return aiohttp.web.json_response({"ok": False, "error": "Wrong admin password"}, status=401)
    atoken = secrets.token_hex(24)
    ADMIN_SESSIONS.add(atoken)
    resp = aiohttp.web.json_response({"ok": True})
    resp.set_cookie("admin_token", atoken, httponly=True, path="/")
    return resp


async def api_admin_create_coupon(request):
    if not is_admin_req(request):
        return aiohttp.web.json_response({"ok": False, "error": "Admin auth required"}, status=401)
    data = await request.json()
    credits_val = int(data.get("credits", 10))
    prefix = str(data.get("prefix", "BDIND")).strip().upper() or "BDIND"
    code = f"{prefix}-{secrets.token_hex(4).upper()}"
    coupons = load_json(COUPONS_FILE, {})
    coupons[code] = {"credits": credits_val, "created": time.time(), "used_by": None, "used_at": None}
    save_json(COUPONS_FILE, coupons)
    return aiohttp.web.json_response({"ok": True, "code": code, "credits": credits_val})


async def api_admin_coupons(request):
    if not is_admin_req(request):
        return aiohttp.web.json_response({"ok": False, "error": "Admin auth required"}, status=401)
    return aiohttp.web.json_response({"ok": True, "coupons": load_json(COUPONS_FILE, {})})


async def api_admin_users(request):
    if not is_admin_req(request):
        return aiohttp.web.json_response({"ok": False, "error": "Admin auth required"}, status=401)
    users = load_json(USERS_FILE, {})
    clean_users = {
        k: {"credits": v.get("credits", 0), "created": v.get("created"), "guilds_count": len(v.get("guilds", []))}
        for k, v in users.items()
    }
    return aiohttp.web.json_response({"ok": True, "users": clean_users})


async def api_admin_add_credits(request):
    if not is_admin_req(request):
        return aiohttp.web.json_response({"ok": False, "error": "Admin auth required"}, status=401)
    data = await request.json()
    uname = str(data.get("username", "")).strip()
    amount = int(data.get("credits", 0))
    users = load_json(USERS_FILE, {})
    if uname not in users:
        return aiohttp.web.json_response({"ok": False, "error": "User not found"}, status=404)
    users[uname]["credits"] = users[uname].get("credits", 0) + amount
    save_json(USERS_FILE, users)
    return aiohttp.web.json_response({"ok": True, "username": uname, "credits": users[uname]["credits"]})


async def api_admin_notices(request):
    return aiohttp.web.json_response({"ok": True, "notices": load_json(NOTICES_FILE, [])})


async def api_admin_notice_create(request):
    if not is_admin_req(request):
        return aiohttp.web.json_response({"ok": False, "error": "Admin auth required"}, status=401)
    data = await request.json()
    title = str(data.get("title", "NOTICE")).strip()
    message = str(data.get("message", "")).strip()
    notices = load_json(NOTICES_FILE, [])
    nid = secrets.token_hex(6)
    notices.insert(0, {"id": nid, "title": title, "message": message, "active": True, "created": time.time()})
    save_json(NOTICES_FILE, notices)
    return aiohttp.web.json_response({"ok": True, "id": nid})


async def api_admin_notice_dismiss(request):
    if not is_admin_req(request):
        return aiohttp.web.json_response({"ok": False, "error": "Admin auth required"}, status=401)
    data = await request.json()
    nid = str(data.get("id", "")).strip()
    notices = load_json(NOTICES_FILE, [])
    for n in notices:
        if n.get("id") == nid:
            n["active"] = False
    save_json(NOTICES_FILE, notices)
    return aiohttp.web.json_response({"ok": True})


async def api_admin_stats(request):
    users = load_json(USERS_FILE, {})
    coupons = load_json(COUPONS_FILE, {})
    with STATE_LOCK:
        is_run = RUNNING_PROC is not None and RUNNING_PROC.poll() is None
    return aiohttp.web.json_response({
        "ok": True,
        "total_users": len(users),
        "total_coupons": len(coupons),
        "active_guilds": len(ACTIVE_GUILDS),
        "engine_running": is_run,
    })


async def api_admin_history(request):
    return aiohttp.web.json_response({"ok": True, "history": load_json(CLAN_HISTORY_FILE, [])})


def create_web_app() -> aiohttp.web.Application:
    app = aiohttp.web.Application()

    # HTML Pages (same JXE routing structure)
    app.router.add_get("/", serve_template("login.html"))
    app.router.add_get("/login", serve_template("login.html"))
    app.router.add_get("/dashboard", serve_template("dashboard.html"))
    app.router.add_get("/index", serve_template("index.html"))
    app.router.add_get("/admin-panel", serve_template("admin.html"))
    app.router.add_get("/admin-panel/", serve_template("admin.html"))

    if os.path.exists(ASSETS_DIR):
        app.router.add_static("/assets/", ASSETS_DIR, name="assets")

    # Core & Stats APIs
    app.router.add_get("/api/ping", api_ping)
    app.router.add_get("/api/stats", api_stats)
    app.router.add_get("/api/state", api_state)
    app.router.add_get("/api/progress", api_progress)
    app.router.add_post("/api/logs/clear", api_logs_clear)

    # Engine & Squad APIs
    app.router.add_post("/api/create_team", api_create_team)
    app.router.add_post("/api/account/add", api_account_add)
    app.router.add_post("/api/account/delete", api_account_delete)
    app.router.add_post("/api/account/refresh", api_account_refresh)
    app.router.add_post("/api/account/pause", api_account_pause)
    app.router.add_post("/api/account/pause_all", api_account_pause_all)
    app.router.add_post("/api/account/restart", api_account_restart)
    app.router.add_get("/api/teams", api_teams)
    app.router.add_post("/api/team/delete", api_team_delete)
    app.router.add_get("/api/clan/info", api_clan_info)

    # Auth & User Portal APIs
    app.router.add_post("/api/auth/register", api_register)
    app.router.add_post("/api/auth/login", api_login)
    app.router.add_post("/api/auth/logout", api_logout)
    app.router.add_get("/api/auth/me", api_me)
    app.router.add_post("/api/user/redeem", api_redeem)
    app.router.add_post("/api/user/start_guild", api_user_start_guild)
    app.router.add_post("/api/user/change_password", api_change_password)
    app.router.add_get("/api/user/squad_info", api_squad_info)
    app.router.add_get("/api/user/history", api_history)
    app.router.add_get("/api/notices", api_notices)

    # Admin APIs
    app.router.add_post("/api/admin/login", api_admin_login)
    app.router.add_post("/api/admin/coupon/create", api_admin_create_coupon)
    app.router.add_get("/api/admin/coupons", api_admin_coupons)
    app.router.add_get("/api/admin/users", api_admin_users)
    app.router.add_post("/api/admin/credits/add", api_admin_add_credits)
    app.router.add_get("/api/admin/notices", api_admin_notices)
    app.router.add_post("/api/admin/notice/create", api_admin_notice_create)
    app.router.add_post("/api/admin/notice/dismiss", api_admin_notice_dismiss)
    app.router.add_get("/api/admin/stats", api_admin_stats)
    app.router.add_get("/api/admin/history", api_admin_history)

    return app


async def main():
    print("======================================================")
    print("   BD+IND GLORY — Full HTML Web Control System")
    print(f"   User Login / Portal : http://localhost:{WEB_PORT}/")
    print(f"   Live Control Index  : http://localhost:{WEB_PORT}/index")
    print(f"   Admin Panel         : http://localhost:{WEB_PORT}/admin-panel")
    print("======================================================")
    app = create_web_app()
    runner = aiohttp.web.AppRunner(app)
    await runner.setup()
    site = aiohttp.web.TCPSite(runner, WEB_HOST, WEB_PORT)
    await site.start()
    while True:
        await asyncio.sleep(3600)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        stop_engine()
        print("\nServer stopped.")
