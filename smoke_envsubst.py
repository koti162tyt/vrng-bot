"""Проверки подстановки ${VAR} в окружение модуля."""

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
TMP = Path(tempfile.mkdtemp(prefix="envsubst-"))
CONF = TMP / "conf.yaml"
MODULES = TMP / "modules"

# Пути задаём до импорта config: он читает окружение при импорте.
os.environ["BOT_CONF_FILE"] = str(CONF)
os.environ["BOT_MODULES_DIR"] = str(MODULES)
os.environ.pop("MODULES_ENABLED", None)

failures = []


def check(name, ok, detail=""):
    print(f"[{'ok  ' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))
    if not ok:
        failures.append(name)


sys.path.insert(0, str(ROOT))
from core import modules

try:
    # --- 1. базовая подстановка ---
    os.environ["DEMO_TOKEN"] = "secret-value"
    got, missing = modules._expand_env("Bearer ${DEMO_TOKEN}")
    check("подстановка одного значения", got == "Bearer secret-value", got)
    check("незаданных нет", missing == [], str(missing))

    # --- 2. несколько переменных ---
    os.environ["A_VAR"] = "1"
    os.environ["B_VAR"] = "2"
    got, missing = modules._expand_env("${A_VAR}-${B_VAR}")
    check("подстановка нескольких", got == "1-2", got)

    # --- 3. незаданная переменная ---
    os.environ.pop("NOPE_VAR", None)
    got, missing = modules._expand_env("${NOPE_VAR}")
    check("незаданная → пустая строка", got == "", repr(got))
    check("незаданная попала в список", missing == ["NOPE_VAR"], str(missing))

    # --- 4. литерал не остаётся в значении ---
    got, missing = modules._expand_env("${NOPE_VAR}")
    check("литерал ${...} не протекает в окружение", "${" not in got, got)

    # --- 5. обычные значения не трогаются ---
    got, missing = modules._expand_env("off")
    check("значение без ссылок не меняется", got == "off" and missing == [], got)

    # --- 6. словарь целиком ---
    os.environ["T1"] = "one"
    os.environ.pop("T2", None)
    env, missing = modules.expand_env_map({"FIRST": "${T1}", "SECOND": "${T2}", "PLAIN": "x"})
    check("словарь: подстановка", env["FIRST"] == "one", env["FIRST"])
    check("словарь: незаданная пустая", env["SECOND"] == "", repr(env["SECOND"]))
    check("словарь: список незаданных", missing == ["T2"], str(missing))
    check("словарь: обычное значение цело", env["PLAIN"] == "x", env["PLAIN"])

    # --- 7. сквозная проверка через launch_spec ---
    repo = TMP / "mod"
    repo.mkdir()
    (repo / "bot.py").write_text("print('hi')\n", encoding="utf-8")
    (repo / "module.yaml").write_text(
        "name: Mod\n"
        "entry: bot.py\n"
        "env:\n"
        "  DISCORD_TOKEN_MAIN: \"${DISCORD_TOKEN_MAIN}\"\n"
        "  OZERNIK_HEALTH_PORT: \"off\"\n",
        encoding="utf-8",
    )

    for args in (["init", "-q", "-b", "main"], ["add", "."],
                 ["-c", "user.email=t@e.st", "-c", "user.name=T", "commit", "-q", "-m", "i"]):
        subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True)

    CONF.write_text(f"modules:\n  - repo: {repo.as_uri()}\n", encoding="utf-8")

    from core import config
    config._cache["stamp"] = None
    spec = config.module_specs()[0]
    modules.sync(spec)

    # case A: переменная задана
    os.environ["DISCORD_TOKEN_MAIN"] = "real-token-123"
    launch = modules.launch_spec(spec)
    check("launch_spec подставляет токен",
          launch["env"]["DISCORD_TOKEN_MAIN"] == "real-token-123",
          launch["env"]["DISCORD_TOKEN_MAIN"])
    check("литерала ${...} в env нет",
          "${" not in str(launch["env"]), str(launch["env"]))
    check("незаданных нет", launch["missing_env"] == [], str(launch["missing_env"]))
    check("обычное значение сохранено", launch["env"]["OZERNIK_HEALTH_PORT"] == "off")

    # case B: переменная не задана
    os.environ.pop("DISCORD_TOKEN_MAIN", None)
    launch = modules.launch_spec(spec)
    check("незаданная → пусто в env",
          launch["env"]["DISCORD_TOKEN_MAIN"] == "", repr(launch["env"]["DISCORD_TOKEN_MAIN"]))
    check("незаданная видна в missing_env",
          launch["missing_env"] == ["DISCORD_TOKEN_MAIN"], str(launch["missing_env"]))

finally:
    os.environ.pop("DEMO_TOKEN", None)
    os.environ.pop("A_VAR", None)
    os.environ.pop("B_VAR", None)
    os.environ.pop("DISCORD_TOKEN_MAIN", None)
    shutil.rmtree(TMP, ignore_errors=True)

print()
if failures:
    print(f"ПРОВАЛЕНО: {len(failures)} — {', '.join(failures)}")
    sys.exit(1)
print("ВСЕ ПРОВЕРКИ ПРОЙДЕНЫ")
