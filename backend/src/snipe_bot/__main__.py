from __future__ import annotations

import os

import uvicorn

from snipe_bot.api import create_app
from snipe_bot.config import get_settings
from snipe_bot.store import PaperStore
from snipe_bot.worker import Worker


def main() -> None:
    settings = get_settings()
    store = PaperStore(settings.state_path, settings.bank_usd, fee_bps=settings.fee_bps)
    worker = Worker(store, settings)
    app = create_app(store, worker, settings)
    port = int(os.environ.get("PORT", settings.port))
    # The local dashboard polls several read endpoints every second. Access
    # logging those successful reads adds needless journal I/O; application
    # warnings/errors remain enabled for operational diagnosis.
    uvicorn.run(app, host=settings.host, port=port, access_log=False)


if __name__ == "__main__":
    main()
