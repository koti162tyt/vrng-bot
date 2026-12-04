"""
Панель раннера. Одна страница / со статусом сервиса и управлением.

Модули объявляются ТОЛЬКО в conf.yaml (git-ссылки). Панель их не добавляет:
она синхронизирует объявленные репозитории, показывает состояние и
переключает активный модуль.

Активный модуль: active_module.txt > conf.yaml > первый объявленный.
Роли панели — env ADMIN_TOKEN_OWNER / ADMIN_TOKEN_ADMIN / ADMIN_TOKEN_JUNIOR.
"""

import html as html_escape
import os
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import yaml
from flask import Flask, Response, jsonify, request

from core import config as core_config
from core import modules as core_modules

from status_registry import (
    append_log,
    mark_clean_exit,
    mark_crashed,
    mark_permanently_failed,
    mark_started,
    reset as registry_reset,
    snapshot,
    update_service_override,
)
from status_assets import STATUS_CSS, STATUS_HTML_TEMPLATE, STATUS_JS

try:
    from waitress import serve as waitress_serve
except ImportError:
    waitress_serve = None


# ============================================================
# НАСТРОЙКИ
# ============================================================
CONF_FILE = core_config.CONF_FILE
PROMPT_FILE = core_config.ROOT / "system_prompt.txt"
RUNTIME_MODULE_FILE = core_config.ROOT / "active_module.txt"

SERVER = core_config.server_config()
PORT = SERVER["port"]
HOST = SERVER["host"]
SELF_URL = SERVER["self_url"]
PING_INTERVAL = SERVER["self_ping_seconds"]

SUPERVISOR = core_config.supervisor_config()
SUPERVISOR_DELAY = SUPERVISOR["delay"]
MAX_RESTARTS = SUPERVISOR["max_restarts"]
RESTART_RESET_AFTER = SUPERVISOR["reset_after"]

BOT_INDEX = 0

# Кириллица в логах не должна зависеть от кодовой страницы консоли.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

app = Flask(__name__)

_state_lock = threading.Lock()
current_proc = None
_stop = threading.Event()
_supervisor_lock = threading.Lock()

_sync_lock = threading.Lock()
_sync_state = {
    "running": False,
    "started": None,
    "finished": None,
    "seconds": None,
    "results": [],
    "error": None,
}


# ============================================================
# РОЛИ И ПРАВА (из env)
# ============================================================
ROLE_PERMISSIONS = {
    "owner": frozenset({"view", "prompt", "restart_bot", "restart_all", "sync"}),
    "admin": frozenset({"view", "prompt", "restart_bot", "sync"}),
    "junior": frozenset({"view"}),
}

ENV_TO_ROLE = {
    "ADMIN_TOKEN_OWNER": "owner",
    "ADMIN_TOKEN_ADMIN": "admin",
    "ADMIN_TOKEN_JUNIOR": "junior",
    "ADMIN_TOKEN": "owner",  # обратная совместимость со старой переменной
}


def _load_admins() -> dict:
    """{token: role}. Читает env на каждый вызов. Пустые пропускает."""
    result = {}
    for env_name, role in ENV_TO_ROLE.items():
        token = (os.getenv(env_name) or "").strip()
        if not token:
            continue
        if token in result:
            continue
        result[token] = role
    return result


def _get_role() -> str | None:
    token = request.cookies.get("admin_token") or request.args.get("token")
    if not token:
        return None
    return _load_admins().get(token)


def _has_perm(perm: str) -> bool:
    role = _get_role()
    if not role:
        return False
    return perm in ROLE_PERMISSIONS.get(role, frozenset())


# ============================================================
# UI-КОНФИГ ИЗ YAML
# ============================================================
UI_DEFAULTS = {
    "title": "Панель управления",
    "subtitle": "Статус сервиса и управление модулями",
    "theme": "dark",
    "accent_color": "#f63b3b",
    "sections": {
        "status": True,
        "controls": True,
        "module": True,
        "prompt": True,
        "footer": True,
    },
    "labels": {
        "controls_heading": "⚙️ Управление",
        "restart_bot": "🔄 Перезапустить модуль",
        "hard_restart": "☠️ Жёсткий рестарт",
        "module_heading": "🎛️ Модули",
        "module_sync": "🔄 Синхронизировать",
        "module_hint": "Список берётся из conf.yaml. Чтобы добавить модуль, впиши его git-ссылку в modules.",
        "prompt_heading": "📝 Системный промпт",
        "save_prompt": "💾 Сохранить промпт",
        "prompt_hint": "Файл: system_prompt.txt. Изменения применяются со следующего сообщения.",
        "login_heading": "🧹 Панель управления",
        "login_hint": "Введи токен доступа",
        "login_button": "Войти",
    },
    "footer": {
        "copyright": "",
        "links": [],
    },
}


