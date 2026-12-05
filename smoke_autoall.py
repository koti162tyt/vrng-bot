"""Проверка: объявленные модули запускаются сразу, без ручного включения."""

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

ROOT = Path(__file__).resolve().parent
TMP = Path(tempfile.mkdtemp(prefix="autoall-"))
MODULES = TMP / "modules"
CONF = TMP / "conf.yaml"
TOKEN = "auto-token"

failures = []


def check(name, ok, detail=""):
    print(f"[{'ok  ' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))
    if not ok:
        failures.append(name)


def git(args, cwd):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)


def make_repo(name):
    repo = TMP / f"repo-{name}"
    repo.mkdir()
    (repo / "bot.py").write_text(
        f"import time\nprint('{name} UP', flush=True)\nwhile True: time.sleep(1)\n",
        encoding="utf-8",
    )
    (repo / "module.yaml").write_text(f"name: {name}\nentry: bot.py\n", encoding="utf-8")
    git(["init", "-q", "-b", "main"], repo)
    git(["config", "user.email", "t@e.st"], repo)
    git(["config", "user.name", "T"], repo)
    git(["add", "."], repo)
    git(["commit", "-q", "-m", "init"], repo)
    return repo


repos = {name: make_repo(name) for name in ("one", "two", "three")}

# В конфиге НЕТ ни одного enabled: true — модули просто объявлены.
CONF.write_text(
    "modules:\n"
    + "".join(f"  - key: {k}\n    repo: {v.as_uri()}\n    name: {k}\n" for k, v in repos.items()),
    encoding="utf-8",
)


def free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


PORT = free_port()
BASE = f"http://127.0.0.1:{PORT}"

env = dict(os.environ)
env.update({
    "BOT_CONF_FILE": str(CONF),
    "BOT_MODULES_DIR": str(MODULES),
    "ADMIN_TOKEN_OWNER": TOKEN,
    "PORT": str(PORT),
    "MODULES_ENABLED": "all",
    "RENDER_EXTERNAL_URL": "",
    "SELF_URL": "",
    "PYTHONIOENCODING": "utf-8",
    "PYTHONUNBUFFERED": "1",
})

proc = subprocess.Popen(
    [sys.executable, "-u", "main.py"],
    cwd=str(ROOT), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
    text=True, encoding="utf-8", errors="replace", env=env,
)
log: list[str] = []
threading.Thread(target=lambda: [log.append(l.rstrip()) for l in proc.stdout], daemon=True).start()


def get(path, method="GET"):
    url = f"{BASE}{path}" + ("&" if "?" in path else "?") + f"token={TOKEN}"
    req = urllib.request.Request(url, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")


def states():
    try:
        status, body = get("/api/modules.json")
        if status != 200:
            return {}
        return {m["key"]: m for m in json.loads(body)["modules"]}
    except Exception:
        return {}


try:
    ready = False
    deadline = time.time() + 60
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"{BASE}/health", timeout=2) as r:
                if r.status == 200:
                    ready = True
                    break
        except Exception:
            time.sleep(0.5)
    check("панель поднялась", ready)

    deadline = time.time() + 120
    st = {}
    while time.time() < deadline:
        st = states()
        if st and all(st.get(k, {}).get("state") == "running" for k in repos):
            break
        time.sleep(1.5)

    for key in repos:
        check(f"{key} запустился сам (без включения)", st.get(key, {}).get("state") == "running",
              str(st.get(key)))
    check("все три модуля имеют разные PID",
          len({st.get(k, {}).get("pid") for k in repos} - {None}) == 3,
          str({k: st.get(k, {}).get("pid") for k in repos}))

    # конфиг не должен был требовать правок: enabled не проставлен вручную
    conf_text = CONF.read_text(encoding="utf-8")
    check("модули работают без enabled: true в исходном конфиге",
          all(s.get("state") == "running" for s in st.values()), conf_text[:80])

finally:
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.communicate(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()
    shutil.rmtree(TMP, ignore_errors=True)

print()
if failures:
    print(f"ПРОВАЛЕНО: {len(failures)} — {', '.join(failures)}")
    sys.exit(1)
print("ВСЕ ПРОВЕРКИ ПРОЙДЕНЫ")
