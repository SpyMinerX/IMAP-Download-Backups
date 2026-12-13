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
import base64, email, email.parser, email.policy, email.utils, html, imaplib, json, os, platform, re
import concurrent.futures, hashlib, shutil
import secrets, socket, ssl, string, sys, threading, time, webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, quote

try:
    from _version import VERSION   # written by the release build
except Exception:
    VERSION = "dev"
WINDOW_MODE = "browser"            # set to "native window" in main() when pywebview is used

def about():
    sysname = {"Darwin": "macOS", "Windows": "Windows", "Linux": "Linux"}.get(platform.system(), platform.system())
    if getattr(sys, "frozen", False):
        kind = "macOS app" if sysname == "macOS" else "Windows exe" if sysname == "Windows" else f"{sysname} binary"
    else:
        kind = f"Python source (Python {platform.python_version()})"
    return {"version": VERSION, "kind": kind, "window": WINDOW_MODE, "arch": platform.machine()}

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
        self.stop = False
        self.conns = []
        self.reset()

    def kill_connections(self):
        """Unblock any thread waiting on the server (used by Stop)."""
        for c in list(self.conns):
            try:
                c.socket().shutdown(socket.SHUT_RDWR)
            except Exception:
                pass
        self.conns = []

    def reset(self):
        self.progress = {"phase": "idle", "folder": "", "folders_done": 0, "folders_total": 0,
                         "server_total": 0, "need_total": 0, "done": 0, "bytes": 0,
                         "folder_done": 0, "folder_total": 0, "current": "",
                         "started": 0, "last_activity": 0, "finished": False,
                         "t_server": 0.0, "t_disk": 0.0, "next_log": 100, "recv": 0, "batch_now": 0, "mode": "backup",
                         "staged": False, "synced": 0}

    def say(self, msg, kind="info"):
        with self.lock:
            self.log.append({"t": time.strftime("%H:%M:%S"), "k": kind, "m": msg})
            self.log = self.log[-400:]
        self.progress["last_activity"] = time.time()

JOB = Job()
BATCH = 25                 # max mails per request
BATCH_BYTES = 12 * 1024 * 1024   # ...and max bytes per request, so big attachments don't stall a request
RETRIES = 6
STALL_TIMEOUT = 60         # seconds without any data before a connection counts as stalled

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
    return m["flags"], delim, utf7_decode(name)

def quote_mailbox(name):
    return '"' + utf7_encode(name).replace("\\", "\\\\").replace('"', '\\"') + '"'

class _Live:
    """Reads server data in 64 KB steps (via imaplib's own read) so the UI can show bytes arriving live."""
    def read(self, size):
        parts = []
        while size > 0:
            d = super().read(min(65536, size))
            if not d:
                break
            parts.append(d)
            size -= len(d)
            JOB.progress["recv"] += len(d)
            JOB.progress["last_activity"] = time.time()
        return b"".join(parts)

class LiveIMAP4(_Live, imaplib.IMAP4):
    pass

class LiveIMAP4_SSL(_Live, imaplib.IMAP4_SSL):
    pass

def connect(p):
    port = int(p.get("port") or (993 if p.get("ssl", True) else 143))
    if p.get("ssl", True):
        c = LiveIMAP4_SSL(p["host"], port, timeout=STALL_TIMEOUT)
    else:
        c = LiveIMAP4(p["host"], port, timeout=STALL_TIMEOUT)
    JOB.conns.append(c)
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

RELEASE_URL = "https://github.com/SpyMinerX/IMAP-Download-Backups/releases/latest/download/"
VIEWER_FILES = ("IMAP-Backup-Windows.exe", "IMAP-Backup-macOS.zip")
VIEWER_README = """HOW TO READ THESE EMAILS WITHOUT INSTALLING ANYTHING
====================================================
This drive holds a backup of your mailbox. Every mail is a normal .eml file
(attachments included) inside the folders next to this file, so you can also drag
them into Apple Mail, Thunderbird or Outlook.

To browse the backup like an inbox, use the viewer app stored here:
  Windows : double-click IMAP-Backup-Windows.exe
            (if Windows warns, click "More info" -> "Run anyway")
  Mac     : double-click IMAP-Backup-macOS.zip to unzip it, then open "IMAP Backup"
Then open the "Browse" tab. The app finds this drive by itself when started from it.
"""

def tls_context():
    """Verified TLS context that also works inside the packaged app (which has no system CA path)."""
    for cafile in (None, "/etc/ssl/cert.pem"):
        try:
            if cafile is None:
                import certifi
                cafile = certifi.where()
            return ssl.create_default_context(cafile=cafile)
        except Exception:
            continue
    return ssl.create_default_context()

def block_indexing(root):
    """macOS: keep Spotlight from indexing a backup drive (it slows writes to a crawl). Only for drives under /Volumes."""
    try:
        if sys.platform != "darwin":
            return
        p = os.path.abspath(root)
        while p != "/" and not os.path.ismount(p):
            p = os.path.dirname(p)
        if p.startswith("/Volumes/") and os.path.isdir(p):
            flag = os.path.join(p, ".metadata_never_index")
            if not os.path.exists(flag):
                open(flag, "w").close()
                JOB.say("Told Spotlight not to index this drive (keeps it fast)", "ok")
    except Exception:
        pass

def ensure_viewer(base):
    """Keep a copy of the viewer apps (Windows exe + macOS app) on the backup drive."""
    import urllib.request
    with open(os.path.join(base, "READ ME - open your emails.txt"), "w", encoding="utf-8") as f:
        f.write(VIEWER_README)
    for name in VIEWER_FILES:
        dest = os.path.join(base, name)
        if os.path.exists(dest) and time.time() - os.path.getmtime(dest) < 14 * 86400:
            continue
        try:
            req = urllib.request.Request(RELEASE_URL + name, headers={"User-Agent": "imap-backup"})
            with urllib.request.urlopen(req, timeout=120, context=tls_context()) as r, open(dest + ".part", "wb") as out:
                while True:
                    chunk = r.read(1 << 20)
                    if not chunk:
                        break
                    out.write(chunk)
            os.replace(dest + ".part", dest)
            JOB.say(f"Saved viewer app {name} on the drive", "ok")
        except Exception as e:
            try:
                os.remove(dest + ".part")
            except OSError:
                pass
            JOB.say(f"Could not save {name} on the drive ({e}) – the mails are still backed up", "warn")
    # when running as the packaged app, also keep a copy of this very program
    if getattr(sys, "frozen", False) and sys.platform.startswith("win"):
        mine = os.path.join(base, "IMAP-Backup-Windows.exe")
        if not os.path.exists(mine):
            try:
                import shutil
                shutil.copy2(sys.executable, mine)
            except Exception:
                pass

def default_root():
    """If this program is started from a backup drive, return that drive so Browse opens it."""
    p = os.path.abspath(sys.executable if getattr(sys, "frozen", False) else __file__)
    for _ in range(8):
        p, tail = os.path.split(p)
        if not tail:
            break
        if tail == BACKUP_DIR and os.path.isfile(os.path.join(p, tail, "backup.json")):
            return p
    return ""

def account_dir(root, host, user):
    return os.path.join(root, BACKUP_DIR, safe_name(f"{user}@{host}"))

def human_bytes(n):
    for u in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or u == "TB":
            return f"{n:.0f} {u}" if u == "B" else f"{n:.1f} {u}"
        n /= 1024

def select_folder(c, name):
    typ, d = c.select(quote_mailbox(name), readonly=True)
    if typ != "OK":
        raise RuntimeError(f"cannot open folder {name}: {d}")
    uv = (c.response("UIDVALIDITY")[1] or [b""])[0]
    uv = uv.decode() if isinstance(uv, bytes) else str(uv)
    typ, d = c.uid("SEARCH", None, "ALL")
    return uv, [int(x) for x in (d[0] or b"").split()]

def fetch_flags(c):
    """{uid: [flags]} for every mail in the selected folder (one cheap command)."""
    typ, d = c.uid("FETCH", "1:*", "(UID FLAGS RFC822.SIZE)")
    out = {}
    if typ != "OK":
        return out, {}
    sizes = {}
    for item in d:
        raw = item[0] if isinstance(item, tuple) else item
        if not isinstance(raw, bytes):
            continue
        m = re.search(rb"UID (\d+)", raw)
        if m:
            out[int(m.group(1))] = [f.decode("utf-8", "replace") for f in imaplib.ParseFlags(raw)]
            sz = re.search(rb"RFC822\.SIZE (\d+)", raw)
            if sz:
                sizes[int(m.group(1))] = int(sz.group(1))
    return out, sizes

def uidset(uids):
    """[5,6,7,10] -> '5:7,10' (ranges are much cheaper for servers than long comma lists)."""
    u = sorted(uids)
    out, i = [], 0
    while i < len(u):
        j = i
        while j + 1 < len(u) and u[j + 1] == u[j] + 1:
            j += 1
        out.append(str(u[i]) if i == j else f"{u[i]}:{u[j]}")
        i = j + 1
    return ",".join(out)

def with_retry(sess, what, fn, retries=RETRIES):
    """Run fn(connection); on network trouble reconnect and try again."""
    for attempt in range(1, retries + 1):
        try:
            return fn(sess["c"])
        except (imaplib.IMAP4.abort, socket.error, OSError, ssl.SSLError) as e:
            if JOB.stop:
                raise
            JOB.say(f"Connection problem while {what} ({e}). "
                    + (f"Reconnecting – attempt {attempt}/{retries} …" if attempt < retries else "Giving up on this request"), "warn")
            if attempt == retries:
                raise
            time.sleep(min(2 * attempt, 10))
            try:
                sess["c"].shutdown()
            except Exception:
                pass
            sess["c"] = connect(sess["p"])
            JOB.say("Reconnected, continuing", "ok")

