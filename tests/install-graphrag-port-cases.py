"""install-graphrag.sh and its port, case by case: whose server is on it × how far that server is × which way the script is called.

One rule: the script says a server runs, writes the number of a moved server, or stops a server only after it has seen that the
process that listens there has this very index open. What cannot be told is never taken for this index's.

  install-graphrag-port-cases.py [--going-on] [words …]   only the cases whose name holds every word; --going-on = all of them, also after a FAIL
  INSTALLER=<script>                                      the script under test (else the one of this repository)

Real sockets on free high ports of 127.0.0.1, a temporary HOME for every case, no model. The search server is a small stand-in; 8400
is never asked: the script under test is a copy whose usual port is a free one of the case. Only what a case started is stopped.
"""
import concurrent.futures, itertools, json, os, random, re, shutil, signal, socket, subprocess, sys, tempfile, threading, time, unicodedata, urllib.request

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.environ.get("INSTALLER") or os.path.join(REPO, "scripts", "install-graphrag.sh")
GOING_ON = "--going-on" in sys.argv
WORDS = [a for a in sys.argv[1:] if a != "--going-on"]
T = os.path.realpath(tempfile.mkdtemp(prefix="port-cases-"))
AUTO_HEALTH_WAIT = "25"

# The stand-in. ready: seconds until it is ready (-1 = never) · slow: seconds between opening its index and listening, as while a
# real one starts · stop: seconds it goes on after SIGTERM (closes: no longer listening) · then: what it does after its first /health
STAND_IN = r'''
import json, os, signal, socket, subprocess, sys, time
from http.server import BaseHTTPRequestHandler, HTTPServer
o = json.loads(sys.argv[1])
port, db, kind = o["port"], o.get("db", ""), o.get("kind", "server")
held = open(db) if db and o.get("holds", True) and os.path.exists(db) else None
t0 = time.monotonic()
def term(*a):
    if o.get("closes"): srv.socket.close()  # as uvicorn: it takes no more calls, and goes on until the last answer is given
    if o.get("stop"): time.sleep(o["stop"])
    os._exit(0)
signal.signal(signal.SIGTERM, term)
time.sleep(o.get("slow", 0))
class H(BaseHTTPRequestHandler):
    def do_GET(self):
        loading = o.get("ready", 0) < 0 or time.monotonic() - t0 < o.get("ready", 0)
        code, d = 404, {"detail": "Not Found"}
        if self.path == "/pid": code, d = 200, os.getpid()
        elif kind == "server" and self.path == "/health":
            code, d = 200, {"status": "ok", "models_ready": not loading, "db_ready": kind == "server" and not o.get("no_index")}
        elif kind == "server" and self.path == "/ready" and not o.get("first"):
            if o.get("no_index"): code, d = 503, {"detail": {"ready": False, "reason": "db_not_ready"}}
            elif loading: code, d = 503, {"detail": {"ready": False, "reason": "warmup_in_progress"}}
            else: code, d = 200, {"ready": True, "db_path": db}
        b = json.dumps(d).encode()
        if not (self.path == "/health" and o.get("mute")): self.send_response(code); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b); self.wfile.flush()
        if self.path == "/health" and "then" in o:
            srv.socket.close()
            if o["then"]:
                p = subprocess.Popen([sys.executable, sys.argv[0], json.dumps(o["then"])] + sys.argv[2:], start_new_session=True)
                open(o["pids"], "w").write(str(p.pid))
            os._exit(0)
    def log_message(self, *a): pass
if kind in ("silent", "drip"):
    import threading
    s = socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1); s.bind(("127.0.0.1", port)); s.listen(50)
    def go(c):
        try:
            asked = c.recv(9999)
            if b"/pid" in asked:
                b = str(os.getpid()).encode(); c.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % len(b) + b)
            elif kind == "drip":
                c.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n\r\n")
                while True: c.sendall(b": ping\n\n"); time.sleep(2)
            else: time.sleep(3000)
        except OSError: pass
    while True:
        threading.Thread(target=go, args=(s.accept()[0],), daemon=True).start()
if kind == "forward":  # as ssh -L: whoever calls gets the answers of another server
    import threading
    s = socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1); s.bind(("127.0.0.1", port)); s.listen(50)
    def pipe(x, y):
        try:
            while True:
                d = x.recv(65536)
                if not d: break
                y.sendall(d)
        except OSError: pass
        for q in (x, y):
            try: q.shutdown(socket.SHUT_RDWR)
            except OSError: pass
    while True:
        c = s.accept()[0]; r = socket.create_connection(("127.0.0.1", o["to"]))
        threading.Thread(target=pipe, args=(c, r), daemon=True).start(); threading.Thread(target=pipe, args=(r, c), daemon=True).start()
try: srv = HTTPServer(("127.0.0.1", port), H)
except OSError:
    if "late" in o: open(o["late"], "w").close()  # somebody else got the port first
    raise
print("INFO:     Uvicorn running on http://127.0.0.1:%d (Press CTRL+C to quit)" % port, flush=True)
srv.serve_forever()
'''
open(T + "/stand_in.py", "w").write(STAND_IN)
taken, lock = set(), threading.Lock()


def free(p):
    with socket.socket() as s:
        try:
            s.bind(("127.0.0.1", p))
            return True
        except OSError:
            return False


def some_ports(n=8):
    while True:
        p = random.randrange(20000, 29900)
        with lock:
            if all(q not in taken for q in range(p, p + n)) and all(free(q) for q in range(p, p + n)):
                taken.update(range(p, p + n))
                return p


