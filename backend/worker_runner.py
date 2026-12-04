"""
Standalone Durable Worker Process for ISTE CertHub
==================================================
Run separately from the FastAPI web server in production:
  cd backend && python worker_runner.py

Set ENABLE_EMBEDDED_WORKER=false on the web service when running this
dedicated worker process so web requests stay fast and worker restarts
never interrupt HTTP traffic.
"""
import logging
import signal
import sys
import os

# Ensure backend directory is on sys.path
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from database import init_db  # noqa: E402
from engines.worker import DurableWorkerLoop  # noqa: E402

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("worker_runner")


def main():
    init_db()
    worker = DurableWorkerLoop()

    def _handle_sig(signum, frame):
        logger.info(f"Received signal {signum}. Shutting down worker gracefully...")
        worker.stop()
        sys.exit(0)

    signal.signal(signal.SIGINT, _handle_sig)
    signal.signal(signal.SIGTERM, _handle_sig)

    logger.info("Starting standalone durable certificate worker...")
    worker.run_forever()


if __name__ == "__main__":
    main()
