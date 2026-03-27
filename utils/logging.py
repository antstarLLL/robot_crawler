import sys
from loguru import logger


def setup_logging(debug: bool = False) -> None:
    # Keep it simple: INFO by default, DEBUG if requested.
    logger.remove()
    logger.add(
        sys.stderr,
        level="DEBUG" if debug else "INFO",
        colorize=True,
        backtrace=True,
        diagnose=True,
    )