def alive(pid):
    try:
        done, _ = os.waitpid(pid, os.WNOHANG)
        if done:
            return False
    except ChildProcessError:
        pass
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return "Z" not in subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout


def ask(port, path):
    try:
        with urllib.request.urlopen("http://127.0.0.1:%d%s" % (port, path), timeout=10) as r:
            return json.load(r)
    except Exception:
        return None


class Computer:
    """One installed engine: a copy of the script whose usual port is P, an index, and the pointer engine.env."""

    def __init__(self):
        self.P = some_ports()
        self.dir = tempfile.mkdtemp(dir=T)
        self.home, self.engine = self.dir + "/home", self.dir + "/engine"
        self.g = self.home + "/.cache/thiscode/graphrag"
        for d in (self.g + "/venv/bin", self.g + "/index", self.dir + "/other", self.engine + "/scripts", self.engine + "/vendor/graphrag/scripts"):
            os.makedirs(d)
        self.db, self.other = self.g + "/index/vault_graph.db", self.dir + "/other/vault_graph.db"
        for f in (self.db, self.other, self.engine + "/vendor/graphrag/scripts/requirements.txt"):
            open(f, "w").close()
        text = open(SCRIPT, encoding="utf-8").read().replace("8400", str(self.P))
        self.minute = 60
        for a, b in (("time.monotonic() + 60", "time.monotonic() + 6"), ("STOP_WAIT=120", "STOP_WAIT=16")):  # the long waits, shorter
            text = text.replace(a, b)
        open(self.engine + "/scripts/install-graphrag.sh", "w", encoding="utf-8").write(text)
        self.child = self.dir + "/child.json"       # how the server that the script itself starts behaves
        json.dump({}, open(self.child, "w"))
        py = self.g + "/venv/bin/python"
        open(py, "w").write('''#!/bin/sh
case "$1 $2" in
  "-m pip") exit 0 ;;
  "-m uvicorn") ;;
  *) exec "%(py)s" "$@" ;;
esac
for a in "$@"; do [ "$prev" = --port ] && port="$a"; prev="$a"; done
o="$("%(py)s" -c 'import json, sys; print(json.dumps(dict(json.load(open(sys.argv[1])), port=int(sys.argv[2]), db=sys.argv[3])))' "%(child)s" "$port" "$GRAPHRAG_DB_PATH")"
exec "%(py)s" "%(t)s/stand_in.py" "$o" "$@"
''' % {"py": sys.executable, "child": self.child, "t": T})
        os.chmod(py, 0o755)
        shutil.copy(py, self.g + "/venv/bin/pip")
        self.mine, self.out = [], ""
        self.pointer(self.P)

    def pointer(self, port, db=None):
        lines = ["GRAPHRAG_ENGINE_SCRIPTS=" + self.engine + "/vendor/graphrag/scripts", "GRAPHRAG_DB_PATH=" + (db or self.db), "GRAPHRAG_INDEX_DIR=" + os.path.dirname(db or self.db)]
        open(self.g + "/engine.env", "w").write("".join(l + "\n" for l in lines + (["GRAPHRAG_PORT=%s" % port] if port is not None else [])))

    def env_file(self):
        return open(self.g + "/engine.env").read()

    def numbers(self):
        return re.findall(r"^GRAPHRAG_PORT=(.*)$", self.env_file(), re.M)

    def up(self, port, db="", listens=True, seen=True, **o):
        """A program of this case. With db it looks like a search server in the process list, unless seen=False."""
        o = dict(o, port=port, db=db)
        cmd = [sys.executable, T + "/stand_in.py", json.dumps(o)]
        if db and seen:
            cmd += ["-m", "uvicorn", "--app-dir", "/another/engine/scripts", "search_server:app", "--host", "127.0.0.1", "--port", str(port)]
        p = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        self.mine.append(p.pid)
        end = time.monotonic() + 60
        while listens and not o.get("slow") and ask(port, "/pid") != (p.pid if "to" not in o else ask(o["to"], "/pid")):
            assert time.monotonic() < end and p.poll() is None, "the case's own program did not start"
            time.sleep(0.05)
        return p.pid

    def run(self, mode, auto=False, db=None, port=None, when=None, cwd=None, path=None):
        """The script. when = (words, action): the action is done once its screen holds the words."""
        self.mode = mode
        env = {k: v for k, v in os.environ.items() if not k.startswith("GRAPHRAG")}
        env.update(HOME=self.home, CLAUDE_DISCODE_HOME=self.engine, GRAPHRAG_HEALTH_WAIT=AUTO_HEALTH_WAIT, GRAPHRAG_PREFETCH_KURE="0", GRAPHRAG_FORCE="1")
        if auto:
            env["GRAPHRAG_PORT_AUTO"] = "1"
        if db:
            env.update(GRAPHRAG_DB_PATH=db, GRAPHRAG_INDEX_DIR=os.path.dirname(db))
        if port:
            env["GRAPHRAG_PORT"] = str(port)
        if path:
            env["PATH"] = path
        log = tempfile.mktemp(dir=self.dir)
        with open(log, "w") as f:
            p = subprocess.Popen(["bash", self.engine + "/scripts/install-graphrag.sh", mode], env=env, stdin=subprocess.DEVNULL, stdout=f, stderr=subprocess.STDOUT, start_new_session=True, cwd=cwd)
        self.script = p.pid
        end = time.monotonic() + 400
        while p.poll() is None and time.monotonic() < end:
            if when and when[0] in open(log, errors="replace").read():
                when[1]()
                when = None
            time.sleep(0.05)
        if p.poll() is None:
            os.killpg(p.pid, signal.SIGKILL)
        self.out = open(log, errors="replace").read().replace(self.dir, "<T>")
        for pid in re.findall(r"^\[\w+\] pid=(\d+) — waiting", self.out, re.M):
            self.mine.append(int(pid))
        return p.wait()

    def own(self, db=None, port=None, **child):
        """This index's server (or another index's), started by the script itself."""
        json.dump(child, open(self.child, "w"))
        env = self.env_file()
        rc = self.run("--serve", db=db, port=port or self.P)
        assert rc == 0, "the case's own start failed: rc=%d\n%s" % (rc, self.out)
        json.dump({}, open(self.child, "w"))
        open(self.g + "/engine.env", "w").write(env)
        return self.mine[-1]

    def done(self):
        if os.path.exists(self.dir + "/then.pid"):
            self.mine.append(int(open(self.dir + "/then.pid").read()))
        for sig in (signal.SIGTERM, signal.SIGKILL):
            for pid in self.mine:
                try:
                    os.kill(pid, sig)
                except OSError:
                    pass
            time.sleep(0.2)
        for pid in self.mine:
            try:
                os.waitpid(pid, os.WNOHANG)
            except OSError:
                pass