def _load_ui() -> dict:
    """Читает conf.yaml на каждый вызов. Битый/отсутствующий — дефолты."""
    ui = {
        "sections": dict(UI_DEFAULTS["sections"]),
        "labels": dict(UI_DEFAULTS["labels"]),
        "footer": {
            "copyright": UI_DEFAULTS["footer"]["copyright"],
            "links": list(UI_DEFAULTS["footer"]["links"]),
        },
    }
    for k in ("title", "subtitle", "theme", "accent_color"):
        ui[k] = UI_DEFAULTS[k]

    try:
        with CONF_FILE.open("r", encoding="utf-8") as f:
            cfg = yaml.safe_load(f) or {}
    except (FileNotFoundError, yaml.YAMLError) as e:
        print(f"[ui] conf.yaml не прочитан: {e} — беру дефолты", flush=True)
        return ui

    src = cfg.get("ui") or {}
    if not isinstance(src, dict):
        return ui

    for key in ("title", "subtitle", "theme", "accent_color"):
        if isinstance(src.get(key), str):
            ui[key] = src[key]

    if isinstance(src.get("sections"), dict):
        for k, v in src["sections"].items():
            if isinstance(v, bool):
                ui["sections"][k] = v

    if isinstance(src.get("labels"), dict):
        for k, v in src["labels"].items():
            if isinstance(v, str):
                ui["labels"][k] = v

    if isinstance(src.get("footer"), dict):
        if isinstance(src["footer"].get("copyright"), str):
            ui["footer"]["copyright"] = src["footer"]["copyright"]
        if isinstance(src["footer"].get("links"), list):
            ui["footer"]["links"] = [
                lk for lk in src["footer"]["links"]
                if isinstance(lk, dict) and lk.get("label") and lk.get("url")
            ]

    return ui


def _hex_shift(hex_color: str, delta: int) -> str:
    """Сдвигает hex на delta (может быть отрицательным). Для --primary-dark."""
    h = hex_color.lstrip("#")
    if len(h) != 6:
        return hex_color
    try:
        r, g, b = int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
    except ValueError:
        return hex_color
    r = max(0, min(255, r + delta))
    g = max(0, min(255, g + delta))
    b = max(0, min(255, b + delta))
    return f"#{r:02x}{g:02x}{b:02x}"


# ============================================================
# МОДУЛИ
# ============================================================
def _active_spec():
    try:
        return core_modules.resolve_active()
    except (core_config.ConfigError, core_modules.ModuleError) as e:
        print(f"[modules] активный модуль: {e}", flush=True)
        return None


def _module_rows() -> list[dict]:
    """Состояние каждого объявленного модуля для панели."""
    try:
        specs = core_config.module_specs()
    except core_config.ConfigError as e:
        return [{"error": str(e)}]

    active = None
    try:
        active = core_config.active_module_key()
    except core_config.ConfigError:
        pass

    rows = []
    for spec in specs:
        directory = core_modules.module_dir(spec)
        row = {
            "key": spec.key,
            "source": spec.location,
            "kind": "git" if spec.is_git else "path",
            "present": directory.is_dir(),
            "active": spec.key == active or (active is None and spec is specs[0]),
            "entry": None,
            "name": spec.name or spec.key,
            "error": None,
            "cloned": (directory / ".git").is_dir(),
        }
        if row["present"]:
            try:
                entry, manifest = core_modules.find_entry(spec)
                row["entry"] = Path(entry).name
                if not spec.name and isinstance(manifest.get("name"), str):
                    row["name"] = manifest["name"] or spec.key
            except core_modules.ModuleError as e:
                row["error"] = str(e)
        rows.append(row)
    return rows


