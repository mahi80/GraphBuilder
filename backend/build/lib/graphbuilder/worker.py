"""Standalone worker: `python -m graphbuilder.worker`."""

import logging
import signal
import threading

from .config import get_settings
from .db import init_engine
from .jobs import worker_loop


def main() -> None:
    logging.basicConfig(level=get_settings().log_level,
                        format='{"ts":"%(asctime)s","lvl":"%(levelname)s","log":"%(name)s","msg":"%(message)s"}')
    init_engine()
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    worker_loop(stop)


if __name__ == "__main__":
    main()
