#!/usr/bin/env python3
"""Лаунчер «Разлом Бесконечности» для Linux. Нужен только Python 3.8+, ничего доставлять не надо.
  python3 razlom.py                 окно в браузере (страница живёт только на этом компьютере)
  python3 razlom.py --cli           без окна, вопросы в терминале
  python3 razlom.py --cli --dir ~/.minecraft --yes [--lite] [--repair] [--move-foreign]
Делает то же, что версия для Windows: сверяет файлы со списком, докачивает изменённое, старое кладёт в запас
(<папка игры>/razlom-launcher/backup). Миры, options.txt и всё вне папок сборки не трогает."""
import argparse, concurrent.futures as cf, glob, hashlib, http.server, json, os, re, secrets, shutil, socket, struct, sys
import threading, time, urllib.error, urllib.parse, urllib.request, webbrowser, zipfile

VERSION = 1
URL = "https://sadaokamui-demon.github.io/razlom/manifest.json"
OWN = "razlom-launcher"
ROOTS = ("mods", "config", "kubejs", "defaultconfigs", "emotes")
ROOT_FILES = ("README.md", "Клавиши.md", "razlom-version.txt")
UA = {"User-Agent": "razlom-launcher-linux/1.0"}
CONF = os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"), "razlom-launcher.json")


class UserError(Exception):
    pass


# ---------- папка игры ----------
def looks(d):
    return bool(d) and os.path.isdir(d) and any(os.path.exists(os.path.join(d, x)) for x in ("versions", "saves", "options.txt", "launcher_profiles.json", "../mmc-pack.json"))


def find_games():
    h = os.path.expanduser("~"); c = []
    for f in (".tlauncher/tlauncher-2.0.properties", ".tlauncher/tlauncher.properties", ".tlauncher/legacy.properties"):
        try:
            for l in open(os.path.join(h, f), encoding="latin-1"):
                if l.startswith("minecraft.gamedir="):
                    v = re.sub(r"\\u([0-9a-fA-F]{4})", lambda m: chr(int(m[1], 16)), l[18:].strip()); c.append(re.sub(r"\\(.)", r"\1", v))
        except OSError:
            pass
    c += [h + "/.minecraft", h + "/.tlauncher/legacy/Minecraft/game", h + "/.var/app/com.mojang.Minecraft/.minecraft"]
    for b in (".local/share/PrismLauncher", ".var/app/org.prismlauncher.PrismLauncher/data/PrismLauncher", ".local/share/multimc", ".local/share/PolyMC"):
        for n in (".minecraft", "minecraft"):
            c += sorted(glob.glob(os.path.join(glob.escape(h), b, "instances", "*", n)))
    out = []
    for d in c:
        d = os.path.realpath(d)
        if looks(d) and d not in out: out.append(d)
    return sorted(out, key=lambda d: not os.path.exists(os.path.join(d, "razlom-version.txt")))   # где Разлом уже стоит — первой


def has_forge(d, mc):
    try:
        t = open(os.path.join(d, "..", "mmc-pack.json"), encoding="utf-8").read()
        if "net.minecraftforge" in t and mc in t: return True
    except OSError:
        pass
    for j in glob.glob(os.path.join(glob.escape(d), "versions", "*", "*.json")):
        try:
            t = open(j, encoding="utf-8", errors="replace").read()
            if "minecraftforge" in t and mc in t: return True
        except OSError:
            pass
    return False


# ---------- список файлов ----------
def check_url(u):
    p = urllib.parse.urlsplit(u)
    if p.scheme != "https" and not (p.scheme == "http" and p.hostname in ("127.0.0.1", "localhost")): raise UserError("Небезопасный адрес в списке файлов: " + u)
    return u


class Redirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        check_url(newurl); return super().redirect_request(req, fp, code, msg, headers, newurl)


NET = urllib.request.build_opener(Redirects)


def get(u, timeout=30):
    return NET.open(urllib.request.Request(check_url(u), headers=UA), timeout=timeout)


def safe(d, rel):
    """Путь обязан остаться внутри папки игры и только в папках сборки."""
    p = rel.split("/")
    ok = "\\" not in rel and ":" not in rel and "\0" not in rel and all(x and x not in (".", "..") for x in p) and (rel in ROOT_FILES if len(p) == 1 else p[0] in ROOTS)
    if not ok: raise UserError("Недопустимый путь в списке файлов: " + rel)
    return os.path.join(d, *p)


