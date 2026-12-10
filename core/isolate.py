"""
Загрузчик модуля с изолированными зависимостями.

Зачем нужен. Раннер ставит зависимости каждого модуля в отдельный каталог
через pip --target и передаёт его в PYTHONPATH. Но PYTHONPATH стоит ПОСЛЕ
site-packages, поэтому при совпадении имён побеждает системный пакет:
модуль получал flask из системы и werkzeug из своего каталога, версии не
сходились, импорт падал с ImportError.

Что делает загрузчик:

  1. читает каталог зависимостей модуля из PANEL_DEPS_DIR;
  2. ставит его ПЕРВЫМ в sys.path — раньше site-packages и стандартной
     библиотеки;
  3. убирает из sys.path каталоги пакетов, которые есть в deps модуля,
     чтобы чужие копии не подмешивались;
  4. запускает точку входа модуля как __main__.

Так модуль видит свои пакеты и только их, а панель сохраняет свои версии.

Запуск (делает менеджер, вручную не нужно):

    python core/isolate.py <путь к точке входа модуля>
"""

from __future__ import annotations

import os
import runpy
import sys
from pathlib import Path


def _top_level_names(directory: Path) -> set[str]:
    """Имена пакетов и модулей верхнего уровня в каталоге deps."""
    names: set[str] = set()
    try:
        entries = list(directory.iterdir())
    except OSError:
        return names

    for entry in entries:
        name = entry.name
        if name.startswith((".", "_")):
            continue
        if name.endswith((".dist-info", ".egg-info", ".pth", ".so", ".pyd", ".pyc")):
            continue
        if name == "__pycache__":
            continue
        if entry.is_dir():
            names.add(name)
        elif name.endswith(".py"):
            names.add(name[:-3])
    return names


def isolate(deps_dir: str, entry_path: str) -> int:
    """Готовит sys.path и запускает точку входа модуля."""
    deps = Path(deps_dir).resolve()
    entry = Path(entry_path).resolve()

    if not deps.is_dir():
        print(f"[isolate] каталог зависимостей не найден: {deps}", flush=True)
    if not entry.is_file():
        print(f"[isolate] точка входа не найдена: {entry}", flush=True)
        return 1

    own = _top_level_names(deps)

    # Каталоги чужих копий тех же пакетов убираем: иначе они перекроют
    # версии модуля, если окажутся в sys.path раньше.
    cleaned: list[str] = []
    for item in sys.path:
        if not item:
            cleaned.append(item)
            continue
        try:
            path = Path(item)
            name = path.name
        except (OSError, ValueError):
            cleaned.append(item)
            continue

        # Оставляем каталог, если в нём нет наших пакетов.
        if path.is_dir() and name in own:
            continue
        cleaned.append(item)

    sys.path[:] = cleaned

    # Каталог зависимостей — первым, после него папка самого модуля,
    # чтобы модуль мог импортировать свои модули рядом с точкой входа.
    sys.path.insert(0, str(entry.parent))
    sys.path.insert(0, str(deps))

    # Точка входа должна ощущать себя запущенной напрямую.
    sys.argv = [str(entry)] + sys.argv[1:]

    try:
        runpy.run_path(str(entry), run_name="__main__")
    except SystemExit as e:
        code = e.code
        return code if isinstance(code, int) else 0

    return 0


def main() -> int:
    if len(sys.argv) < 2:
        print(
            "использование: python core/isolate.py <точка входа модуля>",
            file=sys.stderr,
        )
        return 2

    entry_path = sys.argv[1]
    deps_dir = (os.getenv("PANEL_DEPS_DIR") or "").strip()

    if not deps_dir:
        # Загрузчик вызван без зависимостей: просто запускаем модуль.
        return isolate(str(Path(entry_path).parent), entry_path)

    return isolate(deps_dir, entry_path)


if __name__ == "__main__":
    sys.exit(main())
