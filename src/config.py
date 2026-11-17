"""Configuration management using pydantic settings"""

from typing import Annotated, List, Optional
from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


class Settings(BaseSettings):
    """Application settings loaded from environment variables"""
    
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore"
    )
    
    # MongoDB
    mongo_uri: str = Field(default="mongodb://localhost:27017", alias="MONGO_URI")
    mongo_db_name: str = Field(default="media_management", alias="MONGO_DB_NAME")
    
    # Primary Bot
    primary_bot_token: str = Field(default="", alias="PRIMARY_BOT_TOKEN")
    primary_bot_username: str = Field(default="", alias="PRIMARY_BOT_USERNAME")
    telegram_api_id: Optional[int] = Field(default=None, alias="TELEGRAM_API_ID")
    telegram_api_hash: Optional[str] = Field(default=None, alias="TELEGRAM_API_HASH")
    
    # Admin IDs
    admin_ids: Annotated[List[int], NoDecode] = Field(
        default_factory=list, alias="ADMIN_IDS"
    )
    
    # FFmpeg
    ffmpeg_path: str = Field(default="ffmpeg", alias="FFMPEG_PATH")
    telegram_api_base_url: Optional[str] = Field(default=None, alias="TELEGRAM_API_BASE_URL")
    telegram_api_local: bool = Field(default=False, alias="TELEGRAM_API_LOCAL")

    # Remote thumbnail worker (deployed on the Alte VPS)
    thumbnail_worker_url: Optional[str] = Field(default=None, alias="THUMBNAIL_WORKER_URL")
    thumbnail_worker_secret: Optional[str] = Field(default=None, alias="THUMBNAIL_WORKER_SECRET")

    # Logging
    log_level: str = Field(default="INFO", alias="LOG_LEVEL")
    log_file: str = Field(default="media_bot.log", alias="LOG_FILE")
    
    @field_validator("admin_ids", mode="before")
    @classmethod
    def parse_admin_ids(cls, value):
        if isinstance(value, str):
            return [int(item.strip()) for item in value.split(",") if item.strip()]
        return value
    
    def get_admin_ids(self) -> List[int]:
        """Parse admin IDs from string"""
        if isinstance(self.admin_ids, list):
            return self.admin_ids
        return []
    
    def is_admin(self, user_id: int) -> bool:
        """Check if user is an admin"""
        return user_id in self.get_admin_ids()


settings = Settings()
