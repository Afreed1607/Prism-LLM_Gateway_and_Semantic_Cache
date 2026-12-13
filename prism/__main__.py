"""Run the gateway: ``python -m prism``."""

from __future__ import annotations

import logging

import uvicorn

from prism.app import create_app
from prism.settings import Settings


def main() -> None:
    settings = Settings.from_env()
    logging.basicConfig(level=settings.log_level, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    uvicorn.run(
        create_app(settings),
        host=settings.host,
        port=settings.port,
        log_level=settings.log_level.lower(),
        access_log=False,  # prism.api.middleware logs requests without headers
        timeout_graceful_shutdown=10,
    )


if __name__ == "__main__":
    main()
