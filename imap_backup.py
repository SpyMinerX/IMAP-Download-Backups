#!/usr/bin/env python3
"""IMAP Backup - download a whole IMAP mailbox to a USB drive and browse it again.

Run:  python3 imap_backup.py      (opens http://127.0.0.1:<port> in your browser)

Storage format (plain, standard, no lock-in):
    <drive>/IMAP-Backup/backup.json                      marks the drive as a backup location
    <drive>/IMAP-Backup/<user@host>/account.json         connection info (NO password)
    <drive>/IMAP-Backup/<user@host>/<Folder>/<Sub>/*.eml one RFC-822 .eml per mail,
                                                         attachments included inside.
.eml files open in Apple Mail, Thunderbird, Outlook, etc. (drag them in), and the
built-in "Browse" tab shows the backup like a normal inbox. Re-running a backup only
downloads mails that are not on the drive yet. Nothing is ever deleted from the drive.
Only the Python standard library is used.
"""
import base64, email, email.policy, email.utils, html, imaplib, json, os, platform, re
import secrets, socket, string, sys, threading, time, webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, quote

BACKUP_DIR = "IMAP-Backup"
TOKEN = secrets.token_urlsafe(24)

# ───────────────────────── IMAP modified UTF-7 ─────────────────────────

def utf7_decode(s):
    def rep(m):
        t = m.group(1)
        if t == "":
            return "&"
        b = base64.b64decode(t.replace(",", "/") + "=" * (-len(t) % 4))
        return b.decode("utf-16-be")
    return re.sub(r"&([^-]*)-", rep, s)

def utf7_encode(s):
    out, buf = [], ""
    def flush():
        nonlocal buf
        if buf:
            b = base64.b64encode(buf.encode("utf-16-be")).decode().rstrip("=").replace("/", ",")
            out.append("&" + b + "-")
            buf = ""
    for ch in s:
        if 0x20 <= ord(ch) <= 0x7e:
            flush()
            out.append("&-" if ch == "&" else ch)
        else:
            buf += ch
    flush()
    return "".join(out)

def safe_name(n):
    n = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", n).strip(" .")
    return n or "_"

# ───────────────────────── Backup engine ─────────────────────────

class Job:
    def __init__(self):
        self.lock = threading.Lock()
        self.running = False
        self.log = []
        self.progress = {"folder": "", "done": 0, "total": 0, "folders_done": 0, "folders_total": 0}
        self.stop = False

    def say(self, msg):
        with self.lock:
            self.log.append(msg)
            self.log = self.log[-500:]

JOB = Job()

def parse_list_line(line):
    if isinstance(line, bytes):
        line = line.decode("utf-8", "replace")
    m = re.match(r'\((?P<flags>[^)]*)\)\s+(?P<delim>"(?:[^"\\]|\\.)*"|NIL)\s+(?P<name>.*)$', line)
    if not m:
        return None
    delim = None if m["delim"] == "NIL" else m["delim"][1:-1].replace("\\\\", "\\")
    name = m["name"].strip()
    if name.startswith('"') and name.endswith('"'):
        name = re.sub(r"\\(.)", r"\1", name[1:-1])
    return m["flags"], delim, name

def quote_mailbox(name):
    return '"' + utf7_encode(name).replace("\\", "\\\\").replace('"', '\\"') + '"'

def connect(p):
    port = int(p.get("port") or (993 if p.get("ssl", True) else 143))
    if p.get("ssl", True):
        c = imaplib.IMAP4_SSL(p["host"], port, timeout=60)
    else:
        c = imaplib.IMAP4(p["host"], port, timeout=60)
    c.login(p["user"], p["password"])
    return c

def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default

def save_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f)
    os.replace(tmp, path)

def account_dir(root, host, user):
    return os.path.join(root, BACKUP_DIR, safe_name(f"{user}@{host}"))

