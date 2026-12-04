"""
Пакет раннера: конфиг, реестр модулей и менеджер процессов.

Панель (main.py) работает только через эти модули.
"""

from . import config, manager, modules

__all__ = ["config", "manager", "modules"]