# ---- what is there before the script is called. Each takes a Computer and returns the pids that have to live on (and, as "at", where
# this index's server answers, when it is not on P).
def nobody(c): return {}
def starting(db):
    return lambda c, port=None: {"free": c.up(port or c.P, c.db if db == "same" else c.other, listens=False, slow=6)}
def loading(c, port=None): return {"live": [c.up(port or c.P, c.db, ready=-1)]}
def ready(c, port=None): return {"live": [c.up(port or c.P, c.db)]}
def loading_other(c, port=None): return {"live": [c.up(port or c.P, c.other, ready=3)]}
def ready_other(c, port=None): return {"live": [c.up(port or c.P, c.other)]}
def never(c, port=None): return {"live": [c.up(port or c.P, c.other, ready=-1)]}
def never_hidden(c, port=None): return {"live": [c.up(port or c.P, c.db, ready=-1, holds=False)]}
def no_index(c, port=None): return {"live": [c.up(port or c.P, c.other, no_index=True, holds=False)]}
def first_other(c, port=None): return {"live": [c.up(port or c.P, c.other, first=True)]}
def first_same(c, port=None): return {"live": [c.up(port or c.P, c.db, first=True)]}
def decoy(c, seen=True):
    """Finding of the review: this index's server that could not get the port, and another index's server that has it."""
    c.up(c.P, c.db, listens=False, slow=600)
    return {"live": [c.up(c.P, c.other, ready=-1, seen=seen)]}
def decoy_alone(c): return decoy(c, seen=False)
def forwarded(c, port=None):
    """Another computer's search server behind a forwarded port: the path it names is letter for letter this index's."""
    far = c.up(c.P + 6, c.db, holds=False, seen=False)
    return {"live": [far, c.up(port or c.P, kind="forward", to=c.P + 6)]}
def program(c): return {"live": [c.up(c.P, kind="program")]}
def and_program(there):
    def both(c):
        a, b = program(c), there(c, c.P + 1)
        return {"live": a["live"] + b.get("live", []), "at": c.P + 1}
    return both
def stale(there):
    def with_bad_number(c):
        c.pointer(99999)
        return there(c)
    return with_bad_number


# ---- the table (경우의 표): what is there → apply without an index · apply with the switch · apply without it · serve with it · serve without it
# action: install · start · reuse · move · stop — and what engine.env says afterwards: P · Q (the moved number) · R (where the server was found) ·
# = (not one letter changed) · - (no new number: the usable one from before stays, else there is no number)
ROWS = [
    ("usual: nobody", nobody, "install/P start/P start/P start/= start/="),
    ("usual: same, starting", starting("same"), "install/P start/P start/P start/= start/="),
    ("usual: same, loading", loading, "install/P reuse/P reuse/P reuse/= reuse/="),
    ("usual: same, ready", ready, "install/P reuse/P reuse/P reuse/= reuse/="),
    ("usual: same, first version", first_same, "install/P reuse/P reuse/P reuse/= reuse/="),
    ("usual: other, loading", loading_other, "install/- move/Q stop/- move/Q stop/="),
    ("usual: other, ready", ready_other, "install/- move/Q stop/- move/Q stop/="),
    ("usual: unknown, never ready", never, "install/- move/Q stop/- move/Q stop/="),
    ("usual: unknown, never ready, on this index", never_hidden, "install/- move/Q stop/- move/Q stop/="),
    ("usual: unknown, without an index", no_index, "install/- move/Q stop/- move/Q stop/="),
    ("usual: unknown, first version", first_other, "install/- move/Q stop/- move/Q stop/="),
    ("usual: unknown, and this index's own cannot get the port", decoy, "install/- move/Q stop/- move/Q stop/="),
    ("usual: unknown and not in the process list, and this index's own cannot get the port", decoy_alone, "install/- move/Q stop/- move/Q stop/="),
    ("usual: another computer's, the same path", forwarded, "install/- move/Q stop/- move/Q stop/="),
    ("program on P: nobody", program, "install/- move/Q stop/- move/Q stop/="),
    ("program on P: same, loading", and_program(loading), "install/- reuse/R stop/- reuse/R stop/="),
    ("program on P: same, ready", and_program(ready), "install/- reuse/R stop/- reuse/R stop/="),
    ("program on P: other, ready", and_program(ready_other), "install/- move/Q2 stop/- move/Q2 stop/="),
    ("program on P: other, loading", and_program(loading_other), "install/- move/Q2 stop/- move/Q2 stop/="),
    ("program on P: unknown", and_program(never), "install/- move/Q2 stop/- move/Q2 stop/="),
    ("stale number: nobody", stale(nobody), "install/P start/P start/P start/P start/P"),
    ("stale number: same, starting", stale(starting("same")), "install/P start/P start/P start/P start/P"),
    ("stale number: same, loading", stale(loading), "install/P reuse/P reuse/P reuse/P reuse/P"),
    ("stale number: same, ready", stale(ready), "install/P reuse/P reuse/P reuse/P reuse/P"),
    ("stale number: other, loading", stale(loading_other), "install/- move/Q stop/- move/Q stop/="),
    ("stale number: other, ready", stale(ready_other), "install/- move/Q stop/- move/Q stop/="),
    ("stale number: unknown", stale(never), "install/- move/Q stop/- move/Q stop/="),
    ("stale number: another computer's, the same path", stale(forwarded), "install/- move/Q stop/- move/Q stop/="),
    ("stale number: program on P", stale(program), "install/- move/Q stop/- move/Q stop/="),
]
WAYS = [("apply, no index", "--apply", False, False), ("apply, switch", "--apply", True, True), ("apply, no switch", "--apply", False, True),
        ("serve, switch", "--serve", True, True), ("serve, no switch", "--serve", False, True)]