class Syncer:
    """Copies finished mails from the fast local staging folder to the (slow) backup drive."""
    def __init__(self, sacc, dacc):
        self.sacc, self.dacc = sacc, dacc
        self.ev, self.t, self.closed = threading.Event(), None, False
        self.copied, self.next_log, self.failed = 0, 200, False

    def start(self):
        def loop():
            while not self.ev.wait(3):
                if not self.once():
                    time.sleep(10)
        self.t = threading.Thread(target=loop, daemon=True)
        self.t.start()

    def _state(self, sdir, ddir, copied):
        sst = load_json(os.path.join(sdir, ".state.json"), None)
        if not sst:
            return
        dpath = os.path.join(ddir, ".state.json")
        dst = load_json(dpath, None)
        uids = set(copied)
        if dst and dst.get("uidvalidity") == sst.get("uidvalidity"):
            uids |= set(dst.get("uids", []))
        new = dict(sst)
        new["uids"] = sorted(uids)
        os.makedirs(ddir, exist_ok=True)
        save_json(dpath, new)

    def _copy(self, src, dst):
        st = os.stat(src)
        shutil.copyfile(src, dst + ".part")
        os.replace(dst + ".part", dst)
        os.utime(dst, (st.st_mtime, st.st_mtime))
        if os.path.getsize(dst) != st.st_size:
            raise OSError("size mismatch after copy")
        os.remove(src)

    def once(self):
        """One pass over the staging folder. Returns False if the drive gave errors."""
        try:
            with concurrent.futures.ThreadPoolExecutor(4) as pool:
                for dirpath, dirs, files in os.walk(self.sacc):
                    names = sorted(x for x in files if is_eml(x))
                    ddir = os.path.join(self.dacc, os.path.relpath(dirpath, self.sacc))
                    if not names and ".state.json" not in files:
                        continue
                    os.makedirs(ddir, exist_ok=True)
                    for k in range(0, len(names), 200):
                        chunk = names[k:k + 200]
                        futs = [(nm, pool.submit(self._copy, os.path.join(dirpath, nm), os.path.join(ddir, nm))) for nm in chunk]
                        ok = []
                        for nm, fu in futs:
                            fu.result()
                            ok.append(uid_of(nm))
                        self._state(dirpath, ddir, ok)
                        self.copied += len(ok)
                        JOB.progress["synced"] = self.copied
                        if self.copied >= self.next_log:
                            self.next_log = self.copied + 500
                            JOB.say(f"Copied {self.copied:,} mails to the drive", "ok")
                    if not names:
                        self._state(dirpath, ddir, [])    # flags etc. for folders without new mails
            self.failed = False
            return True
        except Exception as e:
            if not self.failed:
                JOB.say(f"Drive problem while copying ({e}) – mails stay safe on this computer and are copied next time", "warn")
            self.failed = True
            return False

    def finish(self, show=True):
        if self.closed:
            return
        self.closed = True
        self.ev.set()
        if self.t:
            self.t.join(timeout=600)
        left = sum(1 for _, _, fs in os.walk(self.sacc) for x in fs if is_eml(x))
        if left and show:
            JOB.progress["phase"] = "syncing"
            JOB.say(f"Copying the last {left:,} mails to the drive … (do not unplug it)")
        self.once()

def run_backup(p):
    J = JOB
    P = J.progress
    syncer = None
    try:
        root = p["root"]
        if not os.path.isdir(root):
            raise RuntimeError("Backup drive/folder does not exist")
        dacc = account_dir(root, p["host"], p["user"])
        if p.get("stage"):
            # download to a fast local folder first; a background thread copies finished mails to the drive
            sroot = os.path.join(os.path.expanduser("~"), ".imap-backup-staging", hashlib.sha1(dacc.encode()).hexdigest()[:12])
            acc = account_dir(sroot, p["host"], p["user"])
            P["staged"] = True
        else:
            acc = dacc
        os.makedirs(dacc, exist_ok=True)
        os.makedirs(acc, exist_ok=True)
        block_indexing(root)
        save_json(os.path.join(root, BACKUP_DIR, "backup.json"), {"app": "imap-backup", "version": 1})
        save_json(os.path.join(dacc, "account.json"), {
            "host": p["host"], "port": p.get("port"), "user": p["user"], "ssl": p.get("ssl", True),
            # plain text on purpose (user choice); only written when "remember password" is ticked
            **({"password": p["password"]} if p.get("save_password") else {})})
        P.update(phase="connecting", started=time.time())
        try:
            ensure_viewer(os.path.join(root, BACKUP_DIR))
        except Exception as e:
            J.say(f"Viewer files skipped: {e}", "warn")
        if acc != dacc:
            syncer = Syncer(acc, dacc)
            J.say("Staging on this computer first, then copying to the drive in the background")
            syncer.once()           # mails left over from an earlier run
            syncer.copied = 0
            syncer.start()
        J.say(f"Connecting to {p['host']} …")
        sess = {"p": p, "c": connect(p), "tuner": Tuner(p.get("batch"))}
        if not sess["tuner"].fixed:
            J.say("Auto-tuning the request size for the fastest download")
        J.say("Logged in", "ok")
        typ, data = sess["c"].list()
        folders = []
        for line in data:
            r = parse_list_line(line) if line else None
            if r and "\\noselect" not in r[0].lower():
                folders.append(r)
        folders.sort(key=lambda r: (r[2].upper() != "INBOX", r[2].lower()))  # INBOX first
        P.update(folders_total=len(folders), phase="scanning")
        J.say(f"Found {len(folders)} folders – counting mails …")

        plans = []
        for i, (flags, delim, name) in enumerate(folders):
            if J.stop:
                break
            P.update(folder=name, folders_done=i)
            parts = name.split(delim) if delim else [name]
            fdir = os.path.join(acc, *[safe_name(x) for x in parts])
            os.makedirs(fdir, exist_ok=True)
            state_path = os.path.join(fdir, ".state.json")
            dstate_path = os.path.join(dacc, os.path.relpath(fdir, acc), ".state.json")
            state = load_json(dstate_path if syncer else state_path, {"uidvalidity": None, "uids": []})
            tm = {}
            def scan(c):
                t0 = time.time()
                uv_, uids_ = select_folder(c, name)
                tm["open"] = time.time() - t0
                t0 = time.time()
                r = fetch_flags(c) if uids_ else ({}, {})
                tm["flags"] = time.time() - t0
                return (uv_, uids_) + r
            uv, uids, flags, sizes = with_retry(sess, f"scanning {name}", scan)
            if state["uidvalidity"] not in (None, uv):
                J.say(f"{name}: server renumbered mails (UIDVALIDITY changed) – re-checking everything", "warn")
                state["uids"] = []
            state.update(uidvalidity=uv, imap_name=name)
            state["flags"] = {str(u): f for u, f in flags.items()}  # read/starred etc., refreshed every run
            save_json(state_path, state)
            have = set(state["uids"])
            todo = sorted((u for u in uids if u not in have), reverse=True)   # newest first
            P["server_total"] += len(uids)
            P["need_total"] += len(todo)
            J.say(f"{name}: {len(uids):,} mails on server, {len(todo):,} to download "
                  f"(server: open {tm.get('open', 0):.1f}s, flags {tm.get('flags', 0):.1f}s)")
            plans.append({"name": name, "fdir": fdir, "state_path": state_path, "state": state,
                          "todo": todo, "total": len(uids), "sizes": sizes})

        J.say(f"Total on server: {P['server_total']:,} mails · to download now: {P['need_total']:,}", "ok")
        P.update(phase="downloading", started=time.time())
        for i, pl in enumerate(plans):
            if J.stop:
                J.say("Stopped by user", "warn")
                break
            P.update(folder=pl["name"], folders_done=i, folder_done=0, folder_total=len(pl["todo"]))
            if pl["todo"]:
                download_folder(sess, pl)
        try:
            sess["c"].logout()
        except Exception:
            pass
        if syncer:
            syncer.finish()
        P.update(folders_done=len(plans), phase="done", finished=not J.stop)
        secs = max(time.time() - P["started"], 1)
        J.say(f"Finished: {P['done']:,} new mails ({human_bytes(P['bytes'])}) in {int(secs // 60)} min {int(secs % 60)} s", "ok")
    except Exception as e:
        if J.stop:
            P["phase"] = "done"
            J.say("Stopped by user", "warn")
        else:
            P["phase"] = "error"
            J.say(f"ERROR: {e}", "err")
    finally:
        if syncer:
            try:
                syncer.finish(show=False)       # never strand downloaded mails on the staging folder
            except Exception:
                pass
        J.running = False

KEEP_FLAGS = {"\\Seen", "\\Flagged", "\\Answered", "\\Draft"}

def parse_prefix(prefix):
    parts = [x.strip() for x in re.split(r"[/\\.]", prefix or "") if x.strip()]
    return parts or ["Imported"]

def ensure_folder(c, dest_parts, delim):
    """CREATE (and subscribe) every level of the destination folder path; existing folders are fine."""
    for k in range(1, len(dest_parts) + 1):
        name = delim.join(dest_parts[:k])
        try:
            c.create(quote_mailbox(name))
        except imaplib.IMAP4.error:
            pass
        try:
            c.subscribe(quote_mailbox(name))
        except imaplib.IMAP4.error:
            pass

