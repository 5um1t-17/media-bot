"""Logging configuration"""

import logging
import sys
from pathlib import Path

from src.config import settings


def setup_logging():
    """Configure application logging"""
    log_level = getattr(logging, settings.log_level.upper(), logging.INFO)
    
    log_file = Path(settings.log_file)
    log_file.parent.mkdir(parents=True, exist_ok=True)
    
    logging.basicConfig(
        level=log_level,
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
        handlers=[
            logging.StreamHandler(sys.stdout),
            logging.FileHandler(log_file, encoding="utf-8")
        ]
    )
    
    logging.getLogger("aiogram").setLevel(logging.WARNING)
    logging.getLogger("pymongo").setLevel(logging.WARNING)
    logging.getLogger("aiohttp").setLevel(logging.WARNING)
    
    logger = logging.getLogger(__name__)
    logger.info(f"Logging configured at level {settings.log_level}")


def mask_token(token: str) -> str:
    """Mask bot token for safe logging"""
    if not token:
        return "***"
    parts = token.split(":")
    if len(parts) == 2:
        return f"{parts[0]}:{parts[1][:4]}***"
    return "***"


def log_admin_action(logger, user_id: int, action: str, details: str = "") -> None:
    """Log an admin action with consistent format"""
    logger.info("ADMIN ACTION: user_id=%s action=%s %s", user_id, action, details)


def log_user_action(logger, user_id: int, action: str, details: str = "") -> None:
    """Log a user action with consistent format"""
    logger.info("USER ACTION: user_id=%s action=%s %s", user_id, action, details)


def log_system_event(logger, action: str, details: str = "") -> None:
    """Log a system event with consistent format"""
    logger.info("SYSTEM: action=%s %s", action, details)


def log_error(logger, action: str, user_id: int | None, error: str) -> None:
    """Log an error with consistent format"""
    uid = user_id if user_id is not None else "system"
    logger.error("ERROR: action=%s user_id=%s error=%s", action, uid, error)