def run_backup(p):
    J = JOB
    try:
        root = p["root"]
        if not os.path.isdir(root):
            raise RuntimeError("Backup drive/folder does not exist")
        acc = account_dir(root, p["host"], p["user"])
        os.makedirs(acc, exist_ok=True)
        base = os.path.join(root, BACKUP_DIR)
        save_json(os.path.join(base, "backup.json"), {"app": "imap-backup", "version": 1})
        save_json(os.path.join(acc, "account.json"), {
            "host": p["host"], "port": p.get("port"), "user": p["user"], "ssl": p.get("ssl", True)})
        J.say(f"Connecting to {p['host']} …")
        c = connect(p)
        typ, data = c.list()
        folders = []
        for line in data:
            if not line:
                continue
            r = parse_list_line(line)
            if r and "\\noselect" not in r[0].lower():
                folders.append(r)
        J.say(f"Found {len(folders)} folders")
        J.progress["folders_total"] = len(folders)
        total_new = 0
        for i, (flags, delim, name) in enumerate(folders):
            if J.stop:
                J.say("Stopped by user")
                break
            J.progress.update(folder=name, done=0, total=0, folders_done=i)
            total_new += backup_folder(c, p, acc, name, delim)
        J.progress["folders_done"] = len(folders)
        try:
            c.logout()
        except Exception:
            pass
        J.say(f"Finished. {total_new} new mails saved.")
    except Exception as e:
        J.say(f"ERROR: {e}")
    finally:
        J.running = False

def backup_folder(c, p, acc, name, delim):
    J = JOB
    parts = name.split(delim) if delim else [name]
    fdir = os.path.join(acc, *[safe_name(x) for x in parts])
    os.makedirs(fdir, exist_ok=True)
    state_path = os.path.join(fdir, ".state.json")
    state = load_json(state_path, {"uidvalidity": None, "uids": []})
    try:
        typ, d = c.select(quote_mailbox(name), readonly=True)
        if typ != "OK":
            J.say(f"  skip {name}: {d}")
            return 0
        uv = (c.response("UIDVALIDITY")[1] or [b""])[0]
        uv = uv.decode() if isinstance(uv, bytes) else str(uv)
        if state["uidvalidity"] not in (None, uv):
            J.say(f"  {name}: server renumbered mails (UIDVALIDITY changed) – re-checking everything")
            state["uids"] = []
        state["uidvalidity"] = uv
        state["imap_name"] = name
        typ, d = c.uid("SEARCH", None, "ALL")
        uids = [int(x) for x in (d[0] or b"").split()]
        have = set(state["uids"])
        todo = [u for u in uids if u not in have]
        J.progress.update(total=len(todo), done=0)
        J.say(f"{name}: {len(uids)} on server, {len(todo)} new")
        done = 0
        for k in range(0, len(todo), 10):
            if J.stop:
                break
            batch = todo[k:k + 10]
            typ, d = c.uid("FETCH", ",".join(map(str, batch)), "(BODY.PEEK[] INTERNALDATE)")
            if typ != "OK":
                raise RuntimeError(f"fetch failed in {name}")
            for item in d:
                if not isinstance(item, tuple):
                    continue
                head = item[0].decode("utf-8", "replace")
                m = re.search(r"UID (\d+)", head)
                if not m:
                    continue
                uid = int(m.group(1))
                fn = os.path.join(fdir, f"{uv}_{uid}.eml")
                with open(fn + ".part", "wb") as f:
                    f.write(item[1])
                os.replace(fn + ".part", fn)
                try:
                    t = imaplib.Internaldate2tuple(item[0])
                    if t:
                        ts = time.mktime(t)
                        os.utime(fn, (ts, ts))
                except Exception:
                    pass
                state["uids"].append(uid)
                done += 1
                J.progress["done"] = done
            save_json(state_path, state)
        save_json(state_path, state)
        return done
    except (imaplib.IMAP4.abort, socket.error, OSError) as e:
        J.say(f"  connection problem in {name}: {e}; reconnecting")
        save_json(state_path, state)
        try:
            c.shutdown()
        except Exception:
            pass
        nc = connect(p)
        c.__dict__.update(nc.__dict__)  # reuse the same object with the new connection
        return 0

