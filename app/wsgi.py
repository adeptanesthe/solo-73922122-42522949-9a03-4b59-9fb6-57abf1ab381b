"""WSGI 入口：gunicorn 使用 ``app.wsgi:app``；本地也可 ``python -m app.wsgi``。"""

from __future__ import annotations

import os

from .server import create_app

app = create_app()

if __name__ == "__main__":
    app.run(
        host=os.environ.get("HOST", "127.0.0.1"),
        port=int(os.environ.get("PORT", "8000")),
        use_reloader=False,
    )