def look(c, rc, want, before, live, at=None, P=None):
    """Compare what happened with the cell. Returns the list of what is wrong."""
    P = P or c.P
    action, env = want.split("/")
    wrong, out = [], c.out
    said_healthy = re.findall(r"already healthy on port (\d+)", out)
    said_up = re.findall(r"✓ GraphRAG server running on port (\d+) \(pid=(\d+)\)", out)
    port = {"start": P, "reuse": at or P, "move": P + (2 if env == "Q2" else 1)}.get(action)
    if rc != {"stop": 7, "fail": 6}.get(action, 0):
        wrong.append("rc=%d" % rc)
    if action in ("start", "move"):
        if len(said_up) != 1 or int(said_up[0][0]) != port or said_healthy:
            wrong.append("no single «running on port %d»" % port)
        elif ask(port, "/pid") != int(said_up[0][1]) or not alive(int(said_up[0][1])):
            wrong.append("the process it names does not answer on port %d" % port)
        if (action == "move") != ("starting on port %d instead" % port in out):
            wrong.append("the line that names the new port")
    elif action == "stop" and "--apply" in c.mode and "the engine is installed; only the server was not started" not in out:
        wrong.append("it does not say that the engine is installed")
    elif action == "reuse":
        if said_healthy != [str(port)] or said_up:
            wrong.append("no single «already healthy on port %d»" % port)
        if not os.path.samefile((ask(port, "/ready") or {}).get("db_path", c.db), c.db):
            wrong.append("another index's server was taken")
    elif said_healthy or said_up:
        wrong.append("it says that a server runs")
    if action == "install" and "engine installed" not in out:
        wrong.append("not installed")
    now, numbers = c.env_file(), c.numbers()
    want_env = {"P": [str(P)], "R": [str(at)], "Q": [str(P + 1)], "Q2": [str(P + 2)]}.get(env)
    if env == "=" and now != before:
        wrong.append("engine.env changed")
    elif env == "-":
        had = re.findall(r"^GRAPHRAG_PORT=(\d{4,5})$", before, re.M)
        had = [n for n in had if int(n) <= 65535]
        if numbers != had:
            wrong.append("engine.env: numbers %s, want %s" % (numbers, had))
    elif want_env and numbers != want_env:
        wrong.append("engine.env: numbers %s, want %s" % (numbers, want_env))
    for pid in live:
        if not alive(pid):
            wrong.append("a program that was there is gone")
    if "Traceback" in out:
        wrong.append("Traceback")
    return wrong


def cell(there, way, want):
    def do(c):
        _, mode, auto, index = way
        got = there(c)
        if not index:
            os.remove(c.db)
        before = c.env_file()
        rc = c.run(mode, auto)
        return look(c, rc, want, before, got.get("live", []), got.get("at"))
    return do


CASES = [("%s | %s" % (name, way[0]), cell(there, way, want)) for name, there, wants in ROWS for way, want in zip(WAYS, wants.split())]


def case(name):
    return lambda f: CASES.append((name, f))


# ---- while it is looked at, the server goes away or changes
def grabbed(by):
    """Nobody is there when the script looks; the port is taken before its own server listens."""
    def there(auto, want, mode="--serve"):
        def do(c):
            json.dump({"slow": 4}, open(c.child, "w"))
            live, before = [], c.env_file()
            rc = c.run(mode, auto, when=("waiting for health", lambda: live.append(c.up(c.P, **by(c)))))
            return look(c, rc, want, before, live)
        return do
    return there


