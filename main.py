"""Media Management System - Main Entry Point"""

import asyncio
import logging

from src.database import init_db, close_db
from src.primary_bot import create_primary_bot
from src.utils.logger import setup_logging


async def main():
    """Main entry point"""
    setup_logging()
    logger = logging.getLogger(__name__)
    
    logger.info("Starting Media Management System")
    
    try:
        await init_db()
        logger.info("Database initialized")
        await create_primary_bot()
    except (KeyboardInterrupt, asyncio.CancelledError):
        logger.info("Shutting down...")
    except Exception as e:
        logger.error("Fatal error (%s).", type(e).__name__)
        raise
    finally:
        await close_db()
        logger.info("System stopped")


if __name__ == "__main__":
    asyncio.run(main())