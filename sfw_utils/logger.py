import logging

LOGGER_NAME = "sd_forge_wildcards"


def get_logger() -> logging.Logger:
    logger = logging.getLogger(LOGGER_NAME)
    if logger.handlers:
        return logger

    try:
        from backend.logging import setup_logger

        setup_logger(logger)
    except Exception:
        logger.propagate = False
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("[SD Forge Wildcards] %(levelname)s: %(message)s"))
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)

    return logger


logger = get_logger()
