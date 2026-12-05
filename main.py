"""
Панель раннера. Одна страница / со статусом сервиса и управлением.

Модули объявляются ТОЛЬКО в conf.yaml (git-ссылки) и работают одновременно:
у каждого свой процесс и свой супервизор. Панель показывает состояние,
включает, выключает и перезапускает отдельные модули — на ходу, не трогая
ни панель, ни соседние модули.

Роли панели — env ADMIN_TOKEN_OWNER / ADMIN_TOKEN_ADMIN / ADMIN_TOKEN_JUNIOR.
"""

import html as html_escape
import os
import signal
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
from core.manager import ModuleManager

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

SERVER = core_config.server_config()
PORT = SERVER["port"]
HOST = SERVER["host"]
SELF_URL = SERVER["self_url"]
PING_INTERVAL = SERVER["self_ping_seconds"]

SUPERVISOR = core_config.supervisor_config()

# Кириллица в логах не должна зависеть от кодовой страницы консоли.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

app = Flask(__name__)

_stop = threading.Event()
_sync_lock = threading.Lock()
_sync_state = {
    "running": False,
    "started": None,
    "finished": None,
    "seconds": None,
    "results": [],
    "error": None,
}

# Индекс в status_registry соответствует порядку объявления в conf.yaml.
_index_cache: dict[str, int] = {}


def _index_of(key: str) -> int:
    return _index_cache.get(key, 0)


def _module_log(key: str, stream: str, line: str) -> None:
    index = _index_of(key)
    append_log(index, stream, line)


manager = ModuleManager(
    stop_event=_stop,
    supervisor=SUPERVISOR,
    on_log=_module_log,
    index_of=_index_of,
)


