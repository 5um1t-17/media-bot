"""MongoDB database layer with repository pattern"""

import asyncio
from typing import Optional, List, Dict, Any
from datetime import datetime, timezone
from pathlib import Path

from gridfs import AsyncGridFSBucket
from bson import ObjectId
from pymongo import ASCENDING, DESCENDING, AsyncMongoClient
from pymongo.errors import OperationFailure
from pymongo.asynchronous.database import AsyncDatabase

from src.config import settings
from src.models import (
    AdminModel, DestinationGroupModel,
    MediaEntryModel, MediaFileModel, UploadSessionModel, PublishedPostModel,
    UploadSessionStatus, MediaEntryStatus, PublishStatus
)
from src.utils.logger import log_system_event, log_error, setup_logging

setup_logging()

import logging
logger = logging.getLogger(__name__)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


class Database:
    """Database connection manager"""
    
    def __init__(self):
        self.client: Optional[AsyncMongoClient] = None
        self.db: Optional[AsyncDatabase] = None
        self.files: Optional[AsyncGridFSBucket] = None
    
    async def connect(self):
        """Connect to MongoDB"""
        try:
            self.client = AsyncMongoClient(settings.mongo_uri)
            self.db = self.client[settings.mongo_db_name]
            self.files = AsyncGridFSBucket(self.db, bucket_name="media_files")
            
            # Test connection
            await self.client.admin.command("ping")
            
            # Create indexes
            await self._create_indexes()
            
            logger.info("Connected to MongoDB successfully")
        except Exception as e:
            logger.error("Failed to connect to MongoDB (%s).", type(e).__name__)
            raise
    
    async def close(self):
        """Close database connection"""
        if self.client is not None:
            await self.client.close()
            logger.info("MongoDB connection closed")

    async def store_file(self, filename: str, content: Any, metadata: Dict[str, Any]) -> str:
        if self.files is None:
            raise RuntimeError("MongoDB GridFS is not initialized.")
        file_id = await self.files.upload_from_stream(
            filename, content, metadata=metadata
        )
        log_system_event(logger, "DB_STORE_FILE", f"Stored file {filename} as {file_id}")
        return str(file_id)

    async def read_file(self, file_id: str) -> bytes:
        if self.files is None:
            raise RuntimeError("MongoDB GridFS is not initialized.")
        stream = await self.files.open_download_stream(ObjectId(file_id))
        try:
            return await stream.read()
        finally:
            await stream.close()

    async def copy_file_to_path(self, file_id: str, destination: str) -> None:
        if self.files is None:
            raise RuntimeError("MongoDB GridFS is not initialized.")
        stream = await self.files.open_download_stream(ObjectId(file_id))
        target = Path(destination)
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            with target.open("wb") as output:
                while True:
                    chunk = await stream.read(1024 * 1024)
                    if not chunk:
                        break
                    await asyncio.to_thread(output.write, chunk)
        finally:
            await stream.close()
        log_system_event(logger, "DB_COPY_FILE_TO_PATH", f"Copied GridFS file {file_id} to {destination}")

    async def delete_file(self, file_id: str) -> None:
        if self.files is not None:
            await self.files.delete(ObjectId(file_id))
            log_system_event(logger, "DB_DELETE_FILE", f"Deleted GridFS file {file_id}")

    async def record_publication(
        self,
        media_id: str,
        media_updates: Dict[str, Any],
        post: PublishedPostModel,
    ) -> None:
        if self.client is None or self.db is None:
            raise RuntimeError("MongoDB is not initialized.")
        filter_query = {
            "media_id": media_id,
            "status": {"$ne": MediaEntryStatus.DELETED},
        }
        post_document = post.model_dump(by_alias=True)
        try:
            async with self.client.start_session() as session:
                async with await session.start_transaction():
                    result = await self.db.media_entries.update_one(
                        filter_query,
                        {"$set": media_updates},
                        session=session,
                    )
                    if result.matched_count != 1:
                        raise ValueError("Media entry was deleted before publishing.")
                    await self.db.published_posts.insert_one(
                        post_document, session=session
                    )
        except OperationFailure as exc:
            if exc.code != 20:
                raise
            logger.info(
                "MongoDB transactions are unavailable; using atomic publication writes."
            )
            result = await self.db.media_entries.update_one(
                filter_query, {"$set": media_updates}
            )
            if result.matched_count != 1:
                raise ValueError("Media entry was deleted before publishing.")
            await self.db.published_posts.insert_one(post_document)
        log_system_event(logger, "DB_RECORD_PUBLICATION", f"Recorded publication for media {media_id} as post {post.post_id}")
    
    async def _create_indexes(self):
        """Create database indexes"""
        try:
            # Admins
            await self.db.admins.create_index("telegram_user_id", unique=True)
            
            # Groups
            await self.db.groups.create_index("group_id", unique=True)
            
            # Media entries
            await self.db.media_entries.create_index("media_id", unique=True)
            indexes_cursor = await self.db.media_entries.list_indexes()
            for index in await indexes_cursor.to_list(None):
                if index.get("key") == {"secondary_bot_username": 1}:
                    await self.db.media_entries.drop_index(index["name"])
            await self.db.media_entries.create_index("status")
            await self.db.media_entries.create_index("created_by")
            await self.db.media_entries.create_index("created_at")
            
            # Upload sessions
            await self.db.upload_sessions.create_index("session_id", unique=True)
            await self.db.upload_sessions.create_index("admin_user_id")
            await self.db.upload_sessions.create_index("status")
            await self.db.upload_sessions.create_index("updated_at", expireAfterSeconds=86400)  # 24h TTL
            
            # Published posts
            await self.db.published_posts.create_index("post_id")
            await self.db.published_posts.create_index("media_entry_id")
            await self.db.upload_sessions.create_index(
                [("admin_user_id", ASCENDING), ("status", ASCENDING)]
            )
            
            logger.info("Database indexes created successfully")
        except Exception as e:
            logger.error("Failed to create MongoDB indexes (%s).", type(e).__name__)
            raise


