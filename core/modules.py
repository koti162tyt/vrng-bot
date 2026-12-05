"""
Реестр модулей: синхронизация git-репозиториев и запуск точки входа.

Модуль — это отдельный проект, объявленный в conf.yaml ссылкой на git.
Раннер не знает заранее, что внутри: он клонирует репозиторий в каталог
modules/ внутри проекта и запускает точку входа отдельным процессом.
Каталог исключён из git, поэтому клоны не попадают в коммиты ядра.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import yaml

from . import config

MANIFEST_NAME = "module.yaml"
REQUIREMENTS_NAME = "requirements.txt"
DEPS_DIR_NAME = ".deps"          # сюда ставим зависимости модуля
GIT_TIMEOUT = 300
PIP_TIMEOUT = 600


class ModuleError(RuntimeError):
    """Модуль нельзя синхронизировать или запустить."""


def repo_url_is_safe(url: str) -> bool:
    """Ссылка не должна начинаться с '-' и не должна ломать аргументы git."""
    text = url.strip()
    if not text or text.startswith("-"):
        return False
    allowed = ("https://", "http://", "ssh://", "git://", "git@", "file://")
    if text.startswith(allowed):
        return True
    # Локальный путь к существующему репозиторию.
    return Path(text).exists()


# Хвосты, которые попадают при копировании адреса из браузера:
# .../repo/tree/main, .../repo/blob/main/x.py, .../repo/
_BROWSER_TAIL = ("/tree/", "/blob/", "/commits/", "/releases", "/issues", "/pulls")


def normalize_repo_url(url: str) -> str:
    """Приводит ссылку из адресной строки к виду, который понимает git.

    GitHub-страница репозитория открывается как https://github.com/u/r/tree/main —
    git clone по такой ссылке падает. Здесь хвост отрезается, лишние «/»
    убираются, а суффикс .git добавляется для http(s), если его нет.
    """
    text = (url or "").strip()
    if not text:
        return text

    # git@ и ssh:// оставляем как есть: там своя форма для git.
    if text.startswith(("git@", "ssh://", "git://", "file://")):
        return text

    for tail in _BROWSER_TAIL:
        index = text.find(tail)
        if index != -1:
            text = text[:index]
            break

    text = text.rstrip("/")

    if text.startswith(("http://", "https://")) and not text.endswith(".git"):
        text += ".git"

    return text


def _git(args: list[str], cwd: Path | None = None) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"     # никогда не ждать ввода пароля
    env["GCM_INTERACTIVE"] = "never"
    try:
        return subprocess.run(
            ["git", *args],
            cwd=str(cwd) if cwd else None,
            capture_output=True,
            text=True,
            timeout=GIT_TIMEOUT,
            env=env,
            check=False,
        )
    except FileNotFoundError as e:
        raise ModuleError("git не установлен в системе") from e
    except subprocess.TimeoutExpired as e:
        raise ModuleError(f"git не ответил за {GIT_TIMEOUT}s") from e


def _clone_url(spec: config.ModuleSpec) -> str:
    url = normalize_repo_url(spec.location)
    if not repo_url_is_safe(url):
        raise ModuleError(
            f"{spec.key}: ссылка {spec.location!r} отклонена — разрешены https, ssh, git@ и локальные пути"
        )
    return url


def module_dir(spec: config.ModuleSpec) -> Path:
    """Папка модуля: modules/<key> внутри проекта, либо указанный path."""
    if spec.path:
        return Path(spec.path).expanduser().resolve()
    return config.MODULES_DIR / spec.key


def sync(spec: config.ModuleSpec) -> dict:
    """Клонирует или обновляет модуль. Возвращает отчёт об операции."""
    dest = module_dir(spec)
    report: dict[str, Any] = {"key": spec.key, "dir": str(dest), "action": None, "error": None}

    if not spec.is_git:
        if not dest.is_dir():
            report["error"] = f"path не найден: {dest}"
        else:
            report["action"] = "path"
        return report

    url = _clone_url(spec)

    if not dest.exists():
        dest.parent.mkdir(parents=True, exist_ok=True)
        args = ["clone", "--depth", "1"]
        if spec.ref:
            args += ["--branch", spec.ref]
        args += [url, str(dest)]
        result = _git(args)
        if result.returncode != 0:
            shutil.rmtree(dest, ignore_errors=True)
            report["error"] = _git_error(result, f"не удалось клонировать {url}")
            return report
        report["action"] = "cloned"
        return report

    if not (dest / ".git").exists():
        report["error"] = (
            f"{dest} занята содержимым, которое не является git-репозиторием; "
            "убери папку или укажи другой key"
        )
        return report

    if not spec.sync:
        report["action"] = "skipped"
        return report

    fetch_args = ["fetch", "--depth", "1", "origin"]
    if spec.ref:
        fetch_args.append(spec.ref)
    fetched = _git(fetch_args, cwd=dest)
    if fetched.returncode != 0:
        report["error"] = _git_error(fetched, "не удалось получить обновления")
        return report

    reset = _git(["reset", "--hard", "FETCH_HEAD"], cwd=dest)
    if reset.returncode != 0:
        report["error"] = _git_error(reset, "не удалось переключиться на полученный коммит")
        return report

    report["action"] = "updated"
    return report


def _git_error(result: subprocess.CompletedProcess, prefix: str) -> str:
    detail = (result.stderr or result.stdout or "").strip()
    if detail:
        return f"{prefix}: {detail.splitlines()[-1]}"
    return f"{prefix} (код {result.returncode})"


# ============================================================
# ЗАВИСИМОСТИ МОДУЛЯ
# ============================================================
def deps_dir(spec: config.ModuleSpec) -> Path:
    """Каталог, куда ставятся зависимости модуля (не в общий site-packages)."""
    return config.DEPS_ROOT / spec.key


def requirements_path(spec: config.ModuleSpec) -> Path | None:
    """requirements.txt модуля: явно указанный в conf.yaml или в корне папки."""
    if spec.requirements:
        candidate = (module_dir(spec) / spec.requirements).resolve()
        root = module_dir(spec).resolve()
        if candidate != root and root not in candidate.parents:
            raise ModuleError(f"{spec.key}: requirements {spec.requirements!r} вне папки модуля")
        return candidate if candidate.is_file() else None

    default = module_dir(spec) / REQUIREMENTS_NAME
    return default if default.is_file() else None


def _pip(args: list[str]) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env["PIP_DISABLE_PIP_VERSION_CHECK"] = "1"
    env["PIP_NO_INPUT"] = "1"
    try:
        return subprocess.run(
            [sys.executable, "-m", "pip", *args],
            capture_output=True,
            text=True,
            timeout=PIP_TIMEOUT,
            env=env,
            check=False,
        )
    except subprocess.TimeoutExpired as e:
        raise ModuleError(f"pip не ответил за {PIP_TIMEOUT}s") from e


def install_deps(spec: config.ModuleSpec, force: bool = False) -> dict:
    """Ставит зависимости модуля в его собственный каталог.

    На free Render диск эфемерный, поэтому после клона зависимости надо
    поставить заново. Изоляция по каталогу (--target) не даёт модулям
    перетирать пакеты друг друга и зависимости самого раннера.
    """
    report: dict[str, Any] = {"key": spec.key, "action": None, "error": None, "packages": 0}

    try:
        req = requirements_path(spec)
    except ModuleError as e:
        report["error"] = str(e)
        return report

    if req is None:
        report["action"] = "none"
        return report

    target = deps_dir(spec)
    marker = target / ".installed"
    stamp = _stamp_of(req)
    if not force and marker.is_file():
        try:
            if marker.read_text(encoding="utf-8").strip() == stamp:
                report["action"] = "cached"
                return report
        except OSError:
            pass

    target.mkdir(parents=True, exist_ok=True)
    result = _pip(["install", "--upgrade", "--target", str(target), "-r", str(req)])
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        report["error"] = "pip install не удался: " + (detail.splitlines()[-1] if detail else str(result.returncode))
        return report

    try:
        marker.write_text(stamp, encoding="utf-8")
    except OSError:
        pass

    report["action"] = "installed"
    return report


def _stamp_of(path: Path) -> str:
    try:
        st = path.stat()
        return f"{st.st_mtime_ns}:{st.st_size}"
    except OSError:
        return "0:0"


def deps_pythonpath(spec: config.ModuleSpec) -> str | None:
    """PYTHONPATH для запуска модуля с его собственными зависимостями."""
    target = deps_dir(spec)
    return str(target) if target.is_dir() else None


def read_manifest(directory: Path) -> dict:
    path = directory / MANIFEST_NAME
    try:
        with path.open("r", encoding="utf-8") as f:
            data = yaml.safe_load(f)
    except FileNotFoundError:
        return {}
    except yaml.YAMLError as e:
        raise ModuleError(f"{path.name}: некорректный YAML — {e}") from e
    return data if isinstance(data, dict) else {}


def _entry_from_manifest(manifest: dict) -> str | None:
    for field in ("entry", "main", "script"):
        value = manifest.get(field)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def find_entry(spec: config.ModuleSpec) -> tuple[str, dict]:
    """Точка входа из conf.yaml, иначе из module.yaml. Проверяет границы папки."""
    directory = module_dir(spec)
    if not directory.is_dir():
        raise ModuleError(f"{spec.key}: папка модуля не найдена — {directory}")

    manifest = read_manifest(directory)
    entry = spec.entry or _entry_from_manifest(manifest)
    if not entry:
        raise ModuleError(
            f"{spec.key}: не задана точка входа. Укажи modules[].entry в conf.yaml "
            f"или положи {MANIFEST_NAME} с полем entry в корень репозитория"
        )

    target = (directory / entry).resolve()
    root = directory.resolve()
    if target != root and root not in target.parents:
        raise ModuleError(f"{spec.key}: entry {entry!r} выходит за пределы папки модуля")
    if not target.is_file():
        raise ModuleError(f"{spec.key}: entry {entry!r} не найден в {directory}")
    return str(target), manifest


def launch_spec(spec: config.ModuleSpec) -> dict:
    """Всё, что нужно супервизору: файл, рабочий каталог, подпись, env."""
    entry_path, manifest = find_entry(spec)
    directory = module_dir(spec)

    workdir = directory
    manifest_workdir = manifest.get("working_dir")
    if isinstance(manifest_workdir, str) and manifest_workdir.strip():
        candidate = (directory / manifest_workdir.strip()).resolve()
        root = directory.resolve()
        if candidate == root or root in candidate.parents:
            workdir = candidate

    name = spec.name
    if not name:
        value = manifest.get("name")
        name = value.strip() if isinstance(value, str) and value.strip() else spec.key

    description = spec.description
    if not description:
        value = manifest.get("description")
        description = value.strip() if isinstance(value, str) and value.strip() else ""

    env = {str(k): str(v) for k, v in (manifest.get("env") or {}).items()} \
        if isinstance(manifest.get("env"), dict) else {}
    env.update(spec.env)

    # Порядок в PYTHONPATH: сначала собственные зависимости модуля, затем
    # корень раннера (там core), затем унаследованное окружение.
    paths = []
    deps = deps_pythonpath(spec)
    if deps:
        paths.append(deps)
    paths.append(str(config.ROOT))
    if env.get("PYTHONPATH"):
        paths.append(env["PYTHONPATH"])
    env["PYTHONPATH"] = os.pathsep.join(paths)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"

    return {
        "key": spec.key,
        "entry": entry_path,
        "workdir": str(workdir),
        "name": name,
        "description": description,
        "env": env,
    }


def resolve_all() -> list[config.ModuleSpec]:
    """Все объявленные модули. Каждый работает независимо и параллельно."""
    return config.module_specs()


def orphans() -> list[str]:
    """Папки в modules/, которых нет в conf.yaml — кандидаты на удаление."""
    declared = {spec.key for spec in config.module_specs()}
    root = config.MODULES_DIR
    if not root.is_dir():
        return []
    result = []
    for child in sorted(root.iterdir()):
        if not child.is_dir() or child.name.startswith("."):
            continue
        if child.name not in declared:
            result.append(child.name)
    return result
