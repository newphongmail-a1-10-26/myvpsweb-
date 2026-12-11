import os, sys, re, json, time, socket, signal, secrets, subprocess, threading, hmac, shutil, http.client
from pathlib import Path
from functools import wraps
from flask import Flask, request, session, jsonify, render_template, redirect, url_for, Response

BASE = Path(__file__).resolve().parent
DATA = BASE / "data"
BOTS_DIR = DATA / "bots"
META = DATA / "bots.json"
BOTS_DIR.mkdir(parents=True, exist_ok=True)

ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "")
SECRET_KEY = os.environ.get("SECRET_KEY") or secrets.token_hex(32)
PYTHON = os.environ.get("BOT_PYTHON", str(BASE / "venv" / "bin" / "python"))
if not Path(PYTHON).exists():
    PYTHON = "python3"

app = Flask(__name__)
app.secret_key = SECRET_KEY
app.config["MAX_CONTENT_LENGTH"] = 25 * 1024 * 1024
app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax",
                  PERMANENT_SESSION_LIFETIME=60 * 60 * 24 * 7)

PANEL_PORT = int(os.environ.get("PORT", 8000))
# https://your-domain (no trailing slash) — each bot's public webhook URL is built from this
PUBLIC_BASE_URL = os.environ.get("PUBLIC_BASE_URL", "").strip().strip('"\'').rstrip("/")
lock = threading.RLock()
installing = set()          # bot ids whose packages are being installed
install_sem = threading.Semaphore(1)   # one pip install at a time (RAM)
procs = {}          # bot_id -> Popen (processes started by this panel instance)
restarts = {}       # bot_id -> [timestamps] for crash-loop protection

STARTER = '''import os
from telegram import Update
from telegram.ext import Application, CommandHandler, MessageHandler, filters, ContextTypes

TOKEN = os.environ["BOT_TOKEN"]

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("Hello! The bot is running ✅")

async def echo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(update.message.text)

def main():
    app = Application.builder().token(TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, echo))
    app.run_polling()

if __name__ == "__main__":
    main()
'''

# ---------- storage ----------
def load():
    if META.exists():
        return json.loads(META.read_text())
    return {}

def save(d):
    tmp = META.with_suffix(".tmp")
    tmp.write_text(json.dumps(d, indent=2))
    os.replace(tmp, META)

def bot_dir(bid): return BOTS_DIR / bid
def log_path(bid): return bot_dir(bid) / "bot.log"

def parse_env(text):
    out = {}
    for line in (text or "").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip(); v = v.strip()
        if k.startswith("export "): k = k[7:].strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'": v = v[1:-1]
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", k):
            out[k] = v
    return out

def read_source():
    """returns (source|None, error|None). None,None = no code sent."""
    f = request.files.get("file")
    if f and f.filename:
        try: src = f.read().decode("utf-8-sig")
        except UnicodeDecodeError: return None, "File is not UTF-8 encoded"
    elif "code" in request.form:
        src = request.form["code"]
    else:
        return None, None
    try: compile(src, "bot.py", "exec")
    except SyntaxError as e: return None, f"Syntax error on line {e.lineno}: {e.msg}"
    except (ValueError, RecursionError, MemoryError) as e: return None, f"Could not read the code: {e}"
    return src, None

def python_for(bid):
    p = bot_dir(bid) / "venv" / "bin" / "python"
    return str(p) if p.exists() else PYTHON

def port_free(port):
    s_ = socket.socket()
    try:
        s_.bind(("0.0.0.0", port)); return True
    except OSError:
        return False
    finally:
        s_.close()

def public_url(bid):
    """Public HTTPS base URL of this bot (for webhook and /sms)."""
    if PUBLIC_BASE_URL:
        return f"{PUBLIC_BASE_URL}/b/{bid}"
    return ""

def eff_port(bot):
    p = parse_env(bot.get("env", "")).get("PORT") or bot.get("port")
    return int(p) if p and str(p).isdigit() else None