# ============================================================
# SELF-PING
# ============================================================
def _self_ping():
    if not SELF_URL or PING_INTERVAL <= 0:
        print("[ping] RENDER_EXTERNAL_URL/SELF_URL не задан — self-ping выключен", flush=True)
        return

    url = SELF_URL.rstrip("/") + "/health"
    print(f"[ping] старт: {url} каждые {PING_INTERVAL}s", flush=True)

    while not _stop.is_set():
        if _stop.wait(timeout=PING_INTERVAL):
            return
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "runner-self-ping"})
            with urllib.request.urlopen(req, timeout=15) as resp:
                print(f"[ping] {url} → {resp.status}", flush=True)
        except urllib.error.HTTPError as e:
            print(f"[ping] {url} → HTTP {e.code}", flush=True)
        except Exception as e:
            print(f"[ping] {url} → ошибка: {e}", flush=True)


# ============================================================
# СУПЕРВИЗОР
# ============================================================
def _supervise():
    global current_proc

    if not _supervisor_lock.acquire(blocking=False):
        print("[supervisor] уже запущен, второй поток не стартую", flush=True)
        return

    try:
        spec = _active_spec()
        if spec is None:
            print("[supervisor] активного модуля нет — нечего запускать", flush=True)
            return

        # Первичная синхронизация объявленного модуля: клон или обновление.
        try:
            report = core_modules.sync(spec)
            if report.get("error"):
                print(f"[supervisor] синхронизация {spec.key}: {report['error']}", flush=True)
            elif report.get("action"):
                print(f"[supervisor] синхронизация {spec.key}: {report['action']}", flush=True)
        except core_modules.ModuleError as e:
            print(f"[supervisor] синхронизация {spec.key}: {e}", flush=True)

        try:
            launch = core_modules.launch_spec(spec)
        except core_modules.ModuleError as e:
            print(f"[supervisor] модуль не готов: {e}", flush=True)
            mark_permanently_failed(BOT_INDEX, None)
            return

        bot_file = launch["entry"]
        bot_name = launch["name"]

        restarts = 0
        started_at = None

        while not _stop.is_set():
            env = dict(os.environ)
            env.update(launch["env"])
            try:
                proc = subprocess.Popen(
                    [sys.executable, "-u", bot_file],
                    cwd=launch["workdir"],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    bufsize=1,
                    env=env,
                )
            except OSError as e:
                print(f"[supervisor] не смог запустить {bot_file}: {e}", flush=True)
                mark_permanently_failed(BOT_INDEX, 1)
                return

            with _state_lock:
                current_proc = proc
            started_at = time.monotonic()
            mark_started(BOT_INDEX)
            print(f"[supervisor] {bot_name} запущен (PID {proc.pid}) из {launch['workdir']}", flush=True)

            try:
                for line in iter(proc.stdout.readline, ""):
                    line = line.rstrip("\n")
                    print(f"[{bot_name}] {line}", flush=True)
                    append_log(BOT_INDEX, "stdout", line)
            except Exception as e:
                print(f"[supervisor] ошибка чтения stdout: {e}", flush=True)

            proc.wait()
            with _state_lock:
                current_proc = None

            if _stop.is_set():
                return

            code = proc.returncode
            uptime = time.monotonic() - (started_at or time.monotonic())

            if code == 0:
                print(f"[supervisor] {bot_name} завершился штатно", flush=True)
                mark_clean_exit(BOT_INDEX)
                return

            if uptime >= RESTART_RESET_AFTER and restarts > 0:
                print(f"[supervisor] uptime {uptime:.0f}s — сбрасываю счётчик", flush=True)
                restarts = 0

            if restarts >= MAX_RESTARTS:
                print(f"[supervisor] лимит рестартов ({MAX_RESTARTS})", flush=True)
                mark_permanently_failed(BOT_INDEX, code)
                return

            restarts += 1
            print(f"[supervisor] {bot_name} упал (код {code}), "
                  f"рестарт {restarts}/{MAX_RESTARTS}", flush=True)
            mark_crashed(BOT_INDEX, code, will_restart=True)

            if _stop.wait(timeout=SUPERVISOR_DELAY):
                return
    finally:
        _supervisor_lock.release()


def _restart_bot():
    with _state_lock:
        proc = current_proc
    if proc is not None:
        try:
            proc.terminate()
        except OSError:
            pass


# ============================================================
# HTML
# ============================================================
def _read_prompt() -> str:
    try:
        return PROMPT_FILE.read_text(encoding="utf-8")
    except FileNotFoundError:
        return ""


