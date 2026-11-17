"""Shared constants"""

# Bot types
BOT_TYPE_PRIMARY = "primary"

# Preview modes
PREVIEW_MODE_AUTO = "auto"
PREVIEW_MODE_MANUAL = "manual"

# Media types
MEDIA_PHOTO = "photo"
MEDIA_VIDEO = "video"
MEDIA_GIF = "gif"
MEDIA_ANIMATION = "animation"
MEDIA_AUDIO = "audio"
MEDIA_VOICE = "voice"
MEDIA_DOCUMENT = "document"
MEDIA_VIDEO_NOTE = "video_note"
MEDIA_STICKER = "sticker"

# Session statuses
SESSION_ACTIVE = "active"
SESSION_COMPLETED = "completed"
SESSION_CANCELLED = "cancelled"
SESSION_ERROR = "error"

# Media entry statuses
STATUS_DRAFT = "draft"
STATUS_PUBLISHED = "published"
STATUS_DELETED = "deleted"

# Publish statuses
PUBLISH_PENDING = "pending"
PUBLISH_PUBLISHED = "published"
PUBLISH_FAILED = "failed"

# Error messages
ERR_NOT_ADMIN = "You are not authorized to use admin functions."
ERR_NO_ACTIVE_SESSION = "No active upload session found."
ERR_SESSION_EXPIRED = "Upload session has expired."
ERR_INVALID_MEDIA = "Invalid media file."
ERR_DOWNLOAD_FAILED = "Failed to download media file."
ERR_PREVIEW_REQUIRED = "A preview image or video is required for albums."
ERR_GROUP_NOT_CONFIGURED = "Destination group not configured."
ERR_GROUP_ACCESS_FAILED = "Bot cannot post in the destination group."