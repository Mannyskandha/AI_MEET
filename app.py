"""Starts the app: `python app.py` on this computer, or the `app` object on Vercel."""
import json
import os
from pathlib import Path

from dotenv import load_dotenv

from mailer import Gmail
from store import Store
from web import create_app

ROOT = Path(__file__).parent
load_dotenv(ROOT / ".env")


def load_config():
    if text := os.environ.get("APP_CONFIG"):  # on Vercel: the contents of config.json
        return json.loads(text)
    path = ROOT / "config.json"
    if not path.exists():
        raise SystemExit("config.json not found. Run: python setup_app.py")
    return json.loads(path.read_text(encoding="utf-8"))


config = load_config()
database = os.environ.get("DATABASE_URL") or os.environ.get("POSTGRES_URL")
if os.environ.get("VERCEL") and not database:
    raise RuntimeError("No DATABASE_URL. Connect a Postgres database to this Vercel project.")
app = create_app(config, Store(database or ROOT / "data" / "reports.db"), Gmail())
app.config["SESSION_COOKIE_SECURE"] = bool(os.environ.get("VERCEL"))

if __name__ == "__main__":
    from waitress import serve
    port = config.get("port", 8000)
    print(f"Open http://localhost:{port}", flush=True)
    serve(app, host=config.get("host", "127.0.0.1"), port=port)