def _module_button(row: dict) -> str:
    active = row["active"]
    label = row["name"]
    key = row["key"]

    if active:
        style = ("background:var(--primary-color);color:white;border:none;"
                 "cursor:default;opacity:0.9;")
        onclick_attr = " disabled"
        suffix = " ✓"
    elif not row["present"]:
        style = ("background:var(--white);color:var(--gray);"
                 "border:1px solid var(--border-color);cursor:not-allowed;opacity:0.6;")
        onclick_attr = " disabled title=\"Модуль ещё не синхронизирован\""
        suffix = ""
    else:
        style = ("background:var(--white);color:var(--dark);"
                 "border:1px solid var(--border-color);cursor:pointer;")
        onclick_attr = (
            " onclick=\"if(confirm('Переключить на " + key +
            "? Процесс перезапустится.'))moduleSwitch('" + key + "')\""
        )
        suffix = ""

    return (
        '<button type="button"' + onclick_attr +
        ' style="padding:10px 20px;border-radius:8px;font-weight:600;' + style + '">' +
        html_escape.escape(label) + suffix + '</button>'
    )


def _module_table(rows: list[dict]) -> str:
    if not rows:
        return '<p style="color:var(--gray);font-size:0.9em;margin:0 0 12px;">В conf.yaml нет секции modules.</p>'
    if len(rows) == 1 and "key" not in rows[0] and rows[0].get("error"):
        return (
            '<p style="color:var(--danger-color);font-size:0.9em;margin:0 0 12px;">'
            + html_escape.escape(rows[0]["error"]) + "</p>"
        )

    tr = []
    for row in rows:
        state = []
        if row["active"]:
            state.append('<b style="color:var(--primary-color)">активен</b>')
        if not row["present"]:
            state.append("не синхронизирован")
        elif row["kind"] == "git":
            state.append("локальная копия есть")
        if row["error"]:
            state.append('<span style="color:var(--danger-color)">'
                         + html_escape.escape(row["error"]) + "</span>")

        tr.append(
            "<tr>"
            f'<td style="padding:8px 12px;border-bottom:1px solid var(--border-color);"><code>{html_escape.escape(row["key"])}</code></td>'
            f'<td style="padding:8px 12px;border-bottom:1px solid var(--border-color);font-size:0.88em;color:var(--gray);word-break:break-all;">{html_escape.escape(row["source"])}</td>'
            f'<td style="padding:8px 12px;border-bottom:1px solid var(--border-color);font-size:0.88em;">{", ".join(state) or "—"}</td>'
            "</tr>"
        )

    return (
        '<table style="width:100%;border-collapse:collapse;margin-bottom:16px;font-size:0.9em;">'
        '<thead><tr style="text-align:left;color:var(--gray);font-size:0.85em;">'
        '<th style="padding:8px 12px;">Ключ</th>'
        '<th style="padding:8px 12px;">Источник</th>'
        '<th style="padding:8px 12px;">Состояние</th>'
        "</tr></thead><tbody>" + "".join(tr) + "</tbody></table>"
    )


