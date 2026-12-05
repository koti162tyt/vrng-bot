"""Проверки поведения на free Render: env-состояние, эфемерный диск, зависимости."""

import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
TMP = Path(tempfile.mkdtemp(prefix="render-smoke-"))
MODULES_DIR = TMP / "modules"
CONF = TMP / "conf.yaml"

failures = []


def check(name, ok, detail=""):
    print(f"[{'ok  ' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))
    if not ok:
        failures.append(name)


def git(args, cwd):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)


def make_repo(name, with_requirements=False, requirement=None):
    repo = TMP / name
    repo.mkdir()
    (repo / "bot.py").write_text("print('hi')\n", encoding="utf-8")
    (repo / "module.yaml").write_text(f"name: {name}\nentry: bot.py\n", encoding="utf-8")
    if with_requirements:
        (repo / "requirements.txt").write_text(requirement or "", encoding="utf-8")
    git(["init", "-q", "-b", "main"], repo)
    git(["config", "user.email", "t@e.st"], repo)
    git(["config", "user.name", "T"], repo)
    git(["add", "."], repo)
    git(["commit", "-q", "-m", "init"], repo)
    return repo


repo_a = make_repo("alpha")
repo_b = make_repo("beta")
repo_c = make_repo("gamma", with_requirements=True, requirement="six==1.16.0\n")

CONF.write_text(
    "modules:\n"
    f"  - key: alpha\n    repo: {repo_a.as_uri()}\n"
    f"  - key: beta\n    repo: {repo_b.as_uri()}\n    enabled: false\n"
    f"  - key: gamma\n    repo: {repo_c.as_uri()}\n",
    encoding="utf-8",
)

os.environ["BOT_CONF_FILE"] = str(CONF)
os.environ["BOT_MODULES_DIR"] = str(MODULES_DIR)
os.environ.pop("MODULES_ENABLED", None)

sys.path.insert(0, str(ROOT))
from core import config, manager, modules