def free_port(d):
    used = {eff_port(b) for b in d.values()} - {None}
    port = 5000
    while port in used or port == PANEL_PORT or not port_free(port):
        port += 1
    return port

def rss_mb(pid):
    try:
        for l in open(f"/proc/{pid}/status"):
            if l.startswith("VmRSS"): return round(int(l.split()[1]) / 1024)
    except Exception:
        pass
    return None

def log_line(bid, text):
    try:
        with open(log_path(bid), "ab") as f: f.write(text.encode("utf-8", "replace"))
    except Exception:
        pass

def _install(bid, then_start):
    ok = False
    try:
        with install_sem:
            d = bot_dir(bid); venv = d / "venv"
            log_line(bid, f"\n--- [panel] installing packages {time.strftime('%H:%M:%S')} ---\n")
            if not (venv / "bin" / "python").exists():
                r = subprocess.run([sys.executable, "-m", "venv", str(venv)], capture_output=True, text=True)
                if r.returncode:
                    log_line(bid, "Failed to create venv:\n" + r.stderr); return
            p = subprocess.Popen([str(venv / "bin" / "python"), "-m", "pip", "install", "-r", str(d / "requirements.txt")],
                                 cwd=str(d), stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            with open(log_path(bid), "ab", buffering=0) as f:
                for line in p.stdout: f.write(line)
            p.wait(); ok = p.returncode == 0
            log_line(bid, "--- [panel] install " + ("finished ✅" if ok else "failed ❌ (see log above)") + " ---\n")
    except Exception as e:
        log_line(bid, f"[panel] install error: {e}\n")
    finally:
        installing.discard(bid)
    if ok and then_start:
        start_bot(bid)

def install_async(bid, then_start):
    installing.add(bid)
    threading.Thread(target=_install, args=(bid, then_start), daemon=True).start()

def read_reqs():
    f = request.files.get("reqfile")
    if f and f.filename:
        try: t = f.read(200_000).decode("utf-8-sig")
        except UnicodeDecodeError: return None
    else:
        t = request.form.get("requirements", "")
    return t if t.strip() else None

# ---------- process control ----------
def pid_alive(pid):
    if not pid: return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    # reap if it's our child and already dead
    for p in procs.values():
        if p.pid == pid and p.poll() is not None:
            return False
    return True

def is_running(bot):
    return pid_alive(bot.get("pid"))

def start_bot(bid):
    with lock:
        d = load(); bot = d.get(bid)
        if not bot: return False, "Bot not found"
        if bid in installing: return False, "Packages are installing — start the bot when it finishes"
        if is_running(bot): return True, "Already running"
        entry = bot_dir(bid) / bot.get("entry", "bot.py")
        if not entry.exists(): return False, "Code file is missing"
        lp = log_path(bid)
        if lp.exists() and lp.stat().st_size > 2_000_000:
            lp.write_text("")
        logf = open(lp, "ab", buffering=0)
        logf.write(f"\n--- start {time.strftime('%Y-%m-%d %H:%M:%S')} ---\n".encode())
        env = {k: os.environ[k] for k in ("PATH", "HOME", "LANG", "LC_ALL", "TZ") if k in os.environ}
        if not bot.get("port") and not eff_port(bot):
            bot["port"] = free_port(d)
        if bot.get("port"): env["PORT"] = str(bot["port"])
        purl = public_url(bid)
        if purl:   # webhook base URL for the bot code: RAILWAY_URL / PUBLIC_URL / WEBHOOK_BASE_URL
            env.update({"RAILWAY_URL": purl, "PUBLIC_URL": purl, "WEBHOOK_BASE_URL": purl})
        env.update(parse_env(bot.get("env", "")))
        env.update({"BOT_TOKEN": bot["token"], "PYTHONUNBUFFERED": "1"})
        p = subprocess.Popen([python_for(bid), "-u", str(entry)], cwd=str(bot_dir(bid)), env=env,
                             stdout=logf, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                             start_new_session=True)
        procs[bid] = p
        bot["pid"] = p.pid; bot["desired"] = True
        d[bid] = bot; save(d)
        return True, "Bot started"

def stop_bot(bid, keep_desired=False):
    with lock:
        d = load(); bot = d.get(bid)
        if not bot: return False, "Bot not found"
        pid = bot.get("pid")
        if pid and pid_alive(pid):
            try: os.killpg(pid, signal.SIGTERM)
            except ProcessLookupError: pass
            for _ in range(50):
                if not pid_alive(pid): break
                time.sleep(0.1)
            if pid_alive(pid):
                try: os.killpg(pid, signal.SIGKILL)
                except ProcessLookupError: pass
        if bid in procs:
            try: procs[bid].wait(timeout=1)
            except Exception: pass
            procs.pop(bid, None)
        bot["pid"] = None
        if not keep_desired: bot["desired"] = False
        d[bid] = bot; save(d)
        return True, "Bot stopped"

def watchdog():
    """Restart bots that should be running but died (crash-loop protected)."""
    while True:
        time.sleep(8)
        try:
            with lock:
                for bid, bot in list(load().items()):
                    if bot.get("desired") and bid not in installing and not is_running(bot):
                        now = time.time()
                        hist = [t for t in restarts.get(bid, []) if now - t < 300]
                        if len(hist) >= 5:
                            continue
                        restarts[bid] = hist + [now]
                        with open(log_path(bid), "ab") as f:
                            f.write(b"\n[panel] bot crashed - auto-restarting\n")
                        start_bot(bid)
        except Exception as e:
            print("watchdog error:", e)

_started = False
def boot():
    global _started
    if _started: return
    _started = True
    threading.Thread(target=watchdog, daemon=True).start()
boot()

# ---------- public reverse proxy: https://DOMAIN/b/<bot_id>/... -> the bot's own PORT ----------
# Telegram webhooks and SMS forwarders arrive here without a login; secret/token checks stay in the bot code.
_HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te",
        "trailers", "transfer-encoding", "upgrade", "host", "content-length"}