def _build_admin_html() -> str:
    ui = _load_ui()
    l = ui["labels"]
    sections = dict(ui["sections"])

    # Скрываем секции по правам текущей роли
    if not _has_perm("prompt"):
        sections["prompt"] = False
    if not _has_perm("restart_bot") and not _has_perm("restart_all"):
        sections["controls"] = False
    if not _has_perm("restart_all"):
        sections["module"] = False

    prompt_value = _read_prompt()
    prompt_escaped = (
        html_escape.escape(prompt_value)
        if prompt_value
        else "— пусто, модуль использует встроенный дефолт —"
    )

    active = _active_spec()
    active_key = active.key if active else "—"
    active_file = Path(active.entry or "").name if active else "—"

    role = _get_role() or "?"
    role_badge = f"""
      <div style="background:var(--light-secondary);padding:10px 16px;border-radius:8px;
                  margin-bottom:20px;font-size:0.9em;color:var(--gray);display:flex;
                  justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap;">
        <span>Роль: <b style="color:var(--primary-color)">{html_escape.escape(role)}</b>
              &nbsp;·&nbsp; Модуль: <b style="color:var(--primary-color)">{html_escape.escape(active_key)}</b>
              &nbsp;·&nbsp; Точка входа: <code>{html_escape.escape(active_file)}</code>
        </span>
        <button type="button"
                onclick="fetch('/logout',{{method:'POST'}}).then(()=>location.reload())"
                style="padding:6px 14px;border-radius:6px;border:none;background:var(--danger-color);color:white;cursor:pointer;font-weight:600;font-size:0.85em;">
          🚪 Выйти
        </button>
      </div>
    """

    parts = []
    if sections.get("controls"):
        parts.append(f"""
        <h2 style="font-size:1.5em;margin-bottom:20px;font-weight:700;">{html_escape.escape(l['controls_heading'])}</h2>
        <div style="display:flex;gap:10px;flex-wrap:wrap;margin-bottom:30px;">
          <button type="button" onclick="if(confirm('Перезапустить активный модуль?'))adminPost('/restart-bot')"
                  style="padding:10px 20px;border-radius:8px;border:none;background:var(--primary-color);color:white;cursor:pointer;font-weight:600;">
            {html_escape.escape(l['restart_bot'])}
          </button>
          <button type="button" onclick="if(confirm('Жёсткий рестарт? Процесс панели завершится, хостинг поднимет заново.'))adminPost('/restart-all')"
                  style="padding:10px 20px;border-radius:8px;border:none;background:var(--danger-color);color:white;cursor:pointer;font-weight:600;">
            {html_escape.escape(l['hard_restart'])}
          </button>
        </div>
        """)

    if sections.get("module"):
        rows = _module_rows()
        sync_button = ""
        if _has_perm("sync"):
            sync_button = f"""
          <button type="button" onclick="syncModules()"
                  style="padding:10px 20px;border-radius:8px;border:1px solid var(--border-color);background:var(--white);color:var(--dark);cursor:pointer;font-weight:600;">
            {html_escape.escape(l.get('module_sync', '🔄 Синхронизировать'))}
          </button>"""
        parts.append(f"""
        <h2 style="font-size:1.2em;margin:30px 0 12px;font-weight:700;">
          {html_escape.escape(l['module_heading'])}
        </h2>
        <div style="display:flex;gap:10px;flex-wrap:wrap;margin-bottom:14px;">
          {''.join(_module_button(row) for row in rows if 'key' in row)}{sync_button}
        </div>
        {_module_table(rows)}
        <p style="color:var(--gray);font-size:0.85em;margin-top:8px;">
          {html_escape.escape(l['module_hint'])}
        </p>
        """)

    if sections.get("prompt"):
        parts.append(f"""
        <h2 style="font-size:1.2em;margin-bottom:12px;font-weight:600;">{html_escape.escape(l['prompt_heading'])}</h2>
        <form method="POST" action="/prompt">
          <textarea name="prompt"
                    style="width:100%;min-height:260px;padding:16px;border:1px solid var(--border-color);border-radius:10px;background:var(--white);color:var(--dark);font-family:'SFMono-Regular',Consolas,monospace;font-size:0.9em;line-height:1.5;resize:vertical;">{prompt_escaped}</textarea>
          <div style="margin-top:12px;">
            <button type="submit"
                    style="padding:10px 20px;border-radius:8px;border:none;background:var(--primary-color);color:white;cursor:pointer;font-weight:600;">
              {html_escape.escape(l['save_prompt'])}
            </button>
          </div>
        </form>
        <p style="color:var(--gray);font-size:0.85em;margin-top:8px;">
          {html_escape.escape(l['prompt_hint'])}
        </p>
        """)

    admin_section = ""
    if parts or role_badge:
        admin_section = (
            '<section class="admin-section" '
            'style="margin-top:50px;padding-top:30px;border-top:2px solid var(--border-color);">'
            + role_badge
            + "".join(parts)
            + """<script>
async function adminPost(url){
  const r = await fetch(url, {method:"POST"});
  const j = await r.json().catch(()=>({}));
  alert(JSON.stringify(j));
}
async function syncModules(){
  const r = await fetch('/sync-modules', {method: 'POST'});
  const j = await r.json().catch(()=>({}));
  if (r.status === 409) { alert('Синхронизация уже идёт'); return; }
  if (!r.ok) { alert(JSON.stringify(j)); return; }
  const btn = event && event.target;
  if (btn) { btn.disabled = true; btn.textContent = '⏳ Синхронизация…'; }
  const wait = setInterval(async () => {
    const s = await fetch('/sync-status', {cache:'no-store'}).then(x=>x.json()).catch(()=>null);
    if (!s) return;
    if (!s.running) {
      clearInterval(wait);
      const errs = (s.results || []).filter(m => m.error);
      if (errs.length) alert('Ошибки синхронизации:\\n' + errs.map(e => e.key + ': ' + e.error).join('\\n'));
      location.reload();
    }
  }, 1500);
}
async function moduleSwitch(name){
  const r = await fetch('/switch-module', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({module: name})
  });
  const j = await r.json().catch(()=>({}));
  if (!r.ok) { alert(JSON.stringify(j)); return; }
  document.body.innerHTML = '<div style="padding:60px;text-align:center;font-family:sans-serif;color:var(--dark)">⏳ Переключение на ' + name + '… страница обновится автоматически</div>';
  const wait = setInterval(async () => {
    try {
      const h = await fetch('/health', {cache: 'no-store'});
      if (h.ok) { clearInterval(wait); location.reload(); }
    } catch (e) {}
  }, 2000);
}
</script>"""
            + "</section>"
        )

    html = STATUS_HTML_TEMPLATE

    accent = ui["accent_color"]
    accent_dark = _hex_shift(accent, -16)

    theme = ui["theme"] if ui["theme"] in ("dark", "light", "auto") else "dark"
    theme_attr = "" if theme == "auto" else f' data-theme="{theme}"'
    color_scheme = "light dark" if theme == "auto" else theme

    override_css = f":root {{ --primary-color: {accent}; --primary-dark: {accent_dark}; }}"

    html = html.replace(
        '<link rel="stylesheet" href="__STAYPRESENT_CSS_URL__" />',
        f"<style>{STATUS_CSS}</style><style>{override_css}</style>",
    )
    html = html.replace(
        '<script src="__STAYPRESENT_JS_URL__"></script>',
        f"<script>{STATUS_JS}</script>",
    )
    html = html.replace(
        '<link rel="icon" href="__STAYPRESENT_FAVICON_URL__" id="favicon">',
        '<link rel="icon" href="data:," id="favicon">',
    )

    html = html.replace("__STAYPRESENT_TITLE__", html_escape.escape(ui["title"]))
    html = html.replace("__STAYPRESENT_DESCRIPTION__", html_escape.escape(ui["subtitle"]))
    html = html.replace("__STAYPRESENT_COLOR_SCHEME__", color_scheme)
    html = html.replace("__STAYPRESENT_THEME_ATTR__", theme_attr)
    html = html.replace("__STAYPRESENT_OG_TAGS_BLOCK__", "")
    html = html.replace("__STAYPRESENT_FAVICON_SCRIPT__", "")

    if sections.get("footer"):
        copyright_text = (ui["footer"].get("copyright") or "").strip()
        copyright_block = f'<p>{html_escape.escape(copyright_text)}</p>' if copyright_text else ""
        links = ui["footer"].get("links") or []
        if links:
            link_html = " | ".join(
                f'<a href="{html_escape.escape(lk["url"], quote=True)}">'
                f'{html_escape.escape(lk["label"])}</a>'
                for lk in links
            )
            links_block = f'<div class="footer-links">{link_html}</div>'
        else:
            links_block = ""
    else:
        copyright_block = ""
        links_block = ""
        html = html.replace('<div class="powered-by">', '<div class="powered-by" hidden>')

    html = html.replace("__STAYPRESENT_COPYRIGHT_BLOCK__", copyright_block)
    html = html.replace("__STAYPRESENT_FOOTER_LINKS_BLOCK__", links_block)

    if not sections.get("status"):
        hide_css = (
            "<style>"
            "body > .container > header,"
            "body > .container > .status-summary,"
            "body > .container > .services,"
            "body > .container > .incidents,"
            "body > .container > .metrics"
            "{display:none !important;}"
            "</style>"
        )
        html = html.replace("</head>", hide_css + "</head>")

    if admin_section:
        html = html.replace("      <footer>", admin_section + "\n      <footer>", 1)

    return html