same_index, other_index, never_index, a_program = (lambda c: {"db": c.db}), (lambda c: {"db": c.other}), (lambda c: {"db": c.other, "ready": -1}), (lambda c: {"kind": "program"})
silent = lambda c: {"kind": "silent"}
for name, by, wants in (("same index", same_index, "reuse/= reuse/= reuse/P reuse/P"), ("other index", other_index, "move/Q stop/= move/Q stop/P"),
                        ("unknown", never_index, "move/Q stop/= move/Q stop/P"), ("a program", a_program, "move/Q stop/= move/Q stop/P"), ("a program that never answers", silent, "move/Q stop/= move/Q stop/P")):
    for (way, auto, mode), want in zip((("serve, switch", True, "--serve"), ("serve, no switch", False, "--serve"), ("apply, switch", True, "--apply"), ("apply, no switch", False, "--apply")), wants.split()):
        CASES.append(("meanwhile: %s takes the port first | %s" % (name, way), grabbed(by)(auto, want, mode)))


def turns(first, then, want_auto, want_plain):
    for way, auto, want in (("serve, switch", True, want_auto), ("serve, no switch", False, want_plain)):
        def do(c, auto=auto, want=want):
            c.up(c.P, **dict(first(c), pids=c.dir + "/then.pid", then=then(c) and dict(then(c), port=c.P, late=c.dir + "/late")))
            before = c.env_file()
            rc = c.run("--serve", auto)
            wrong = look(c, rc, want, before, [])
            # Between the one and the other nobody has the port for a moment: a server started just then is as right, when it is the
            # one that got the port and the other one, coming after it, did not.
            if not wrong or not then(c) or look(c, rc, "start/=", before, []):
                return wrong
            end = time.monotonic() + 10
            while not os.path.exists(c.dir + "/late") and time.monotonic() < end:
                time.sleep(0.05)
            return [] if os.path.exists(c.dir + "/late") else wrong
        CASES.append(("meanwhile: %s | %s" % (turns.name, way), do))


turns.name = "same index's goes away after its first answer"; turns(same_index, lambda c: None, "start/=", "start/=")
turns.name = "same index's gives way to another index's"; turns(lambda c: {"db": c.db, "ready": -1}, other_index, "move/Q", "stop/=")
turns.name = "same index's gives way to an unknown one"; turns(lambda c: {"db": c.db, "ready": -1}, never_index, "move/Q", "stop/=")
turns.name = "another index's gives way to the same index's"; turns(never_index, same_index, "reuse/=", "reuse/=")
turns.name = "another index's goes away without an answer, and the same index's is there"; turns(lambda c: {"db": c.other, "mute": True}, same_index, "reuse/=", "reuse/=")


# ---- --serve and the servers this script started before
@case("own server: the same index | serve → stopped and started again")
def _(c):
    old, before = c.own(), c.env_file()
    rc = c.run("--serve", True)
    return look(c, rc, "start/=", before, []) + (["the old one still runs"] if alive(old) else []) + ([] if "stopping previous server pid=%d" % old in c.out else ["not told"])


@case("own server: the same index, still loading | serve → stopped and started again")
def _(c):
    old, before = c.own(ready=-1), c.env_file()
    rc = c.run("--serve")
    return look(c, rc, "start/=", before, []) + (["the old one still runs"] if alive(old) else [])


def rebuilt(name, ready):
    @case("own server: the index was deleted and built again, %s | serve → stopped and started on the new one" % name)
    def _(c):
        old = c.own(ready=ready)
        os.remove(c.db)
        open(c.db, "w").close()
        before = c.env_file()
        return look(c, c.run("--serve"), "start/=", before, []) + (["the old one still runs"] if alive(old) else [])


rebuilt("ready", 0)
rebuilt("loading", -1)


@case("own server: the index was moved away and built again | serve → stopped and started on the new one")
def _(c):
    old, before = c.own(), c.env_file()
    os.rename(c.g + "/index", c.g + "/index.old")
    os.makedirs(c.g + "/index")
    open(c.db, "w").close()
    return look(c, c.run("--serve"), "start/=", before, []) + (["the old one still runs"] if alive(old) else [])


if sys.platform == "darwin":
    @case("own server, and lsof takes four seconds each time | serve, switch → stopped and started again")
    def _(c):
        old, before = c.own(), c.env_file()
        os.makedirs(c.dir + "/slow")
        open(c.dir + "/slow/lsof", "w").write('#!/bin/sh\nsleep 4\nexec /usr/sbin/lsof "$@"\n')
        os.chmod(c.dir + "/slow/lsof", 0o755)
        rc = c.run("--serve", True, path=c.dir + "/slow:" + os.environ["PATH"])
        return look(c, rc, "start/=", before, []) + (["the old one still runs"] if alive(old) else [])


@case("own server: another index | serve, switch → left running, the next port")
def _(c):
    old, before = c.own(db=c.other), c.env_file()
    return look(c, c.run("--serve", True), "move/Q", before, [old])


@case("own server: another index | serve, no switch → left running, stop")
def _(c):
    old, before = c.own(db=c.other), c.env_file()
    return look(c, c.run("--serve"), "stop/=", before, [old])


@case("own server: two indexes in turn → each start stops only its own")
def _(c):
    other = c.own(db=c.other, port=c.P + 1)
    same, before = c.own(), c.env_file()
    wrong = look(c, c.run("--serve", True), "start/=", before, [other]) + (["the old one still runs"] if alive(same) else [])
    new = int(re.findall(r"\(pid=(\d+)\)", c.out)[-1])
    rc = c.run("--serve", True, db=c.other, port=c.P + 1)
    return wrong + ["then: " + w for w in look(c, rc, "start/=", before, [new], P=c.P + 1) if "another" not in w] + (["the other index's old one still runs"] if alive(other) else [])


