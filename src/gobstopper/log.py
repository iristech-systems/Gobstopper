from loguru import logger
import os
import sys

_LOG_FORMAT = (
    "<magenta>{time:YYYY-MM-DD HH:mm:ss.SSS}</magenta> | "
    "<level>{level: <8}</level> | "
    "<yellow>{extra[request_id]}</yellow> | "
    "<blue>{name}</blue>:<cyan>{function}</cyan>:<green>{line}</green> - <level>{message}</level>\n"
)


def _patch_record(record):
    """Ensure extra['request_id'] always exists without interpolating untrusted strings into format templates."""
    extra = record["extra"]
    if "request_id" not in extra or extra["request_id"] is None:
        extra["request_id"] = "Gobstopper-SYS"


def custom_format(record):
    """Safe formatter that never interpolates user-supplied values into the Loguru format string."""
    _patch_record(record)
    return _LOG_FORMAT


def setup_logging(level=None, sink=sys.stderr, serialize=False):
    """
    Set up Loguru logger with Gobstopper defaults.
    Respects GOBSTOPPER_LOG_LEVEL (default INFO in production, DEBUG otherwise)
    and GOBSTOPPER_LOG_FORMAT=json for structured JSON logs.
    """
    if level is None:
        env = os.getenv("ENV", "development").lower()
        default_level = "INFO" if env == "production" else "DEBUG"
        level = os.getenv("GOBSTOPPER_LOG_LEVEL", default_level).upper()
    if not serialize:
        serialize = os.getenv("GOBSTOPPER_LOG_FORMAT", "text").lower() == "json"

    logger.remove()
    logger.configure(patcher=_patch_record)
    if serialize:
        logger.add(sink, level=level, serialize=True, enqueue=True)
    else:
        logger.add(sink, level=level, format=_LOG_FORMAT, enqueue=True)
    return logger


# Default logger
log = setup_logging()