def run_upload(p):
    """Append the backed-up mails to another IMAP account, below a prefix folder. Never touches existing mail."""
    J, P = JOB, JOB.progress
    try:
        root, account = p["root"], p["account"]
        accdir = safe_join(root, account)
        dest = p["dest"]
        prefix = parse_prefix(p.get("prefix"))
        keep_flags = p.get("keep_flags", True)
        P.update(mode="upload", phase="connecting", started=time.time())
        J.say(f"Connecting to {dest['host']} …")
        sess = {"p": dest, "c": connect(dest)}
        J.say("Logged in", "ok")
        typ, d = sess["c"].list('""', '""')
        r = parse_list_line(d[0]) if d and d[0] else None
        delim = (r[1] if r and r[1] else "/")
        key = f"{dest['user']}@{dest['host']}/{'/'.join(prefix)}"
        wanted = set(p.get("folders") or [])
        plans = []
        P["phase"] = "scanning"
        for fo in list_folders(root, account):
            if wanted and fo["path"] not in wanted:
                continue
            fdir = safe_join(root, account, *fo["path"].split("/"))
            files = sorted((f for f in os.listdir(fdir) if is_eml(f)), key=uid_of)
            if not files:
                continue
            up_path = os.path.join(fdir, ".uploaded.json")
            up = load_json(up_path, {})
            done_set = set(up.get(key, []))
            todo = [f for f in files if f not in done_set]
            P["server_total"] += len(files)
            P["need_total"] += len(todo)
            parts = [x.replace(delim, "_") for x in fo["path"].split("/")]
            plans.append({"rel": fo["path"], "fdir": fdir, "up_path": up_path, "up": up, "done": done_set,
                          "todo": todo, "dest": prefix + parts, "key": key})
            J.say(f"{fo['path']}: {len(files):,} mails, {len(todo):,} to upload → {delim.join(prefix + parts)}")
        J.say(f"Total in backup: {P['server_total']:,} mails · to upload now: {P['need_total']:,}", "ok")
        P.update(phase="uploading", started=time.time(), folders_total=len(plans))
        failed = 0
        for i, pl in enumerate(plans):
            if J.stop:
                break
            P.update(folder=pl["rel"], folders_done=i, folder_done=0, folder_total=len(pl["todo"]))
            if not pl["todo"]:
                continue
            with_retry(sess, f"creating {delim.join(pl['dest'])}", lambda c, pl=pl: ensure_folder(c, pl["dest"], delim))
            dest_name = delim.join(pl["dest"])
            fl, known = folder_flags(pl["fdir"])
            last_save = time.time()
            for fn in pl["todo"]:
                if J.stop:
                    break
                path = os.path.join(pl["fdir"], fn)
                with open(path, "rb") as f:
                    data = f.read()
                flags = [x for x in fl.get(fn, set()) if x in KEEP_FLAGS] if keep_flags else []
                fstr = "(" + " ".join(sorted(flags)) + ")" if flags else None
                when = imaplib.Time2Internaldate(os.path.getmtime(path))
                try:
                    typ, d = with_retry(sess, f"uploading {pl['rel']}", lambda c: c.append(quote_mailbox(dest_name), fstr, when, data))
                except imaplib.IMAP4.error as e:
                    typ, d = "NO", [str(e)]
                if typ != "OK":
                    failed += 1
                    J.say(f"{pl['rel']}/{fn}: server rejected it ({d[0] if d else typ}) – skipped", "warn")
                    continue
                pl["done"].add(fn)
                try:
                    h = email.parser.BytesHeaderParser(policy=email.policy.default).parsebytes(data[:20000])
                    P["current"] = f"{pl['rel']} › {str(h['subject'] or '(no subject)')[:90]}"
                except Exception:
                    P["current"] = f"{pl['rel']} › {fn}"
                P["done"] += 1
                P["folder_done"] += 1
                P["bytes"] += len(data)
                P["last_activity"] = time.time()
                if time.time() - last_save > 5:
                    pl["up"][pl["key"]] = sorted(pl["done"])
                    save_json(pl["up_path"], pl["up"])
                    last_save = time.time()
                if P["done"] >= P["next_log"]:
                    P["next_log"] = P["done"] + 100
                    el = max(time.time() - P["started"], 1)
                    J.say(f"{pl['rel']}: {P['folder_done']:,}/{P['folder_total']:,} · overall {P['done']:,}/{P['need_total']:,} · "
                          f"{human_bytes(P['bytes'])} · {P['done'] / el:.1f} mails/s")
            pl["up"][pl["key"]] = sorted(pl["done"])
            save_json(pl["up_path"], pl["up"])
            J.say(f"{pl['rel']}: uploaded {P['folder_done']:,} mails", "ok")
        P.update(folders_done=len(plans), phase="done", finished=not J.stop)
        try:
            sess["c"].logout()
        except Exception:
            pass
        J.say(f"Finished: {P['done']:,} mails uploaded ({human_bytes(P['bytes'])})" + (f", {failed} skipped" if failed else ""),
              "warn" if failed else "ok")
    except Exception as e:
        if J.stop:
            P["phase"] = "done"
            J.say("Stopped by user", "warn")
        else:
            P["phase"] = "error"
            J.say(f"ERROR: {e}", "err")
    finally:
        J.running = False

PLOCK = threading.Lock()

