"""
Реестр модулей: синхронизация git-репозиториев и запуск точки входа.

Модуль — это отдельный проект, объявленный в conf.yaml ссылкой на git.
Раннер не знает заранее, что внутри: он клонирует репозиторий в каталог
клонов (по умолчанию .modules рядом с репозиторием ядра) и запускает
точку входа отдельным процессом. В репозитории ядра клонов нет.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import yaml

from . import config

MANIFEST_NAME = "module.yaml"
GIT_TIMEOUT = 300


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
    url = spec.location
    if not repo_url_is_safe(url):
        raise ModuleError(
            f"{spec.key}: ссылка {url!r} отклонена — разрешены https, ssh, git@ и локальные пути"
        )
    return url


def module_dir(spec: config.ModuleSpec) -> Path:
    """Папка модуля: <каталог клонов>/<key> для git, либо указанный path."""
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
    # Модуль может импортировать core, даже когда его код лежит в другой папке.
    # PYTHONPATH задаём в UTF-8: иначе на Windows он не переживает перекодировку.
    env["PYTHONPATH"] = str(config.ROOT) + (
        os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else ""
    )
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


def resolve_active() -> config.ModuleSpec | None:
    """Активный модуль: active_module.txt > conf.yaml > первый объявленный."""
    specs = config.module_specs()
    if not specs:
        return None
    wanted = config.active_module_key()
    if wanted:
        for spec in specs:
            if spec.key == wanted:
                return spec
        raise ModuleError(
            f"активный модуль {wanted!r} не объявлен в conf.yaml "
            f"(есть: {', '.join(s.key for s in specs)})"
        )
    return specs[0]


def orphans() -> list[str]:
    """Папки в каталоге клонов, которых нет в conf.yaml — кандидаты на удаление."""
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
