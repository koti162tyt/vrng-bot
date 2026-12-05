"""Сквозная проверка реестра модулей на временном git-репозитории."""

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
TMP = Path(tempfile.mkdtemp(prefix="runner-smoke-"))
MODULE_REPO = TMP / "demo-module"
MODULES_DIR = TMP / "modules"
CONF = TMP / "conf.yaml"

failures = []


def check(name, condition, detail=""):
    status = "ok  " if condition else "FAIL"
    print(f"[{status}] {name}" + (f" — {detail}" if detail and not condition else ""))
    if not condition:
        failures.append(name)


def git(args, cwd):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)


# --- готовим репозиторий-модуль ---
MODULE_REPO.mkdir()
(MODULE_REPO / "bot.py").write_text("print('demo bot')\n", encoding="utf-8")
(MODULE_REPO / "module.yaml").write_text(
    "name: Demo bot\n"
    "description: Минимальный модуль для теста\n"
    "entry: bot.py\n"
    "working_dir: .\n"
    "env:\n"
    "  DEMO_MODE: '1'\n",
    encoding="utf-8",
)
git(["init", "-q", "-b", "main"], MODULE_REPO)
git(["config", "user.email", "test@example.com"], MODULE_REPO)
git(["config", "user.name", "Test"], MODULE_REPO)
git(["add", "."], MODULE_REPO)
git(["commit", "-q", "-m", "init"], MODULE_REPO)

CONF.write_text(
    f"modules:\n"
    f"  - key: demo\n"
    f"    repo: {MODULE_REPO.as_uri()}\n"
    f"    name: Demo boot\n",
    encoding="utf-8",
)

os.environ["BOT_CONF_FILE"] = str(CONF)
os.environ["BOT_MODULES_DIR"] = str(MODULES_DIR)

# импорт после установки env, чтобы пути подхватились
sys.path.insert(0, str(ROOT))
from core import config, modules