def load_manifest(url):
    with get(url, 20) as r: m = json.loads(r.read(64 << 20).decode("utf-8"))
    if m.get("format") != 1 or not m.get("bundle"): raise UserError("Этот лаунчер устарел: скачай новый.")
    for p in [x["path"] for x in m["mods"]] + list(m["bundle"]["files"]) + list((m.get("lite") or {"files": {}})["files"]) + m.get("removed", []): safe("/x", p)
    return m


def sha(f):
    h = hashlib.sha256()
    with open(f, "rb") as s:
        for b in iter(lambda: s.read(1 << 20), b""): h.update(b)
    return h.hexdigest()


def load_state(d):
    try:
        with open(os.path.join(d, OWN, "state-linux.json"), encoding="utf-8") as f: return json.load(f)
    except (OSError, ValueError):
        return None


def write_json(p, o):
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p + ".tmp", "w", encoding="utf-8") as f: json.dump(o, f, ensure_ascii=False)
    os.replace(p + ".tmp", p)


# ---------- сверка ----------
class Plan:
    pass


def scan(m, d, lite, repair, progress=lambda v: None):
    p = Plan(); L = (m.get("lite") or None) if lite else None; st = load_state(d)
    p.m, p.dir, p.lite, p.old, p.fresh = m, d, bool(L), st or {"version": 0, "files": {}}, st is None
    p.want = {x["path"]: x["sha256"] for x in m["mods"]}; p.want.update(m["bundle"]["files"])
    if L: p.want.update(L["files"])
    old, keep = p.old["files"], set(m.get("keepIfExists", [])); p.seen, bad = {}, set()

    def one(kv):
        rel, h = kv; f = safe(d, rel)
        if not os.path.isfile(f): return rel, None
        s = os.stat(f); o = old.get(rel)
        now = o if not repair and o and o["size"] == s.st_size and o["time"] == s.st_mtime_ns else {"hash": sha(f), "size": s.st_size, "time": s.st_mtime_ns}
        # игрок (или сам мод) поменял настройку, а в сборке она прежняя: оставляем его вариант
        if now["hash"] != h and not repair and o and o["hash"] == h and rel.startswith("config/"): return rel, o
        return rel, now if now["hash"] == h or rel in keep else None
    with cf.ThreadPoolExecutor(4) as ex:
        for i, (rel, now) in enumerate(ex.map(one, list(p.want.items()))):
            if now: p.seen[rel] = now
            else: bad.add(rel)
            progress((i + 1) / len(p.want))
    lf = L["files"] if L else {}
    p.mods = [x for x in m["mods"] if x["path"] in bad]; p.liteFiles = [x for x in lf if x in bad]
    p.bundle = [x for x in m["bundle"]["files"] if x in bad and x not in lf]
    p.remove = [x for x in dict.fromkeys(list(old) + m.get("removed", [])) if x not in p.want and os.path.isfile(safe(d, x))]
    p.foreign = [x for x in ("mods/" + os.path.basename(f) for f in sorted(glob.glob(os.path.join(glob.escape(d), "mods", "*.jar")))) if x not in p.want and x not in p.remove]
    p.download = sum(x["size"] for x in p.mods) + (m["bundle"]["size"] if p.bundle else 0) + (L["size"] if p.liteFiles else 0)
    p.files = len(p.mods) + len(p.bundle) + len(p.liteFiles); p.empty = p.files + len(p.remove) == 0
    return p


# ---------- скачивание ----------
def fetch(url, want, size, to, got):
    if os.path.exists(to) and sha(to) == want: got(size); return
    last = None
    for a in range(4):
        n = 0
        try:
            if a: time.sleep(1.5 * a)
            with get(url) as r, open(to + ".part", "wb") as o:
                for b in iter(lambda: r.read(1 << 17), b""):
                    o.write(b); n += len(b); got(len(b))
                    if n > size: raise OSError("файл больше, чем должен быть")
            if sha(to + ".part") != want: raise OSError("файл пришёл битым")
            os.replace(to + ".part", to); return
        except (OSError, ValueError) as e:
            got(-n); last = e
    raise UserError(f"Не скачался {os.path.basename(urllib.parse.urlsplit(url).path)}: {last}. Проверь интернет и нажми ещё раз, готовое не потеряется.")