# Global database instance
db_instance = Database()


async def init_db():
    """Initialize database connection"""
    await db_instance.connect()


async def close_db():
    """Close database connection"""
    await db_instance.close()


def get_db() -> AsyncDatabase:
    """Get database instance"""
    return db_instance.db


# Repository classes

class AdminRepository:
    """Repository for admin users"""
    
    def __init__(self, database: AsyncDatabase):
        self.collection = database.admins
    
    async def create(self, admin: AdminModel) -> AdminModel:
        """Create a new admin"""
        data = admin.model_dump(by_alias=True)
        await self.collection.insert_one(data)
        return admin
    
    async def get_by_telegram_id(self, telegram_user_id: int) -> Optional[AdminModel]:
        """Get admin by Telegram user ID"""
        data = await self.collection.find_one({"telegram_user_id": telegram_user_id})
        if data:
            return AdminModel(**data)
        return None
    
    async def list_all(self) -> List[AdminModel]:
        """List all admins"""
        cursor = self.collection.find({})
        return [AdminModel(**doc) async for doc in cursor]
    
    async def is_admin(self, telegram_user_id: int) -> bool:
        """Check if user is an admin"""
        count = await self.collection.count_documents({
            "telegram_user_id": telegram_user_id,
            "is_active": True
        })
        return count > 0


class DestinationGroupRepository:
    """Repository for destination group configurations"""
    
    def __init__(self, database: AsyncDatabase):
        self.collection = database.groups
    
    async def create(self, group: DestinationGroupModel) -> DestinationGroupModel:
        """Create a new destination group"""
        data = group.model_dump(by_alias=True)
        await self.collection.insert_one(data)
        return group
    
    async def get_by_group_id(self, group_id: int) -> Optional[DestinationGroupModel]:
        """Get group by ID"""
        data = await self.collection.find_one({"group_id": group_id})
        if data:
            return DestinationGroupModel(**data)
        return None
    
    async def list_active(self) -> List[DestinationGroupModel]:
        """List all active groups"""
        cursor = self.collection.find({"is_active": True}).sort(
            "updated_at", DESCENDING
        )
        return [DestinationGroupModel(**doc) async for doc in cursor]
    
    async def update(self, group_id: int, update_data: Dict[str, Any]) -> bool:
        """Update group configuration"""
        update_data["updated_at"] = _utc_now()
        result = await self.collection.update_one(
            {"group_id": group_id},
            {"$set": update_data}
        )
        return result.modified_count > 0

    async def deactivate_others(self, group_id: int) -> bool:
        result = await self.collection.update_many(
            {"group_id": {"$ne": group_id}, "is_active": True},
            {"$set": {"is_active": False, "updated_at": _utc_now()}},
        )
        return result.acknowledged