@case("own server: started before the other index's → still stopped and started again")
def _(c):
    same = c.own()
    other = c.own(db=c.other, port=c.P + 1)      # now the pid file names this one
    before = c.env_file()
    return look(c, c.run("--serve", True), "start/=", before, [other]) + (["the old one still runs"] if alive(same) else [])


@case("own server elsewhere, a program has the port | serve, no switch → it is not stopped for nothing")
def _(c):
    old = c.own(port=c.P + 1)
    live, before = program(c)["live"], c.env_file()
    return look(c, c.run("--serve"), "stop/=", before, live + [old])


@case("own server elsewhere, a program has the port | serve, switch → started again next to it")
def _(c):
    old = c.own(port=c.P + 1)
    live, before = program(c)["live"], c.env_file()
    return look(c, c.run("--serve", True), "move/Q", before, live) + (["the old one still runs"] if alive(old) else [])


@case("own server: slow to stop | serve → waited for, told, then started")
def _(c):
    old, before = c.own(stop=14), c.env_file()  # the script counts its rounds, which take longer than a second on a busy computer
    wrong = look(c, c.run("--serve"), "start/=", before, [])
    return wrong + (["the old one still runs"] if alive(old) else []) + ([] if "still stopping" in c.out else ["the wait is not told"])


@case("own server: does not stop | serve → fail, no claim")
def _(c):
    old, before = c.own(stop=300), c.env_file()
    return look(c, c.run("--serve"), "fail/=", before, [old])


@case("own server elsewhere, another computer's has the port | serve, no switch → it is not stopped for nothing")
def _(c):
    old = c.own(port=c.P + 1)
    live, before = forwarded(c)["live"], c.env_file()
    return look(c, c.run("--serve"), "stop/=", before, live + [old])