def game_running(d):
    """Игра открыта из этой папки? Linux занятые файлы не запирает, поэтому смотрим процессы."""
    d = os.path.realpath(d)
    for c in glob.glob("/proc/[0-9]*/cmdline"):
        try:
            a = open(c, "rb").read().decode("utf-8", "replace").split("\0")
            if "--gameDir" in a and os.path.realpath(a[a.index("--gameDir") + 1]) == d: return True
            if "java" in os.path.basename(a[0]) and os.path.realpath(os.path.join(os.path.dirname(c), "cwd")) == d: return True
        except (OSError, IndexError):
            pass
    return False


# ---------- установка: сначала всё скачать и проверить, потом трогать папку игры ----------
def apply(p, move_foreign, say=lambda s, v: None):
    if game_running(p.dir): raise UserError("Игра открыта. Закрой Minecraft и нажми ещё раз.")
    own = os.path.join(p.dir, OWN); tmp = os.path.join(own, "tmp"); os.makedirs(tmp, exist_ok=True)
    need = p.download * 2 + (200 << 20)
    if shutil.disk_usage(p.dir).free < need: raise UserError(f"Мало места на диске. Нужно ещё примерно {need >> 20} МБ.")
    done, lock = [0], threading.Lock()

    def got(k):
        with lock: done[0] += k; say("Качаю", min(1, done[0] / max(1, p.download)))
    jobs = [(x["url"], x["sha256"], x["size"]) for x in p.mods]
    for b, l in ((p.m["bundle"], p.bundle), (p.m.get("lite"), p.liteFiles)):
        if l: jobs.append((b["url"], b["sha256"], b["size"]))
    with cf.ThreadPoolExecutor(5) as ex:
        fs = [ex.submit(fetch, u, h, s, os.path.join(tmp, h), got) for u, h, s in jobs]
        try:
            for f in cf.as_completed(fs): f.result()
        except BaseException:
            for f in fs: f.cancel()
            raise
    if game_running(p.dir): raise UserError("Пока качалось, открылась игра. Закрой Minecraft и нажми ещё раз, скачанное не потеряется.")
    backup = os.path.join(own, "backup", time.strftime("%Y-%m-%d_%H-%M-%S") + "-" + secrets.token_hex(2))
    gone = p.remove + (p.foreign if move_foreign else []); write = [x["path"] for x in p.mods] + p.bundle + p.liteFiles
    step, total = [0], max(1, len(gone) + len(write))

    def tick(): step[0] += 1; say("Ставлю", step[0] / total)

    def stash(rel):
        f = os.path.join(p.dir, *rel.split("/"))
        if os.path.lexists(f):
            b = os.path.join(backup, *rel.split("/")); os.makedirs(os.path.dirname(b), exist_ok=True); shutil.move(f, b)
        else: os.makedirs(os.path.dirname(f), exist_ok=True)
        return f
    for x in gone: safe(p.dir, x); stash(x); tick()
    for x in p.mods: shutil.copyfile(os.path.join(tmp, x["sha256"]), stash(x["path"])); tick()
    for b, l in ((p.m["bundle"], p.bundle), (p.m.get("lite"), p.liteFiles)):
        if not l: continue
        with zipfile.ZipFile(os.path.join(tmp, b["sha256"])) as z:
            for rel in l:
                with z.open(rel) as i, open(stash(rel), "wb") as o: shutil.copyfileobj(i, o)
                tick()
    files = dict(p.seen)
    for x in write:
        f = safe(p.dir, x); h = sha(f); s = os.stat(f)
        if h != p.want[x]: raise UserError("Файл записался с ошибкой: " + x + ". Нажми ещё раз.")
        files[x] = {"hash": h, "size": s.st_size, "time": s.st_mtime_ns}
    write_json(os.path.join(own, "state-linux.json"), {"version": p.m["version"], "lite": p.lite, "files": files})
    if move_foreign and p.foreign:
        with open(os.path.join(backup, "НЕ-УДАЛЯТЬ.txt"), "w", encoding="utf-8") as f: f.write("Здесь моды, которые были у тебя до Разлома. Верни их в папку mods, если понадобятся.")
    shutil.rmtree(tmp, ignore_errors=True)
    for d in sorted(glob.glob(os.path.join(glob.escape(own), "backup", "*")), reverse=True)[5:]:
        if not os.path.exists(os.path.join(d, "НЕ-УДАЛЯТЬ.txt")): shutil.rmtree(d, ignore_errors=True)