def _login_page(err: str = "") -> str:
    ui = _load_ui()
    l = ui["labels"]
    accent = ui["accent_color"]
    theme = ui["theme"] if ui["theme"] in ("dark", "light", "auto") else "dark"

    if theme == "light":
        bg, card, line, text, muted, input_bg = "#f8fafc", "#ffffff", "#e2e8f0", "#0f172a", "#64748b", "#f1f5f9"
    else:
        bg, card, line, text, muted, input_bg = "#0b1220", "#16202f", "#2d3b4e", "#e6edf3", "#94a3b8", "#0b1220"

    e = f'<p style="color:#f87171;margin:0 0 1rem">{html_escape.escape(err)}</p>' if err else ""

    return f"""<!DOCTYPE html><html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{html_escape.escape(ui['title'])}</title>
<style>
  body{{background:{bg};color:{text};font-family:-apple-system,sans-serif;
        display:flex;justify-content:center;align-items:center;min-height:100vh;margin:0;}}
  .box{{background:{card};padding:2rem;border-radius:12px;border:1px solid {line};width:360px;}}
  h1{{color:{accent};margin:0 0 0.5rem;font-size:1.4rem;}}
  p{{color:{muted};margin:0 0 1rem;font-size:.9rem;}}
  input{{width:100%;padding:10px 14px;margin:0 0 1rem;border:1px solid {line};border-radius:8px;
         background:{input_bg};color:{text};box-sizing:border-box;font-size:1rem;}}
  button{{width:100%;padding:10px;background:{accent};color:white;border:none;border-radius:8px;
          cursor:pointer;font-weight:600;font-size:1rem;}}
  button:hover{{opacity:.9;}}
</style></head><body>
<div class="box">
  <h1>{html_escape.escape(l['login_heading'])}</h1>
  <p>{html_escape.escape(l['login_hint'])}</p>
  {e}
  <form method="POST" action="/login">
    <input type="password" name="token" placeholder="ADMIN_TOKEN" autocomplete="off">
    <button type="submit">{html_escape.escape(l['login_button'])}</button>
  </form>
</div>
</body></html>"""