class MediaEntryRepository:
    """Repository for media entries"""
    
    def __init__(self, database: AsyncDatabase):
        self.collection = database.media_entries
    
    async def create(self, media_entry: MediaEntryModel) -> MediaEntryModel:
        """Create a new media entry"""
        data = media_entry.model_dump(by_alias=True)
        await self.collection.insert_one(data)
        return media_entry
    
    async def get_by_media_id(self, media_id: str) -> Optional[MediaEntryModel]:
        """Get media entry by unique ID"""
        data = await self.collection.find_one({"media_id": media_id})
        if data:
            return MediaEntryModel(**data)
        return None
    
    async def update(self, media_id: str, update_data: Dict[str, Any]) -> bool:
        """Update media entry"""
        update_data["updated_at"] = _utc_now()
        result = await self.collection.update_one(
            {"media_id": media_id},
            {"$set": update_data}
        )
        return result.modified_count > 0
    
    async def mark_published(self, media_id: str, post_id: int, deep_link: str) -> bool:
        """Mark media entry as published"""
        result = await self.collection.update_one(
            {"media_id": media_id},
            {"$set": {
                "status": MediaEntryStatus.PUBLISHED,
                "publish_status": PublishStatus.PUBLISHED,
                "published_post_id": post_id,
                "deep_link": deep_link,
                "published_at": _utc_now(),
                "updated_at": _utc_now()
            }}
        )
        return result.modified_count > 0
    
    async def delete(self, media_id: str) -> bool:
        """Soft delete media entry"""
        result = await self.collection.update_one(
            {"media_id": media_id},
            {"$set": {
                "status": MediaEntryStatus.DELETED,
                "updated_at": _utc_now()
            }}
        )
        return result.modified_count > 0
    
    async def list_by_admin(self, admin_id: int, limit: int = 50) -> List[MediaEntryModel]:
        """List media entries by admin, excluding soft-deleted ones"""
        cursor = self.collection.find(
            {"created_by": admin_id, "status": {"$ne": MediaEntryStatus.DELETED}}
        ).sort("created_at", DESCENDING).limit(limit)
        return [MediaEntryModel(**doc) async for doc in cursor]
    
    async def count_by_status(self, status: MediaEntryStatus) -> int:
        """Count media entries by status"""
        return await self.collection.count_documents({"status": status})


class UploadSessionRepository:
    """Repository for upload sessions"""
    
    def __init__(self, database: AsyncDatabase):
        self.collection = database.upload_sessions
    
    async def create(self, session: UploadSessionModel) -> UploadSessionModel:
        """Create a new upload session"""
        data = session.model_dump(by_alias=True)
        await self.collection.insert_one(data)
        return session
    
    async def get_by_session_id(self, session_id: str) -> Optional[UploadSessionModel]:
        """Get upload session by ID"""
        data = await self.collection.find_one({"session_id": session_id})
        if data:
            return UploadSessionModel(**data)
        return None
    
    async def get_by_admin(self, admin_user_id: int) -> Optional[UploadSessionModel]:
        """Get active upload session for admin"""
        data = await self.collection.find_one({
            "admin_user_id": admin_user_id,
            "status": UploadSessionStatus.ACTIVE
        })
        if data:
            return UploadSessionModel(**data)
        return None
    
    async def update(self, session_id: str, update_data: Dict[str, Any]) -> bool:
        """Update upload session"""
        update_data["updated_at"] = _utc_now()
        result = await self.collection.update_one(
            {"session_id": session_id},
            {"$set": update_data}
        )
        return result.modified_count > 0

    async def add_file(
        self,
        session_id: str,
        media_file: MediaFileModel,
        media_group_id: Optional[str],
        message_id: int,
    ) -> bool:
        update: Dict[str, Any] = {
            "$push": {
                "collected_files": media_file.model_dump(mode="json"),
                "message_ids": message_id,
            },
            "$set": {"updated_at": _utc_now()},
        }
        if media_group_id:
            update["$set"]["media_group_id"] = media_group_id
            update["$set"]["is_album"] = True
        result = await self.collection.update_one(
            {
                "session_id": session_id,
                "status": UploadSessionStatus.ACTIVE,
                "message_ids": {"$ne": message_id},
            },
            update,
        )
        return result.modified_count > 0
    
    async def complete(self, session_id: str) -> bool:
        """Mark session as completed"""
        result = await self.collection.update_one(
            {"session_id": session_id},
            {"$set": {
                "status": UploadSessionStatus.COMPLETED,
                "updated_at": _utc_now()
            }}
        )
        return result.modified_count > 0
    
    async def cancel(self, session_id: str) -> bool:
        """Cancel upload session"""
        result = await self.collection.update_one(
            {"session_id": session_id},
            {"$set": {
                "status": UploadSessionStatus.CANCELLED,
                "updated_at": _utc_now()
            }}
        )
        return result.modified_count > 0
    
    async def list_active(self) -> List[UploadSessionModel]:
        """List all active sessions"""
        cursor = self.collection.find({"status": UploadSessionStatus.ACTIVE})
        return [UploadSessionModel(**doc) async for doc in cursor]


class PublishedPostRepository:
    """Repository for published posts"""
    
    def __init__(self, database: AsyncDatabase):
        self.collection = database.published_posts
    
    async def create(self, post: PublishedPostModel) -> PublishedPostModel:
        """Create a published post record"""
        data = post.model_dump(by_alias=True)
        await self.collection.insert_one(data)
        return post
    
    async def get_by_post_id(self, post_id: int, group_id: int) -> Optional[PublishedPostModel]:
        """Get published post by message ID"""
        data = await self.collection.find_one({"post_id": post_id, "group_id": group_id})
        if data:
            return PublishedPostModel(**data)
        return None
    
    async def list_by_media(self, media_entry_id: str) -> List[PublishedPostModel]:
        """List published posts for a media entry"""
        cursor = self.collection.find({"media_entry_id": media_entry_id})
        return [PublishedPostModel(**doc) async for doc in cursor]