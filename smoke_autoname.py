"""Проверка: из одной ссылки repo выводятся ключ, имя и описание из README."""

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
TMP = Path(tempfile.mkdtemp(prefix="autoname-"))
CONF = TMP / "conf.yaml"
MODULES = TMP / "modules"

failures = []


def check(name, ok, detail=""):
    print(f"[{'ok  ' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))
    if not ok:
        failures.append(name)


def git(args, cwd):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)


def make_repo(dirname, readme=None, manifest=None):
    repo = TMP / dirname
    repo.mkdir()
    (repo / "bot.py").write_text("print('hi')\n", encoding="utf-8")
    if manifest:
        (repo / "module.yaml").write_text(manifest, encoding="utf-8")
    if readme is not None:
        (repo / "README.md").write_text(readme, encoding="utf-8")
    git(["init", "-q", "-b", "main"], repo)
    git(["config", "user.email", "t@e.st"], repo)
    git(["config", "user.name", "T"], repo)
    git(["add", "."], repo)
    git(["commit", "-q", "-m", "init"], repo)
    return repo


# 1. Только ссылка: имя из репозитория, описание из README с бейджами.
repo1 = make_repo(
    "weather-bot",
    readme=(
        "# Weather Bot\n"
        "\n"
        "[![Build](https://img.shields.io/badge/build-passing-green)](https://x)\n"
        "![logo](logo.png)\n"
        "\n"
        "Бот, который присылает прогноз погоды в чат.\n"
        "Поддерживает несколько городов.\n"
        "\n"
        "## Установка\n"
        "pip install -r requirements.txt\n"
    ),
    manifest="name: Weather Bot\nentry: bot.py\n",
)

# 2. README без бейджей, описание = первый абзац после заголовка.
repo2 = make_repo(
    "task-runner",
    readme="# Task Runner\n\nОчередь задач с ретраями и метриками.\n",
    manifest="entry: bot.py\n",
)

# 3. README нет — описание пустое, имя из ссылки.
repo3 = make_repo("plain-module", readme=None, manifest="entry: bot.py\n")

# 4. Явные name/description в conf.yaml важнее всего.
repo4 = make_repo(
    "custom-name-repo",
    readme="# X\n\nИз README, не должно попасть.\n",
    manifest="name: Manifest Name\nentry: bot.py\n",
)

CONF.write_text(
    "modules:\n"
    f"  - repo: {repo1.as_uri()}\n"
    f"  - repo: {repo2.as_uri()}\n"
    f"  - repo: {repo3.as_uri()}\n"
    f"  - repo: {repo4.as_uri()}\n"
    f"    name: Явное имя\n"
    f"    description: Явное описание\n",
    encoding="utf-8",
)

os.environ["BOT_CONF_FILE"] = str(CONF)
os.environ["BOT_MODULES_DIR"] = str(MODULES)
os.environ.pop("MODULES_ENABLED", None)

sys.path.insert(0, str(ROOT))
from core import config, modules

try:
    specs = config.module_specs()
    check("объявлено 4 модуля без единого key", len(specs) == 4, str(len(specs)))

    keys = [s.key for s in specs]
    check("ключи выведены из имён репозиториев",
          keys == ["weather-bot", "task-runner", "plain-module", "custom-name-repo"], str(keys))

    for spec in specs:
        modules.sync(spec)

    # --- имя и описание ---
    launch1 = modules.launch_spec(specs[0])
    check("имя из репозитория", launch1["name"] == "Weather Bot", launch1["name"])
    check("описание из README без бейджей и картинок",
          launch1["description"] == "Бот, который присылает прогноз погоды в чат. Поддерживает несколько городов.",
          launch1["description"])

    launch2 = modules.launch_spec(specs[1])
    check("описание из README (короткий случай)",
          launch2["description"] == "Очередь задач с ретраями и метриками.", launch2["description"])

    launch3 = modules.launch_spec(specs[2])
    check("без README описание пустое", launch3["description"] == "", repr(launch3["description"]))
    check("без README имя из ссылки plain module", launch3["name"] == "Plain Module", launch3["name"])

    launch4 = modules.launch_spec(specs[3])
    check("явное имя важнее манифеста и README", launch4["name"] == "Явное имя", launch4["name"])
    check("явное описание важнее README", launch4["description"] == "Явное описание", launch4["description"])

    # --- усечение длинного описания ---
    long_repo = make_repo(
        "long-desc",
        readme="# Long\n\n" + ("Очень длинное предложение про модуль. " * 20) + "\n",
        manifest="entry: bot.py\n",
    )
    CONF.write_text(f"modules:\n  - repo: {long_repo.as_uri()}\n", encoding="utf-8")
    config._cache["stamp"] = None
    spec_long = config.module_specs()[0]
    modules.sync(spec_long)
    desc = modules.launch_spec(spec_long)["description"]
    check("длинное описание усечено", len(desc) <= modules.DESCRIPTION_LIMIT + 1, f"длина {len(desc)}")
    check("усечение по границе предложения", desc.endswith(".") or desc.endswith("…"), desc[-40:])

finally:
    shutil.rmtree(TMP, ignore_errors=True)

print()
if failures:
    print(f"ПРОВАЛЕНО: {len(failures)} — {', '.join(failures)}")
    sys.exit(1)
print("ВСЕ ПРОВЕРКИ ПРОЙДЕНЫ")