try:
    # --- 1. объявление ---
    specs = config.module_specs()
    check("module_specs читает conf", len(specs) == 1 and specs[0].key == "demo")
    spec = specs[0]

    # --- 2. клон ---
    report = modules.sync(spec)
    check("sync клонирует модуль", report["action"] == "cloned", str(report))
    check("папка модуля создана", (MODULES_DIR / "demo" / "bot.py").is_file())
    saved_dir = os.environ.pop("BOT_MODULES_DIR", None)
    try:
        check("по умолчанию modules/ внутри проекта",
              config._modules_dir() == (ROOT / "modules").resolve(), str(config._modules_dir()))
    finally:
        if saved_dir is not None:
            os.environ["BOT_MODULES_DIR"] = saved_dir
    check("modules/ исключён из git",
          "modules/" in (ROOT / ".gitignore").read_text(encoding="utf-8"))

    # --- 3. точка входа и запуск ---
    launch = modules.launch_spec(spec)
    check("entry найден", launch["entry"].endswith("bot.py"), launch["entry"])
    check("подпись из conf.yaml", launch["name"] == "Demo boot", launch["name"])
    check("workdir внутри модуля", launch["workdir"] == str((MODULES_DIR / "demo").resolve()))
    check("env из манифеста", launch["env"].get("DEMO_MODE") == "1")
    check("PYTHONPATH с корнем раннера", str(ROOT) in launch["env"]["PYTHONPATH"])

    # --- 4. повторная синхронизация (обновление) ---
    (MODULE_REPO / "extra.py").write_text("X = 1\n", encoding="utf-8")
    git(["add", "."], MODULE_REPO)
    git(["commit", "-q", "-m", "update"], MODULE_REPO)
    report = modules.sync(spec)
    check("sync обновляет модуль", report["action"] == "updated", str(report))
    check("новый файл появился", (MODULES_DIR / "demo" / "extra.py").is_file())

    # --- 5. объявленные модули ---
    check("resolve_all возвращает все", [s.key for s in modules.resolve_all()] == ["demo"])
    check("enabled по умолчанию включён", config.enabled_specs()[0].key == "demo")
    config.save_enabled([])
    check("save_enabled выключает модуль", config.enabled_specs() == [])
    config.save_enabled(["demo"])
    check("save_enabled включает модуль", [s.key for s in config.enabled_specs()] == ["demo"])

    # --- 6. защита от выхода за папку модуля ---
    (MODULES_DIR / "demo" / "module.yaml").write_text("entry: ../escape.py\n", encoding="utf-8")
    try:
        modules.find_entry(spec)
        check("entry вне папки отклонён", False)
    except modules.ModuleError as e:
        check("entry вне папки отклонён", "за пределы" in str(e), str(e))

    (MODULES_DIR / "demo" / "module.yaml").write_text("entry: nope.py\n", encoding="utf-8")
    try:
        modules.find_entry(spec)
        check("отсутствующий entry отклонён", False)
    except modules.ModuleError as e:
        check("отсутствующий entry отклонён", "не найден" in str(e), str(e))

    (MODULES_DIR / "demo" / "module.yaml").write_text("entry: bot.py\n", encoding="utf-8")

    # --- 7. небезопасные ссылки ---
    check("ссылка с дефисом отклонена", not modules.repo_url_is_safe("--upload-pack=evil"))
    check("обычный https принят", modules.repo_url_is_safe("https://github.com/u/r.git"))
    check("git@ принят", modules.repo_url_is_safe("git@github.com:u/r.git"))

    # --- 7b. нормализация ссылки из адресной строки браузера ---
    url_cases = {
        "https://github.com/u/r.git": "https://github.com/u/r.git",
        "https://github.com/u/r": "https://github.com/u/r.git",
        "https://github.com/u/r/": "https://github.com/u/r.git",
        "https://github.com/u/r/tree/main": "https://github.com/u/r.git",
        "https://github.com/u/r/blob/main/bot.py": "https://github.com/u/r.git",
        "https://github.com/u/r/commits/main": "https://github.com/u/r.git",
        "git@github.com:u/r.git": "git@github.com:u/r.git",
        "ssh://git@host/u/r.git": "ssh://git@host/u/r.git",
    }
    for raw, expected in url_cases.items():
        got = modules.normalize_repo_url(raw)
        check(f"нормализация {raw}", got == expected, f"получено {got}")

    # --- 8. ошибки конфига ---
    CONF.write_text("modules:\n  - key: Bad Key!\n    repo: https://x/y.git\n", encoding="utf-8")
    try:
        config.module_specs()
        check("недопустимый key отклонён", False)
    except config.ConfigError as e:
        check("недопустимый key отклонён", "недопустим" in str(e), str(e))

    CONF.write_text(
        "modules:\n  - key: demo\n    repo: https://x/y.git\n  - key: demo\n    repo: https://x/z.git\n",
        encoding="utf-8",
    )
    try:
        config.module_specs()
        check("дубль ключа отклонён", False)
    except config.ConfigError as e:
        check("дубль ключа отклонён", "уже занят" in str(e), str(e))

    CONF.write_text("modules:\n  - key: demo\n    repo: https://x/y.git\n    path: /tmp/x\n", encoding="utf-8")
    try:
        config.module_specs()
        check("repo+path отклонены", False)
    except config.ConfigError as e:
        check("repo+path отклонены", "взаимоисключающие" in str(e), str(e))

    # --- 9. сироты ---
    CONF.write_text(f"modules:\n  - key: demo\n    repo: {MODULE_REPO.as_uri()}\n", encoding="utf-8")
    (MODULES_DIR / "leftover").mkdir()
    check("сироты находятся", modules.orphans() == ["leftover"], str(modules.orphans()))

finally:
    shutil.rmtree(TMP, ignore_errors=True)

print()
if failures:
    print(f"ПРОВАЛЕНО: {len(failures)} — {', '.join(failures)}")
    sys.exit(1)
print("ВСЕ ПРОВЕРКИ ПРОЙДЕНЫ")
