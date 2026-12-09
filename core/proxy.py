"""
Прокси к веб-интерфейсам модулей.

Внешний порт у панели один, модули его не занимают. Модулю, у которого
нужен HTTP-интерфейс, панель выдаёт ЛОКАЛЬНЫЙ порт на 127.0.0.1 и
проксирует к нему запросы по пути /m/<ключ>/...

    браузер  →  панель:8080/m/alpha/stats
    панель   →  127.0.0.1:<порт alpha>/stats
    модуль   →  ответ тем же телом

Так модули могут отдавать любые пути, не открывая ничего наружу: локальный
порт слушает только loopback.
"""

from __future__ import annotations

import html as html_escape

import httpx
from flask import Response, jsonify, request

# Заголовки, которые нельзя передавать дальше как есть.
_HOP_BY_HOP = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
    "host",
    "content-length",
}

# Сколько ждать ответа модуля по умолчанию.
DEFAULT_TIMEOUT = 30.0


def _clean(headers) -> dict:
    """Убирает заголовки, которые ломают проксирование."""
    return {
        name: value
        for name, value in headers.items()
        if name.lower() not in _HOP_BY_HOP
    }


def proxy_request(port: int, subpath: str, timeout: float = DEFAULT_TIMEOUT) -> Response:
    """Переправляет текущий запрос модулю на его локальный порт.

    Возвращает ответ модуля как есть: статус, заголовки, тело. Если модуль
    не отвечает, отдаёт понятную ошибку, а не 500 без деталей.
    """
    path = "/" + (subpath or "").lstrip("/")

    url = f"http://127.0.0.1:{port}{path}"
    if request.query_string:
        url += "?" + request.query_string.decode("latin-1")

    headers = _clean(request.headers)
    body = request.get_data() or None

    try:
        with httpx.Client(timeout=timeout, follow_redirects=False) as client:
            upstream = client.request(
                request.method,
                url,
                headers=headers,
                content=body,
            )
    except httpx.ConnectError:
        return _error_page(
            502,
            "Модуль не отвечает",
            f"Нет соединения с модулем на локальном порту {port}. "
            "Возможно, он ещё запускается или не поднял HTTP-сервер.",
        )
    except httpx.TimeoutException:
        return _error_page(
            504,
            "Модуль не ответил вовремя",
            f"Модуль на порту {port} не ответил за {timeout:.0f} с.",
        )
    except httpx.HTTPError as e:
        return _error_page(
            502,
            "Ошибка при обращении к модулю",
            f"{type(e).__name__}: {e}",
        )

    response = Response(
        upstream.content,
        status=upstream.status_code,
        headers=_clean(upstream.headers),
    )
    return response


def _error_page(status: int, title: str, detail: str) -> Response:
    """Понятная страница ошибки вместо пустого 500."""
    html = f"""<!DOCTYPE html>
<html lang="ru"><head><meta charset="utf-8">
<title>{status}: {html_escape.escape(title)}</title>
<style>
  body {{ margin:0; padding:60px 20px; background:#0b1220; color:#e6edf3;
         font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif; }}
  .box {{ max-width:620px; margin:0 auto; background:#16202f; border:1px solid #2d3b4e;
          border-radius:12px; padding:28px; }}
  h1 {{ margin:0 0 12px; font-size:1.4rem; color:#f63b3b; }}
  p {{ margin:0; color:#94a3b8; line-height:1.6; }}
</style></head>
<body><div class="box">
  <h1>{status} — {html_escape.escape(title)}</h1>
  <p>{html_escape.escape(detail)}</p>
</div></body></html>"""
    return Response(html, status=status, mimetype="text/html")