def engine_like(c, port, **o):
    """A server of this very engine, as an earlier version of the script started it, with its pid file."""
    p = subprocess.Popen([sys.executable, T + "/stand_in.py", json.dumps(dict(o, port=port)), "-m", "uvicorn", "--app-dir", c.engine + "/vendor/graphrag/scripts",
                          "search_server:app", "--host", "127.0.0.1", "--port", str(port)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    os.makedirs(c.g + "/run", exist_ok=True)
    open(c.g + "/run/graphrag.pid", "w").write("%d\n" % p.pid)
    return p


@case("own server: started before there was an index, by a version before 1.6.0 | serve → stopped and started on the index")
def _(c):
    old, before = engine_like(c, c.P, no_index=True), c.env_file()
    c.mine.append(old.pid)
    while ask(c.P, "/pid") != old.pid:
        time.sleep(0.05)
    return look(c, c.run("--serve"), "start/=", before, []) + (["the old one still runs"] if alive(old.pid) else [])


@case("own server: has ended and nobody has collected it, as in some containers | serve → started, no wait")
def _(c):
    old, before = engine_like(c, c.P, db=c.db), c.env_file()
    while ask(c.P, "/pid") != old.pid:
        time.sleep(0.05)
    wrong = look(c, c.run("--serve"), "start/=", before, []) + (["waited for it"] if "still stopping" in c.out else [])
    old.wait()
    return wrong


@case("own server: another index's by the same relative path from another folder | serve, no switch → left running, stop")
def _(c):
    here, there = c.dir + "/volA", c.dir + "/volB"
    for d in (here, there):
        os.makedirs(d + "/index")
        open(d + "/index/vault_graph.db", "w").close()
    rc = c.run("--serve", db="index/vault_graph.db", port=c.P, cwd=there)
    other = c.mine[-1]
    assert rc == 0, c.out
    before = c.env_file()
    return look(c, c.run("--serve", db="index/vault_graph.db", port=c.P, cwd=here), "stop/=", before, [other])


@case("nobody can tell who listens: the pid file names another index's | serve, no switch → left running, stop")
def _(c):
    blind(c)
    other = engine_like(c, c.P, db=c.other, slow=900)
    c.mine.append(other.pid)
    ours, before = ready(c)["live"], c.env_file()
    return look(c, c.run("--serve"), "stop/=", before, ours + [other.pid])


# ---- the pid file names a process of this engine that has this index open, but it cannot be seen that it listens on its port: it is not
# stopped, and nothing is started next to it
def not_listening(name, there):
    for way, auto in (("serve, switch", True), ("serve, no switch", False)):
        def do(c, auto=auto):
            live, before = there(c), c.env_file()
            wrong = look(c, c.run("--serve", auto), "stop/=", before, live)
            return wrong + ([] if "nothing was started" in c.out else ["not told"]) + (["it says it stops it"] if "stopping previous" in c.out else [])
        CASES.append(("own server: %s | %s → left running, stop" % (name, way), do))


def own_starting(c):
    p = engine_like(c, c.P, db=c.db, slow=900)
    c.mine.append(p.pid)
    time.sleep(1)
    return [p.pid]


def own_stopping(c):
    old = c.own(stop=300, closes=True)
    os.kill(old, signal.SIGTERM)
    while not free(c.P):
        time.sleep(0.05)
    return [old]


def own_without_its_port(c):
    other = ready_other(c)["live"]
    return other + own_starting(c)


def own_and_ports_hidden(c):
    """The open files can be seen, who listens cannot."""
    old = c.own()
    script = c.engine + "/scripts/install-graphrag.sh"
    text = open(script, encoding="utf-8").read()
    for a, b in (('"-iTCP:%d" % port', '"-iTCP:1"'), ("/proc/net/tcp", "/no-such-tcp")):
        assert a in text
        text = text.replace(a, b)
    open(script, "w", encoding="utf-8").write(text)
    return [old]


not_listening("still starting", own_starting)
not_listening("already told to stop, still finishing", own_stopping)
not_listening("could not get its port, which another index's has", own_without_its_port)
not_listening("who listens cannot be seen", own_and_ports_hidden)


# ---- a server without any index does not say whose it is: only what it was started on tells
def without_an_index(name, there, wants):
    for (way, auto), want in zip((("serve, switch", True), ("serve, no switch", False)), wants):
        def do(c, auto=auto, want=want):
            old, before = there(c), c.env_file()
            stays = want != "start/="
            wrong = look(c, c.run("--serve", auto), want, before, [old] if stays else [])
            return wrong + ([] if stays or not alive(old) else ["the old one still runs"])
        CASES.append(("own server without an index: %s | %s → %s" % (name, way, "stopped and started on the index" if want == "start/=" else "left running"), do))


def unreadable(c):
    old = c.own(no_index=True, holds=False)
    script = c.engine + "/scripts/install-graphrag.sh"
    text = open(script, encoding="utf-8").read()
    for a, b in (('"-wwE"', '"-ww"'), ("/proc/%s/environ", "/no-such/%s")):
        assert a in text
        text = text.replace(a, b)
    open(script, "w", encoding="utf-8").write(text)
    return old


without_an_index("started on this index", lambda c: c.own(no_index=True, holds=False), ("start/=", "start/="))
without_an_index("started on another index", lambda c: c.own(db=c.other, no_index=True, holds=False), ("move/Q", "stop/="))
without_an_index("what it was started on cannot be read", unreadable, ("move/Q", "stop/="))


@case("own server elsewhere, and every port it could go to is in use | serve, switch → it is not stopped for nothing")
def _(c):
    old = c.own(port=c.P + 5)
    script = c.engine + "/scripts/install-graphrag.sh"
    text = open(script, encoding="utf-8").read()
    assert "PORT + 50" in text
    open(script, "w", encoding="utf-8").write(text.replace("PORT + 50", "PORT + 2"))
    live = [c.up(c.P, kind="program"), c.up(c.P + 1, kind="program"), c.up(c.P + 2, c.other)]
    before = c.env_file()
    return look(c, c.run("--serve", True), "stop/=", before, live + [old])


@case("own server: listens and never answers | serve → stopped and started again")
def _(c):
    old, before = engine_like(c, c.P, db=c.db, kind="silent"), c.env_file()
    c.mine.append(old.pid)
    while free(c.P):
        time.sleep(0.05)
    return look(c, c.run("--serve"), "start/=", before, []) + (["the old one still runs"] if alive(old.pid) else [])


@case("nobody can tell who listens: the pid file names this index's | serve, switch → left running, the next port")
def _(c):
    old = c.own()
    blind(c)
    before = c.env_file()
    return look(c, c.run("--serve", True), "move/Q", before, [old])


@case("Ctrl-C while the ports are looked at | serve, switch → nothing is started")
def _(c):
    program(c)
    c.up(c.P + 1, kind="silent")
    before = c.env_file()
    timer = threading.Timer(3, lambda: os.killpg(c.script, signal.SIGINT))
    timer.start()
    rc = c.run("--serve", True)
    return ([] if rc else ["rc=0"]) + ([] if "starting" not in c.out and "running on" not in c.out else ["it went on"]) + ([] if c.env_file() == before else ["engine.env changed"])


@case("engine.env cannot be written after the start | serve, switch → the server it says is running does run")
def _(c):
    program(c)
    os.makedirs(c.g + "/engine.env.tmp/x")
    c.run("--serve", True)
    said = re.findall(r"running on port (\d+) \(pid=(\d+)\)", c.out)
    time.sleep(1.5)
    return [] if len(said) == 1 and int(said[0][0]) == c.P + 1 and ask(c.P + 1, "/pid") == int(said[0][1]) else ["says %s, and there is %s" % (said, ask(c.P + 1, "/pid"))]


@case("engine.env names this index, the script is called through a link | serve, switch → the moved number is written there")
def _(c):
    os.symlink(c.g + "/index", c.dir + "/idx")
    live, before = ready_other(c)["live"], c.env_file()
    return look(c, c.run("--serve", True, db=c.dir + "/idx/vault_graph.db"), "move/Q", before, live)


@case("the started server ends by itself | serve → fail at once, no claim")
def _(c):
    os.remove(c.child)
    before, t = c.env_file(), time.monotonic()
    wrong = look(c, c.run("--serve"), "fail/=", before, [])
    return wrong + (["waited %d seconds for a server that had ended" % (time.monotonic() - t)] if time.monotonic() - t > 20 else [])


@case("fifty ports in use | serve, switch → stop")
def _(c):
    c.done()
    script = c.engine + "/scripts/install-graphrag.sh"
    text = open(script, encoding="utf-8").read()
    assert "PORT + 50" in text
    open(script, "w", encoding="utf-8").write(text.replace("PORT + 50", "PORT + 2"))
    live = [c.up(c.P, kind="program"), c.up(c.P + 1, kind="program"), c.up(c.P + 2, c.other)]
    before = c.env_file()
    return look(c, c.run("--serve", True), "stop/=", before, live)


@case("engine.env of another index | serve, switch → moved, that pointer is not changed")
def _(c):
    c.pointer(c.P, c.other)
    live, before = ready_other(c)["live"], c.env_file()
    wrong = look(c, c.run("--serve", True), "move/=", before, live)
    return wrong


# ---- where the index is, and what the computer lets the script see
def placed(name, place):
    """The index is reached by a path that differs letter by letter from the one its server has."""
    for state, ready in (("ready", 0), ("loading", -1)):
        for own in (False, True):
            def do(c, ready=ready, own=own):
                given, real = place(c)
                os.makedirs(os.path.dirname(real), exist_ok=True)
                open(real, "w").close()
                if own:
                    c.own(db=real, ready=ready)
                else:
                    c.up(c.P, real, ready=ready)
                before = c.env_file()
                rc = c.run("--serve", True, db=given)
                there = os.path.samefile(given, real)
                assert there
                c.db = given
                return look(c, rc, "start/=" if own else "reuse/=", before, [])
            CASES.append(("path: %s, %s, %s | serve" % (name, state, "started by the script" if own else "not started by it"), do))


def linked(c):
    os.makedirs(c.dir + "/generations/7")
    os.symlink("7", c.dir + "/generations/current")
    return c.dir + "/generations/current/vault_graph.db", c.dir + "/generations/7/vault_graph.db"


placed("through a link", linked)
placed("blanks and Korean", lambda c: (c.dir + "/내 볼트 (1)/vault_graph.db",) * 2)
if sys.platform == "darwin":
    placed("Korean, composed and decomposed", lambda c: (c.dir + "/한글 볼트/vault_graph.db", c.dir + "/" + unicodedata.normalize("NFD", "한글 볼트") + "/vault_graph.db"))


def blind(c):
    """A computer on which nobody can be asked who listens."""
    script = c.engine + "/scripts/install-graphrag.sh"
    text = open(script, encoding="utf-8").read()
    for a, b in (('"lsof"', '"no-such-lsof"'), ("/usr/sbin/lsof", "/no-such-lsof"), ("/proc/net/tcp", "/no-such-tcp"), ('"/proc/%s/fd"', '"/no-such/%s/fd"')):
        text = text.replace(a, b)
    open(script, "w", encoding="utf-8").write(text)


for name, there, want in (("nobody", nobody, "start/="), ("same, ready", ready, "move/Q"), ("same, loading", loading, "move/Q"), ("other, ready", ready_other, "move/Q"), ("a program", program, "move/Q")):
    def do(c, there=there, want=want):
        blind(c)
        live, before = there(c).get("live", []), c.env_file()
        return look(c, c.run("--serve", True), want, before, live)
    CASES.append(("nobody can tell who listens: %s | serve, switch" % name, do))


# ---- --check says «running» only of this index's server, and never waits
for name, there, says in (("nobody", nobody, "not running (optional"), ("same, ready", ready, "running on port"), ("same, loading", loading, "running on port"),
                          ("other, ready", ready_other, "not running — port"), ("another computer's, the same path", forwarded, "not running — port"),
                          ("a program that goes on answering", lambda c: {"live": [c.up(c.P, kind="drip")]}, "not running — port"), ("unknown", never, "not running — port"), ("a program", program, "not running — port")):
    def do(c, there=there, says=says):
        live, before = there(c).get("live", []), c.env_file()
        t = time.monotonic()
        rc = c.run("--check")
        assert time.monotonic() - t < 60, "it took %d seconds" % (time.monotonic() - t)
        line = re.findall(r"^GraphRAG server: (.*)$", c.out, re.M)
        return ([] if rc == 0 else ["rc=%d" % rc]) + ([] if len(line) == 1 and line[0].startswith(says) else ["says %s" % line]) + ([] if c.env_file() == before else ["engine.env changed"]) + ([] if all(map(alive, live)) else ["a program is gone"])
    CASES.append(("check: %s" % name, do))


@case("check: nobody, and there is no python3")
def _(c):
    shutil.rmtree(c.g + "/venv")
    os.makedirs(c.dir + "/bin")
    for tool in ("bash", "sh", "cat", "sed", "grep", "tail", "tr", "ps", "dirname", "uname", "env"):
        if shutil.which(tool):
            os.symlink(shutil.which(tool), c.dir + "/bin/" + tool)
    c.run("--check", path=c.dir + "/bin")
    return [] if "GraphRAG server: not running (optional" in c.out and "not found" not in c.out else ["it does not say «not running (optional …)»"]


stop_all = threading.Event()


def one(named):
    name, f = named
    if stop_all.is_set():
        return name, None, ""
    c = Computer()
    try:
        wrong = f(c)
    except Exception as e:
        wrong = ["%s: %s" % (type(e).__name__, e)]
    finally:
        c.done()
    if wrong and not GOING_ON:
        stop_all.set()
    return name, wrong, c.out


chosen = [x for x in CASES if all(w in x[0] for w in WORDS)]
bad = 0
try:
    with concurrent.futures.ThreadPoolExecutor(int(os.environ.get("CASES_AT_ONCE", "6"))) as pool:
        for name, wrong, out in pool.map(one, chosen):
            if wrong is None:
                continue
            if wrong:
                bad += 1
                print("FAIL: %s — %s" % (name, "; ".join(wrong)) + ("" if GOING_ON else "\n" + out), flush=True)
            elif GOING_ON:
                print("ok: " + name, flush=True)
finally:
    shutil.rmtree(T, ignore_errors=True)
print("%d of %d cases wrong" % (bad, len(chosen)) if bad else "PASS")
sys.exit(bool(bad))
