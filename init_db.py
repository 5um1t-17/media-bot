"""Database initialization script"""

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from src.database import init_db, close_db, get_db
from src.database import AdminRepository
from src.config import settings


async def init():
    """Initialize the database with indexes"""
    print("Initializing database...")
    try:
        await init_db()
        db = get_db()

        if settings.admin_ids:
            admin_repo = AdminRepository(db)
            for admin_id in settings.admin_ids:
                existing = await admin_repo.get_by_telegram_id(admin_id)
                if not existing:
                    from src.models import AdminModel

                    admin = AdminModel(
                        telegram_user_id=admin_id,
                        username="admin",
                        first_name="Admin",
                    )
                    await admin_repo.create(admin)
                    print(f"Created admin: {admin_id}")

        print("Database initialization complete!")
    finally:
        await close_db()


if __name__ == "__main__":
    asyncio.run(init())