# ============================================================
# РОЛИ И ПРАВА (из env)
# ============================================================
ROLE_PERMISSIONS = {
    "owner": frozenset({"view", "prompt", "restart_bot", "restart_all", "sync", "toggle"}),
    "admin": frozenset({"view", "prompt", "restart_bot", "sync", "toggle"}),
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
        "restart_bot": "🔄 Перезапустить все модули",
        "hard_restart": "☠️ Жёсткий рестарт панели",
        "module_heading": "🎛️ Модули",
        "module_sync": "🔄 Синхронизировать",
        "module_enable_all": "▶ Включить все",
        "module_hint": "Список берётся из conf.yaml. Включение и выключение применяется сразу, без перезапуска панели.",
        "prompt_heading": "📝 Системный промпт",
        "save_prompt": "💾 Сохранить промпт",
        "prompt_hint": "Файл: system_prompt.txt. Изменения применяются со следующего сообщения.",
        "login_heading": "Панель управления",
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
def _module_rows() -> list[dict]:
    """Состояние каждого объявленного модуля для панели."""
    try:
        specs = core_config.module_specs()
    except core_config.ConfigError as e:
        return [{"error": str(e)}]

    live = manager.snapshot()
    rows = []
    for spec in specs:
        directory = core_modules.module_dir(spec)
        rt = live.get(spec.key) or {}
        row = {
            "key": spec.key,
            "source": spec.location,
            "kind": "git" if spec.is_git else "path",
            "present": directory.is_dir(),
            "enabled": spec.enabled,
            "state": rt.get("state", "stopped"),
            "pid": rt.get("pid"),
            "uptime": rt.get("uptime", 0),
            "restarts": rt.get("restarts", 0),
            "name": spec.name or spec.key,
            "entry": None,
            "error": rt.get("last_error"),
            "deps": rt.get("deps"),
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


def _state_badge(row: dict) -> str:
    state = row["state"]
    colors = {
        "running": "var(--primary-color)",
        "starting": "#d97706",
        "restarting": "#d97706",
        "failed": "var(--danger-color)",
        "stopped": "var(--gray)",
    }
    text = {
        "running": f"работает · PID {row['pid']}" if row["pid"] else "работает",
        "starting": "запускается",
        "restarting": "перезапускается",
        "failed": "ошибка",
        "stopped": "остановлен",
    }.get(state, state)
    return (f'<b style="color:{colors.get(state, "var(--gray)")}">'
            f"{html_escape.escape(text)}</b>")


def _module_button(row: dict) -> str:
    label = row["name"]
    key = row["key"]
    running = row["state"] in ("running", "starting", "restarting")

    if not row["present"] and row["enabled"]:
        style = ("background:var(--white);color:var(--gray);"
                 "border:1px solid var(--border-color);cursor:not-allowed;opacity:0.6;")
        onclick = " disabled title=\"Модуль ещё не синхронизирован\""
        suffix = ""
    else:
        style = ("background:var(--white);color:var(--dark);"
                 "border:1px solid var(--border-color);cursor:pointer;")
        action = "disable" if row["enabled"] else "enable"
        title = "Выключить" if row["enabled"] else "Включить"
        onclick = (f' onclick="moduleToggle(\'{key}\',\'{action}\')" '
                   f'title="{title}"')
        suffix = " ⏻"

    return (
        '<span style="display:inline-flex;align-items:center;gap:6px;">'
        '<button type="button"' + onclick +
        ' style="padding:10px 20px;border-radius:8px;font-weight:600;' + style + '">' +
        html_escape.escape(label) + suffix + '</button>'
        '<button type="button" onclick="moduleRestart(\'' + key + '\')" '
        'title="Перезапустить только этот модуль" '
        'style="padding:10px 12px;border-radius:8px;border:1px solid var(--border-color);'
        'background:var(--white);color:var(--dark);cursor:pointer;">'
        + ("↻" if running else "▶") + '</button>'
        "</span>"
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
        extra = []
        if not row["enabled"]:
            extra.append("выключен")
        if not row["present"]:
            extra.append("не синхронизирован")
        if row["uptime"]:
            extra.append(f"{int(row['uptime'])} с")
        if row["restarts"]:
            extra.append(f"рестартов: {row['restarts']}")
        if row["deps"]:
            extra.append(f"зависимости: {row['deps']}")
        if row["error"]:
            extra.append('<span style="color:var(--danger-color)">'
                         + html_escape.escape(str(row["error"])) + "</span>")

        tr.append(
            "<tr>"
            f'<td style="padding:8px 12px;border-bottom:1px solid var(--border-color);"><code>{html_escape.escape(row["key"])}</code></td>'
            f'<td style="padding:8px 12px;border-bottom:1px solid var(--border-color);font-size:0.88em;color:var(--gray);word-break:break-all;">{html_escape.escape(row["source"])}</td>'
            f'<td style="padding:8px 12px;border-bottom:1px solid var(--border-color);font-size:0.88em;">{_state_badge(row)}</td>'
            f'<td style="padding:8px 12px;border-bottom:1px solid var(--border-color);font-size:0.85em;color:var(--gray);">{" · ".join(extra) or "—"}</td>'
            "</tr>"
        )

    return (
        '<table style="width:100%;border-collapse:collapse;margin-bottom:16px;font-size:0.9em;">'
        '<thead><tr style="text-align:left;color:var(--gray);font-size:0.85em;">'
        '<th style="padding:8px 12px;">Ключ</th>'
        '<th style="padding:8px 12px;">Источник</th>'
        '<th style="padding:8px 12px;">Состояние</th>'
        '<th style="padding:8px 12px;">Детали</th>'
        "</tr></thead><tbody>" + "".join(tr) + "</tbody></table>"
    )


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
# HTML
# ============================================================
def _read_prompt() -> str:
    try:
        return PROMPT_FILE.read_text(encoding="utf-8")
    except FileNotFoundError:
        return ""


def _build_admin_html() -> str:
    ui = _load_ui()
    l = ui["labels"]
    sections = dict(ui["sections"])

    # Скрываем секции по правам текущей роли
    if not _has_perm("prompt"):
        sections["prompt"] = False
    if not _has_perm("restart_bot") and not _has_perm("restart_all"):
        sections["controls"] = False
    if not _has_perm("toggle"):
        sections["module"] = False

    prompt_value = _read_prompt()
    prompt_escaped = (
        html_escape.escape(prompt_value)
        if prompt_value
        else "— пусто, модуль использует встроенный дефолт —"
    )

    rows = _module_rows()
    running = sum(1 for r in rows if r.get("state") == "running")
    total = len([r for r in rows if "key" in r])

    source = core_config.enabled_state_source()
    source_note = {
        "env-all": '<span style="color:#d97706;">источник: MODULES_ENABLED=all — включены все</span>',
        "env": '<span style="color:#d97706;">источник: MODULES_ENABLED</span>',
    }.get(source, '<span style="color:var(--gray);">источник: conf.yaml</span>')

    role = _get_role() or "?"
    role_badge = f"""
      <div style="background:var(--light-secondary);padding:10px 16px;border-radius:8px;
                  margin-bottom:20px;font-size:0.9em;color:var(--gray);display:flex;
                  justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap;">
        <span>Роль: <b style="color:var(--primary-color)">{html_escape.escape(role)}</b>
              &nbsp;·&nbsp; Модулей запущено:
              <b style="color:var(--primary-color)">{running} / {total}</b>
              &nbsp;·&nbsp; {source_note}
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
          <button type="button" onclick="if(confirm('Перезапустить все модули? Панель продолжит работу.'))adminPost('/restart-bot')"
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
        sync_button = ""
        if _has_perm("sync"):
            sync_button = f"""
          <button type="button" onclick="syncModules()"
                  style="padding:10px 20px;border-radius:8px;border:1px solid var(--border-color);background:var(--white);color:var(--dark);cursor:pointer;font-weight:600;">
            {html_escape.escape(l.get('module_sync', '🔄 Синхронизировать'))}
          </button>"""
        enable_all_button = ""
        if _has_perm("toggle") and any(not row.get("enabled") for row in rows if "key" in row):
            enable_all_button = f"""
          <button type="button" onclick="moduleAll()"
                  style="padding:10px 20px;border-radius:8px;border:none;background:var(--primary-color);color:white;cursor:pointer;font-weight:600;">
            {html_escape.escape(l.get('module_enable_all', '▶ Включить все'))}
          </button>"""
        parts.append(f"""
        <h2 style="font-size:1.2em;margin:30px 0 12px;font-weight:700;">
          {html_escape.escape(l['module_heading'])}
        </h2>
        <div style="display:flex;gap:10px;flex-wrap:wrap;margin-bottom:14px;">
          {''.join(_module_button(row) for row in rows if 'key' in row)}{enable_all_button}{sync_button}
        </div>
        {_module_table(rows)}
        <p style="color:var(--gray);font-size:0.85em;margin-top:8px;">
          {html_escape.escape(l['module_hint'])}
        </p>
        <p style="color:#d97706;font-size:0.82em;margin-top:6px;">
          На бесплатном хостинге диск сбрасывается при деплое и засыпании:
          клоны и зависимости модулей ставятся заново, а набор включённых
          модулей после перезапуска берётся из переменной окружения MODULES_ENABLED.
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
  location.reload();
}
async function moduleToggle(key, action){
  const r = await fetch('/module/' + encodeURIComponent(key) + '/' + action, {method:'POST'});
  const j = await r.json().catch(()=>({}));
  if (!r.ok) { alert(JSON.stringify(j)); return; }
  location.reload();
}
async function moduleRestart(key){
  const r = await fetch('/module/' + encodeURIComponent(key) + '/restart', {method:'POST'});
  const j = await r.json().catch(()=>({}));
  if (!r.ok) { alert(JSON.stringify(j)); return; }
  location.reload();
}
async function moduleAll(){
  const r = await fetch('/modules/enable-all', {method:'POST'});
  const j = await r.json().catch(()=>({}));
  if (!r.ok) { alert(JSON.stringify(j)); return; }
  document.body.innerHTML = '<div style="padding:60px;text-align:center;font-family:sans-serif;color:var(--dark)">⏳ Включаю все модули…</div>';
  const wait = setInterval(async () => {
    const s = await fetch('/api/modules.json', {cache:'no-store'}).then(x=>x.json()).catch(()=>null);
    if (!s) return;
    const mods = s.modules || [];
    const busy = mods.some(m => m.state === 'starting' || m.state === 'restarting');
    if (!busy) { clearInterval(wait); location.reload(); }
  }, 2000);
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
    return jsonify({"status": "ok", "modules": manager.running_keys()})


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
    data["poll_seconds"] = 5
    return jsonify(data)


@app.route("/api/modules.json")
def api_modules_json():
    """Состояние модулей для автообновления страницы без перезагрузки."""
    if not _has_perm("view"):
        return jsonify({"error": "forbidden"}), 403
    return jsonify({"modules": _module_rows()})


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
    """Перезапускает все включённые модули. Панель продолжает работу."""
    if not _has_perm("restart_bot"):
        return jsonify({"error": "forbidden"}), 403

    def worker():
        manager.stop_all()
        manager.reconcile()

    threading.Thread(target=worker, daemon=True).start()
    return jsonify({"status": "restarting", "modules": manager.running_keys()})


@app.route("/restart-all", methods=["POST"])
def restart_all_route():
    if not _has_perm("restart_all"):
        return jsonify({"error": "forbidden"}), 403
    threading.Timer(1.0, lambda: os._exit(0)).start()
    return jsonify({"status": "dying"})


@app.route("/modules/enable-all", methods=["POST"])
def modules_enable_all_route():
    """Включает все объявленные модули одним действием."""
    if not _has_perm("toggle"):
        return jsonify({"error": "forbidden"}), 403

    try:
        specs = core_config.module_specs()
    except core_config.ConfigError as e:
        return jsonify({"error": str(e)}), 500

    if not specs:
        return jsonify({"status": "empty", "modules": []})

    keys = [spec.key for spec in specs]
    try:
        core_config.save_enabled(keys)
    except (core_config.ConfigError, OSError) as e:
        return jsonify({"error": f"не удалось записать conf.yaml: {e}"}), 500

    started = []
    for spec in core_config.module_specs():
        threading.Thread(target=manager.start_module, args=(spec,), daemon=True).start()
        started.append(spec.key)

    print(f"[main] enable-all: {', '.join(started)}", flush=True)
    return jsonify({"status": "enabling", "modules": started})


@app.route("/module/<key>/enable", methods=["POST"])
def module_enable_route(key: str):
    """Включает модуль на ходу: правка conf.yaml + запуск процесса."""
    if not _has_perm("toggle"):
        return jsonify({"error": "forbidden"}), 403

    try:
        specs = core_config.module_specs()
    except core_config.ConfigError as e:
        return jsonify({"error": str(e)}), 500

    if key not in [spec.key for spec in specs]:
        return jsonify({"error": f"unknown module: {key!r}"}), 404

    enabled = [spec.key for spec in specs if spec.enabled or spec.key == key]
    try:
        core_config.save_enabled(enabled)
    except (core_config.ConfigError, OSError) as e:
        return jsonify({"error": f"не удалось записать conf.yaml: {e}"}), 500

    spec = next(spec for spec in core_config.module_specs() if spec.key == key)
    threading.Thread(target=manager.start_module, args=(spec,), daemon=True).start()
    return jsonify({"status": "enabling", "module": key})


@app.route("/module/<key>/disable", methods=["POST"])
def module_disable_route(key: str):
    """Выключает модуль на ходу: процесс гасится, остальные работают."""
    if not _has_perm("toggle"):
        return jsonify({"error": "forbidden"}), 403

    try:
        specs = core_config.module_specs()
    except core_config.ConfigError as e:
        return jsonify({"error": str(e)}), 500

    if key not in [spec.key for spec in specs]:
        return jsonify({"error": f"unknown module: {key!r}"}), 404

    enabled = [spec.key for spec in specs if spec.enabled and spec.key != key]
    try:
        core_config.save_enabled(enabled)
    except (core_config.ConfigError, OSError) as e:
        return jsonify({"error": f"не удалось записать conf.yaml: {e}"}), 500

    threading.Thread(target=manager.stop_module, args=(key,), daemon=True).start()
    return jsonify({"status": "disabling", "module": key})


@app.route("/module/<key>/restart", methods=["POST"])
def module_restart_route(key: str):
    """Горячий перезапуск одного модуля: панель и соседи не трогаются."""
    if not _has_perm("restart_bot"):
        return jsonify({"error": "forbidden"}), 403

    try:
        specs = core_config.module_specs()
    except core_config.ConfigError as e:
        return jsonify({"error": str(e)}), 500

    if key not in [spec.key for spec in specs]:
        return jsonify({"error": f"unknown module: {key!r}"}), 404

    threading.Thread(target=manager.restart_module, args=(key,), daemon=True).start()
    return jsonify({"status": "restarting", "module": key})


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


# ============================================================
# ЗАПУСК
# ============================================================
def _shutdown(signum, frame):
    print(f"[main] сигнал {signum}, останавливаюсь", flush=True)
    _stop.set()
    manager.stop_all(timeout=3.0)
    sys.exit(0)


def _registry_init(specs: list) -> None:
    """Регистрирует объявленные модули в status_registry по порядку."""
    configs, names = [], []
    for spec in specs:
        configs.append({"file": None, "module": spec.key, "args": [], "env": {}, "status": None})
        names.append(spec.name or spec.key)
    if not configs:
        return
    for index, spec in enumerate(specs):
        _index_cache[spec.key] = index
    registry_reset(
        configs,
        display_names=names,
        track_web_server=False,
        bot_status=[True] * len(configs),
    )
    for index, spec in enumerate(specs):
        update_service_override(spec.key, spec.name or spec.key, spec.description or "")


if __name__ == "__main__":
    signal.signal(signal.SIGINT, _shutdown)
    signal.signal(signal.SIGTERM, _shutdown)

    # Free Render пересоздаёт диск: набор включённых модулей берём из env,
    # иначе после деплоя вернулось бы состояние из git-версии conf.yaml.
    try:
        applied = core_config.apply_enabled_env()
        if applied is not None:
            print(f"[main] MODULES_ENABLED применён: {', '.join(applied) or '—'}", flush=True)
    except core_config.ConfigError as e:
        print(f"[main] MODULES_ENABLED: {e}", flush=True)

    try:
        specs = core_config.module_specs()
    except core_config.ConfigError as e:
        print(f"[main] conf.yaml: {e}", flush=True)
        specs = []

    if specs:
        print(f"[main] объявлено модулей: {len(specs)} "
              f"(включено {len([s for s in specs if s.enabled])})", flush=True)
        _registry_init(specs)
    else:
        print("[main] в conf.yaml нет объявленных модулей", flush=True)

    threading.Thread(target=_self_ping, daemon=True).start()

    # Менеджер сам поднимает включённые модули и следит за conf.yaml.
    manager.start_reconciler()

    if waitress_serve is not None:
        print(f"[main] waitress на порту {PORT}", flush=True)
        waitress_serve(app, host=HOST, port=PORT, threads=8)
    else:
        print(f"[main] flask dev-server на порту {PORT}", flush=True)
        app.run(host=HOST, port=PORT, threaded=True)
