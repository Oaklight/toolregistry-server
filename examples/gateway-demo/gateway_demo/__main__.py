"""Run the gateway demo on the native zerodep gateway.

Environment:

* ``GATEWAY_HOST`` / ``GATEWAY_PORT`` — bind address (default ``0.0.0.0:8000``);
* ``GATEWAY_ADMIN_TOKEN`` — operator token for the admin frontend;
* ``GATEWAY_KEYS_FILE`` — SQLite key database (default ``keys.db``);
* ``GATEWAY_TOOL_SOURCE`` — ``auto``, ``hub`` or ``local``;
* ``GATEWAY_LOG_LEVEL`` — logging level (default ``info``).
"""

import logging
import os

from .app import create_app


def main() -> None:
    """Start the four-frontend native gateway demo."""
    logging.basicConfig(
        level=os.environ.get("GATEWAY_LOG_LEVEL", "info").upper(),
        format="%(levelname)s %(name)s: %(message)s",
    )
    host = os.environ.get("GATEWAY_HOST", "0.0.0.0")
    port = int(os.environ.get("GATEWAY_PORT", "8000"))
    gateway = create_app(host=host, port=port)
    gateway.run(host=host, port=port)


if __name__ == "__main__":
    main()
