"""WSGI entrypoint for Baota Python project mode."""

import os
import sys

PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from polymarket_bot.web_app import app


if __name__ == "__main__":
    # Local fallback run (not used in production behind gunicorn)
    app.run(host="127.0.0.1", port=5000, debug=False)