# ---------- сервер, обновление себя ----------
def server_status(addr):
    host, _, port = addr.partition(":"); port = int(port or 25565)

    def var(v):
        o = b""
        while True:
            o += bytes([v & 127 | (128 if v > 127 else 0)]); v >>= 7
            if not v: return o
    with socket.create_connection((host, port), 5) as c:
        s = c.makefile("rb"); h = b"\0" + var(763) + var(len(host.encode())) + host.encode() + struct.pack(">H", port) + b"\1"; c.sendall(var(len(h)) + h + b"\1\0")

        def rd():
            r = k = 0
            while True:
                b = s.read(1)
                if not b: raise OSError("сервер молчит")
                r |= (b[0] & 127) << k; k += 7
                if b[0] < 128 or k > 28: return r
        rd(); rd(); n = rd()
        if n > 4 << 20: raise OSError("странный ответ")
        j = json.loads(s.read(n).decode("utf-8"))["players"]
        return j["online"], j["max"], [x["name"] for x in j.get("sample") or []]


def self_update(m):
    u = m.get("linux"); me = os.path.abspath(__file__)
    if not u or u["version"] <= VERSION or "--updated" in sys.argv: return
    with get(u["url"]) as r: b = r.read(4 << 20)
    if hashlib.sha256(b).hexdigest() != u["sha256"]: raise UserError("Новая версия лаунчера пришла битой.")
    try:
        with open(me + ".new", "wb") as f: f.write(b)
        shutil.copymode(me, me + ".new"); os.replace(me + ".new", me)
    except OSError as e:
        print("Лаунчер не смог обновить себя:", e); return
    os.execv(sys.executable, [sys.executable, me] + sys.argv[1:] + ["--updated"])


def conf(**kw):
    try:
        with open(CONF, encoding="utf-8") as f: c = json.load(f)
    except (OSError, ValueError): c = {}
    if kw: c.update(kw); write_json(CONF, c)
    return c


def why(e):
    if isinstance(e, UserError): return str(e)
    if isinstance(e, PermissionError): return f"Нет прав на запись: {e.filename}"
    if isinstance(e, (urllib.error.URLError, socket.timeout, ConnectionError)): return "Нет связи с хранилищем. Проверь интернет: установленная сборка от этого не пострадала."
    return f"{type(e).__name__}: {e}"


def mb(n): return f"{n / 1048576:.1f} МБ".replace(".", ",")


# ---------- терминал ----------
def cli(a):
    m = load_manifest(a.url); self_update(m); d = a.dir and os.path.realpath(os.path.expanduser(a.dir)); found = [] if d else find_games()
    if not d and len(found) > 1 and not a.yes:
        for i, x in enumerate(found): print(f"  {i + 1}. {x}")
        s = input("Куда ставить? Номер или путь: ").strip(); d = found[int(s) - 1] if s.isdigit() and 0 < int(s) <= len(found) else os.path.realpath(os.path.expanduser(s))
    elif not d: d = found[0] if found else ""
    if not looks(d): raise UserError("Не похоже на папку игры: " + (d or "не нашёл Minecraft") + ". Укажи её: --dir /путь/к/.minecraft (внутри должны быть versions или saves).")
    print("Папка игры:", d); last = [""]

    def say(s, v):
        t = f"{s}… {int(v * 100)}%"
        if t != last[0]: last[0] = t; print("\r" + t + "   ", end="", flush=True)
    p = scan(m, d, a.lite, a.repair, lambda v: say("Сверяю", v)); print()
    move = a.move_foreign
    if p.foreign:
        print("Моды не из Разлома, с ними игра может не запуститься:", *("  " + x[5:] for x in p.foreign), sep="\n")
        if not a.yes: move = input("Убрать их в запас? Ничего не удалится. [д/н] ").strip().lower() in ("д", "да", "y", "yes")
    if not p.empty:
        print(f"Скачать {mb(p.download)}, файлов: {p.files}, убрать старых: {len(p.remove)}")
        if not a.yes and input("Ставить? [д/н] ").strip().lower() not in ("д", "да", "y", "yes"): return
    apply(p, move, say); print(f"\nРазлом r{m['version']} на месте.")
    if not has_forge(d, m["minecraft"]): print(f"Нет Forge: в своём лаунчере установи {m['minecraft']} ({m['forge']}).")


