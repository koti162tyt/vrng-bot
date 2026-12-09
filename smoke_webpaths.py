"""Проверки динамических веб-путей: локальный порт модуля и прокси панели."""

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(r"C:\Users\Kotik\Desktop\py\vrng-bot")
TMP = Path(tempfile.mkdtemp(prefix="webpaths-"))
REPO = TMP / "web-module"
CONF = TMP / "conf.yaml"
MODULES = TMP / "modules"
TOKEN = "web-token"

os.environ["BOT_CONF_FILE"] = str(CONF)
os.environ["BOT_MODULES_DIR"] = str(MODULES)
os.environ.pop("MODULES_ENABLED", None)

sys.path.insert(0, str(ROOT))
from core import config, modules

failures = []


def check(name, ok, detail=""):
    print(f"[{'ok  ' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))
    if not ok:
        failures.append(name)


def git(args, cwd):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)


def free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


# --- модуль, который слушает выданный панелью локальный порт ---
REPO.mkdir()
(REPO / "bot.py").write_text(
    "import os\n"
    "from http.server import BaseHTTPRequestHandler, HTTPServer\n"
    "\n"
    "PORT = int(os.environ['PANEL_MODULE_PORT'])\n"
    "HOST = os.environ['PANEL_MODULE_HOST']\n"
    "PREFIX = os.environ.get('PANEL_PUBLIC_PATH', '')\n"
    "\n"
    "class H(BaseHTTPRequestHandler):\n"
    "    def do_GET(self):\n"
    "        body = ('path=' + self.path + '; prefix=' + PREFIX).encode()\n"
    "        self.send_response(200)\n"
    "        self.send_header('Content-Type', 'text/plain; charset=utf-8')\n"
    "        self.send_header('Content-Length', str(len(body)))\n"
    "        self.end_headers()\n"
    "        self.wfile.write(body)\n"
    "    def log_message(self, *a):\n"
    "        pass\n"
    "\n"
    "print('WEB MODULE PORT=' + str(PORT), flush=True)\n"
    "HTTPServer((HOST, PORT), H).serve_forever()\n",
    encoding="utf-8",
)
(REPO / "module.yaml").write_text(
    "name: Web module\n"
    "entry: bot.py\n"
    "web: true\n"
    "web_path: stats\n",
    encoding="utf-8",
)
git(["init", "-q", "-b", "main"], REPO)
git(["config", "user.email", "t@e.st"], REPO)
git(["config", "user.name", "T"], REPO)
git(["add", "."], REPO)
git(["commit", "-q", "-m", "init"], REPO)

CONF.write_text(f"modules:\n  - repo: {REPO.as_uri()}\n", encoding="utf-8")

mgr = None
try:
    spec = config.module_specs()[0]
    modules.sync(spec)

    manifest = modules.read_manifest(modules.module_dir(spec))
    check("манифест объявляет web", manifest.get("web") is True, str(manifest.get("web")))
    check("путь модуля из манифеста", manifest.get("web_path") == "stats",
          manifest.get("web_path"))

    launch = modules.launch_spec(spec)
    check("launch_spec знает про web", launch["web"] is True, str(launch["web"]))
    check("публичный путь нормализован", launch["web_path"] == "/stats", launch["web_path"])

    port = modules.local_port(spec.key)
    check("порт выделен", isinstance(port, int) and port > 0, str(port))
    check("порт пришёл в env", launch["env"]["PANEL_MODULE_PORT"] == str(port),
          launch["env"].get("PANEL_MODULE_PORT"))
    check("хост — только loopback", launch["env"]["PANEL_MODULE_HOST"] == "127.0.0.1",
          launch["env"].get("PANEL_MODULE_HOST"))
    check("ключ модуля в env", launch["env"]["PANEL_MODULE_KEY"] == spec.key)
    check("префикс пути в env", launch["env"]["PANEL_PUBLIC_PATH"] == "/stats")

    # --- стабильность порта при повторном запуске ---
    again = modules.launch_spec(spec)
    check("порт стабилен между запусками",
          again["env"]["PANEL_MODULE_PORT"] == str(port),
          again["env"]["PANEL_MODULE_PORT"])

    # --- панель: проксирование к модулю ---
    panel_port = free_port()
    env = dict(os.environ)
    env.update({
        "BOT_CONF_FILE": str(CONF),
        "BOT_MODULES_DIR": str(MODULES),
        "ADMIN_TOKEN_OWNER": TOKEN,
        "PORT": str(panel_port),
        "RENDER_EXTERNAL_URL": "",
        "SELF_URL": "",
        "PYTHONIOENCODING": "utf-8",
        "PYTHONUNBUFFERED": "1",
    })

    proc = subprocess.Popen(
        [sys.executable, "-u", "main.py"],
        cwd=str(ROOT), stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, encoding="utf-8", errors="replace", env=env,
    )
    log = []
    threading.Thread(
        target=lambda: [log.append(l.rstrip()) for l in proc.stdout], daemon=True
    ).start()

    base = f"http://127.0.0.1:{panel_port}"

    def wait_panel(timeout=90):
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                with urllib.request.urlopen(f"{base}/health", timeout=2) as r:
                    if r.status == 200:
                        return True
            except Exception:
                time.sleep(0.5)
        return False

    def get(path, timeout=40):
        """Запрос к панели с токеном: прокси требует авторизации."""
        sep = "&" if "?" in path else "?"
        req = urllib.request.Request(f"{base}{path}{sep}token={TOKEN}")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.status, r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode("utf-8", "replace")

    check("панель поднялась", wait_panel())

    # Без токена прокси закрыт — это ожидаемо.
    anon = urllib.request.Request(f"{base}/m/{spec.key}/")
    try:
        with urllib.request.urlopen(anon, timeout=10) as r:
            anon_status = r.status
    except urllib.error.HTTPError as e:
        anon_status = e.code
    check("без токена прокси закрыт", anon_status == 403, str(anon_status))

    # Ждём, пока модуль поднимет свой HTTP на локальном порту.
    up = False
    deadline = time.time() + 90
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=2) as r:
                if r.status == 200:
                    up = True
                    break
        except Exception:
            time.sleep(0.5)
    check("модуль слушает локальный порт", up, f"порт {port}")

    # Внешний порт панели — единственный; модуль наружу не открыт.
    status, body = get(f"/m/{spec.key}/")
    check("прокси отдаёт ответ модуля", status == 200, str(status))
    check("прокси передаёт путь", "path=/" in body, body[:120])
    check("модуль видит свой префикс", "prefix=/stats" in body, body[:120])

    status, body = get(f"/m/{spec.key}/some/deep/path?x=1")
    check("вложенный путь доходит", status == 200 and "some/deep/path" in body, body[:160])
    check("query-строка доходит", "x=1" in body, body[:160])

    status, body = get("/m/unknown-module/")
    check("неизвестный модуль — 404", status == 404, str(status))

    status, body = get("/")
    check("панель показывает ссылку на интерфейс", "открыть интерфейс" in body, body[:200])
    check("панель показывает локальный порт", str(port) in body, "порт не найден")

    proc.terminate()
    try:
        proc.communicate(timeout=15)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.communicate()

finally:
    if mgr is not None:
        mgr.stop_all(timeout=3.0)
    shutil.rmtree(TMP, ignore_errors=True)

print()
if failures:
    print(f"ПРОВАЛЕНО: {len(failures)} — {', '.join(failures)}")
    sys.exit(1)
print("ВСЕ ПРОВЕРКИ ПРОЙДЕНЫ")
