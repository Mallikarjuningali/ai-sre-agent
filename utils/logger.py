import logging
import os
from datetime import datetime
from logging.handlers import RotatingFileHandler
from zoneinfo import ZoneInfo

from config.settings import LOG_BACKUP_COUNT, LOG_MAX_BYTES, LOG_TIMEZONE

LOG_DIR = "output/logs"
os.makedirs(LOG_DIR, exist_ok=True)

try:
    _tz = ZoneInfo(LOG_TIMEZONE)
except Exception:
    # Bad LOG_TIMEZONE env value - fall back to UTC rather than crashing
    # every process that imports this module.
    _tz = ZoneInfo("UTC")

timestamp = datetime.now(_tz).strftime("%d-%m-%Y_%H-%M-%S")

log_file = os.path.join(LOG_DIR, f"{timestamp}.log")


def get_logger(name):

    logger = logging.getLogger(name)

    if logger.handlers:
        return logger

    logger.setLevel(logging.INFO)

    formatter = logging.Formatter(
        "%(asctime)s | %(levelname)s | %(name)s | %(message)s"
    )

    # RotatingFileHandler (issue #13) - a long-lived process (the API
    # server in particular) used to write to one FileHandler-backed file
    # for its entire lifetime with no size cap at all.
    file_handler = RotatingFileHandler(
        log_file, maxBytes=LOG_MAX_BYTES, backupCount=LOG_BACKUP_COUNT
    )
    file_handler.setFormatter(formatter)

    console_handler = logging.StreamHandler()
    console_handler.setFormatter(formatter)

    logger.addHandler(file_handler)
    logger.addHandler(console_handler)

    logger.propagate = False

    return logger