# ---------- окно: страница на 127.0.0.1 ----------
class Ui:
    def __init__(s, a):
        s.a, s.m, s.plan, s.busy, s.lock = a, None, None, False, threading.Lock(); c = conf(); d = a.dir or c.get("dir")
        s.games = find_games(); s.dir = os.path.realpath(os.path.expanduser(d)) if d else ""; s.lite = a.lite or bool(c.get("lite"))
        if not looks(s.dir): s.dir = s.games[0] if s.games else ""
        s.v = {"head": "Слушаю Разлом…", "sub": "", "bar": -1, "btn": "", "act": "", "foreign": []}; s.srv = ""; s.seen = time.time()

    def show(s, head, sub="", btn="", act="", bar=-1, foreign=()): s.v = {"head": head, "sub": sub, "bar": bar, "btn": btn, "act": act, "foreign": list(foreign)}

    def state(s):
        m = s.m or {}
        return dict(s.v, dir=s.dir, games=s.games, lite=s.lite, busy=s.busy, server=s.srv, news=m.get("news", [])[:5], site=m.get("site", ""), version=m.get("version", ""))

    def work(s, f, *a):
        with s.lock:
            if s.busy: return
            s.busy = True

        def run():
            try: f(*a)
            except Exception as e: s.plan = None; s.show("Не вышло", why(e), "ЕЩЁ РАЗ", "check")
            finally: s.busy = False
        threading.Thread(target=run, daemon=True).start()

    def ping(s):
        try: o, x, n = server_status(s.m["server"]); s.srv = f"сервер живой, онлайн {o} из {x}" + (": " + ", ".join(n) if n else "")
        except Exception: s.srv = "сервер спит"

    def check(s, repair=False):
        s.show("Слушаю Разлом…", "проверяю, есть ли новая версия"); s.m = load_manifest(s.a.url); self_update(s.m)
        if s.m.get("server"): threading.Thread(target=s.ping, daemon=True).start()
        if not s.dir: s.show("Не нашёл Minecraft", "впиши ниже папку, где лежат versions и saves"); return
        h = "Проверяю каждый файл…" if repair else "Сверяю файлы…"
        p = scan(s.m, s.dir, s.lite, repair, lambda v: s.show(h, "", bar=v)); s.plan = p
        if p.empty and not p.foreign: apply(p, False); return s.ready()
        if p.empty: return s.show("В папке mods есть чужие моды", "с ними игра может не запуститься, а сервер не пустить", "ОСТАВИТЬ", "ready", foreign=p.foreign)
        new = p.fresh and len(p.mods) > len(s.m["mods"]) / 2
        s.show("Разлом ещё не открыт" if new else "Нашёл, что починить" if repair else "Разлом изменился",
               f"скачать {mb(p.download)}, файлов: {p.files}" if p.files else f"убрать старых файлов: {len(p.remove)}", "УСТАНОВИТЬ" if new else "ОБНОВИТЬ", "go", foreign=p.foreign)

    def go(s, move):
        p = s.plan
        if not p: return s.check()
        apply(p, move, lambda t, v: s.show(f"{t}… {int(v * 100)}%", f"{mb(v * p.download)} из {mb(p.download)}" if t == "Качаю" else "", bar=v)); s.plan = None; s.ready()

    def ready(s):
        if has_forge(s.dir, s.m["minecraft"]): s.show("Разлом открыт", "всё на месте: запускай игру в своём лаунчере, версия Forge " + s.m["minecraft"], "ПРОВЕРИТЬ ЕЩЁ РАЗ", "check", 1)
        else: s.show("Сборка на месте, но нет Forge", f"в своём лаунчере установи Forge {s.m['minecraft']} ({s.m['forge']}) в эту же папку", "ПРОВЕРИТЬ ЕЩЁ РАЗ", "check", 1)

    def do(s, q):
        a = q.get("act")
        if a == "quit": threading.Thread(target=lambda: (time.sleep(.3), os._exit(0)), daemon=True).start(); return
        if s.busy: return
        if a == "dir":
            d = os.path.realpath(os.path.expanduser(str(q.get("dir", "")).strip()))
            if not looks(d): s.show("Это не похоже на папку игры", d + ": внутри должны быть versions или saves"); return
            s.dir = d; conf(dir=d); s.work(s.check)
        elif a == "lite": s.lite = bool(q.get("on")); conf(lite=s.lite); s.work(s.check)
        elif a == "repair": s.work(s.check, True)
        elif a == "go": s.work(s.go, bool(q.get("move")))
        elif a == "ready": s.ready()
        elif a == "check": s.work(s.check)