class Tuner:
    """Finds the fastest mails-per-request by measuring real throughput (bytes/s) and hill-climbing."""
    LADDER = [5, 10, 25, 50, 100, 200]
    PROBES = 3          # requests measured per size
    GAIN = 1.08         # a bigger size must be >8% faster to win (prefer the steadier smaller one)
    RECHECK = 120       # requests between re-checks once locked

    def __init__(self, fixed=0):
        self.fixed = max(0, min(200, int(fixed or 0)))
        self.i, self.samples, self.best, self.locked = 1, [], None, False
        self.first, self.since, self.rate = True, 0, 0.0
        self.cap = 10 ** 9      # lowered when the server times out on big requests
        self.lock = threading.Lock()

    def next_size(self):
        with self.lock:
            if self.first:          # tiny first request = quick visible progress
                self.first = False
                return min(5, self.fixed or 5, self.cap)
            return min(self.fixed or self.LADDER[self.i], self.cap)

    def shrink(self, n):
        """A request of this many mails timed out: never ask for more than n again."""
        with self.lock:
            self.cap = max(1, min(self.cap, n))
            if not self.fixed:
                idx = 0
                for k, v in enumerate(self.LADDER):
                    if v <= self.cap:
                        idx = k
                self.i, self.locked, self.since, self.samples = idx, True, 0, []
                self.best = (self.best[0] if self.best else 0.0, idx)
            JOB.progress["batch_now"] = min(self.fixed or self.LADDER[self.i], self.cap)
            JOB.say(f"Server too slow for bigger requests – using at most {self.cap} mails per request", "warn")

    def record(self, planned, nbytes, secs):
        if self.fixed or secs <= 0 or nbytes <= 0:
            return
        with self.lock:
            if planned != self.LADDER[self.i]:
                return              # in-flight request from an earlier size
            self.samples.append(nbytes / secs)
            if self.locked:
                self.since += 1
                if self.since >= self.RECHECK and len(self.samples) >= self.PROBES:
                    self.rate = sorted(self.samples)[len(self.samples) // 2]
                    self.best, self.locked, self.since, self.samples = (self.rate, self.i), False, 0, []
                    if self.i + 1 < len(self.LADDER):
                        self.i += 1
                    else:
                        self.locked = True
                self.samples = self.samples[-self.PROBES:]
                P = JOB.progress
                P["batch_now"] = self.LADDER[self.i]
                return
            if len(self.samples) < self.PROBES:
                return
            rate = sorted(self.samples)[len(self.samples) // 2]
            self.samples = []
            if self.best is None or rate > self.best[0] * self.GAIN:
                self.best = (rate, self.i)
                if self.i + 1 < len(self.LADDER):
                    JOB.say(f"Auto-tune: {self.LADDER[self.i]} mails/request → {human_bytes(rate)}/s, trying {self.LADDER[self.i + 1]}")
                    self.i += 1
                else:
                    self.locked = True
                    JOB.say(f"Auto-tune: using {self.LADDER[self.i]} mails/request ({human_bytes(rate)}/s)", "ok")
            else:
                JOB.say(f"Auto-tune: {self.LADDER[self.i]} mails/request → {human_bytes(rate)}/s (not faster); "
                        f"using {self.LADDER[self.best[1]]}", "ok")
                self.i, self.locked, self.since, self.rate = self.best[1], True, 0, self.best[0]
            JOB.progress["batch_now"] = self.LADDER[self.i]

def download_folder(sess, pl):
    """Download a folder's new mails over several IMAP connections in parallel."""
    J, P = JOB, JOB.progress
    name, fdir, state = pl["name"], pl["fdir"], pl["state"]
    tuner, todo, sizes = sess["tuner"], pl["todo"], pl.get("sizes", {})
    pos, requeue = [0], []

    def get_batch():
        """Next request: handed-back mails first, then the next tuner-sized slice (capped by bytes)."""
        with PLOCK:
            if requeue:
                return requeue.pop()
            if pos[0] >= len(todo):
                return None
            n = tuner.next_size()
            batch, nb = [], 0
            while pos[0] < len(todo) and len(batch) < n:
                sz = sizes.get(todo[pos[0]], 0)
                if batch and nb + sz > BATCH_BYTES:
                    break
                batch.append(todo[pos[0]])
                nb += sz
                pos[0] += 1
            return batch, n

    def has_work():
        with PLOCK:
            return bool(requeue) or pos[0] < len(todo)

    want = max(1, min(8, int(sess["p"].get("workers") or 4)))
    n_workers = max(1, min(want, len(todo) // 5))
    errors, extra, fails = [], [], [0]
    last_save = [time.time()]

    def worker(idx):
        ws = sess if idx == 0 else {"p": sess["p"], "c": None, "sel": None}
        if idx:
            try:
                ws["c"] = connect(sess["p"])
                extra.append(ws)
            except Exception as e:
                J.say(f"Server refused connection #{idx + 1} ({e}) – continuing with fewer connections", "warn")
                return
        while not J.stop and not errors:
            got = get_batch()
            if got is None:
                return
            batch, planned = got if isinstance(got, tuple) else (got, 0)

            def fetch(c, batch=batch):
                if ws.get("sel") != (c, name):   # (re)select on first use and after any reconnect
                    select_folder(c, name)
                    ws["sel"] = (c, name)
                return c.uid("FETCH", uidset(batch), "(BODY.PEEK[] INTERNALDATE)")
            t0 = time.time()
            try:
                typ, d = with_retry(ws, f"downloading {name}", fetch, RETRIES if len(batch) == 1 else 1)
                if typ != "OK":
                    raise RuntimeError(f"fetch failed in {name}: {d}")
                fails[0] = 0
            except (imaplib.IMAP4.abort, socket.error, OSError, ssl.SSLError) as e:
                if J.stop:
                    return
                if not (isinstance(e, TimeoutError) or "timed out" in str(e)):
                    # the server closed the connection (not a timeout): smaller requests won't help.
                    # Hand the batch back whole, use fewer connections, and wait before reconnecting.
                    with PLOCK:
                        requeue.append(batch)
                    if idx:
                        J.say(f"Server closed connection #{idx + 1} – continuing with fewer connections", "warn")
                        return
                    fails[0] += 1
                    if fails[0] >= 8:
                        errors.append(e)
                        return
                    J.say("Server closed the connection – waiting 15 s, then reconnecting", "warn")
                    for _ in range(15):
                        if J.stop:
                            return
                        time.sleep(1)
                    try:
                        try:
                            ws["c"].shutdown()
                        except Exception:
                            pass
                        ws["c"] = connect(sess["p"])
                    except Exception as e2:
                        errors.append(e2)
                        return
                    continue
                if len(batch) > 1:
                    # the server went silent too long for this many mails: split the request, remember the limit
                    h = len(batch) // 2
                    with PLOCK:
                        requeue.append(batch[h:])
                        requeue.append(batch[:h])
                    tuner.shrink(h)
                    J.say(f"{name}: a request of {len(batch)} mails failed – retrying as smaller requests", "warn")
                    time.sleep(2)
                    try:
                        try:
                            ws["c"].shutdown()
                        except Exception:
                            pass
                        ws["c"] = connect(sess["p"])
                    except Exception as e2:
                        if idx:
                            J.say(f"Could not reconnect connection #{idx + 1} ({e2}) – continuing with fewer connections", "warn")
                        else:
                            errors.append(e2)
                        return
                    continue
                fails[0] += 1       # a single mail that never arrives: skip it (retried on the next run)
                J.say(f"{name}: skipped mail UID {batch[0]} after repeated errors ({e}) – it will be retried next run", "warn")
                if fails[0] >= 5:
                    errors.append(e)
                    return
                try:
                    ws["c"] = connect(sess["p"])
                except Exception as e2:
                    errors.append(e2)
                    return
                continue
            except Exception as e:
                errors.append(e)
                return
            t1 = time.time()
            if P.get("reqs", 0) < 6:
                P["reqs"] = P.get("reqs", 0) + 1
                J.say(f"Request #{P['reqs']}: {len(batch)} mails in {t1 - t0:.1f}s ({human_bytes(sum(len(it[1]) for it in d if isinstance(it, tuple)))})")
            tuner.record(planned, sum(len(it[1]) for it in d if isinstance(it, tuple)), t1 - t0)
            got, written = set(), []
            for item in d:
                if not isinstance(item, tuple):
                    continue
                m = re.search(r"UID (\d+)", item[0].decode("utf-8", "replace"))
                if not m:
                    continue
                uid = int(m.group(1))
                fn = os.path.join(fdir, f"{state['uidvalidity']}_{uid}.eml")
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
                try:
                    h = email.parser.BytesHeaderParser(policy=email.policy.default).parsebytes(item[1][:20000])
                    cur = f"{name} › {str(h['subject'] or '(no subject)')[:90]}"
                except Exception:
                    cur = f"{name} › {os.path.basename(fn)}"
                got.add(uid)
                written.append((uid, len(item[1]), cur))
            t2 = time.time()
            with PLOCK:
                for uid, size, cur in written:
                    state["uids"].append(uid)
                    P["done"] += 1
                    P["folder_done"] += 1
                    P["bytes"] += size
                    P["current"] = cur
                P["t_server"] += t1 - t0
                P["t_disk"] += t2 - t1
                P["last_activity"] = time.time()
                missing = [u for u in batch if u not in got]
                if missing:
                    J.say(f"{name}: {len(missing)} mails vanished from the server meanwhile, skipped", "warn")
                if time.time() - last_save[0] > 5:
                    ts0 = time.time()
                    save_json(pl["state_path"], state)
                    P["t_disk"] += time.time() - ts0
                    last_save[0] = time.time()
                if P["done"] >= P["next_log"]:
                    P["next_log"] = P["done"] + 100
                    el = max(time.time() - P["started"], 1)
                    tot = max(P["t_server"] + P["t_disk"], 0.001)
                    J.say(f"{name}: {P['folder_done']:,}/{P['folder_total']:,} · overall {P['done']:,}/{P['need_total']:,} · "
                          f"{human_bytes(P['bytes'])} · {P['done'] / el:.1f} mails/s · "
                          f"server {P['t_server'] / tot * 100:.0f}% / drive {P['t_disk'] / tot * 100:.0f}% of time")

    threads = [threading.Thread(target=worker, args=(i,), daemon=True) for i in range(n_workers)]
    if n_workers > 1:
        J.say(f"{name}: downloading over {n_workers} parallel connections")
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    while has_work() and not J.stop and not errors:   # batches handed back by dropped connections
        t = threading.Thread(target=worker, args=(0,), daemon=True)
        t.start()
        t.join()
    for ws in extra:
        try:
            ws["c"].logout()
        except Exception:
            pass
    with PLOCK:
        save_json(pl["state_path"], state)
    if errors:
        raise errors[0]
    J.say(f"{name}: done ({P['folder_done']:,} mails)", "ok")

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
        emls = [f for f in fn if is_eml(f)]
        rel = os.path.relpath(dp, acc)
        if rel == ".":
            continue
        fl, known = folder_flags(dp)
        unread = sum(1 for f in emls if known and "\\Seen" not in fl.get(f, {"\\Seen"}))
        out.append({"path": rel.replace(os.sep, "/"), "count": len(emls), "unread": unread})
    out.sort(key=lambda f: (f["path"].lower() != "inbox", f["path"].lower()))
    return out

def summarize(path):
    """Cheap header-only summary (reads just the first 64 KB of the file)."""
    with open(path, "rb") as f:
        head = f.read(65536)
    msg = email.parser.BytesHeaderParser(policy=email.policy.default).parsebytes(head)
    try:
        ts = email.utils.parsedate_to_datetime(str(msg["date"])).timestamp()
    except Exception:
        ts = os.path.getmtime(path)
    att = (msg.get_content_type() or "").lower() in ("multipart/mixed", "multipart/report", "application/pkcs7-mime")
    return {"s": str(msg["subject"] or "(no subject)"), "f": str(msg["from"] or ""),
            "t": str(msg["to"] or ""), "d": ts, "a": att}

IDX = {}          # folder dir -> {filename: summary}
INDEXERS = {}     # folder dir -> {"done", "total", "running"}
IDX_LOCK = threading.Lock()
_FLAG_CACHE = {}

def folder_flags(fdir):
    """{filename: set(flags)} from the folder's .state.json (filename = <uidvalidity>_<uid>.eml)."""
    path = os.path.join(fdir, ".state.json")
    try:
        mt = os.path.getmtime(path)
    except OSError:
        return {}, False
    c = _FLAG_CACHE.get(path)
    if c and c[0] == mt:
        return c[1], c[2]
    st = load_json(path, {})
    uv, fl = st.get("uidvalidity"), st.get("flags", {})
    res = ({f"{uv}_{u}.eml": set(v) for u, v in fl.items()}, bool(fl))
    _FLAG_CACHE[path] = (mt, *res)
    return res

def get_idx(fdir):
    with IDX_LOCK:
        if fdir not in IDX:
            IDX[fdir] = load_json(os.path.join(fdir, ".index.json"), {})
        return IDX[fdir]

def save_idx(fdir):
    try:
        save_json(os.path.join(fdir, ".index.json"), dict(get_idx(fdir)))
    except (OSError, RuntimeError):
        pass

def index_files(fdir, names):
    idx = get_idx(fdir)
    for f in names:
        if f not in idx:
            try:
                idx[f] = summarize(os.path.join(fdir, f))
            except Exception:
                idx[f] = {"s": "(unreadable)", "f": "", "t": "", "d": 0, "a": False}

def start_indexer(fdir, files):
    """Index every mail of a folder in the background so search works; returns progress dict."""
    st = INDEXERS.setdefault(fdir, {"done": 0, "total": 0, "running": False})
    if st["running"]:
        return st
    idx = get_idx(fdir)
    todo = [f for f in files if f not in idx]
    st.update(total=len(files), done=len(files) - len(todo))
    if not todo:
        return st
    st["running"] = True
    base = len(files) - len(todo)
    def work():
        try:
            for k in range(0, len(todo), 200):
                index_files(fdir, todo[k:k + 200])
                st["done"] = base + min(k + 200, len(todo))
                if (k // 200) % 10 == 9:
                    save_idx(fdir)
            save_idx(fdir)
        finally:
            st["done"] = st["total"]
            st["running"] = False
    threading.Thread(target=work, daemon=True).start()
    return st

def is_eml(name):
    """A real mail file. Ignores the hidden '._name' shadow files macOS creates on FAT/exFAT drives."""
    return name.endswith(".eml") and not name.startswith(".")

def uid_of(fn):
    m = re.search(r"_(\d+)\.eml$", fn)
    return int(m.group(1)) if m else 0

def list_eml(fdir):
    return sorted((f for f in os.listdir(fdir) if is_eml(f)), key=uid_of, reverse=True)

def attachments_of(msg):
    return [p for p in msg.walk() if not p.is_multipart()
            and (p.get_filename() or p.get_content_disposition() == "attachment")]

import ipaddress, urllib.request, urllib.error

def _public_host(host):
    """True only if every address the host resolves to is a normal public internet address."""
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError:
        return False
    for i in infos:
        ip = ipaddress.ip_address(i[4][0].split("%")[0])
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved or ip.is_unspecified:
            return False
    return bool(infos)

class _SafeRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        p = urlparse(newurl)
        if p.scheme not in ("http", "https") or not _public_host(p.hostname or ""):
            raise urllib.error.URLError("blocked redirect")
        return super().redirect_request(req, fp, code, msg, headers, newurl)

def fetch_remote_image(url):
    """Fetch a remote image for an email on behalf of the viewer (public hosts only, images only)."""
    p = urlparse(url)
    if p.scheme not in ("http", "https") or not _public_host(p.hostname or ""):
        raise ValueError("blocked")
    opener = urllib.request.build_opener(_SafeRedirect, urllib.request.HTTPSHandler(context=tls_context()))
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (IMAP-Backup viewer)", "Accept": "image/*,*/*;q=0.5"})
    with opener.open(req, timeout=15) as r:
        ctype = r.headers.get_content_type()
        data = r.read(15 * 1024 * 1024 + 1)
    if not ctype.startswith("image/") or len(data) > 15 * 1024 * 1024:
        raise ValueError("not an image")
    return ctype, data

_URL_ATTR = re.compile(r"""(?i)(\b(?:src|background)\s*=\s*["']?)(https?://[^"'\s>]+)""")
_URL_CSS = re.compile(r"""(?i)url\(\s*["']?(https?://[^)"']+)["']?\s*\)""")

def proxy_remote_images(text):
    """Point remote images at the viewer's own image proxy so they load (inside the CSP)."""
    px = lambda u: f"/api/img?token={TOKEN}&u={quote(html.unescape(u), safe='')}"
    text = _URL_ATTR.sub(lambda m: m.group(1) + px(m.group(2)), text)
    return _URL_CSS.sub(lambda m: f"url({px(m.group(1))})", text)  # unquoted: safe inside style="..." too

def read_message(root, account, folder, fname, remote=False):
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
    if is_html and remote:
        text = proxy_remote_images(text)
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
            if u.path == "/api/about":
                return self._send(200, about())
            if u.path == "/api/default_root":
                return self._send(200, {"root": default_root()})
            if u.path == "/api/drives":
                return self._send(200, list_drives())
            if u.path == "/api/status":
                with JOB.lock:
                    return self._send(200, {"running": JOB.running, "log": JOB.log, "now": time.time(),
                                            "progress": JOB.progress})
            if u.path == "/api/img":
                try:
                    ctype, data = fetch_remote_image(g("u"))
                except Exception:
                    return self._send(404, b"", "image/gif")
                return self._send(200, data, ctype, {"Cache-Control": "private, max-age=3600"})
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
                fdir = safe_join(root, g("account"), *g("folder").split("/"))
                files = list_eml(fdir)
                fl, known = folder_flags(fdir)
                qtext, flt = g("q").lower(), g("flt")
                off, lim = int(g("offset") or 0), 200
                st = start_indexer(fdir, files) if (off == 0 or qtext) else INDEXERS.get(fdir, {})
                def flagged(f):
                    flags = fl.get(f, {"\\Seen"} if known else set())  # unknown = treat as read
                    return known and "\\Seen" not in flags, "\\Flagged" in flags
                cand = files
                if flt:
                    cand = [f for f in files if (flagged(f)[0] if flt == "unread" else flagged(f)[1])]
                idx = get_idx(fdir)
                if qtext:   # search only sees mails indexed so far (progress is reported to the UI)
                    cand = [f for f in cand if f in idx and qtext in (idx[f]["s"] + " " + idx[f]["f"] + " " + idx[f]["t"]).lower()]
                page = cand[off:off + lim]
                index_files(fdir, page)   # lazy: only the visible page is read from disk
                rows = []
                for f in page:
                    u_, st_ = flagged(f)
                    rows.append({"file": f, **idx[f], "u": u_, "st": st_})
                return self._send(200, {"total": len(cand), "rows": rows, "indexing": dict(st or {})})
            if u.path == "/api/index_status":
                fdir = safe_join(root, g("account"), *g("folder").split("/"))
                return self._send(200, dict(INDEXERS.get(fdir, {"done": 0, "total": 0, "running": False})))
            if u.path == "/api/message":
                return self._send(200, read_message(root, g("account"), g("folder"), g("file"), g("remote") == "1"))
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
                if not p.get("password") and p.get("root") and p.get("host") and p.get("user"):
                    saved = load_json(os.path.join(account_dir(p["root"], p["host"], p["user"]), "account.json"), {})
                    p["password"] = saved.get("password", "")
                for k in ("root", "host", "user", "password"):
                    if not p.get(k):
                        return self._send(400, {"error": f"Missing {k}"})
                JOB.running, JOB.stop, JOB.log, JOB.conns = True, False, [], []
                JOB.reset()
                threading.Thread(target=run_backup, args=(p,), daemon=True).start()
                return self._send(200, {"ok": True})
            if u.path == "/api/quit":
                self._send(200, {"ok": True})
                threading.Thread(target=self.server.shutdown, daemon=True).start()
                return
            if u.path == "/api/upload/start":
                if JOB.running:
                    return self._send(409, {"error": "A job is already running"})
                d = p.get("dest") or {}
                for k in ("host", "user", "password"):
                    if not d.get(k):
                        return self._send(400, {"error": f"Missing destination {k}"})
                if not valid_root(p.get("root", "")) or not p.get("account"):
                    return self._send(400, {"error": "Choose a backup drive and account first"})
                safe_join(p["root"], p["account"])
                JOB.running, JOB.stop, JOB.log, JOB.conns = True, False, [], []
                JOB.reset()
                threading.Thread(target=run_upload, args=(p,), daemon=True).start()
                return self._send(200, {"ok": True})
            if u.path == "/api/backup/stop":
                JOB.stop = True
                JOB.kill_connections()
                return self._send(200, {"ok": True})
            self._send(404, {"error": "not found"})
        except Exception as e:
            self._send(500, {"error": str(e)})

# ───────────────────────── UI ─────────────────────────

PAGE = r"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><title>IMAP Backup</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
:root{--ac:#5b5ff0;--ac2:#8a4fe8;--bg:#f2f3f8;--card:#fff;--bd:#e3e5ee;--tx:#1b1d2a;--mut:#6b7086}
*{box-sizing:border-box}
body{margin:0;font:14px -apple-system,BlinkMacSystemFont,"Segoe UI",system-ui,sans-serif;color:var(--tx);background:var(--bg);height:100vh;display:flex;flex-direction:column}
header{background:linear-gradient(120deg,var(--ac),var(--ac2));color:#fff;padding:10px 20px;display:flex;gap:10px;align-items:center;box-shadow:0 2px 12px #5b5ff055;z-index:2}
header h1{font-size:17px;margin:0 18px 0 8px;font-weight:650;letter-spacing:.2px}
header svg{width:30px;height:30px;filter:drop-shadow(0 2px 4px #0003)}
.tab{border:0;background:#ffffff22;color:#fff;padding:7px 16px;border-radius:20px;font:inherit;cursor:pointer;transition:.15s}
.tab:hover{background:#ffffff38}.tab.on{background:#fff;color:var(--ac);font-weight:600}
header .s{background:#ffffff22;color:#fff}
main{flex:1;min-height:0;display:flex}
section{display:none;flex:1;min-width:0}
section.on{display:flex}
#backup{padding:24px;gap:20px;overflow:auto;flex-wrap:wrap;align-content:flex-start}
.card{background:var(--card);border:1px solid var(--bd);border-radius:14px;padding:18px 20px;flex:1 1 380px;max-width:560px;min-width:0;box-shadow:0 4px 18px #1b1d2a0d}
#about{font-size:11px;opacity:.85;margin-right:6px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;min-width:0}
header{flex-wrap:wrap}
.card h2{margin:0 0 12px;font-size:15px;display:flex;align-items:center;gap:8px}
.card h2 i{font-style:normal;background:linear-gradient(120deg,var(--ac),var(--ac2));color:#fff;width:22px;height:22px;border-radius:50%;display:inline-flex;align-items:center;justify-content:center;font-size:12px}
label{display:block;margin:10px 0 4px;font-size:12px;color:var(--mut);font-weight:500}
input[type=text],input[type=password],input[type=number],input[type=search]{width:100%;padding:8px 10px;border:1px solid var(--bd);border-radius:8px;font:inherit;background:#fafbff;transition:.15s}
input:focus{outline:0;border-color:var(--ac);box-shadow:0 0 0 3px #5b5ff026;background:#fff}
button.p{background:linear-gradient(120deg,var(--ac),var(--ac2));color:#fff;border:0;border-radius:9px;padding:10px 18px;font:inherit;font-weight:600;cursor:pointer;margin-top:14px;box-shadow:0 4px 12px #5b5ff044;transition:.15s}
button.p:hover{transform:translateY(-1px)}
button.s{background:#eceefa;border:0;border-radius:8px;padding:7px 12px;font:inherit;cursor:pointer;color:var(--tx)}
button.s:hover{background:#e0e3f6}
button:disabled{opacity:.5;cursor:default;transform:none!important}
.drive{display:flex;justify-content:space-between;gap:8px;padding:10px 12px;border:1px solid var(--bd);border-radius:10px;margin:6px 0;cursor:pointer;transition:.15s}
.drive:hover{border-color:#b9bcf5}.drive.sel{border-color:var(--ac);background:#f0f0ff;box-shadow:0 0 0 3px #5b5ff01f}
.drive small{display:block;color:var(--mut)}
.badge{font-size:11px;background:#1fb978;color:#fff;border-radius:10px;padding:2px 9px;align-self:center;white-space:nowrap}
#prog-card{flex:1 1 100%;max-width:none}
.tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:10px;margin:4px 0 14px}
.tile{background:#f6f7fd;border-radius:10px;padding:10px 12px}
.tile b{display:block;font-size:20px;font-variant-numeric:tabular-nums}
.tile span{font-size:11px;color:var(--mut);text-transform:uppercase;letter-spacing:.5px}
.pbar{height:14px;background:#e9ebf7;border-radius:8px;overflow:hidden}
.pbar div{height:100%;width:0;border-radius:8px;background:linear-gradient(120deg,var(--ac),var(--ac2));transition:width .5s}
.pbar.run div{background-image:linear-gradient(45deg,#ffffff30 25%,transparent 25%,transparent 50%,#ffffff30 50%,#ffffff30 75%,transparent 75%),linear-gradient(120deg,var(--ac),var(--ac2));background-size:24px 24px,100% 100%;animation:mv 1s linear infinite}
@keyframes mv{to{background-position:24px 0,0 0}}
.pct{display:flex;justify-content:space-between;font-size:12px;color:var(--mut);margin:6px 0 10px}
#now{display:flex;align-items:center;gap:10px;font-size:13px;background:#f6f7fd;border-radius:10px;padding:9px 12px;min-height:38px}
#now .dot{width:10px;height:10px;border-radius:50%;background:#aab;flex:none}
#now.run .dot{background:#1fb978;animation:pu 1.2s infinite}
#now.err .dot{background:#e5484d}
@keyframes pu{0%{box-shadow:0 0 0 0 #1fb97888}100%{box-shadow:0 0 0 10px #1fb97800}}
#now span{white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
#log{background:#14152a;border-radius:10px;font:12px ui-monospace,Menlo,Consolas,monospace;padding:10px 12px;height:clamp(150px,30vh,460px);overflow:auto;margin-top:12px}
#log div{padding:1px 0;white-space:pre-wrap;user-select:text;-webkit-user-select:text}#log{user-select:text;-webkit-user-select:text}#log .t{color:#6b7099;margin-right:8px}
.k-info{color:#d5d8f5}.k-ok{color:#5be0a0}.k-warn{color:#f5c25b}.k-err{color:#ff7b80}
#loadbar{position:fixed;left:0;top:0;height:3px;width:100%;z-index:9;opacity:0;transition:opacity .25s;pointer-events:none;
 background:linear-gradient(90deg,transparent,#fff 40%,#ffd86b 60%,transparent);background-size:50% 100%;background-repeat:no-repeat;animation:ld 1.1s linear infinite}
#loadbar.on{opacity:1}
@keyframes ld{from{background-position:-50% 0}to{background-position:150% 0}}
#idxrow{display:none;padding:6px 14px;background:#f6f7fd;border-bottom:1px solid var(--bd);font-size:12px;color:var(--mut);align-items:center;gap:10px}
#idxrow.on{display:flex}#idxrow .pbar{flex:1;height:6px}
.skel{height:58px;margin:0;border-bottom:1px solid #eff0f7;background:linear-gradient(90deg,#f1f2f9 25%,#e6e8f5 37%,#f1f2f9 63%);background-size:400% 100%;animation:sk 1.3s ease infinite}
@keyframes sk{0%{background-position:100% 0}100%{background-position:0 0}}
#browse{flex-direction:column}
.bar{padding:10px 14px;background:#fff;border-bottom:1px solid var(--bd);display:flex;gap:10px;align-items:center}
.bar select{padding:7px 10px;border:1px solid var(--bd);border-radius:8px;font:inherit;background:#fafbff}
#broot{color:var(--mut);font-size:12px}
.panes{flex:1;min-height:0;display:flex}
#folders{width:clamp(150px,18vw,260px);flex:none;overflow:auto;background:#fafbff;border-right:1px solid var(--bd);padding:6px}
.f{padding:7px 10px;cursor:pointer;display:flex;justify-content:space-between;white-space:nowrap;border-radius:8px;margin-bottom:1px}
.f:hover{background:#eceefa}.f.on{background:linear-gradient(120deg,var(--ac),var(--ac2));color:#fff}
.f span{opacity:.65;font-size:12px;margin-left:8px}
#list{width:clamp(250px,30vw,440px);flex:none;overflow:auto;background:#fff;border-right:1px solid var(--bd)}
.m{padding:10px 14px;border-bottom:1px solid #eff0f7;cursor:pointer}
.m:hover{background:#f6f7fd}.m.on{background:#eceeff;box-shadow:inset 3px 0 0 var(--ac)}
.m.unread b{font-weight:700}.m:not(.unread) b{font-weight:500}
.m.unread:before{content:"";float:left;width:9px;height:9px;border-radius:50%;background:var(--ac);margin:5px 8px 0 -4px}
.star{color:#f5a623}
.m b,.m div{white-space:nowrap;overflow:hidden;text-overflow:ellipsis;display:block}
.m div{color:var(--mut);font-size:13px}.m small{color:#9aa0b8}
#view{flex:1;min-width:0;background:#fff;display:flex;flex-direction:column;overflow:auto}
#hdr{padding:16px 20px;border-bottom:1px solid var(--bd)}
#hdr h3{margin:0 0 8px;font-size:18px}
#hdr div{color:var(--mut);font-size:13px;margin-top:2px}
#atts{padding:10px 20px;display:flex;gap:8px;flex-wrap:wrap}
#atts a{background:#eceefa;padding:5px 12px;border-radius:16px;color:var(--tx);text-decoration:none;font-size:13px}
#atts a:hover{background:#dfe2fa}
#body{flex:none;border:0;width:100%;min-height:300px;background:#fff}
.empty{color:#9aa0b8;padding:34px;text-align:center}
@media (max-width:900px){#backup{padding:14px;gap:14px}.card{flex-basis:100%;max-width:none}.bar{flex-wrap:wrap}.bar input[type=search]{max-width:none!important;flex:1 1 160px}}
@media (max-width:760px){
 header h1{display:none}#about{display:none}
 .panes{flex-direction:column}
 #folders{width:100%;height:110px;border-right:0;border-bottom:1px solid var(--bd)}
 #list{width:100%;height:38%;border-right:0;border-bottom:1px solid var(--bd)}
 #view{min-height:0;flex:1}}
@media (max-height:600px){#log{height:120px}.tile b{font-size:16px}}
</style></head><body>
<div id="loadbar"></div>
<header><svg viewBox="0 0 64 64"><rect x="4" y="4" width="56" height="56" rx="14" fill="#fff" opacity=".18"/><rect x="14" y="10" width="36" height="22" rx="4" fill="#fff"/><path d="M16 13l16 12 16-12" fill="none" stroke="#7b3fe4" stroke-width="3" stroke-linecap="round" stroke-linejoin="round"/><path d="M32 35v8m-5-4l5 5 5-5" fill="none" stroke="#fff" stroke-width="3" stroke-linecap="round" stroke-linejoin="round"/><rect x="12" y="47" width="40" height="9" rx="4" fill="#fff"/><circle cx="45" cy="51.5" r="2" fill="#1fb978"/></svg><h1>IMAP Backup</h1>
<button class="tab on" data-t="backup">Backup</button><button class="tab" data-t="browse">Browse</button><button class="tab" data-t="upload">Upload</button><span style="flex:1"></span><span id="about" title="Build information"></span><button class="s" onclick="quit()">Quit</button></header>
<main>
<section id="backup" class="on">
 <div class="card"><h2><i>1</i>Backup drive</h2>
  <div id="drives"></div>
  <label>…or type a folder path</label><input type="text" id="root" placeholder="/Volumes/MyUSB">
  <button class="s" onclick="loadDrives()" style="margin-top:10px">↻ Refresh drives</button>
  <div id="rootinfo" style="margin-top:10px;font-size:12px;color:var(--mut)"></div>
 </div>
 <div class="card"><h2><i>2</i>IMAP account</h2>
  <label>Server</label><input type="text" id="host" placeholder="imap.example.com">
  <div style="display:flex;gap:10px"><div style="flex:1"><label>Port</label><input type="number" id="port" value="993"></div>
  <div style="flex:1"><label>&nbsp;</label><label style="margin:9px 0;color:var(--tx)"><input type="checkbox" id="ssl" checked onchange="port.value=ssl.checked?993:143"> SSL/TLS</label></div></div>
  <label>Parallel connections (1–8) – more = faster if the server is the bottleneck</label><input type="number" id="workers" value="4" min="1" max="8">
  <label>Mails per request – leave empty for automatic (finds the fastest size itself)</label><input type="number" id="batch" placeholder="Auto" min="1" max="200">
  <label>Username</label><input type="text" id="user" autocomplete="off">
  <label>Password (use an app password for Gmail/iCloud/etc.)</label><input type="password" id="password" autocomplete="off">
  <label style="margin:8px 0 0;color:var(--tx)"><input type="checkbox" id="stage" checked> Download to this computer first, then copy to the drive (much faster for slow USB sticks)</label>
  <label style="margin:8px 0 0;color:var(--tx)"><input type="checkbox" id="savepw"> Remember password on this drive</label>
  <div style="font-size:11px;color:var(--mut);margin-top:2px">Stored as plain text in the backup folder – anyone holding the drive can read it.</div>
  <button class="p" id="go" onclick="start()">⬇ Start / update backup</button>
  <button class="s" id="stop" onclick="stopJob()" style="display:none;margin-left:8px">Stop</button>
 </div>
 <div class="card" id="prog-card"><h2><i>3</i>Progress</h2>
  <div class="tiles">
   <div class="tile"><span id="l-server">On server</span><b id="t-server">–</b></div>
   <div class="tile"><span id="l-done">Downloaded</span><b id="t-done">–</b></div>
   <div class="tile"><span>Speed</span><b id="t-speed">–</b></div>
   <div class="tile"><span>Time left</span><b id="t-eta">–</b></div>
  </div>
  <div class="pbar" id="pbar"><div id="pfill"></div></div>
  <div class="pct"><span id="pl">Ready</span><span id="pr"></span></div>
  <div id="bn" style="font-size:12px;color:var(--mut);margin:-4px 0 10px;min-height:16px"></div>
  <div id="now"><span class="dot"></span><span id="nowtxt">Waiting to start</span></div>
  <div style="display:flex;gap:8px;justify-content:flex-end;margin-top:8px"><button class="s" onclick="copyLog(false)">Copy log</button><button class="s" onclick="copyLog(true)">Copy errors only</button><span id="copied" style="font-size:12px;color:var(--mut);align-self:center"></span></div>
  <div id="log"></div></div>
</section>
<section id="upload">
 <div class="card"><h2><i>1</i>Backup to upload</h2>
  <div style="font-size:12px;color:var(--mut)">Uses the drive chosen on the Backup tab: <b id="uroot">–</b></div>
  <label>Account in the backup</label><select id="uacct" onchange="loadUFolders()" style="width:100%;padding:8px;border:1px solid var(--bd);border-radius:8px;font:inherit"></select>
  <label>Folders to upload <a href="#" onclick="ufAll(true);return false">all</a> · <a href="#" onclick="ufAll(false);return false">none</a></label>
  <div id="ufolders" style="max-height:230px;overflow:auto;border:1px solid var(--bd);border-radius:8px;padding:6px 10px"></div>
 </div>
 <div class="card"><h2><i>2</i>Destination IMAP account</h2>
  <label>Server</label><input type="text" id="uhost" placeholder="imap.example.com">
  <div style="display:flex;gap:10px"><div style="flex:1"><label>Port</label><input type="number" id="uport" value="993"></div>
  <div style="flex:1"><label>&nbsp;</label><label style="margin:9px 0;color:var(--tx)"><input type="checkbox" id="ussl" checked onchange="uport.value=ussl.checked?993:143"> SSL/TLS</label></div></div>
  <label>Username</label><input type="text" id="uuser" autocomplete="off">
  <label>Password (use an app password where required)</label><input type="password" id="upassword" autocomplete="off">
  <label>Put everything in this folder (prefix)</label><input type="text" id="uprefix" value="Imported">
  <div style="font-size:11px;color:var(--mut);margin-top:3px">e.g. <b>Imported</b> → <b>Imported/INBOX</b>, <b>Imported/Sent</b> … Existing mail is never touched or deleted.</div>
  <label style="color:var(--tx)"><input type="checkbox" id="ukeep" checked> Keep read / starred / answered flags</label>
  <button class="p" id="ugo" onclick="startUpload()">⬆ Start upload</button>
  <button class="s" onclick="stopJob()" style="margin-left:8px">Stop</button>
 </div>
</section>
<section id="browse">
 <div class="bar"><span id="broot"></span><select id="acct" onchange="loadFolders()"></select>
  <input id="q" type="search" placeholder="Search subject / from / to" oninput="debounce()" style="flex:1;max-width:340px">
  <label style="margin:0;color:var(--tx);white-space:nowrap"><input type="checkbox" id="remote" checked onchange="localStorage.remote=this.checked?1:0;cur&&show(cur)"> Load images</label>
  <select id="flt" onchange="offset=0;loadMessages(true)"><option value="">All mail</option><option value="unread">Unread</option><option value="starred">★ Starred</option></select></div>
 <div id="idxrow"><span id="idxtxt"></span><div class="pbar run"><div id="idxfill"></div></div></div>
 <div class="panes"><div id="folders"></div><div id="list"></div>
  <div id="view"><div class="empty">Select a backup drive on the Backup tab, then pick a folder and a message.</div></div></div>
</section>
</main>
<script>
const TOKEN="__TOKEN__";
const $=id=>document.getElementById(id);
let pending=0;const lb=()=>$("loadbar").classList.toggle("on",pending>0);
const api=(p,o={},quiet=false)=>{if(!quiet){pending++;lb()}
 return fetch(p,{...o,headers:{"X-Token":TOKEN,"Content-Type":"application/json"}}).then(async r=>{const j=await r.json();if(!r.ok)throw new Error(j.error||r.status);return j}).finally(()=>{if(!quiet){pending--;lb()}})};
const qs=o=>new URLSearchParams(o).toString();
let root="",folder="",cur=null,offset=0;
if(localStorage.remote==="0")document.addEventListener("DOMContentLoaded",()=>{$("remote").checked=false});
document.querySelectorAll(".tab").forEach(b=>b.onclick=()=>{
 document.querySelectorAll(".tab").forEach(x=>x.classList.toggle("on",x===b));
 document.querySelectorAll("section").forEach(s=>s.classList.toggle("on",s.id===b.dataset.t));
 if(b.dataset.t==="browse")openBrowse();
 if(b.dataset.t==="upload")openUpload();
 if(b.dataset.t==="backup"||b.dataset.t==="upload")document.getElementById(b.dataset.t).appendChild($("prog-card"));});
async function loadDrives(){
 const d=await api("/api/drives");$("drives").innerHTML="";
 d.forEach(x=>{const e=document.createElement("div");e.className="drive"+(x.path===root?" sel":"");
  e.innerHTML="<span></span>"+(x.has_backup?'<span class="badge">backup found</span>':"");
  e.firstChild.textContent=x.name+"  ("+x.path+")";e.onclick=()=>setRoot(x.path);$("drives").appendChild(e);});
 if(!d.length)$("drives").textContent="No external drives found.";}
async function setRoot(p){
 root=p;$("root").value=p;loadDrives();
 const a=await api("/api/accounts?"+qs({root:p}));
 if(a.length){const x=a[0];$("rootinfo").textContent="Existing backup recognised: "+a.map(y=>y.user+"@"+y.host).join(", ")+" – "+(x.password?"password loaded – press Start to update it.":"enter the password and press Start to update it.");
  $("host").value=x.host;$("user").value=x.user;$("ssl").checked=x.ssl!==false;$("password").value=x.password||"";$("savepw").checked=!!x.password;if(x.port)$("port").value=x.port;}
 else $("rootinfo").textContent="No backup here yet – one will be created in "+p+"/IMAP-Backup";}
$("root").onchange=()=>setRoot($("root").value.trim());
async function start(){
 try{await api("/api/backup/start",{method:"POST",body:JSON.stringify({root:$("root").value.trim(),host:$("host").value.trim(),
  port:+$("port").value,ssl:$("ssl").checked,user:$("user").value.trim(),password:$("password").value,save_password:$("savepw").checked,stage:$("stage").checked,workers:+$("workers").value||4,batch:+$("batch").value||0})});poll();}
 catch(e){alert(e.message)}}
async function stopJob(){await api("/api/backup/stop",{method:"POST",body:"{}"})}
let timer,LOGDATA=[],LOGSIG="";
async function copyLog(errOnly){
 const rows=LOGDATA.filter(e=>!errOnly||e.k==="err"||e.k==="warn"||e.k==="error");
 const txt=rows.map(e=>e.t+"  "+e.m).join("\n");
 let ok=false;try{await navigator.clipboard.writeText(txt);ok=true}catch(_){}
 if(!ok){const a=document.createElement("textarea");a.value=txt;document.body.appendChild(a);a.select();try{ok=document.execCommand("copy")}catch(_){}a.remove()}
 $("copied").textContent=ok?"Copied "+rows.length+" lines":"Copy failed - select the text in the log instead";
 setTimeout(()=>$("copied").textContent="",3000)}
async function poll(){
 clearTimeout(timer);const s=await api("/api/status");const p=s.progress;
 const L=$("log"),atBottom=L.scrollHeight-L.scrollTop-L.clientHeight<40;
 LOGDATA=s.log;const sig=s.log.length+"|"+(s.log.length?s.log[s.log.length-1].m:"");
 if(sig!==LOGSIG){LOGSIG=sig;L.innerHTML="";s.log.forEach(e=>{const d=document.createElement("div");d.className="k-"+e.k;
  d.innerHTML='<span class="t"></span><span></span>';d.children[0].textContent=e.t;d.children[1].textContent=e.m;L.appendChild(d)});
 if(atBottom)L.scrollTop=1e9}
 $("go").disabled=s.running;$("ugo").disabled=s.running;$("stop").style.display=s.running?"":"none";
 const el=Math.max(s.now-p.started,1),rate=p.done/el,left=p.need_total-p.done;
 const fmt=n=>n.toLocaleString(),hb=n=>n<1024?n+" B":n<1048576?(n/1024).toFixed(1)+" KB":n<1073741824?(n/1048576).toFixed(1)+" MB":(n/1073741824).toFixed(2)+" GB";
 const dur=t=>t<60?Math.round(t)+" s":t<3600?Math.floor(t/60)+" min "+Math.round(t%60)+" s":Math.floor(t/3600)+" h "+Math.round(t%3600/60)+" min";
 const up=p.mode==="upload";$("l-server").textContent=up?"In backup":"On server";$("l-done").textContent=up?"Uploaded":"Downloaded";
 $("t-server").textContent=p.server_total?fmt(p.server_total):"–";
 $("t-done").textContent=p.need_total?fmt(p.done)+" / "+fmt(p.need_total):(p.phase==="done"?"0 new":"–");
 $("t-speed").textContent=(p.phase==="downloading"||p.phase==="uploading")&&p.done?rate.toFixed(1)+"/s":"–";
 $("t-eta").textContent=(p.phase==="downloading"||p.phase==="uploading")&&p.done&&left>0?dur(left/rate):"–";
 const pct=p.need_total?p.done/p.need_total*100:(p.phase==="done"?100:0);
 $("pfill").style.width=(p.phase==="scanning"||p.phase==="connecting"?5:pct)+"%";
 $("pbar").classList.toggle("run",s.running);
 const ph={idle:"Ready",connecting:"Connecting to server…",scanning:`Counting mails in folder ${p.folders_done+1}/${p.folders_total}…`,
  syncing:"Copying the last mails to the drive – do not unplug it",downloading:`Downloading – folder ${p.folders_done+1}/${p.folders_total}: ${p.folder}`,uploading:`Uploading – folder ${p.folders_done+1}/${p.folders_total}: ${p.folder}`,
  done:p.finished?(up?"Upload complete ✓":"Backup complete ✓"):"Stopped",error:"Failed"}[p.phase]||"";
 $("pl").textContent=ph;$("pr").textContent=p.need_total?pct.toFixed(1)+"%  ·  "+hb(p.bytes):"";
 const tt=p.t_server+p.t_disk;$("bn").textContent=(p.phase==="downloading"&&tt>0?`Time spent: waiting for server ${Math.round(p.t_server/tt*100)}% · writing ${p.staged?"locally":"to drive"} ${Math.round(p.t_disk/tt*100)}%`+(p.batch_now?` · ${p.batch_now} mails/request`:""):"")+((p.staged&&(p.phase==="downloading"||p.phase==="syncing"))?`${p.phase==="downloading"&&tt>0?" · ":""}${p.synced.toLocaleString()} of ${p.done.toLocaleString()} copied to the drive`:"");
 const idle=s.now-p.last_activity,n=$("now");n.className=s.running?"run":(p.phase==="error"?"err":"");
 $("nowtxt").textContent=s.running?((p.phase==="downloading"||p.phase==="uploading")&&p.current?p.current:ph)+(p.phase==="downloading"?`   ·   ${hb(p.recv)} received`:p.phase==="uploading"?`   ·   ${hb(p.bytes)} sent`:"")+(idle>8?`   (no data for ${Math.round(idle)} s – server is slow or busy, still waiting)`:""):(p.phase==="done"||p.phase==="error"?ph:"Waiting to start");
 if(s.running)timer=setTimeout(poll,700);}
async function openBrowse(){
 root=$("root").value.trim();$("broot").textContent=root||"(no drive selected)";
 if(!root)return;
 const a=await api("/api/accounts?"+qs({root}));
 $("acct").innerHTML="";a.forEach(x=>{const o=document.createElement("option");o.value=x.dir;o.textContent=x.user+"@"+x.host;$("acct").appendChild(o)});
 if(a.length)loadFolders();else $("folders").innerHTML='<div class="empty">No backup on this drive</div>';}
async function loadFolders(){
 $("folders").innerHTML='<div class="skel" style="height:34px;margin:6px"></div>'.repeat(6);
 const f=await api("/api/folders?"+qs({root,account:$("acct").value}));
 $("folders").innerHTML="";
 f.forEach(x=>{const e=document.createElement("div");e.className="f";
  const depth=x.path.split("/").length-1;e.style.paddingLeft=(10+depth*14)+"px";
  e.innerHTML="<div></div><span></span>";e.firstChild.textContent=x.path.split("/").pop();e.lastChild.textContent=x.unread?x.unread+" / "+x.count:(x.count||"");
  e.onclick=()=>{document.querySelectorAll(".f").forEach(z=>z.classList.remove("on"));e.classList.add("on");folder=x.path;offset=0;pendingSearch=false;loadMessages(true)};
  $("folders").appendChild(e);});
 const inbox=[...document.querySelectorAll(".f")][0];if(inbox)inbox.click();}
let dt;function debounce(){clearTimeout(dt);dt=setTimeout(()=>{offset=0;loadMessages(true)},300)}
let seq=0,loadingMore=false,idxTimer,io;
const skel=n=>Array.from({length:n},()=>'<div class="skel"></div>').join("");
async function loadMessages(reset){
 const my=++seq;if(!reset&&loadingMore)return;loadingMore=true;
 if(reset){$("list").innerHTML=skel(8);$("list").scrollTop=0}
 let r;try{r=await api("/api/messages?"+qs({root,account:$("acct").value,folder,q:$("q").value,flt:$("flt").value,offset}))}
 catch(e){loadingMore=false;if(my===seq)$("list").innerHTML='<div class="empty">'+e.message+"</div>";return}
 if(my!==seq)return;loadingMore=false;
 if(reset)$("list").innerHTML="";
 $("list").querySelector(".more")?.remove();
 if(!r.total&&reset)$("list").innerHTML='<div class="empty">'+($("q").value&&r.indexing&&r.indexing.running?"No matches yet – still indexing…":"No messages")+"</div>";
 r.rows.forEach(m=>{const e=document.createElement("div");e.className="m"+(m.u?" unread":"");
  const d=new Date(m.d*1000).toLocaleString();
  e.innerHTML="<b></b><div></div><small></small>";
  e.children[0].textContent=(m.a?"📎 ":"")+m.s;if(m.st){const st=document.createElement("span");st.className="star";st.textContent="★ ";e.children[0].prepend(st)}
  e.children[1].textContent=m.f;e.children[2].textContent=d;
  e.onclick=()=>{document.querySelectorAll(".m").forEach(z=>z.classList.remove("on"));e.classList.add("on");show(m.file)};
  $("list").appendChild(e);});
 offset+=r.rows.length;
 if(offset<r.total){const b=document.createElement("div");b.className="empty more";b.textContent=`Loading more… (${(r.total-offset).toLocaleString()} left)`;$("list").appendChild(b);
  io&&io.disconnect();io=new IntersectionObserver(es=>{if(es[0].isIntersecting){io.disconnect();loadMessages(false)}},{root:$("list"),rootMargin:"300px"});io.observe(b);}
 trackIndex(r.indexing);}
function trackIndex(st){
 clearTimeout(idxTimer);const row=$("idxrow");
 if(!st||!st.running){row.classList.remove("on");if(st&&st.total&&$("q").value&&pendingSearch){pendingSearch=false;offset=0;loadMessages(true)}return}
 row.classList.add("on");if($("q").value)pendingSearch=true;
 $("idxtxt").textContent=`Indexing mail for search… ${st.done.toLocaleString()} / ${st.total.toLocaleString()}`+($("q").value?" (results grow as indexing proceeds)":"");
 $("idxfill").style.width=(st.total?st.done/st.total*100:0)+"%";
 const f=folder;idxTimer=setTimeout(async()=>{if(f!==folder)return;
  try{trackIndex(await api("/api/index_status?"+qs({root,account:$("acct").value,folder}),{},true))}catch(e){}},900);}
let pendingSearch=false;
async function show(file){
 $("view").innerHTML='<div class="skel" style="height:90px"></div><div class="skel" style="height:40px"></div><div class="skel" style="height:300px"></div>';
 cur=file;const m=await api("/api/message?"+qs({root,account:$("acct").value,folder,file,remote:$("remote").checked?1:0}));
 const v=$("view");v.innerHTML='<div id="hdr"><h3></h3><div id="h1"></div><div id="h2"></div><div id="h3"></div></div><div id="atts"></div><iframe id="body" sandbox="allow-same-origin" scrolling="no"></iframe>';
 v.querySelector("h3").textContent=m.subject;
 $("h1").textContent="From: "+m.from;$("h2").textContent="To: "+m.to+(m.cc?"   Cc: "+m.cc:"");$("h3").textContent=m.date;
 const base=qs({token:TOKEN,root,account:$("acct").value,folder,file});
 m.attachments.forEach(a=>{const l=document.createElement("a");l.href="/api/attachment?"+base+"&i="+a.i;
  l.textContent="📎 "+a.name+" ("+Math.ceil(a.size/1024)+" KB)";$("atts").appendChild(l)});
 const e=document.createElement("a");e.href="/api/eml?"+base;e.textContent="⬇ .eml";$("atts").appendChild(e);
 const esc=t=>t.replace(/[&<>]/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;"}[c]));
 const csp='<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; img-src \'self\' data:; style-src \'unsafe-inline\'; font-src data:"><base target="_blank"><style>body{margin:12px;font:14px -apple-system,Segoe UI,system-ui,sans-serif;overflow-wrap:anywhere}img{max-width:100%;height:auto}</style>';
 const fr=$("body");fr.onload=()=>{const d=fr.contentDocument;if(!d)return;
  const fit=()=>{fr.style.height=Math.max(300,d.documentElement.scrollHeight+8)+"px"};fit();
  d.querySelectorAll("img").forEach(i=>i.addEventListener("load",fit));
  try{new ResizeObserver(fit).observe(d.body)}catch(e){}};
 fr.srcdoc=csp+(m.html?m.body:'<pre style="white-space:pre-wrap;font:14px system-ui">'+esc(m.body)+"</pre>");}
async function openUpload(){
 root=$("root").value.trim();$("uroot").textContent=root||"(none – pick a drive on the Backup tab)";
 if(!root)return;const a=await api("/api/accounts?"+qs({root}));
 $("uacct").innerHTML="";a.forEach(x=>{const o=document.createElement("option");o.value=x.dir;o.textContent=x.user+"@"+x.host;$("uacct").appendChild(o)});
 if(a.length)loadUFolders();else $("ufolders").textContent="No backup on this drive";}
async function loadUFolders(){
 const f=await api("/api/folders?"+qs({root,account:$("uacct").value}));$("ufolders").innerHTML="";
 f.filter(x=>x.count).forEach(x=>{const l=document.createElement("label");l.style.cssText="margin:3px 0;color:var(--tx);display:flex;gap:6px";
  l.innerHTML='<input type="checkbox" checked><span></span>';l.children[0].value=x.path;l.children[1].textContent=x.path+" ("+x.count.toLocaleString()+")";$("ufolders").appendChild(l)});}
function ufAll(v){$("ufolders").querySelectorAll("input").forEach(i=>i.checked=v)}
async function startUpload(){
 const folders=[...$("ufolders").querySelectorAll("input:checked")].map(i=>i.value);
 if(!folders.length)return alert("Select at least one folder");
 try{await api("/api/upload/start",{method:"POST",body:JSON.stringify({root,account:$("uacct").value,folders,prefix:$("uprefix").value.trim()||"Imported",
  keep_flags:$("ukeep").checked,dest:{host:$("uhost").value.trim(),port:+$("uport").value,ssl:$("ussl").checked,user:$("uuser").value.trim(),password:$("upassword").value}})});poll();}
 catch(e){alert(e.message)}}
async function quit(){if(confirm("Quit IMAP Backup? (A running backup will stop.)")){await api("/api/quit",{method:"POST",body:"{}"}).catch(()=>{});document.body.innerHTML='<div class="empty">Closed. You can close this tab.</div>'}}
api("/api/about",{},true).then(a=>{$("about").textContent=`${a.version.startsWith("v")?a.version:"build "+a.version} · ${a.kind} · ${a.arch} · ${a.window}`});
loadDrives();
api("/api/default_root").then(async r=>{if(r.root){await setRoot(r.root);document.querySelector('[data-t=browse]').click()}});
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
    global WINDOW_MODE
    WINDOW_MODE = "native window"
    win = webview.create_window("IMAP Backup", url, width=1280, height=820, min_size=(640, 480))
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