@app.route("/b/<bid>/", defaults={"rest": ""}, methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"])
@app.route("/b/<bid>/<path:rest>", methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"])
def bot_proxy(bid, rest):
    b = load().get(bid)
    if not b or not is_running(b):
        return jsonify(error="bot not running"), 503
    port = eff_port(b)
    if not port:
        return jsonify(error="bot has no port"), 503
    path = "/" + rest
    if request.query_string:
        path += "?" + request.query_string.decode("latin-1")
    headers = {k: v for k, v in request.headers if k.lower() not in _HOP}
    headers["X-Forwarded-For"] = request.headers.get("X-Forwarded-For", request.remote_addr or "")
    headers["X-Forwarded-Proto"] = request.headers.get("X-Forwarded-Proto", request.scheme)
    try:
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
        c.request(request.method, path, body=request.get_data() or None, headers=headers)
        r = c.getresponse(); data = r.read(); c.close()
    except Exception as e:
        return jsonify(error=f"bot unreachable: {e.__class__.__name__}"), 502
    out = Response(data, status=r.status)
    for k, v in r.getheaders():
        if k.lower() not in _HOP:
            out.headers[k] = v
    return out

# ---------- auth ----------
def login_required(f):
    @wraps(f)
    def w(*a, **k):
        if not session.get("ok"):
            if request.path.startswith("/api/"):
                return jsonify(error="Please log in"), 401
            return redirect(url_for("login"))
        return f(*a, **k)
    return w

@app.route("/login", methods=["GET", "POST"])
def login():
    err = None
    if request.method == "POST":
        if ADMIN_PASSWORD and hmac.compare_digest(request.form.get("password", ""), ADMIN_PASSWORD):
            session.permanent = True; session["ok"] = True
            return redirect(url_for("index"))
        time.sleep(1); err = "Incorrect password"
    if not ADMIN_PASSWORD:
        err = "ADMIN_PASSWORD is not set (check the .env file)"
    return render_template("login.html", err=err)

@app.route("/logout")
def logout():
    session.clear(); return redirect(url_for("login"))

@app.route("/")
@login_required
def index():
    return render_template("index.html", starter=STARTER)

# ---------- api ----------
def view(bid, b):
    return {"id": bid, "name": b["name"], "running": is_running(b), "desired": b.get("desired", False),
            "token_hint": "…" + b["token"][-6:], "created": b.get("created"),
            "installing": bid in installing, "port": eff_port(b), "public_url": public_url(bid),
            "rss": rss_mb(b.get("pid")) if is_running(b) else None}

@app.get("/api/bots")
@login_required
def list_bots():
    return jsonify([view(i, b) for i, b in load().items()])

@app.post("/api/bots")
@login_required
def create_bot():
    name = (request.form.get("name") or "").strip()[:60]; token = (request.form.get("token") or "").strip()
    if not name or ":" not in token:
        return jsonify(error="Enter a name and a valid bot token"), 400
    src, err = read_source()
    if err: return jsonify(error=err), 400
    reqs = read_reqs()
    bid = secrets.token_hex(4)
    bot_dir(bid).mkdir(parents=True)
    (bot_dir(bid) / "bot.py").write_text(src if src is not None else STARTER, encoding="utf-8")
    with lock:
        d = load()
        d[bid] = {"name": name, "token": token, "entry": "bot.py", "pid": None, "desired": False,
                  "env": request.form.get("env", ""), "created": time.strftime("%Y-%m-%d %H:%M")}
        d[bid]["port"] = free_port(d)
        save(d)
    if reqs is not None:
        (bot_dir(bid) / "requirements.txt").write_text(reqs, encoding="utf-8")
        install_async(bid, True)
        return jsonify(id=bid, message="Installing packages — the bot will start when done (see logs)")
    ok, msg = start_bot(bid)
    return jsonify(id=bid, message=msg)

def need(bid):
    b = load().get(bid)
    if not b: raise KeyError
    return b

@app.errorhandler(KeyError)
def nf(e): return jsonify(error="Bot not found"), 404

@app.errorhandler(413)
def too_big(e): return jsonify(error="File is larger than 25 MB"), 413

@app.post("/api/bots/<bid>/<action>")
@login_required
def action(bid, action):
    need(bid)
    if action == "start": ok, m = start_bot(bid)
    elif action == "stop": ok, m = stop_bot(bid)
    elif action == "restart":
        stop_bot(bid); ok, m = start_bot(bid)
    else: return jsonify(error="Unknown action"), 400
    return jsonify(ok=ok, message=m)

@app.delete("/api/bots/<bid>")
@login_required
def delete_bot(bid):
    need(bid); stop_bot(bid)
    with lock:
        d = load(); d.pop(bid, None); save(d)
    shutil.rmtree(bot_dir(bid), ignore_errors=True)
    return jsonify(ok=True)

@app.get("/api/bots/<bid>/logs")
@login_required
def logs(bid):
    need(bid); lp = log_path(bid)
    if not lp.exists(): return jsonify(logs="")
    with open(lp, "rb") as f:
        f.seek(0, 2); size = f.tell(); f.seek(max(0, size - 20000))
        return jsonify(logs=f.read().decode("utf-8", "replace"))

@app.route("/api/bots/<bid>/config", methods=["GET", "POST"])
@login_required
def config(bid):
    b = need(bid); fp = bot_dir(bid) / "bot.py"
    if request.method == "GET":
        size = fp.stat().st_size if fp.exists() else 0
        rp = bot_dir(bid) / "requirements.txt"
        out = {"size": size, "env": b.get("env", ""), "port": eff_port(b),
               "requirements": rp.read_text(encoding="utf-8") if rp.exists() else "",
               "own_env": (bot_dir(bid) / "venv").exists()}
        if size <= 200_000: out["code"] = fp.read_text(encoding="utf-8")
        return jsonify(out)
    src, err = read_source()
    if err: return jsonify(error=err), 400
    with lock:
        d = load(); b = d[bid]
        if src is not None: fp.write_text(src, encoding="utf-8")
        if "env" in request.form: b["env"] = request.form["env"]
        t = (request.form.get("token") or "").strip()
        if t:
            if ":" not in t: return jsonify(error="Invalid token"), 400
            b["token"] = t
        d[bid] = b; save(d)
    reqs = read_reqs()
    restart = request.form.get("restart") == "1"
    msg = "Saved"
    if reqs is not None:
        (bot_dir(bid) / "requirements.txt").write_text(reqs, encoding="utf-8")
        if restart: stop_bot(bid)
        install_async(bid, restart)
        msg = "Installing packages" + (" — the bot will restart when done" if restart else "") + " (see logs)"
    elif restart:
        stop_bot(bid); start_bot(bid); msg = "Saved and restarted"
    return jsonify(ok=True, message=msg)

@app.get("/api/bots/<bid>/webhook")
@login_required
def webhook_info(bid):
    """Ask Telegram what webhook it has for this bot (token is masked in the reply)."""
    import urllib.request
    b = need(bid)
    try:
        with urllib.request.urlopen(f"https://api.telegram.org/bot{b['token']}/getWebhookInfo", timeout=10) as r:
            res = json.loads(r.read().decode()).get("result", {})
    except Exception as e:
        return jsonify(error=f"Could not reach Telegram: {e.__class__.__name__}"), 502
    url = (res.get("url") or "").replace(b["token"], "<TOKEN>")
    return jsonify(url=url, pending=res.get("pending_update_count", 0),
                   last_error=res.get("last_error_message", ""), mode="webhook" if url else "polling / none")

pip_state = {"running": False, "ok": None, "output": ""}

def _pip_worker(pkgs):
    try:
        p = subprocess.Popen([PYTHON, "-m", "pip", "install", "--upgrade", *pkgs],
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        for line in p.stdout:
            pip_state["output"] = (pip_state["output"] + line)[-6000:]
        p.wait(); pip_state["ok"] = (p.returncode == 0)
    except Exception as e:
        pip_state["output"] += f"\n{e}"; pip_state["ok"] = False
    finally:
        pip_state["running"] = False

@app.route("/api/pip", methods=["GET", "POST"])
@login_required
def pip_install():
    if request.method == "GET": return jsonify(pip_state)
    if pip_state["running"]: return jsonify(error="Another install is already running"), 409
    pkgs = (request.get_json(force=True).get("packages") or "").split()
    if not pkgs or any(p.startswith("-") for p in pkgs):
        return jsonify(error="Enter package names"), 400
    pip_state.update(running=True, ok=None, output="")
    threading.Thread(target=_pip_worker, args=(pkgs,), daemon=True).start()
    return jsonify(ok=True)

@app.get("/api/system")
@login_required
def system():
    load1 = os.getloadavg()[0]
    mem = {}
    try:
        for l in open("/proc/meminfo"):
            k, v = l.split(":"); mem[k] = int(v.split()[0])
        used = round((mem["MemTotal"] - mem["MemAvailable"]) / 1024)
        total = round(mem["MemTotal"] / 1024)
    except Exception:
        used = total = 0
    du = shutil.disk_usage("/")
    return jsonify(load=round(load1, 2), mem_used=used, mem_total=total,
                   disk_used=round(du.used / 2**30, 1), disk_total=round(du.total / 2**30, 1))

if __name__ == "__main__":
    app.run("0.0.0.0", int(os.environ.get("PORT", 8000)))
