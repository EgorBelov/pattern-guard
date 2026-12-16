import asyncio
import logging

from settings import load_config


if __name__ == "__main__":
    load_config()
    from .runner import run_worker

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    asyncio.run(run_worker())
