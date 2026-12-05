"""Проверки объявления env самим модулем."""

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
TMP = Path(tempfile.mkdtemp(prefix="envdecl-"))
CONF = TMP / "conf.yaml"
MODULES = TMP / "modules"

os.environ["BOT_CONF_FILE"] = str(CONF)
os.environ["BOT_MODULES_DIR"] = str(MODULES)
os.environ.pop("MODULES_ENABLED", None)

failures = []


def check(name, ok, detail=""):
    print(f"[{'ok  ' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))
    if not ok:
        failures.append(name)


sys.path.insert(0, str(ROOT))
from core import config, modules


class FakeSpec:
    def __init__(self, env=None):
        self.key = "fake"
        self.env = env or {}


try:
    # ---------- 1. приоритеты ----------
    os.environ["REQ_TOKEN"] = "REQ-123"
    os.environ["REF_VAR"] = "ref-value"
    manifest = {
        "env": {
            "REQ_TOKEN": {"required": True, "description": "токен бота"},
            "OPT": {"default": "fallback"},
            "PLAIN": "off",
            "REF": "${REF_VAR}",
            "NEEDED_MIN": {"required": True},
        }
    }
    env, missing, req_missing = modules._build_env(FakeSpec(), manifest)

    check("обязательная переменная взята из окружения",
          env.get("REQ_TOKEN") == "REQ-123", env.get("REQ_TOKEN"))
    check("default подставлен", env.get("OPT") == "fallback", env.get("OPT"))
    check("простое значение как есть", env.get("PLAIN") == "off", env.get("PLAIN"))
    check("ссылка подставлена", env.get("REF") == "ref-value", env.get("REF"))
    check("отсутствующая обязательная в списке",
          req_missing == ["NEEDED_MIN"], str(req_missing))
    check("отсутствующая обязательная не попала в env",
          "NEEDED_MIN" not in env, str(env))

    # ---------- 2. conf.yaml перекрывает манифест ----------
    env, missing, req_missing = modules._build_env(
        FakeSpec({"REQ_TOKEN": "from-conf"}), manifest
    )
    check("conf.yaml важнее окружения",
          env.get("REQ_TOKEN") == "from-conf", env.get("REQ_TOKEN"))
    check("после перекрытия обязательная закрыта",
          "NEEDED_MIN" in req_missing, str(req_missing))

    # ---------- 3. секреты не обязаны быть ----------
    manifest2 = {"env": {"OPTIONAL_SECRET": {"secret": True, "description": "если есть"}}}
    env, missing, req_missing = modules._build_env(FakeSpec(), manifest2)
    check("необязательная отсутствует — не ошибка", req_missing == [], str(req_missing))
    check("необязательная в missing для панели",
          missing == ["OPTIONAL_SECRET"], str(missing))

    # ---------- 4. отчёт для панели ----------
    report = modules.requirements_report(manifest, {"REQ_TOKEN": "x", "REF_VAR": "y"})
    names = {d["name"] for d in report["declared"]}
    check("отчёт перечисляет объявленные", names == {"REQ_TOKEN", "OPT", "PLAIN", "REF", "NEEDED_MIN"}, str(names))
    check("отчёт: чего не хватает", report["missing"] == ["NEEDED_MIN"], str(report["missing"]))
    check("отчёт: обязательные отсутствующие",
          report["required_missing"] == ["NEEDED_MIN"], str(report["required_missing"]))
    check("отчёт: найденные", "REQ_TOKEN" in report["found"], str(report["found"]))

    desc = {d["name"]: d for d in report["declared"]}
    check("отчёт содержит описание", desc["REQ_TOKEN"]["description"] == "токен бота")
    check("отчёт содержит признак обязательности", desc["REQ_TOKEN"]["required"] is True)
    check("отчёт: необязательная не обязательная", desc["OPT"]["required"] is False)

    # ---------- 5. сквозная проверка: модуль без обязательной не стартует ----------
    repo = TMP / "mod"
    repo.mkdir()
    (repo / "bot.py").write_text("print('hi')\n", encoding="utf-8")
    (repo / "module.yaml").write_text(
        "name: Mod\n"
        "entry: bot.py\n"
        "env:\n"
        "  MUST_HAVE:\n"
        "    required: true\n"
        "    description: \"токен\"\n"
        "  WITH_DEFAULT:\n"
        "    default: \"auto\"\n",
        encoding="utf-8",
    )
    for args in (["init", "-q", "-b", "main"], ["add", "."],
                 ["-c", "user.email=t@e.st", "-c", "user.name=T", "commit", "-q", "-m", "i"]):
        subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True)

    CONF.write_text(f"modules:\n  - repo: {repo.as_uri()}\n", encoding="utf-8")
    config._cache["stamp"] = None
    spec = config.module_specs()[0]
    modules.sync(spec)

    os.environ.pop("MUST_HAVE", None)
    try:
        modules.launch_spec(spec)
        check("без обязательной модуль не стартует", False)
    except modules.ModuleError as e:
        check("без обязательной модуль не стартует", "MUST_HAVE" in str(e), str(e))
        check("ошибка называет переменные", "требует переменные" in str(e), str(e))

    os.environ["MUST_HAVE"] = "present"
    launch = modules.launch_spec(spec)
    check("с обязательной стартует", launch["required_missing"] == [], str(launch["required_missing"]))
    check("значение дошло до env", launch["env"]["MUST_HAVE"] == "present", launch["env"]["MUST_HAVE"])
    check("default тоже в env", launch["env"]["WITH_DEFAULT"] == "auto", launch["env"]["WITH_DEFAULT"])

finally:
    for name in ("REQ_TOKEN", "REF_VAR", "MUST_HAVE"):
        os.environ.pop(name, None)
    shutil.rmtree(TMP, ignore_errors=True)

print()
if failures:
    print(f"ПРОВАЛЕНО: {len(failures)} — {', '.join(failures)}")
    sys.exit(1)
print("ВСЕ ПРОВЕРКИ ПРОЙДЕНЫ")
