"""Проверки динамической подгрузки обновлений модулей."""

import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(r"C:\Users\Kotik\Desktop\py\vrng-bot")
TMP = Path(tempfile.mkdtemp(prefix="updates-"))
REPO = TMP / "live-module"
CONF = TMP / "conf.yaml"
MODULES = TMP / "modules"

import os

os.environ["BOT_CONF_FILE"] = str(CONF)
os.environ["BOT_MODULES_DIR"] = str(MODULES)
os.environ.pop("MODULES_ENABLED", None)

sys.path.insert(0, str(ROOT))
from core import config, manager, modules

failures = []


def check(name, ok, detail=""):
    print(f"[{'ok  ' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))
    if not ok:
        failures.append(name)


def git(args, cwd):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)


def commit(message):
    git(["add", "."], REPO)
    git(["-c", "user.email=t@e.st", "-c", "user.name=T", "commit", "-q", "-m", message], REPO)


# --- готовим репозиторий модуля ---
REPO.mkdir()
(REPO / "bot.py").write_text(
    "import time, pathlib\n"
    "print('MODULE VERSION ONE', flush=True)\n"
    "(pathlib.Path(__file__).parent / 'started.txt').write_text('1')\n"
    "while True: time.sleep(1)\n",
    encoding="utf-8",
)
(REPO / "module.yaml").write_text("name: Live module\nentry: bot.py\n", encoding="utf-8")
git(["init", "-q", "-b", "main"], REPO)
git(["config", "user.email", "t@e.st"], REPO)
git(["config", "user.name", "T"], REPO)
commit("v1")

CONF.write_text(f"modules:\n  - repo: {REPO.as_uri()}\n", encoding="utf-8")

mgr = manager.ModuleManager(
    stop_event=threading.Event(),
    supervisor={"delay": 0.2, "max_restarts": 2, "reset_after": 60.0},
    on_log=lambda k, s, l: None,
    index_of=lambda k: 0,
)

try:
    spec = config.module_specs()[0]
    modules.sync(spec)

    # --- 1. ревизии видны ---
    local = modules.local_revision(spec)
    check("локальная ревизия читается", bool(local), str(local))

    remote, err = modules.remote_revision(spec)
    check("удалённая ревизия читается", bool(remote) and not err, f"{remote} / {err}")
    check("ревизии совпадают", local == remote, f"{local} vs {remote}")

    # --- 2. обновлений нет ---
    report = modules.sync(spec)
    check("sync без изменений — up-to-date", report["action"] == "up-to-date", report["action"])
    check("changed=False без изменений", report["changed"] is False, str(report["changed"]))

    # --- 3. появился новый коммит ---
    (REPO / "bot.py").write_text(
        "import time, pathlib\n"
        "print('MODULE VERSION TWO', flush=True)\n"
        "(pathlib.Path(__file__).parent / 'started.txt').write_text('2')\n"
        "while True: time.sleep(1)\n",
        encoding="utf-8",
    )
    commit("v2")

    check("check_update замечает обновление",
          mgr.check_update("live-module")["available"] is True,
          str(mgr.check_update("live-module")))

    # --- 4. применение обновления ---
    report = mgr.update_module("live-module")
    check("update_module подтянул изменения", report.get("changed") is True, str(report))
    check("ревизия изменилась", report.get("previous") != report.get("revision"),
          f"{report.get('previous')} → {report.get('revision')}")
    check("код модуля обновился",
          "VERSION TWO" in (MODULES / "live-module" / "bot.py").read_text(encoding="utf-8"))

    # --- 5. повторное обновление не трогает модуль ---
    again = mgr.update_module("live-module")
    check("повторное обновление — без изменений", again.get("changed") is False, str(again))

    # --- 6. запуск и автообновление работающего модуля ---
    mgr.start_module(spec)
    deadline = time.time() + 40
    while time.time() < deadline:
        st = mgr.snapshot().get("live-module", {})
        if st.get("state") == "running":
            break
        time.sleep(0.5)
    st = mgr.snapshot().get("live-module", {})
    check("модуль запущен", st.get("state") == "running", str(st))

    pid_before = st.get("pid")

    # Новый коммит, пока модуль работает.
    (REPO / "bot.py").write_text(
        "import time, pathlib\n"
        "print('MODULE VERSION THREE', flush=True)\n"
        "(pathlib.Path(__file__).parent / 'started.txt').write_text('3')\n"
        "while True: time.sleep(1)\n",
        encoding="utf-8",
    )
    commit("v3")

    report = mgr.update_module("live-module")
    check("обновление работающего модуля прошло", report.get("changed") is True, str(report))

    deadline = time.time() + 40
    pid_after = pid_before
    while time.time() < deadline:
        st = mgr.snapshot().get("live-module", {})
        pid_after = st.get("pid")
        if st.get("state") == "running" and pid_after not in (None, pid_before):
            break
        time.sleep(0.5)

    check("процесс перезапущен с новым PID", pid_after not in (None, pid_before),
          f"{pid_before} → {pid_after}")
    check("состояние снова running",
          mgr.snapshot()["live-module"]["state"] == "running",
          str(mgr.snapshot()["live-module"]))

    # --- 7. check_updates по всем модулям ---
    results = mgr.check_updates()
    check("check_updates возвращает список", isinstance(results, list) and len(results) == 1, str(results))

finally:
    mgr.stop_all(timeout=5.0)
    shutil.rmtree(TMP, ignore_errors=True)

print()
if failures:
    print(f"ПРОВАЛЕНО: {len(failures)} — {', '.join(failures)}")
    sys.exit(1)
print("ВСЕ ПРОВЕРКИ ПРОЙДЕНЫ")