# ───────────────────────── Browsing ─────────────────────────

def valid_root(root):
    return bool(root) and os.path.isfile(os.path.join(root, BACKUP_DIR, "backup.json"))

def safe_join(root, *parts):
    base = os.path.realpath(os.path.join(root, BACKUP_DIR))
    path = os.path.realpath(os.path.join(base, *parts))
    if path != base and not path.startswith(base + os.sep):
        raise ValueError("bad path")
    return path

def list_drives():
    cands = []
    s = platform.system()
    if s == "Darwin":
        base = "/Volumes"
        cands = [os.path.join(base, d) for d in sorted(os.listdir(base))] if os.path.isdir(base) else []
    elif s == "Windows":
        cands = [f"{l}:\\" for l in string.ascii_uppercase if os.path.exists(f"{l}:\\")]
    else:
        for base in ("/media", "/run/media", "/mnt"):
            if os.path.isdir(base):
                for d in sorted(os.listdir(base)):
                    full = os.path.join(base, d)
                    cands += [os.path.join(full, x) for x in sorted(os.listdir(full))] \
                        if base == "/run/media" and os.path.isdir(full) else [full]
    out = []
    for path in cands:
        if os.path.isdir(path):
            out.append({"path": path, "name": os.path.basename(path.rstrip("\\/")) or path,
                        "has_backup": valid_root(path)})
    return out

def list_accounts(root):
    base = os.path.join(root, BACKUP_DIR)
    out = []
    for d in sorted(os.listdir(base)):
        info = load_json(os.path.join(base, d, "account.json"), None)
        if info:
            out.append({"dir": d, **info})
    return out

def list_folders(root, account):
    acc = safe_join(root, account)
    out = []
    for dp, dn, fn in os.walk(acc):
        dn[:] = sorted(x for x in dn if not x.startswith("."))
        n = sum(1 for f in fn if f.endswith(".eml"))
        rel = os.path.relpath(dp, acc)
        if rel == ".":
            continue
        out.append({"path": rel.replace(os.sep, "/"), "count": n})
    out.sort(key=lambda f: (f["path"].lower() != "inbox", f["path"].lower()))
    return out

def summarize(path):
    with open(path, "rb") as f:
        msg = email.message_from_binary_file(f, policy=email.policy.default)  # full parse for attachments
    try:
        ts = email.utils.parsedate_to_datetime(str(msg["date"])).timestamp()
    except Exception:
        ts = os.path.getmtime(path)
    att = any(p.get_filename() or p.get_content_disposition() == "attachment"
              for p in msg.walk() if not p.is_multipart())
    return {"s": str(msg["subject"] or "(no subject)"), "f": str(msg["from"] or ""),
            "t": str(msg["to"] or ""), "d": ts, "a": att}

def folder_index(root, account, folder):
    fdir = safe_join(root, account, *folder.split("/"))
    ipath = os.path.join(fdir, ".index.json")
    idx = load_json(ipath, {})
    files = [f for f in os.listdir(fdir) if f.endswith(".eml")]
    dirty = False
    for f in files:
        if f not in idx:
            try:
                idx[f] = summarize(os.path.join(fdir, f))
            except Exception:
                idx[f] = {"s": "(unreadable)", "f": "", "t": "", "d": 0, "a": False}
            dirty = True
    for f in [f for f in idx if f not in set(files)]:
        del idx[f]
    if dirty:
        try:
            save_json(ipath, idx)
        except OSError:
            pass
    return fdir, idx

def attachments_of(msg):
    return [p for p in msg.walk() if not p.is_multipart()
            and (p.get_filename() or p.get_content_disposition() == "attachment")]