# ============================================================
# РОУТЫ
# ============================================================
@app.route("/health")
def health():
    return jsonify({"status": "ok"})


@app.route("/")
def index():
    if not _load_admins():
        return Response(
            "<h1 style='font-family:sans-serif;text-align:center;margin-top:4rem'>"
            "Ни одного ADMIN_TOKEN_* не задано в env</h1>",
            status=503,
        )
    if not _has_perm("view"):
        return Response(_login_page(), mimetype="text/html")
    return Response(_build_admin_html(), mimetype="text/html")


@app.route("/login", methods=["POST"])
def login():
    token = (request.form.get("token") or "").strip()
    admins = _load_admins()
    if token and token in admins:
        resp = Response(status=302)
        resp.headers["Location"] = "/"
        resp.set_cookie("admin_token", token, httponly=True, samesite="Strict")
        return resp
    return Response(_login_page("Неверный токен"), status=403, mimetype="text/html")


@app.route("/logout", methods=["POST"])
def logout():
    resp = Response(status=302)
    resp.headers["Location"] = "/"
    resp.delete_cookie("admin_token")
    return resp


@app.route("/api/status.json")
def api_status_json():
    if not _has_perm("view"):
        return jsonify({"error": "forbidden"}), 403

    timezone = "auto"
    time_format = "24h"
    try:
        with CONF_FILE.open("r", encoding="utf-8") as f:
            cfg = yaml.safe_load(f) or {}
        ui_cfg = cfg.get("ui") or {}
        if isinstance(ui_cfg, dict):
            if isinstance(ui_cfg.get("timezone"), str):
                timezone = ui_cfg["timezone"]
            if isinstance(ui_cfg.get("time_format"), str):
                time_format = ui_cfg["time_format"]
    except (FileNotFoundError, yaml.YAMLError):
        pass

    data = snapshot(admin=True, timezone=timezone, time_format=time_format)
    data["admin_available"] = False
    data["poll_seconds"] = 10
    return jsonify(data)


@app.route("/prompt", methods=["POST"])
def save_prompt():
    if not _has_perm("prompt"):
        return Response("forbidden", status=403)
    text = (request.form.get("prompt") or "").strip()
    if text and not text.startswith("—"):
        PROMPT_FILE.write_text(text, encoding="utf-8")
    return Response(status=302, headers={"Location": "/"})


@app.route("/restart-bot", methods=["POST"])
def restart_bot_route():
    if not _has_perm("restart_bot"):
        return jsonify({"error": "forbidden"}), 403
    _restart_bot()
    return jsonify({"status": "restarting"})


@app.route("/restart-all", methods=["POST"])
def restart_all_route():
    if not _has_perm("restart_all"):
        return jsonify({"error": "forbidden"}), 403
    threading.Timer(1.0, lambda: os._exit(0)).start()
    return jsonify({"status": "dying"})


