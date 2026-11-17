"""Pydantic models for MongoDB documents"""

from datetime import datetime, timezone
from typing import List, Optional, Dict, Any
from pydantic import BaseModel, Field
from enum import Enum


class MediaType(str, Enum):
    PHOTO = "photo"
    VIDEO = "video"
    GIF = "gif"
    ANIMATION = "animation"
    AUDIO = "audio"
    VOICE = "voice"
    DOCUMENT = "document"
    VIDEO_NOTE = "video_note"
    STICKER = "sticker"


class UploadSessionStatus(str, Enum):
    ACTIVE = "active"
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    ERROR = "error"


class MediaEntryStatus(str, Enum):
    DRAFT = "draft"
    PUBLISHED = "published"
    DELETED = "deleted"


class PublishStatus(str, Enum):
    PENDING = "pending"
    PUBLISHED = "published"
    FAILED = "failed"


class AdminModel(BaseModel):
    """Admin user document"""
    telegram_user_id: int
    username: Optional[str] = None
    first_name: Optional[str] = None
    last_name: Optional[str] = None
    is_active: bool = True
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class DestinationGroupModel(BaseModel):
    """Destination group configuration"""
    group_id: int
    title: Optional[str] = None
    username: Optional[str] = None
    bot_can_post: bool = False
    is_active: bool = True
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class MediaFileModel(BaseModel):
    """Individual media file within an upload"""
    file_type: str
    file_id: str
    blob_id: Optional[str] = None
    file_unique_id: Optional[str] = None
    file_size: Optional[int] = None
    width: Optional[int] = None
    height: Optional[int] = None
    duration: Optional[int] = None
    file_name: Optional[str] = None
    mime_type: Optional[str] = None
    caption: Optional[str] = None
    # For video thumbnails
    thumbnail_file_id: Optional[str] = None
    thumbnail_width: Optional[int] = None
    thumbnail_height: Optional[int] = None
    # Order in album
    order_index: int = 0
    # Additional metadata
    extra_data: Dict[str, Any] = Field(default_factory=dict)


class MediaEntryModel(BaseModel):
    """Complete media entry (single media or album)"""
    media_id: str  # Unique media ID for deep links
    title: Optional[str] = None
    description: Optional[str] = None
    caption: Optional[str] = None
    is_album: bool = False
    files: List[MediaFileModel] = Field(default_factory=list)
    status: MediaEntryStatus = MediaEntryStatus.DRAFT
    
    # Preview information
    preview_file_id: Optional[str] = None
    preview_type: Optional[str] = None  # photo, video
    preview_width: Optional[int] = None
    preview_height: Optional[int] = None
    preview_file_size: Optional[int] = None
    
    # Publishing information
    destination_group_id: Optional[int] = None
    published_post_id: Optional[int] = None
    publish_status: Optional[PublishStatus] = None
    published_at: Optional[datetime] = None
    
    # Deep link
    deep_link: Optional[str] = None
    
    created_by: int  # Admin user ID
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class UploadSessionModel(BaseModel):
    """Temporary upload session for an admin"""
    session_id: str
    admin_user_id: int
    status: UploadSessionStatus = UploadSessionStatus.ACTIVE
    caption: Optional[str] = None
    media_group_id: Optional[str] = None  # For album detection
    is_album: bool = False
    collected_files: List[MediaFileModel] = Field(default_factory=list)
    media_entry_id: Optional[str] = None
    preview_mode: Optional[str] = None  # auto, manual
    preview_confirmed: bool = False
    phase: str = "collecting"
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    message_ids: List[int] = Field(default_factory=list)


class PublishedPostModel(BaseModel):
    """Record of a published post in the destination group"""
    post_id: int  # Telegram message ID
    group_id: int
    media_entry_id: str
    preview_message_id: Optional[int] = None
    link_message_id: Optional[int] = None
    published_by: int
    published_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    deep_link: str
    caption: Optional[str] = None