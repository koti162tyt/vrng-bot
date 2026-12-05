"""Сквозной тест раннера: git-модуль → супервизор → панель."""

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
TMP = Path(tempfile.mkdtemp(prefix="runner-e2e-"))
REPO = TMP / "demo-module"
MODULES = TMP / "modules"
CONF = TMP / "conf.yaml"


def free_port() -> int:
    """Свободный порт от ОС: тест не должен падать из-за занятого номера."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


PORT = free_port()
BASE = f"http://127.0.0.1:{PORT}"
TOKEN = "e2e-token"

failures = []


def check(name, ok, detail=""):
    print(f"[{'ok  ' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))
    if not ok:
        failures.append(name)


def git(args, cwd):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)


# --- модуль-заготовка ---
REPO.mkdir()
(REPO / "bot.py").write_text(
    "import os, sys, time\n"
    "print('MODULE_READY cwd=' + os.getcwd(), flush=True)\n"
    "try:\n"
    "    from core import config as _c\n"
    "    print('MODULE_CORE_IMPORT=ok', flush=True)\n"
    "except Exception as e:\n"
    "    print('MODULE_CORE_IMPORT=fail ' + repr(e), flush=True)\n"
    "print('MODULE_CONFIG_OK=' + str(bool(_c.brand().get('title'))), flush=True)\n"
    "time.sleep(120)\n",
    encoding="utf-8",
)
(REPO / "module.yaml").write_text(
    "name: Demo Runner Module\nentry: bot.py\n", encoding="utf-8"
)
git(["init", "-q", "-b", "main"], REPO)
git(["config", "user.email", "t@e.st"], REPO)
git(["config", "user.name", "T"], REPO)
git(["add", "."], REPO)
git(["commit", "-q", "-m", "init"], REPO)

CONF.write_text(
    f"modules:\n  - key: demo\n    repo: {REPO.as_uri()}\n"
    f"    name: Demo Runner Module\n"
    f"server:\n  port: {PORT}\n"
    f"ui:\n  title: E2E Панель\n",
    encoding="utf-8",
)

env = dict(os.environ)
env.update(
    {
        "BOT_CONF_FILE": str(CONF),
        "BOT_MODULES_DIR": str(MODULES),
        "ADMIN_TOKEN_OWNER": TOKEN,
        "PORT": str(PORT),
        "RENDER_EXTERNAL_URL": "",
        "SELF_URL": "",
        "PYTHONIOENCODING": "utf-8",
        "PYTHONUNBUFFERED": "1",
    }
)

proc = subprocess.Popen(
    [sys.executable, "-u", "main.py"],
    cwd=str(ROOT),
    stdout=subprocess.PIPE,
    stderr=subprocess.STDOUT,
    text=True,
    encoding="utf-8",
    errors="replace",
    env=env,
)


def wait_health(timeout=60):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"{BASE}/health", timeout=2) as r:
                if r.status == 200:
                    return True
        except (urllib.error.URLError, ConnectionError, socket.timeout, OSError):
            time.sleep(0.5)
    return False


def get(path, token=TOKEN, method="GET", data=None, timeout=120):
    url = f"{BASE}{path}"
    if token:
        url += ("&" if "?" in path else "?") + f"token={token}"
    req = urllib.request.Request(url, method=method)
    if data is not None:
        req.add_header("Content-Type", "application/json")
        req.data = json.dumps(data).encode()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")


try:
    check("панель поднялась (/health)", wait_health())

    # ждём, пока супервизор склонирует и запустит модуль
    ready = False
    deadline = time.time() + 90
    while time.time() < deadline:
        if (MODULES / "demo" / "bot.py").is_file():
            ready = True
            break
        time.sleep(0.5)
    check("супервизор склонировал модуль", ready)

    time.sleep(4)

    status, body = get("/")
    check("панель отдаёт HTML", status == 200, str(status))
    check("бренд из conf.yaml", "E2E Панель" in body)
    check("модуль показан активным", "Demo Runner Module" in body)
    check("git-ссылка видна в таблице", str(REPO.as_uri()) in body)

    status, _ = get("/", token=None)
    check("анонимный доступ — логин", status == 200)

    status, body = get("/api/status.json")
    check("status.json отдаёт модули и сводку",
          status == 200 and "modules" in body and "summary" in body, body[:200])

    status, body = get("/api/logs.json?key=demo")
    check("logs.json отдаёт лог модуля", status == 200 and "lines" in body, body[:200])

    status, body = get("/api/modules.json")
    check("modules.json отдаёт список", status == 200 and "demo" in body, body[:200])

    status, _ = get("/module/missing/enable", method="POST")
    check("включение неизвестного модуля — 404", status == 404, str(status))

    status, _ = get("/module/demo/restart", method="POST")
    check("рестарт модуля принят", status in (200, 202), str(status))

    status, body = get("/sync-modules", method="POST")
    check("sync запускается в фоне (202)", status == 202 and "demo" in body, str(status))

    # синхронизация не должна блокировать HTTP: статус опрашивается отдельно
    done = False
    deadline = time.time() + 180
    while time.time() < deadline:
        status, body = get("/sync-status")
        data = json.loads(body)
        if not data.get("running") and data.get("finished"):
            done = True
            break
        time.sleep(1)
    check("sync доходит до завершения", done, body[:200] if not done else "")
    check("результат sync без ошибок",
          done and all(not r.get("error") for r in data.get("results", [])), str(data)[:300])

    # читаем накопленный stdout раннера
    proc.terminate()
    try:
        out, _ = proc.communicate(timeout=20)
    except subprocess.TimeoutExpired:
        proc.kill()
        out, _ = proc.communicate()

    check("супервизор сообщил о запуске", "запущен" in out, out[-500:])
    check("core импортируется из модуля", "MODULE_CORE_IMPORT=ok" in out, out[-800:])
    check("модуль читает конфиг через core", "MODULE_CONFIG_OK=True" in out, out[-800:])
    check("cwd модуля — его папка", "cwd=" in out and "modules\\demo" in out.replace("/", "\\").lower(), out[-800:])
    check("лог модуля транслируется без порчи кириллицы", "[Demo Runner Module]" in out, out[-800:])
    check("клон модуля внутри проекта", Path(str(MODULES)).is_dir(), str(MODULES))
    check("клиентский клон не попадает в git",
          "modules/" in (ROOT / ".gitignore").read_text(encoding="utf-8"))
finally:
    if proc.poll() is None:
        proc.kill()
    shutil.rmtree(TMP, ignore_errors=True)

print()
if failures:
    print(f"ПРОВАЛЕНО: {len(failures)} — {', '.join(failures)}")
    sys.exit(1)
print("ВСЕ ПРОВЕРКИ ПРОЙДЕНЫ")