try:
    # --- 1. парсинг MODULES_ENABLED ---
    check("парсер: обычный список", config.parse_modules_enabled("alpha,beta") == ["alpha", "beta"])
    check("парсер: пробелы и точки с запятой",
          config.parse_modules_enabled(" alpha ; beta ") == ["alpha", "beta"])
    check("парсер: пустая строка — пустой набор",
          config.parse_modules_enabled("") == [])
    check("парсер: unset — None", config.parse_modules_enabled(None) is None)

    # --- 1b. "all" включает всё объявленное ---
    declared = ["alpha", "beta", "gamma"]
    for raw in ("all", "*", "все"):
        check(f"all-режим: {raw!r} включает всё",
              config._expand_all(config.parse_modules_enabled(raw), declared) == declared,
              str(config._expand_all(config.parse_modules_enabled(raw), declared)))
    check("all с исключением", 
          config._expand_all(config.parse_modules_enabled("all,-gamma"), declared) == ["alpha", "beta"])
    check("только исключение = все кроме",
          config._expand_all(config.parse_modules_enabled("-gamma"), declared) == ["alpha", "beta"])
    check("пустое значение не включает всё",
          config._expand_all(config.parse_modules_enabled(""), declared) == [])

    # --- 2. env задаёт исходный набор ---
    check("без env источник — conf", config.enabled_state_source() == "conf")
    # beta выключен явно, gamma без поля enabled — по умолчанию включён.
    check("по conf включены alpha и gamma",
          sorted(s.key for s in config.enabled_specs()) == ["alpha", "gamma"],
          str([s.key for s in config.enabled_specs()]))

    os.environ["MODULES_ENABLED"] = "alpha,gamma"
    check("с env источник — env", config.enabled_state_source() == "env")
    applied = config.apply_enabled_env()
    check("apply_enabled_env вернул набор", applied == ["alpha", "gamma"], str(applied))
    check("env включил gamma в conf",
          sorted(s.key for s in config.enabled_specs()) == ["alpha", "gamma"],
          str([s.key for s in config.enabled_specs()]))

    # --- 3. env с пустым значением выключает всё ---
    os.environ["MODULES_ENABLED"] = ""
    config.apply_enabled_env()
    check("пустой MODULES_ENABLED выключает всё", config.enabled_specs() == [],
          str([s.key for s in config.enabled_specs()]))

    # --- 4. неизвестный ключ в env — понятная ошибка ---
    os.environ["MODULES_ENABLED"] = "alpha,nope"
    try:
        config.apply_enabled_env()
        check("неизвестный модуль в env отклонён", False)
    except config.ConfigError as e:
        check("неизвестный модуль в env отклонён", "nope" in str(e), str(e))

    # --- 5. эмуляция эфемерного диска: правка через панель исчезает ---
    os.environ["MODULES_ENABLED"] = "beta"
    config.save_enabled(["beta"])                     # «панель выключила всё, кроме beta»
    check("панель записала набор в conf", [s.key for s in config.enabled_specs()] == ["beta"])

    # деплой: диск пересоздан — возвращаем исходный conf.yaml из git
    CONF.write_text(
        "modules:\n"
        f"  - key: alpha\n    repo: {repo_a.as_uri()}\n"
        f"  - key: beta\n    repo: {repo_b.as_uri()}\n    enabled: false\n"
        f"  - key: gamma\n    repo: {repo_c.as_uri()}\n",
        encoding="utf-8",
    )
    config._cache["stamp"] = None
    check("после деплоя в conf снова default",
          sorted(s.key for s in config.enabled_specs()) == ["alpha", "gamma"],
          str([s.key for s in config.enabled_specs()]))
    config.apply_enabled_env()
    check("env вернул нужный набор после деплоя",
          [s.key for s in config.enabled_specs()] == ["beta"],
          str([s.key for s in config.enabled_specs()]))

    # --- 6. зависимости модуля ---
    os.environ["MODULES_ENABLED"] = "gamma"
    config.apply_enabled_env()
    spec_gamma = next(s for s in config.module_specs() if s.key == "gamma")
    spec_alpha = next(s for s in config.module_specs() if s.key == "alpha")

    modules.sync(spec_gamma)
    req = modules.requirements_path(spec_gamma)
    check("requirements.txt найден", req is not None and req.name == "requirements.txt")

    check("у модуля без requirements путь None",
          modules.requirements_path(spec_alpha) is None)

    deps = modules.deps_dir(spec_gamma)
    check("каталог зависимостей отдельный", deps.name == "gamma" and str(deps).startswith(str(TMP)))

    report = modules.install_deps(spec_gamma)
    check("install_deps ставит пакеты", report.get("action") in ("installed", "cached"), str(report))
    check("зависимости легли в свой каталог", (deps / "six").is_dir() or (deps / "six.py").exists(),
          str(list(deps.iterdir())[:5]))

    cached = modules.install_deps(spec_gamma)
    check("повторная установка из кэша", cached.get("action") == "cached", str(cached))

    check("у модуля без requirements установка — none",
          modules.install_deps(spec_alpha).get("action") == "none")

    launch = modules.launch_spec(spec_gamma)
    paths = launch["env"]["PYTHONPATH"].split(os.pathsep)
    check("PYTHONPATH: сначала зависимости модуля", paths[0] == str(deps), str(paths))
    check("PYTHONPATH: затем корень раннера", str(ROOT) in paths, str(paths))

    # --- 7. выход за пределы папки через requirements ---
    CONF.write_text(
        "modules:\n"
        f"  - key: gamma\n    repo: {repo_c.as_uri()}\n    requirements: ../escape.txt\n",
        encoding="utf-8",
    )
    config._cache["stamp"] = None
    spec_bad = config.module_specs()[0]
    try:
        modules.requirements_path(spec_bad)
        check("requirements вне папки отклонён", False)
    except modules.ModuleError as e:
        check("requirements вне папки отклонён", "вне папки" in str(e), str(e))

    # --- 8. недоступный git: повтор с backoff, а не вечный «папка не найдена» ---
    CONF.write_text(
        "modules:\n"
        "  - key: broken\n"
        "    repo: https://127.0.0.1:9/nonexistent/repo.git\n"
        "    name: Broken\n",
        encoding="utf-8",
    )
    config._cache["stamp"] = None

    calls = {"n": 0}
    real_sync = modules.sync

    def counting_sync(spec):
        calls["n"] += 1
        return real_sync(spec)

    modules.sync = counting_sync
    stop = threading.Event()
    mgr = manager.ModuleManager(
        stop_event=stop,
        supervisor={"delay": 0.1, "max_restarts": 1, "reset_after": 60.0},
        on_log=lambda k, s, l: None,
        index_of=lambda k: 0,
    )
    try:
        mgr.reconcile()
        first = (mgr.snapshot().get("broken") or {}).get("last_error") or ""
        check("ошибка клонирования сохраняется дословно",
              "не удалось клонировать" in first, first[:80])

        for _ in range(3):
            mgr.reconcile()
            time.sleep(0.3)
        check("в пределах паузы повторных клонов нет", calls["n"] == 1, f"попыток: {calls['n']}")
        check("ошибка не подменяется на «папка не найдена»",
              "не удалось клонировать" in ((mgr.snapshot().get("broken") or {}).get("last_error") or ""),
              str(mgr.snapshot().get("broken"))[:120])

        mgr.get("broken").next_sync_at = time.monotonic() - 1.0
        before = calls["n"]
        mgr.reconcile()
        check("после паузы клон повторяется", calls["n"] > before, f"было {before}, стало {calls['n']}")
        check("backoff растёт", mgr.get("broken").sync_attempts >= 2,
              str(mgr.get("broken").sync_attempts))
    finally:
        stop.set()
        mgr.stop_all(timeout=2.0)
        modules.sync = real_sync

finally:
    os.environ.pop("MODULES_ENABLED", None)
    shutil.rmtree(TMP, ignore_errors=True)

print()
if failures:
    print(f"ПРОВАЛЕНО: {len(failures)} — {', '.join(failures)}")
    sys.exit(1)
print("ВСЕ ПРОВЕРКИ ПРОЙДЕНЫ")