def read_message(root, account, folder, fname):
    fdir = safe_join(root, account, *folder.split("/"))
    path = safe_join(root, account, *folder.split("/"), os.path.basename(fname))
    with open(path, "rb") as f:
        msg = email.message_from_binary_file(f, policy=email.policy.default)
    body = msg.get_body(preferencelist=("html", "plain"))
    text, is_html = "", False
    if body is not None:
        try:
            text = body.get_content()
        except Exception:
            text = body.get_payload(decode=True).decode("utf-8", "replace")
        is_html = body.get_content_type() == "text/html"
    if is_html:  # inline cid: images as data URIs; remote content stays blocked by CSP
        for p in msg.walk():
            cid = p.get("Content-ID")
            if cid and p.get_content_maintype() == "image":
                data = p.get_payload(decode=True) or b""
                uri = f"data:{p.get_content_type()};base64,{base64.b64encode(data).decode()}"
                text = text.replace("cid:" + cid.strip("<>"), uri)
    atts = [{"i": i, "name": p.get_filename() or f"attachment-{i}", "type": p.get_content_type(),
             "size": len(p.get_payload(decode=True) or b"")} for i, p in enumerate(attachments_of(msg))]
    return {"subject": str(msg["subject"] or "(no subject)"), "from": str(msg["from"] or ""),
            "to": str(msg["to"] or ""), "cc": str(msg["cc"] or ""), "date": str(msg["date"] or ""),
            "body": text, "html": is_html, "attachments": atts}

def read_attachment(root, account, folder, fname, i):
    path = safe_join(root, account, *folder.split("/"), os.path.basename(fname))
    with open(path, "rb") as f:
        msg = email.message_from_binary_file(f, policy=email.policy.default)
    p = attachments_of(msg)[i]
    return p.get_filename() or f"attachment-{i}", p.get_content_type(), p.get_payload(decode=True) or b""

# ───────────────────────── HTTP server ─────────────────────────

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json", extra=None):
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode()
        elif isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _auth(self, q):
        host = self.headers.get("Host", "")
        if not re.match(r"^(127\.0\.0\.1|localhost)(:\d+)?$", host):
            return False
        return secrets.compare_digest(self.headers.get("X-Token") or q.get("token", [""])[0], TOKEN)

    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        if u.path == "/":
            return self._send(200, PAGE.replace("__TOKEN__", TOKEN), "text/html; charset=utf-8")
        if not self._auth(q):
            return self._send(403, {"error": "forbidden"})
        try:
            g = lambda k: q.get(k, [""])[0]
            if u.path == "/api/drives":
                return self._send(200, list_drives())
            if u.path == "/api/status":
                with JOB.lock:
                    return self._send(200, {"running": JOB.running, "log": JOB.log, "progress": JOB.progress})
            root = g("root")
            if u.path == "/api/accounts":
                if not valid_root(root):
                    return self._send(200, [])
                return self._send(200, list_accounts(root))
            if not valid_root(root):
                return self._send(400, {"error": "not a backup location"})
            if u.path == "/api/folders":
                return self._send(200, list_folders(root, g("account")))
            if u.path == "/api/messages":
                fdir, idx = folder_index(root, g("account"), g("folder"))
                s = g("q").lower()
                rows = [{"file": f, **v} for f, v in idx.items()
                        if not s or s in (v["s"] + " " + v["f"] + " " + v["t"]).lower()]
                rows.sort(key=lambda r: r["d"], reverse=True)
                off, lim = int(g("offset") or 0), 200
                return self._send(200, {"total": len(rows), "rows": rows[off:off + lim]})
            if u.path == "/api/message":
                return self._send(200, read_message(root, g("account"), g("folder"), g("file")))
            if u.path == "/api/attachment":
                name, ctype, data = read_attachment(root, g("account"), g("folder"), g("file"), int(g("i")))
                return self._send(200, data, "application/octet-stream",
                                  {"Content-Disposition": "attachment; filename*=UTF-8''" + quote(name)})
            if u.path == "/api/eml":
                path = safe_join(root, g("account"), *g("folder").split("/"), os.path.basename(g("file")))
                with open(path, "rb") as f:
                    return self._send(200, f.read(), "message/rfc822",
                                      {"Content-Disposition": "attachment; filename=" + quote(os.path.basename(path))})
            self._send(404, {"error": "not found"})
        except Exception as e:
            self._send(500, {"error": str(e)})

    def do_POST(self):
        u = urlparse(self.path)
        if not self._auth({}):
            return self._send(403, {"error": "forbidden"})
        try:
            n = int(self.headers.get("Content-Length") or 0)
            p = json.loads(self.rfile.read(n) or b"{}")
            if u.path == "/api/backup/start":
                if JOB.running:
                    return self._send(409, {"error": "A backup is already running"})
                for k in ("root", "host", "user", "password"):
                    if not p.get(k):
                        return self._send(400, {"error": f"Missing {k}"})
                JOB.running, JOB.stop, JOB.log = True, False, []
                JOB.progress.update(folder="", done=0, total=0, folders_done=0, folders_total=0)
                threading.Thread(target=run_backup, args=(p,), daemon=True).start()
                return self._send(200, {"ok": True})
            if u.path == "/api/quit":
                self._send(200, {"ok": True})
                threading.Thread(target=self.server.shutdown, daemon=True).start()
                return
            if u.path == "/api/backup/stop":
                JOB.stop = True
                return self._send(200, {"ok": True})
            self._send(404, {"error": "not found"})
        except Exception as e:
            self._send(500, {"error": str(e)})