PAGE = """<!doctype html><html lang="ru"><meta charset="utf-8"><meta name="viewport" content="width=device-width"><title>Разлом Бесконечности</title><style>
:root{color-scheme:dark}*{box-sizing:border-box}body{margin:0;min-height:100vh;background:radial-gradient(60% 50% at 50% 0,#3a1d63 0,#0b0812 75%) no-repeat #0b0812;color:#d9d2e8;font:17px/1.5 system-ui,sans-serif}
main{max-width:680px;margin:0 auto;padding:7vh 20px 40px}h1{font:400 52px/1 Georgia,serif;color:#f5efff;margin:0;text-shadow:0 0 30px #a35cffcc}h1 small{display:block;font-size:21px;color:#c9b6ea;margin-top:8px}
h2{font:400 30px/1.2 Georgia,serif;color:#f5efff;margin:44px 0 4px}#sub{min-height:1.5em;color:#b3a8cb;overflow-wrap:anywhere}#box{height:5px;background:#241a3a;margin:18px 0;border-radius:3px;overflow:hidden}#bar{height:100%;width:0;background:linear-gradient(90deg,#b57bff,#7fe7ff)}
button{font:inherit;color:#f5efff;background:#241a3a;border:1px solid #4a3570;border-radius:5px;padding:7px 14px;cursor:pointer}button:hover{border-color:#b57bff}button:disabled{opacity:.45;cursor:default}#go{font-size:20px;padding:14px 34px;background:#5c2fa3;letter-spacing:.06em}
#row{display:flex;gap:14px;align-items:center;flex-wrap:wrap}section{margin-top:34px;padding-top:22px;border-top:1px solid #2c2242}input[type=text]{flex:1;min-width:240px;font:15px monospace;padding:8px 10px;background:#151021;color:inherit;border:1px solid #2c2242;border-radius:5px}
li{margin:.3em 0}ul{padding-left:1.2em}#fo{background:#2a1420;border-radius:6px;padding:12px 16px;margin:14px 0}a{color:#7fe7ff}.d{color:#9a8fb4;font-size:15px}label{cursor:pointer}</style>
<main><h1>Разлом<small>Бесконечности</small></h1><h2 id="head" aria-live="polite"></h2><div id="sub"></div><div id="box"><div id="bar"></div></div>
<div id="fo" hidden><b>Моды не из Разлома:</b><div id="fl" class="d"></div><label><input type="checkbox" id="mv" checked> убрать их в запас (ничего не удалится)</label></div>
<div id="row"><button id="go"></button><button id="fix">Починить</button><span id="srv" class="d"></span></div>
<section><div id="row"><input type="text" id="dir" list="gs" aria-label="Папка игры" spellcheck="false"><datalist id="gs"></datalist><button id="sd">Сменить папку</button></div><p><label><input type="checkbox" id="lite"> слабый ПК: облегчённые настройки</label></p></section>
<section id="nw"><b>Что нового</b><ul id="news"></ul><a id="site" target="_blank" rel="noopener">Читать весь патчноут</a></section><section><button id="q">Закрыть лаунчер</button></section></main>
<script>const T=location.hash.slice(1),$=i=>document.getElementById(i);let S={},off=0;const post=b=>fetch('/api',{method:'POST',headers:{'X-Token':T},body:JSON.stringify(b)}).then(r=>r.json());
function draw(s){S=s;$('head').textContent=s.head;$('sub').textContent=s.sub;$('bar').style.width=Math.max(0,s.bar*100)+'%';$('go').textContent=s.busy?'СЕКУНДУ…':s.btn;$('go').hidden=!s.busy&&!s.btn;for(const i of['go','fix','sd','lite'])$(i).disabled=s.busy;
if(document.activeElement!==$('dir'))$('dir').value=s.dir;$('lite').checked=s.lite;$('srv').textContent=s.server;$('fo').hidden=!s.foreign.length;$('fl').textContent=s.foreign.map(x=>x.slice(5)).join(', ');
const k=s.news.join();if($('news').dataset.k!==k){$('news').dataset.k=k;$('news').replaceChildren(...s.news.map(x=>{const l=document.createElement('li');l.textContent=x;return l}));$('gs').replaceChildren(...s.games.map(x=>{const o=document.createElement('option');o.value=x;return o}))}
$('nw').hidden=!s.news.length;if(/^https:/.test(s.site))$('site').href=s.site;else $('site').hidden=true}
async function tick(){try{draw(await post({}));off=0}catch{if(++off>3){$('head').textContent='Лаунчер закрыт';$('sub').textContent='эту вкладку можно закрыть';return}}setTimeout(tick,S.busy?250:900)}
const act=b=>post(b).then(draw);$('go').onclick=()=>act(S.foreign.length&&$('mv').checked?{act:'go',move:true}:{act:S.act});$('fix').onclick=()=>act({act:'repair'});$('sd').onclick=()=>act({act:'dir',dir:$('dir').value});$('lite').onchange=e=>act({act:'lite',on:e.target.checked});$('q').onclick=()=>act({act:'quit'});tick()</script></html>"""


