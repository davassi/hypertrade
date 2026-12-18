"""Run the independent eToro service with python -m hypertrade.etoro."""

import sqlite3

import uvicorn
from pydantic import ValidationError

from .api import create_app
from .config import Settings


def main() -> None:
    try:
        settings = Settings()
    except ValidationError as exc:
        fields = ", ".join(
            str(err["loc"][0]) if err["loc"] else "settings"
            for err in exc.errors(include_input=False)
        )
        raise SystemExit(
            f"Invalid HYPERTRADE_ETORO_ configuration ({fields}). See docs/etoro.md."
        ) from None
    except ValueError:
        # Malformed JSON is rejected by the environment source before model validation.
        raise SystemExit("Invalid HYPERTRADE_ETORO_TOKENS JSON. See docs/etoro.md.") from None
    try:
        app = create_app(settings)
    except (OSError, sqlite3.Error, ValueError):
        raise SystemExit(
            "Cannot initialize the eToro service. Check HYPERTRADE_ETORO_DB_PATH."
        ) from None
    uvicorn.run(app, host="127.0.0.1", port=settings.port, proxy_headers=False, access_log=False)


if __name__ == "__main__":
    main()
