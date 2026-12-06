"""Command-line entry point for the separate analysis worker process."""

import logging
import signal
from threading import Event

from app.core.config import get_settings
from app.db.session import SessionLocal, engine
from app.worker.service import AnalysisWorker


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
    settings = get_settings()
    if engine.dialect.name != "postgresql":
        engine.dispose()
        raise RuntimeError("The worker command requires PostgreSQL; SQLite is for tests only.")

    stop_event = Event()

    def request_stop(signum: int, frame: object) -> None:
        del signum, frame
        stop_event.set()

    signal.signal(signal.SIGINT, request_stop)
    signal.signal(signal.SIGTERM, request_stop)
    worker = AnalysisWorker(SessionLocal, settings)
    try:
        worker.run_forever(stop_event)
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