# ───────────────────────── UI ─────────────────────────

PAGE = r"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><title>IMAP Backup</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
*{box-sizing:border-box}
body{margin:0;font:14px -apple-system,system-ui,Segoe UI,sans-serif;color:#1d1d1f;background:#f5f5f7;height:100vh;display:flex;flex-direction:column}
header{background:#fff;border-bottom:1px solid #d8d8dc;padding:8px 16px;display:flex;gap:16px;align-items:center}
header h1{font-size:16px;margin:0 12px 0 0}
.tab{border:0;background:none;padding:6px 12px;border-radius:6px;font:inherit;cursor:pointer}
.tab.on{background:#0071e3;color:#fff}
main{flex:1;min-height:0;display:flex}
section{display:none;flex:1;min-width:0}
section.on{display:flex}
#backup{padding:24px;gap:24px;overflow:auto;flex-wrap:wrap;align-content:flex-start}
.card{background:#fff;border:1px solid #d8d8dc;border-radius:10px;padding:16px;width:420px}
.card h2{margin:0 0 10px;font-size:15px}
label{display:block;margin:8px 0 3px;font-size:12px;color:#555}
input[type=text],input[type=password],input[type=number]{width:100%;padding:7px 9px;border:1px solid #c4c4c9;border-radius:6px;font:inherit}
button.p{background:#0071e3;color:#fff;border:0;border-radius:6px;padding:8px 14px;font:inherit;cursor:pointer;margin-top:12px}
button.s{background:#e8e8ed;border:0;border-radius:6px;padding:6px 10px;font:inherit;cursor:pointer}
button:disabled{opacity:.5}
.drive{display:flex;justify-content:space-between;padding:8px;border:1px solid #d8d8dc;border-radius:6px;margin:4px 0;cursor:pointer}
.drive.sel{border-color:#0071e3;background:#eaf3ff}
.badge{font-size:11px;background:#28a745;color:#fff;border-radius:10px;padding:1px 8px;align-self:center}
#log{background:#111;color:#cfc;font:12px ui-monospace,Menlo,monospace;padding:10px;border-radius:8px;height:260px;overflow:auto;white-space:pre-wrap;margin-top:8px}
progress{width:100%;margin-top:8px}
#browse{flex-direction:column}
.bar{padding:8px 12px;background:#fff;border-bottom:1px solid #d8d8dc;display:flex;gap:8px;align-items:center}
.bar select,.bar input{padding:5px 8px;border:1px solid #c4c4c9;border-radius:6px;font:inherit}
.panes{flex:1;min-height:0;display:flex}
#folders{width:210px;overflow:auto;background:#fafafa;border-right:1px solid #d8d8dc}
.f{padding:6px 10px;cursor:pointer;display:flex;justify-content:space-between;white-space:nowrap}
.f:hover{background:#eee}.f.on{background:#0071e3;color:#fff}
.f span{opacity:.6;font-size:12px;margin-left:8px}
#list{width:380px;overflow:auto;background:#fff;border-right:1px solid #d8d8dc}
.m{padding:8px 12px;border-bottom:1px solid #eee;cursor:pointer}
.m:hover{background:#f3f3f6}.m.on{background:#0071e3;color:#fff}
.m b,.m div{white-space:nowrap;overflow:hidden;text-overflow:ellipsis;display:block}
.m small{opacity:.7}
#view{flex:1;min-width:0;background:#fff;display:flex;flex-direction:column;overflow:auto}
#hdr{padding:12px 16px;border-bottom:1px solid #eee}
#hdr h3{margin:0 0 6px}
#hdr div{color:#555;font-size:13px}
#atts{padding:8px 16px;display:flex;gap:8px;flex-wrap:wrap}
#atts a{background:#e8e8ed;padding:4px 10px;border-radius:14px;color:#1d1d1f;text-decoration:none;font-size:13px}
#body{flex:1;border:0;width:100%;min-height:300px}
.empty{color:#888;padding:30px;text-align:center}
</style></head><body>
<header><h1>📬 IMAP Backup</h1>
<button class="tab on" data-t="backup">Backup</button><button class="tab" data-t="browse">Browse</button><span style="flex:1"></span><button class="s" onclick="quit()">Quit</button></header>
<main>
<section id="backup" class="on">
 <div class="card"><h2>1. Choose backup drive</h2>
  <div id="drives"></div>
  <label>…or type a folder path</label><input type="text" id="root" placeholder="/Volumes/MyUSB">
  <button class="s" onclick="loadDrives()" style="margin-top:8px">Refresh drives</button>
  <div id="rootinfo" style="margin-top:8px;font-size:12px;color:#555"></div>
 </div>
 <div class="card"><h2>2. IMAP account</h2>
  <label>Server</label><input type="text" id="host" placeholder="imap.example.com">
  <div style="display:flex;gap:8px"><div style="flex:1"><label>Port</label><input type="number" id="port" value="993"></div>
  <div style="flex:1"><label>&nbsp;</label><label style="margin:8px 0"><input type="checkbox" id="ssl" checked onchange="port.value=ssl.checked?993:143"> SSL/TLS</label></div></div>
  <label>Username</label><input type="text" id="user" autocomplete="off">
  <label>Password (never saved; use an app password for Gmail/iCloud/etc.)</label><input type="password" id="password" autocomplete="off">
  <button class="p" id="go" onclick="start()">Start / update backup</button>
  <button class="s" id="stop" onclick="stopJob()" style="display:none">Stop</button>
 </div>
 <div class="card" style="width:870px;max-width:100%"><h2>Progress</h2><progress id="prog" value="0" max="1"></progress>
  <div id="ptext" style="font-size:12px;color:#555"></div><div id="log"></div></div>
</section>
<section id="browse">
 <div class="bar"><span id="broot"></span><select id="acct" onchange="loadFolders()"></select>
  <input id="q" type="search" placeholder="Search subject / from / to" oninput="debounce()" style="flex:1;max-width:340px"></div>
 <div class="panes"><div id="folders"></div><div id="list"></div>
  <div id="view"><div class="empty">Select a backup drive on the Backup tab, then pick a folder and a message.</div></div></div>
</section>
</main>
<script>
const TOKEN="__TOKEN__";
const $=id=>document.getElementById(id);
const api=(p,o={})=>fetch(p,{...o,headers:{"X-Token":TOKEN,"Content-Type":"application/json"}}).then(async r=>{const j=await r.json();if(!r.ok)throw new Error(j.error||r.status);return j});
const qs=o=>new URLSearchParams(o).toString();
let root="",folder="",cur=null,offset=0;
document.querySelectorAll(".tab").forEach(b=>b.onclick=()=>{
 document.querySelectorAll(".tab").forEach(x=>x.classList.toggle("on",x===b));
 document.querySelectorAll("section").forEach(s=>s.classList.toggle("on",s.id===b.dataset.t));
 if(b.dataset.t==="browse")openBrowse();});
async function loadDrives(){
 const d=await api("/api/drives");$("drives").innerHTML="";
 d.forEach(x=>{const e=document.createElement("div");e.className="drive"+(x.path===root?" sel":"");
  e.innerHTML="<span></span>"+(x.has_backup?'<span class="badge">backup found</span>':"");
  e.firstChild.textContent=x.name+"  ("+x.path+")";e.onclick=()=>setRoot(x.path);$("drives").appendChild(e);});
 if(!d.length)$("drives").textContent="No external drives found.";}
async function setRoot(p){
 root=p;$("root").value=p;loadDrives();
 const a=await api("/api/accounts?"+qs({root:p}));
 if(a.length){const x=a[0];$("rootinfo").textContent="Existing backup recognised: "+a.map(y=>y.user+"@"+y.host).join(", ")+" – enter the password and press Start to update it.";
  $("host").value=x.host;$("user").value=x.user;$("ssl").checked=x.ssl!==false;if(x.port)$("port").value=x.port;}
 else $("rootinfo").textContent="No backup here yet – one will be created in "+p+"/IMAP-Backup";}
$("root").onchange=()=>setRoot($("root").value.trim());
async function start(){
 try{await api("/api/backup/start",{method:"POST",body:JSON.stringify({root:$("root").value.trim(),host:$("host").value.trim(),
  port:+$("port").value,ssl:$("ssl").checked,user:$("user").value.trim(),password:$("password").value})});poll();}
 catch(e){alert(e.message)}}
async function stopJob(){await api("/api/backup/stop",{method:"POST",body:"{}"})}
let timer;
async function poll(){
 clearTimeout(timer);const s=await api("/api/status");const p=s.progress;
 $("log").textContent=s.log.join("\n");$("log").scrollTop=1e9;
 $("go").disabled=s.running;$("stop").style.display=s.running?"":"none";
 $("prog").max=p.total||1;$("prog").value=p.done;
 $("ptext").textContent=s.running?`Folder ${p.folders_done+1}/${p.folders_total}: ${p.folder} – ${p.done}/${p.total} new mails`:"";
 if(s.running)timer=setTimeout(poll,800);}
async function openBrowse(){
 root=$("root").value.trim();$("broot").textContent=root||"(no drive selected)";
 if(!root)return;
 const a=await api("/api/accounts?"+qs({root}));
 $("acct").innerHTML="";a.forEach(x=>{const o=document.createElement("option");o.value=x.dir;o.textContent=x.user+"@"+x.host;$("acct").appendChild(o)});
 if(a.length)loadFolders();else $("folders").innerHTML='<div class="empty">No backup on this drive</div>';}
async function loadFolders(){
 const f=await api("/api/folders?"+qs({root,account:$("acct").value}));
 $("folders").innerHTML="";
 f.forEach(x=>{const e=document.createElement("div");e.className="f";
  const depth=x.path.split("/").length-1;e.style.paddingLeft=(10+depth*14)+"px";
  e.innerHTML="<div></div><span></span>";e.firstChild.textContent=x.path.split("/").pop();e.lastChild.textContent=x.count||"";
  e.onclick=()=>{document.querySelectorAll(".f").forEach(z=>z.classList.remove("on"));e.classList.add("on");folder=x.path;offset=0;loadMessages(true)};
  $("folders").appendChild(e);});
 const inbox=[...document.querySelectorAll(".f")][0];if(inbox)inbox.click();}
let dt;function debounce(){clearTimeout(dt);dt=setTimeout(()=>{offset=0;loadMessages(true)},300)}
async function loadMessages(reset){
 if(reset)$("list").innerHTML='<div class="empty">Loading…</div>';
 const r=await api("/api/messages?"+qs({root,account:$("acct").value,folder,q:$("q").value,offset}));
 if(reset)$("list").innerHTML="";
 $("list").querySelector(".more")?.remove();
 if(!r.total&&reset)$("list").innerHTML='<div class="empty">No messages</div>';
 r.rows.forEach(m=>{const e=document.createElement("div");e.className="m";
  const d=new Date(m.d*1000).toLocaleString();
  e.innerHTML="<b></b><div></div><small></small>";
  e.children[0].textContent=(m.a?"📎 ":"")+m.s;e.children[1].textContent=m.f;e.children[2].textContent=d;
  e.onclick=()=>{document.querySelectorAll(".m").forEach(z=>z.classList.remove("on"));e.classList.add("on");show(m.file)};
  $("list").appendChild(e);});
 offset+=r.rows.length;
 if(offset<r.total){const b=document.createElement("div");b.className="empty more";b.textContent=`Load more (${r.total-offset} left)`;b.style.cursor="pointer";b.onclick=()=>loadMessages(false);$("list").appendChild(b);}}
async function show(file){
 const m=await api("/api/message?"+qs({root,account:$("acct").value,folder,file}));
 const v=$("view");v.innerHTML='<div id="hdr"><h3></h3><div id="h1"></div><div id="h2"></div><div id="h3"></div></div><div id="atts"></div><iframe id="body" sandbox></iframe>';
 v.querySelector("h3").textContent=m.subject;
 $("h1").textContent="From: "+m.from;$("h2").textContent="To: "+m.to+(m.cc?"   Cc: "+m.cc:"");$("h3").textContent=m.date;
 const base=qs({token:TOKEN,root,account:$("acct").value,folder,file});
 m.attachments.forEach(a=>{const l=document.createElement("a");l.href="/api/attachment?"+base+"&i="+a.i;
  l.textContent="📎 "+a.name+" ("+Math.ceil(a.size/1024)+" KB)";$("atts").appendChild(l)});
 const e=document.createElement("a");e.href="/api/eml?"+base;e.textContent="⬇ .eml";$("atts").appendChild(e);
 const esc=t=>t.replace(/[&<>]/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;"}[c]));
 const csp='<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; img-src data:; style-src \'unsafe-inline\'"><base target="_blank">';
 $("body").srcdoc=csp+(m.html?m.body:'<pre style="white-space:pre-wrap;font:14px system-ui">'+esc(m.body)+"</pre>");}
async function quit(){if(confirm("Quit IMAP Backup? (A running backup will stop.)")){await api("/api/quit",{method:"POST",body:"{}"}).catch(()=>{});document.body.innerHTML='<div class="empty">Closed. You can close this tab.</div>'}}
loadDrives();
</script></body></html>
"""

def main():
    port = 8765
    while True:
        try:
            srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
            break
        except OSError:
            port += 1
    url = f"http://127.0.0.1:{port}/"
    try:
        import webview  # native window (WKWebView / WebView2 / GTK); optional
    except Exception:
        webview = None
    if webview is None:
        print(f"IMAP Backup running at {url}  (Ctrl+C to quit)")
        threading.Timer(0.5, lambda: webbrowser.open(url)).start()
        try:
            srv.serve_forever()
        except KeyboardInterrupt:
            pass
        return
    win = webview.create_window("IMAP Backup", url, width=1280, height=820, min_size=(900, 560))
    def serve():
        srv.serve_forever()
        try:
            win.destroy()
        except Exception:
            pass
    threading.Thread(target=serve, daemon=True).start()
    try:
        webview.settings["ALLOW_DOWNLOADS"] = True
    except Exception:
        pass
    webview.start()
    srv.shutdown()

if __name__ == "__main__":
    main()