@app.route("/sync-modules", methods=["POST"])
def sync_modules_route():
    """Клонирует/обновляет репозитории из conf.yaml в фоне.

    git может отвечать десятки секунд, поэтому HTTP-ответ отдаётся сразу:
    панель не должна держать запрос открытым. Состояние — в /sync-status.
    """
    if not _has_perm("sync"):
        return jsonify({"error": "forbidden"}), 403

    try:
        specs = core_config.module_specs()
    except core_config.ConfigError as e:
        return jsonify({"error": str(e)}), 500

    with _sync_lock:
        if _sync_state["running"]:
            return jsonify({"status": "busy", **_sync_state}), 409
        _sync_state.update(
            running=True, started=time.time(), finished=None,
            seconds=None, results=[], error=None,
        )
        keys = [spec.key for spec in specs]

    def worker(items):
        results = []
        started = time.monotonic()
        for spec in items:
            item_started = time.monotonic()
            try:
                result = core_modules.sync(spec)
            except core_modules.ModuleError as e:
                result = {"key": spec.key, "error": str(e)}
            result["seconds"] = round(time.monotonic() - item_started, 2)
            results.append(result)
            print(f"[main] sync {spec.key}: {result.get('action') or result.get('error')}", flush=True)
        with _sync_lock:
            _sync_state.update(
                running=False,
                finished=time.time(),
                seconds=round(time.monotonic() - started, 2),
                results=results,
            )

    threading.Thread(target=worker, args=(list(specs),), daemon=True).start()
    return jsonify({"status": "started", "modules": keys}), 202


@app.route("/sync-status")
def sync_status_route():
    if not _has_perm("view"):
        return jsonify({"error": "forbidden"}), 403
    with _sync_lock:
        return jsonify(dict(_sync_state))


@app.route("/switch-module", methods=["POST"])
def switch_module_route():
    if not _has_perm("restart_all"):
        return jsonify({"error": "forbidden"}), 403

    data = request.get_json(silent=True) or request.form
    module = str((data or {}).get("module") or "").strip().lower()

    try:
        specs = core_config.module_specs()
    except core_config.ConfigError as e:
        return jsonify({"error": str(e)}), 500

    keys = [spec.key for spec in specs]
    if module not in keys:
        return jsonify({"error": f"unknown module: {module!r}", "allowed": keys}), 400

    target = next(spec for spec in specs if spec.key == module)
    try:
        core_modules.find_entry(target)
    except core_modules.ModuleError as e:
        return jsonify({"error": str(e), "hint": "Нажми «Синхронизировать» после добавления в conf.yaml"}), 400

    current = core_config.active_module_key() or (keys[0] if keys else None)
    if module == current:
        return jsonify({"status": "already_active", "module": module})

    try:
        core_config.write_active_module(module)
    except OSError as e:
        return jsonify({"error": f"can't write {RUNTIME_MODULE_FILE}: {e}"}), 500

    print(f"[main] switch-module: {current} → {module}, рестарт", flush=True)
    threading.Timer(1.0, lambda: os._exit(0)).start()
    return jsonify({"status": "switching", "from": current, "to": module})


# ============================================================
# ЗАПУСК
# ============================================================
def _shutdown(signum, frame):
    print(f"[main] сигнал {signum}, останавливаюсь", flush=True)
    _stop.set()
    with _state_lock:
        proc = current_proc
    if proc is not None:
        try:
            proc.terminate()
        except OSError:
            pass
    sys.exit(0)


if __name__ == "__main__":
    signal.signal(signal.SIGINT, _shutdown)
    signal.signal(signal.SIGTERM, _shutdown)

    active = _active_spec()
    if active is not None:
        print(f"[main] активный модуль: {active.key} ({active.location})", flush=True)
        display = active.name or active.key
    else:
        print("[main] в conf.yaml нет объявленных модулей", flush=True)
        display = "module"

    registry_reset(
        [{"file": None, "module": display, "args": [], "env": {}, "status": None}],
        display_names=[display],
        track_web_server=False,
        bot_status=[True],
    )
    update_service_override(display, display, "")

    # Синхронизация и запуск — в фоне: веб-панель должна подняться сразу,
    # даже если git-клон занимает десятки секунд.
    threading.Thread(target=_supervise, daemon=True).start()
    threading.Thread(target=_self_ping, daemon=True).start()

    if waitress_serve is not None:
        print(f"[main] waitress на порту {PORT}", flush=True)
        waitress_serve(app, host=HOST, port=PORT, threads=4)
    else:
        print(f"[main] flask dev-server на порту {PORT}", flush=True)
        app.run(host=HOST, port=PORT, threaded=True)