def window(a):
    ui, token = Ui(a), secrets.token_urlsafe(24)

    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *x): pass

        def out(self, code, body, ct):
            self.send_response(code); self.send_header("Content-Type", ct + "; charset=utf-8"); self.send_header("Content-Length", str(len(body))); self.send_header("Cache-Control", "no-store"); self.end_headers(); self.wfile.write(body)

        def do_GET(self): self.out(200, PAGE.encode(), "text/html") if self.path == "/" else self.out(404, b"", "text/plain")

        def do_POST(self):
            # чужая страница в браузере не знает ключа, а чужой Host отсекает подмену адреса
            if self.path != "/api" or not secrets.compare_digest(self.headers.get("X-Token", ""), token) or self.headers.get("Host") != f"127.0.0.1:{port}": return self.out(403, b"{}", "application/json")
            try: q = json.loads(self.rfile.read(min(65536, int(self.headers.get("Content-Length") or 0))) or b"{}")
            except ValueError: q = {}
            ui.seen = time.time()
            if isinstance(q, dict) and q.get("act"): ui.do(q)
            self.out(200, json.dumps(ui.state()).encode(), "application/json")
    s = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H); port = s.server_address[1]; url = f"http://127.0.0.1:{port}/#{token}"
    threading.Thread(target=s.serve_forever, daemon=True).start(); ui.work(ui.check)
    print("Лаунчер открыт в браузере. Если вкладка не появилась, открой сам:\n " + url + "\nЗакрыть: Ctrl+C", flush=True)
    if not a.no_open: threading.Thread(target=webbrowser.open, args=(url,), daemon=True).start()
    while ui.busy or time.time() - ui.seen < 600: time.sleep(1)      # вкладку закрыли — через 10 минут уходим сами


def main():
    p = argparse.ArgumentParser(description="Лаунчер «Разлом Бесконечности» для Linux")
    for f, h in (("--cli", "без окна, в терминале"), ("--yes", "не задавать вопросов"), ("--lite", "облегчённые настройки"), ("--repair", "перепроверить каждый файл"), ("--move-foreign", "чужие моды убрать в запас"), ("--no-open", argparse.SUPPRESS), ("--updated", argparse.SUPPRESS)): p.add_argument(f, action="store_true", help=h)
    p.add_argument("--dir", help="папка игры (.minecraft)"); p.add_argument("--url", default=URL, help=argparse.SUPPRESS); a = p.parse_args()
    if os.geteuid() == 0 and not a.yes: raise UserError("Не запускай от root: файлы игры станут чужими для тебя.")
    (cli if a.cli else window)(a)


if __name__ == "__main__":
    try: main()
    except KeyboardInterrupt: print()
    except EOFError: sys.exit("\nНет ответа. Для запуска без вопросов добавь --yes.")
    except Exception as e: sys.exit("\nНе вышло. " + why(e))
