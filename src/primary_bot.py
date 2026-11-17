"""Primary bot: admin configuration, media intake, previews, and publishing."""

import asyncio
import html
import logging
import re
import time
import uuid
from typing import Any, Optional

from aiogram import Bot, Dispatcher, F, Router
from aiogram.exceptions import TelegramAPIError, TelegramRetryAfter
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery,
    BufferedInputFile,
    InputMediaAudio,
    InputMediaDocument,
    InputMediaPhoto,
    InputMediaVideo,
    Message,
)
from pymongo.errors import PyMongoError

from src.config import settings
from src.database import (
    AdminRepository,
    DestinationGroupRepository,
    MediaEntryRepository,
    PublishedPostRepository,
    UploadSessionRepository,
    db_instance,
    get_db,
)
from src.deep_links import generate_deep_link
from src.keyboard import (
    get_admin_main_keyboard,
    get_cancel_keyboard,
    get_cancel_preview_keyboard,
    get_delete_confirm_keyboard,
    get_media_list_keyboard,
    get_preview_confirm_keyboard,
    get_preview_selection_keyboard,
    get_upload_caption_choice_keyboard,
    get_upload_controls_keyboard,
    get_upload_photo_choice_keyboard,
)
from src.models import (
    AdminModel,
    DestinationGroupModel,
    MediaEntryModel,
    MediaEntryStatus,
    MediaFileModel,
    MediaType,
    PublishStatus,
    PublishedPostModel,
    UploadSessionModel,
)
from src.telegram_api import create_bot
from src.thumbnail_client import ThumbnailWorkerError, request_video_thumbnail

logger = logging.getLogger(__name__)

from src.utils.logger import (  # noqa: E402
    log_admin_action,
    log_system_event,
    log_error,
    log_user_action,
)

_MEDIA_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
SUPPORTED_CONTENT_TYPES = (
    "photo",
    "video",
    "animation",
    "document",
    "audio",
    "voice",
    "video_note",
    "sticker",
)


class PrimaryBotStates(StatesGroup):
    waiting_group_id = State()
    waiting_media = State()
    waiting_manual_preview = State()
    waiting_upload_caption = State()
    waiting_caption_edit = State()


class PrimaryBot:
    def __init__(self) -> None:
        self.bot: Optional[Bot] = None
        self.dp: Optional[Dispatcher] = None
        self.router: Optional[Router] = None
        self._admin_locks: dict[int, asyncio.Lock] = {}
        self._album_receipts: dict[tuple[int, str], tuple[Message, float]] = {}

    async def initialize(self) -> None:
        log_system_event(logger, "PRIMARY_BOT_INIT", "Initializing primary bot")
        if not settings.primary_bot_token:
            log_error(logger, "PRIMARY_BOT_INIT", None, "PRIMARY_BOT_TOKEN not configured")
            raise RuntimeError("PRIMARY_BOT_TOKEN must be configured.")
        self.bot = create_bot(settings.primary_bot_token)
        self.dp = Dispatcher()
        self.router = Router()
        self._register_handlers()
        self.dp.include_router(self.router)
        try:
            me = await self.bot.get_me()
            settings.primary_bot_username = me.username or ""
            log_system_event(logger, "PRIMARY_BOT_INITIALIZED", f"Bot initialized as @{me.username}")
        except TelegramAPIError:
            log_error(logger, "PRIMARY_BOT_INIT", None, "Could not validate PRIMARY_BOT_TOKEN with Telegram")
            await self.bot.session.close()
            self.bot = None
            raise RuntimeError("Could not validate PRIMARY_BOT_TOKEN with Telegram.")

    def _register_handlers(self) -> None:
        assert self.router is not None
        self.router.message.register(
            self.handle_deep_link_start, CommandStart(deep_link=True)
        )
        for name, handler in (
            ("start", self.cmd_start),
            ("config", self.cmd_config),
            ("upload", self.cmd_upload),
            ("done", self.cmd_done),
            ("cancel", self.cmd_cancel),
            ("status", self.cmd_status),
            ("media", self.cmd_media),
            ("delete", self.cmd_delete),
            ("help", self.cmd_help),
            ("republish", self.cmd_republish),
        ):
            command = CommandStart() if name == "start" else Command(name)
            self.router.message.register(handler, command)

        self.router.message.register(
            self.handle_config_group, PrimaryBotStates.waiting_group_id
        )
        self.router.message.register(
            self.handle_caption_edit, PrimaryBotStates.waiting_caption_edit
        )
        self.router.message.register(
            self.handle_upload_caption, PrimaryBotStates.waiting_upload_caption
        )
        self.router.message.register(
            self.handle_media, F.content_type.in_(SUPPORTED_CONTENT_TYPES)
        )

        callbacks = (
            ("admin_config", self.cb_config),
            ("admin_upload", self.cb_upload),
            ("admin_status", self.cb_status),
            ("admin_media", self.cb_media),
            ("admin_delete", self.cb_delete),
            ("admin_help", self.cb_help),
            ("admin_back", self.cb_back),
            ("upload_done", self.cb_done),
            ("preview_auto", self.cb_preview_auto),
            ("preview_manual", self.cb_preview_manual),
            ("upload_photo_preview_yes", self.cb_upload_photo_preview_yes),
            ("upload_photo_preview_no", self.cb_upload_photo_preview_no),
            ("upload_caption_yes", self.cb_upload_caption_yes),
            ("upload_caption_no", self.cb_upload_caption_no),
            ("cancel_upload", self.cb_cancel_upload),
            ("republish:", self.cb_republish_button),
            ("edit_caption:", self.cb_edit_caption),
            ("media_detail:", self.cb_media_detail),
            ("confirm_preview:", self.cb_confirm_preview),
            ("replace_preview:", self.cb_replace_preview),
            ("cancel_preview:", self.cb_cancel_preview),
            ("delete_confirm:", self.cb_delete_confirm),
            ("delete_cancel:", self.cb_delete_cancel),
        )
        for prefix, handler in callbacks:
            if prefix.endswith(":"):
                self.router.callback_query.register(
                    handler, F.data.startswith(prefix)
                )
            else:
                self.router.callback_query.register(handler, F.data == prefix)

    async def start_polling(self) -> None:
        if self.bot and self.dp:
            await self.dp.start_polling(self.bot)

    async def stop(self) -> None:
        if self.bot:
            await self.bot.session.close()

    def _repos(self) -> dict[str, Any]:
        database = get_db()
        return {
            "admins": AdminRepository(database),
            "groups": DestinationGroupRepository(database),
            "media": MediaEntryRepository(database),
            "sessions": UploadSessionRepository(database),
            "posts": PublishedPostRepository(database),
        }

    async def _is_admin(self, user_id: int) -> bool:
        if settings.is_admin(user_id):
            return True
        return await self._repos()["admins"].is_admin(user_id)

    async def _require_admin(
        self, message: Message, user_id: Optional[int] = None
    ) -> bool:
        if user_id is None and message.from_user:
            user_id = message.from_user.id
        if user_id is not None and await self._is_admin(user_id):
            return True
        await message.answer("Baka, you are not an admin.")
        return False

    async def _require_callback_admin(self, callback: CallbackQuery) -> bool:
        if await self._is_admin(callback.from_user.id):
            return True
        await callback.answer("Baka, you are not an admin.", show_alert=True)
        return False

    def _lock_for(self, user_id: int) -> asyncio.Lock:
        return self._admin_locks.setdefault(user_id, asyncio.Lock())

    async def _active_group(self, repos: dict[str, Any]):
        groups = await repos["groups"].list_active()
        return groups[0] if groups else None

    async def _send_menu(self, message: Message) -> None:
        repos = self._repos()
        groups = await repos["groups"].list_active()
        await message.answer(
            "Media Management\n"
            f"Destination groups: {len(groups)}\n\n"
            "Choose an action or use /help.",
            reply_markup=get_admin_main_keyboard(),
        )

    async def cmd_start(self, message: Message, state: FSMContext) -> None:
        if not await self._require_admin(message):
            return
        log_admin_action(logger, message.from_user.id, "CMD_START", "Admin opened main menu")
        if settings.is_admin(message.from_user.id):
            await self._repos()["admins"].collection.update_one(
                {"telegram_user_id": message.from_user.id},
                {
                    "$setOnInsert": AdminModel(
                        telegram_user_id=message.from_user.id,
                        username=message.from_user.username,
                        first_name=message.from_user.first_name,
                        last_name=message.from_user.last_name,
                    ).model_dump(mode="python")
                },
                upsert=True,
            )
        await state.clear()
        await self._send_menu(message)

    async def handle_deep_link_start(self, message: Message) -> None:
        parts = (message.text or "").split(maxsplit=1)
        media_id = parts[1].strip() if len(parts) == 2 else ""
        if not _MEDIA_ID_PATTERN.fullmatch(media_id):
            await message.answer("This media link is invalid.")
            return
        if not message.from_user:
            return
        log_user_action(
            logger,
            message.from_user.id,
            "MEDIA_LINK_ACCESS",
            f"User accessing media {media_id}",
        )
        await self._deliver_media(message, media_id)

    async def cmd_config(
        self,
        message: Message,
        state: FSMContext,
        admin_user_id: Optional[int] = None,
    ) -> None:
        if not await self._require_admin(message, admin_user_id):
            return
        user_id = admin_user_id if admin_user_id is not None else message.from_user.id
        log_admin_action(logger, user_id, "CMD_CONFIG", "Admin started group configuration")
        await state.set_state(PrimaryBotStates.waiting_group_id)
        await message.answer(
            "Send the destination group ID or forward a message from that group.",
            reply_markup=get_cancel_keyboard(),
        )

    async def cmd_upload(
        self,
        message: Message,
        state: FSMContext,
        admin_user_id: Optional[int] = None,
    ) -> None:
        if not await self._require_admin(message, admin_user_id):
            return
        user_id = admin_user_id if admin_user_id is not None else message.from_user.id
        log_admin_action(logger, user_id, "CMD_UPLOAD", "Admin started upload session")
        repos = self._repos()
        group = await self._active_group(repos)
        if not group:
            await message.answer(
                "Configure a destination group with /config before uploading."
            )
            return
        async with self._lock_for(user_id):
            session = await repos["sessions"].get_by_admin(user_id)
            if session:
                if session.phase == "preview_confirmation" and session.media_entry_id:
                    entry = await repos["media"].get_by_media_id(session.media_entry_id)
                    if entry and entry.preview_file_id:
                        await state.set_state(PrimaryBotStates.waiting_media)
                        await self._send_preview_confirmation(
                            message, entry.preview_file_id, entry.media_id,
                            MediaType(entry.preview_type) if entry.preview_type else MediaType.PHOTO,
                        )
                        return
                if session.phase == "preview_selection":
                    await state.set_state(PrimaryBotStates.waiting_media)
                    await message.answer(
                        "Your upload is ready for preview selection.",
                        reply_markup=get_preview_selection_keyboard(),
                    )
                    return
                if session.phase == "preview_photo_choice":
                    await state.set_state(PrimaryBotStates.waiting_media)
                    await self._prompt_uploaded_photo_choice(message, state, session)
                    return
                if session.phase == "waiting_preview":
                    await state.set_state(PrimaryBotStates.waiting_manual_preview)
                    await message.answer(
                        "Your upload is waiting for a preview photo. Send one photo or cancel the upload.",
                        reply_markup=get_cancel_keyboard(),
                    )
                    return
                if session.phase == "caption_choice":
                    await state.set_state(PrimaryBotStates.waiting_media)
                    await message.answer(
                        self._caption_choice_prompt(session),
                        reply_markup=get_upload_caption_choice_keyboard(
                            bool(self._existing_upload_caption(session))
                        ),
                    )
                    return
                if session.phase == "waiting_caption":
                    await state.set_state(PrimaryBotStates.waiting_upload_caption)
                    await message.answer(
                        self._caption_input_prompt(session),
                        reply_markup=get_cancel_keyboard(),
                    )
                    return
                if session.collected_files:
                    count = len(session.collected_files)
                    item_label = "item" if count == 1 else "items"
                    prompt = (
                        f"{count} {item_label} received. "
                        "If you are sending an album, wait for all its items, then tap Done."
                    )
                    keyboard = get_upload_controls_keyboard()
                else:
                    prompt = (
                        "Your upload is ready. Send one media item or one Telegram album. "
                        "After it is received, tap Done to continue."
                    )
                    keyboard = get_cancel_keyboard()
                await message.answer(prompt, reply_markup=keyboard)
                await state.set_state(
                    PrimaryBotStates.waiting_manual_preview
                    if session.phase == "waiting_preview"
                    else PrimaryBotStates.waiting_media
                )
                return
            session = UploadSessionModel(
                session_id=uuid.uuid4().hex,
                admin_user_id=user_id,
            )
            await repos["sessions"].create(session)
            await state.set_state(PrimaryBotStates.waiting_media)
        await message.answer(
            "Upload started.\n\n"
            "Send one media item or one Telegram album. If you send an album, wait until "
            "all items are received. Tap Done (or send /done) to set the group-post "
            "caption and choose a preview. Nothing is published until you confirm.",
            reply_markup=get_cancel_keyboard(),
        )

    async def cmd_done(self, message: Message, state: FSMContext) -> None:
        if not await self._require_admin(message):
            return
        log_admin_action(logger, message.from_user.id, "CMD_DONE", "Admin finished upload and requested preview selection")
        repos = self._repos()
        async with self._lock_for(message.from_user.id):
            session = await repos["sessions"].get_by_admin(message.from_user.id)
            if not session or not session.collected_files:
                await message.answer("No uploaded media found. Use /upload first.")
                return
            if session.phase == "waiting_preview":
                await message.answer(
                    "This album requires a separate photo preview. Send a photo."
                )
                return
            await repos["sessions"].update(
                session.session_id, {"phase": "caption_choice"}
            )
        await state.set_state(PrimaryBotStates.waiting_media)
        await message.answer(
            self._caption_choice_prompt(session),
            reply_markup=get_upload_caption_choice_keyboard(
                bool(self._existing_upload_caption(session))
            ),
        )

    async def cb_done(self, callback: CallbackQuery, state: FSMContext) -> None:
        if not await self._require_callback_admin(callback):
            return
        await callback.answer()
        log_admin_action(logger, callback.from_user.id, "CB_DONE", "Admin tapped Done to finish upload")
        repos = self._repos()
        async with self._lock_for(callback.from_user.id):
            session = await repos["sessions"].get_by_admin(callback.from_user.id)
            if not session or not session.collected_files:
                await callback.message.answer("No uploaded media found. Use /upload first.")
                return
            if session.phase == "waiting_preview":
                await callback.message.answer(
                    "Send a separate album preview first."
                )
                return
            await repos["sessions"].update(
                session.session_id, {"phase": "caption_choice"}
            )
        await state.set_state(PrimaryBotStates.waiting_media)
        await callback.message.edit_text(
            self._caption_choice_prompt(session),
            reply_markup=get_upload_caption_choice_keyboard(
                bool(self._existing_upload_caption(session))
            ),
        )

    @staticmethod
    def _existing_upload_caption(session: UploadSessionModel) -> Optional[str]:
        for media_file in sorted(
            session.collected_files, key=lambda item: item.order_index
        ):
            caption = (media_file.caption or "").strip()
            if caption:
                return caption
        return None

    def _caption_choice_prompt(self, session: UploadSessionModel) -> str:
        caption = session.caption or self._existing_upload_caption(session)
        if caption:
            return (
                f"Current caption:\n{caption}\n\n"
                "Would you like to append more text to the group post?"
            )
        return "Would you like to add a caption to the group post?"

    def _caption_input_prompt(self, session: UploadSessionModel) -> str:
        if session.caption or self._existing_upload_caption(session):
            return (
                "Send the text to append after the existing caption "
                "(up to 900 characters total)."
            )
        return "Send the caption for the group post (up to 900 characters)."

    async def _prompt_uploaded_photo_choice(
        self, message: Message, state: FSMContext, session: UploadSessionModel
    ) -> None:
        photo = self._first_upload_photo(session)
        if not photo:
            await self._repos()["sessions"].update(
                session.session_id, {"phase": "preview_selection"}
            )
            await state.set_state(PrimaryBotStates.waiting_media)
            await message.answer(
                "Caption step complete. Choose a preview option.",
                reply_markup=get_preview_selection_keyboard(),
            )
            return

        await self._repos()["sessions"].update(
            session.session_id, {"phase": "preview_photo_choice"}
        )
        await state.set_state(PrimaryBotStates.waiting_media)
        await message.answer_photo(
            photo=photo.file_id,
            caption="Your upload contains this photo. Use it as the preview?",
            reply_markup=get_upload_photo_choice_keyboard(),
        )

    async def cb_upload_caption_yes(
        self, callback: CallbackQuery, state: FSMContext
    ) -> None:
        if not await self._require_callback_admin(callback):
            return
        await callback.answer()
        session = await self._repos()["sessions"].get_by_admin(callback.from_user.id)
        if not session or not session.collected_files:
            await callback.message.edit_text("Upload session not found.")
            return
        await self._repos()["sessions"].update(
            session.session_id, {"phase": "waiting_caption"}
        )
        await state.set_state(PrimaryBotStates.waiting_upload_caption)
        await callback.message.edit_text(
            self._caption_input_prompt(session),
            reply_markup=get_cancel_keyboard(),
        )

    async def cb_upload_caption_no(
        self, callback: CallbackQuery, state: FSMContext
    ) -> None:
        if not await self._require_callback_admin(callback):
            return
        await callback.answer()
        repos = self._repos()
        session = await repos["sessions"].get_by_admin(callback.from_user.id)
        if not session or not session.collected_files:
            await callback.message.edit_text("Upload session not found.")
            return
        caption = session.caption or self._existing_upload_caption(session)
        await repos["sessions"].update(
            session.session_id,
            {"caption": caption, "phase": "caption_saved"},
        )
        session.caption = caption
        await state.set_state(PrimaryBotStates.waiting_media)
        await callback.message.edit_text("Caption step complete.")
        await self._prompt_uploaded_photo_choice(callback.message, state, session)

    async def handle_upload_caption(
        self, message: Message, state: FSMContext
    ) -> None:
        if not await self._require_admin(message):
            return
        added_caption = (message.text or "").strip()
        if not added_caption:
            await message.answer("Please send caption text, or use Cancel.")
            return
        repos = self._repos()
        session = await repos["sessions"].get_by_admin(message.from_user.id)
        if not session or not session.collected_files:
            await state.clear()
            await message.answer("Upload session not found. Start again with /upload.")
            return

        existing_caption = session.caption or self._existing_upload_caption(session)
        caption = (
            f"{existing_caption}\n\n{added_caption}"
            if existing_caption
            else added_caption
        )
        if len(caption) > 900:
            await message.answer(
                f"The complete caption would be {len(caption)} characters. "
                "Keep it within 900 characters and send it again."
            )
            return

        await repos["sessions"].update(
            session.session_id,
            {"caption": caption, "phase": "caption_saved"},
        )
        session.caption = caption
        await state.set_state(PrimaryBotStates.waiting_media)
        await message.answer("Caption saved.")
        await self._prompt_uploaded_photo_choice(message, state, session)

    async def cmd_cancel(self, message: Message, state: FSMContext) -> None:
        if not await self._require_admin(message):
            return
        log_admin_action(logger, message.from_user.id, "CMD_CANCEL", "Admin cancelled upload session")
        await self._cancel_session(message.from_user.id)
        await state.clear()
        await message.answer("Upload cancelled.", reply_markup=get_admin_main_keyboard())

    async def _cancel_session(self, user_id: int) -> None:
        repos = self._repos()
        session = await repos["sessions"].get_by_admin(user_id)
        if not session:
            return
        log_admin_action(logger, user_id, "CANCEL_SESSION", f"Cancelling upload session {session.session_id} with {len(session.collected_files)} file(s)")
        for item in session.collected_files:
            if item.blob_id:
                await db_instance.delete_file(item.blob_id)
        if session.media_entry_id:
            await repos["media"].delete(session.media_entry_id)
        await repos["sessions"].cancel(session.session_id)

    async def cmd_status(
        self, message: Message, admin_user_id: Optional[int] = None
    ) -> None:
        if not await self._require_admin(message, admin_user_id):
            return
        user_id = admin_user_id if admin_user_id is not None else message.from_user.id
        log_admin_action(logger, user_id, "CMD_STATUS", "Admin checked system status")
        repos = self._repos()
        drafts = await repos["media"].count_by_status(MediaEntryStatus.DRAFT)
        published = await repos["media"].count_by_status(MediaEntryStatus.PUBLISHED)
        session = await repos["sessions"].get_by_admin(user_id)
        active = f"\nYour active session: {len(session.collected_files)} file(s)" if session else ""
        await message.answer(
            f"Status\nDraft media: {drafts}\nPublished media: {published}{active}"
        )

    async def cmd_media(
        self, message: Message, admin_user_id: Optional[int] = None
    ) -> None:
        if not await self._require_admin(message, admin_user_id):
            return
        user_id = admin_user_id if admin_user_id is not None else message.from_user.id
        log_admin_action(logger, user_id, "CMD_MEDIA", "Admin listed media entries")
        entries = await self._repos()["media"].list_by_admin(user_id)
        if not entries:
            await message.answer("No media entries found.")
            return
        items = [
            {
                "media_id": entry.media_id,
                "title": entry.title or entry.caption or "Untitled",
                "status": entry.status.value,
                "is_album": entry.is_album,
            }
            for entry in entries
        ]
        await message.answer("Select a media entry:", reply_markup=get_media_list_keyboard(items))

    async def cmd_delete(
        self, message: Message, admin_user_id: Optional[int] = None
    ) -> None:
        if not await self._require_admin(message, admin_user_id):
            return
        user_id = admin_user_id if admin_user_id is not None else message.from_user.id
        parts = (
            (message.text or "").split(maxsplit=1)
            if admin_user_id is None
            else []
        )
        if len(parts) == 2:
            entry = await self._owned_entry(parts[1], user_id)
            if not entry:
                await message.answer("Media entry not found.")
                return
            log_admin_action(logger, user_id, "CMD_DELETE", f"Admin requested deletion of media {entry.media_id}")
            await message.answer(
                f"Delete media {entry.media_id}?",
                reply_markup=get_delete_confirm_keyboard(entry.media_id),
            )
            return
        await self.cmd_media(message, admin_user_id)

    async def cmd_republish(self, message: Message) -> None:
        if not await self._require_admin(message):
            return
        parts = (message.text or "").split(maxsplit=1)
        if len(parts) != 2:
            await message.answer("Usage: /republish MEDIA_ID")
            return
        entry = await self._owned_entry(parts[1], message.from_user.id)
        if not entry or entry.status == MediaEntryStatus.DELETED:
            await message.answer("Media entry not found or deleted.")
            return
        log_admin_action(logger, message.from_user.id, "CMD_REPUBLISH", f"Admin republished media {entry.media_id}")
        await self._publish_to_group(message, entry, self._repos())

    async def cmd_help(
        self, message: Message, admin_user_id: Optional[int] = None
    ) -> None:
        if not await self._require_admin(message, admin_user_id):
            return
        user_id = admin_user_id if admin_user_id is not None else message.from_user.id
        log_admin_action(logger, user_id, "CMD_HELP", "Admin requested help")
        await message.answer(
            "Commands:\n/start — admin menu\n"
            "/config — configure the destination group\n"
            "/upload — start one media/album upload\n/done — choose preview\n"
            "/cancel — cancel the current upload\n/status — system status\n"
            "/media — list and manage media\n/delete MEDIA_ID — delete media\n"
            "/republish MEDIA_ID — publish an existing entry again\n"
            "/help — this message\n\n"
            "Album items must arrive as one Telegram media group and albums always "
            "require a separate preview. The Primary Bot delivers originals directly "
            "from Telegram file IDs without downloading."
        )

    async def handle_config_group(self, message: Message, state: FSMContext) -> None:
        if not await self._require_admin(message):
            return
        forward = getattr(message, "forward_from_chat", None)
        try:
            group_id = forward.id if forward else int((message.text or "").strip())
        except ValueError:
            await message.answer("Send a numeric group ID (for example -1001234567890).")
            return
        try:
            assert self.bot is not None
            primary = await self.bot.get_me()
            chat = await self.bot.get_chat(group_id)
            member = await self.bot.get_chat_member(group_id, primary.id)
            if member.status not in ("administrator", "creator"):
                raise ValueError("The Primary Bot must be a group administrator.")
            if getattr(member, "can_post_messages", True) is False:
                raise ValueError("The Primary Bot does not have permission to publish.")
        except (TelegramAPIError, ValueError):
            await message.answer(
                "The Primary Bot cannot publish to that group. Add it as an administrator "
                "with permission to post, then send the group ID again."
            )
            return

        repos = self._repos()
        group = DestinationGroupModel(
            group_id=group_id,
            title=chat.title,
            username=chat.username,
            bot_can_post=True,
        )
        try:
            existing_group = await repos["groups"].get_by_group_id(group_id)
            if existing_group:
                await repos["groups"].update(
                    group_id,
                    {
                        "title": group.title,
                        "username": group.username,
                        "bot_can_post": True,
                        "is_active": True,
                    },
                )
            else:
                await repos["groups"].create(group)
            if not await repos["groups"].deactivate_others(group_id):
                raise RuntimeError("Could not deactivate previous destination groups.")
        except (PyMongoError, RuntimeError) as exc:
            log_error(
                logger,
                "CONFIG_GROUP_SAVED",
                message.from_user.id,
                f"Could not finish saving group {group_id}: {exc}",
            )
            await message.answer(
                "The group was verified but its configuration could not be fully "
                "saved. Check MongoDB and run /config again."
            )
            return
        log_admin_action(
            logger,
            message.from_user.id,
            "CONFIG_GROUP_SAVED",
            f"Destination group saved: {group_id} ({group.title})",
        )
        await state.clear()
        await message.answer(
            f"Destination group {group_id} configured for the Primary Bot.",
            reply_markup=get_admin_main_keyboard(),
        )

    async def handle_media(self, message: Message, state: FSMContext) -> None:
        if not message.from_user or not await self._is_admin(message.from_user.id):
            return
        current_state = await state.get_state()
        if current_state == PrimaryBotStates.waiting_manual_preview.state:
            await self.handle_manual_preview(message, state)
            return

        receipt: Optional[Message] = None
        repos = self._repos()
        try:
            async with self._lock_for(message.from_user.id):
                receipt = await self._get_media_receipt(message)
                log_admin_action(
                    logger,
                    message.from_user.id,
                    "MEDIA_RECEIVED",
                    f"Received {message.content_type} message_id={message.message_id}"
                )
                session = await repos["sessions"].get_by_admin(message.from_user.id)
                if not session:
                    await receipt.edit_text("Use /upload before sending media.")
                    return
                if session.phase != "collecting":
                    await receipt.edit_text(
                        "This upload is complete. Choose a preview or cancel it."
                    )
                    return
                media_group_id = message.media_group_id
                if session.collected_files:
                    first_group = session.media_group_id
                    if not first_group or media_group_id != first_group:
                        await receipt.edit_text(
                            "Each upload session accepts one file or one Telegram album. "
                            "Use /done for the current upload or /cancel to start over."
                        )
                        return

                try:
                    media_file = await self._extract_media_file_info(message)
                    media_file.order_index = message.message_id
                    # No download/store — just reuse the Telegram file_id directly.
                    # This keeps media receipt under ~2-3 seconds.
                    added = await repos["sessions"].add_file(
                        session.session_id,
                        media_file,
                        media_group_id,
                        message.message_id,
                    )
                    if not added:
                        await receipt.edit_text("This media was already received.")
                        return
                except (
                    TelegramAPIError,
                    OSError,
                    RuntimeError,
                    ValueError,
                    PyMongoError,
                ) as exc:
                    logger.error(
                        "Could not process an uploaded media file (%s).",
                        type(exc).__name__,
                    )
                    await receipt.edit_text(
                        "Media details could not be saved. Check MongoDB and retry with /upload."
                    )
                    return

                refreshed = await repos["sessions"].get_by_session_id(session.session_id)
                count = len(refreshed.collected_files) if refreshed else 1
                if refreshed and refreshed.is_album:
                    item_label = "item" if count == 1 else "items"
                    confirmation = (
                        f"Received {count} {item_label} in this album. "
                        "Wait for all album items, "
                        "then tap Done."
                    )
                else:
                    confirmation = "Media received. Tap Done to choose a preview."
                log_admin_action(logger, message.from_user.id, "MEDIA_SAVED", f"Added media to session {session.session_id}, total files={count}")
                await receipt.edit_text(
                    confirmation,
                    reply_markup=get_upload_controls_keyboard(),
                )
        except PyMongoError as exc:
            logger.error(
                "Could not update upload session for admin %s (%s).",
                message.from_user.id,
                type(exc).__name__,
            )
            error_text = (
                "Media could not be added to the upload session. "
                "Check MongoDB and try again."
            )
            if receipt:
                await receipt.edit_text(error_text)
            else:
                await message.answer(error_text)

    async def _get_media_receipt(self, message: Message) -> Message:
        if not message.from_user:
            raise ValueError("An upload receipt requires an admin sender.")
        if not message.media_group_id:
            return await message.answer("Media received. Saving its Telegram reference...")

        key = (message.from_user.id, message.media_group_id)
        now = time.monotonic()
        expired = [
            receipt_key
            for receipt_key, (_, last_used) in self._album_receipts.items()
            if now - last_used > 300
        ]
        for receipt_key in expired:
            self._album_receipts.pop(receipt_key, None)

        cached = self._album_receipts.get(key)
        if cached:
            receipt, _ = cached
            self._album_receipts[key] = (receipt, now)
            return receipt

        receipt = await message.answer("Receiving album. Saving its media references...")
        self._album_receipts[key] = (receipt, now)
        return receipt

    async def _extract_media_file_info(self, message: Message) -> MediaFileModel:
        if message.photo:
            item = message.photo[-1]
            return MediaFileModel(
                file_type=MediaType.PHOTO,
                file_id=item.file_id,
                file_unique_id=item.file_unique_id,
                file_size=item.file_size,
                width=item.width,
                height=item.height,
                caption=message.caption,
            )
        for attr, media_type in (
            ("video", MediaType.VIDEO),
            ("animation", MediaType.ANIMATION),
            ("document", MediaType.DOCUMENT),
            ("audio", MediaType.AUDIO),
            ("voice", MediaType.VOICE),
            ("video_note", MediaType.VIDEO_NOTE),
            ("sticker", MediaType.STICKER),
        ):
            item = getattr(message, attr)
            if item:
                thumb = getattr(item, "thumbnail", None)
                return MediaFileModel(
                    file_type=media_type,
                    file_id=item.file_id,
                    file_unique_id=item.file_unique_id,
                    file_size=item.file_size,
                    width=getattr(item, "width", None),
                    height=getattr(item, "height", None),
                    duration=getattr(item, "duration", None),
                    file_name=getattr(item, "file_name", None),
                    mime_type=getattr(item, "mime_type", None),
                    caption=message.caption,
                    thumbnail_file_id=thumb.file_id if thumb else None,
                    thumbnail_width=thumb.width if thumb else None,
                    thumbnail_height=thumb.height if thumb else None,
                )
        raise ValueError("Unsupported media type")

    async def cb_preview_auto(self, callback: CallbackQuery, state: FSMContext) -> None:
        if not await self._require_callback_admin(callback):
            return
        await callback.answer()
        repos = self._repos()
        session = await repos["sessions"].get_by_admin(callback.from_user.id)
        if not session or not session.collected_files:
            await callback.message.answer("Upload session not found.")
            return

        video_file = self._first_video(session)
        if video_file:
            await self._generate_video_preview(
                callback.message, state, session, video_file, callback.from_user.id
            )
            return

        media_file = self._first_upload_photo(session)
        if not media_file:
            await self._request_manual_preview(callback, state, session)
            return

        media_id = await self._create_draft(
            callback.from_user.id, session, media_file.file_id, MediaType.PHOTO
        )
        await callback.message.edit_text("Review the preview below.")
        await self._send_preview_confirmation(
            callback.message, media_file.file_id, media_id, MediaType.PHOTO
        )

    @staticmethod
    def _first_upload_photo(session: UploadSessionModel) -> Optional[MediaFileModel]:
        files = sorted(session.collected_files, key=lambda item: item.order_index)
        return next(
            (item for item in files if item.file_type == MediaType.PHOTO),
            None,
        )

    @staticmethod
    def _first_video(session: UploadSessionModel) -> Optional[MediaFileModel]:
        files = sorted(session.collected_files, key=lambda item: item.order_index)
        return next(
            (item for item in files if PrimaryBot._is_video_media(item)),
            None,
        )

    @staticmethod
    def _is_video_media(media_file: MediaFileModel) -> bool:
        return media_file.file_type in (
            MediaType.VIDEO,
            MediaType.VIDEO_NOTE,
            MediaType.ANIMATION,
        ) or (
            media_file.file_type == MediaType.DOCUMENT
            and (media_file.mime_type or "").lower().startswith("video/")
        )

    async def _generate_video_preview(
        self,
        target_message: Any,
        state: FSMContext,
        session: UploadSessionModel,
        video_file: MediaFileModel,
        admin_id: int,
    ) -> None:
        await self._edit_text_or_caption(
            target_message,
            "Generating a preview from the first 4 seconds of the video. This may take a little while.",
            reply_markup=None,
        )
        try:
            image_bytes = await request_video_thumbnail(video_file.file_id)
        except ThumbnailWorkerError as exc:
            logger.warning("Automatic video preview failed: %s", exc)
            await self._edit_text_or_caption(
                target_message,
                "Automatic thumbnail generation failed. You can choose Manual Preview and send a photo, or check the Alte worker setup.",
                reply_markup=get_preview_selection_keyboard(),
            )
            return

        preview_message = await target_message.answer_photo(
            photo=BufferedInputFile(image_bytes, filename="video-preview.jpg"),
            caption="Generated from the first 4 seconds. Preparing approval…",
        )
        if not preview_message.photo:
            await preview_message.edit_caption(
                caption="Telegram did not return the generated preview image. Try again."
            )
            return

        photo = preview_message.photo[-1]
        media_id = await self._create_draft(
            admin_id,
            session,
            photo.file_id,
            MediaType.PHOTO,
            photo.width,
            photo.height,
            photo.file_size,
        )
        await state.set_state(PrimaryBotStates.waiting_media)
        await preview_message.edit_caption(
            caption="This is the generated preview. Continue to publish?",
            reply_markup=get_preview_confirm_keyboard(media_id),
        )

    async def cb_upload_photo_preview_yes(
        self, callback: CallbackQuery, state: FSMContext
    ) -> None:
        if not await self._require_callback_admin(callback):
            return
        await callback.answer()
        session = await self._repos()["sessions"].get_by_admin(callback.from_user.id)
        upload_photo = self._first_upload_photo(session) if session else None
        if not session or not upload_photo:
            await self._edit_text_or_caption(
                callback.message,
                "The uploaded photo is no longer available. Start the upload again.",
                reply_markup=None,
            )
            return

        media_id = await self._create_draft(
            callback.from_user.id,
            session,
            upload_photo.file_id,
            MediaType.PHOTO,
            upload_photo.width,
            upload_photo.height,
            upload_photo.file_size,
        )
        await state.set_state(PrimaryBotStates.waiting_media)
        await self._edit_text_or_caption(
            callback.message,
            "This is the preview. Continue to publish?",
            reply_markup=get_preview_confirm_keyboard(media_id),
        )

    async def cb_upload_photo_preview_no(
        self, callback: CallbackQuery, state: FSMContext
    ) -> None:
        if not await self._require_callback_admin(callback):
            return
        await callback.answer()
        session = await self._repos()["sessions"].get_by_admin(callback.from_user.id)
        if not session or not session.collected_files:
            await self._edit_text_or_caption(
                callback.message,
                "The upload is no longer available. Start again with /upload.",
                reply_markup=None,
            )
            return
        await self._repos()["sessions"].update(
            session.session_id, {"phase": "preview_selection"}
        )
        await self._edit_text_or_caption(
            callback.message,
            "Okay. Choose AUTO for an automatic preview or MANUAL to send a different photo.",
            reply_markup=get_preview_selection_keyboard(),
        )

    async def _request_manual_preview(
        self, callback: CallbackQuery, state: FSMContext, session: UploadSessionModel
    ) -> None:
        await self._repos()["sessions"].update(
            session.session_id, {"phase": "waiting_preview"}
        )
        await state.set_state(PrimaryBotStates.waiting_manual_preview)
        reason = (
            "This album has no photo to use as its preview."
            if session.is_album
            else "This media type needs a separate photo preview."
        )
        await callback.message.edit_text(
            f"{reason} Send a photo.",
            reply_markup=get_cancel_keyboard(),
        )

    async def cb_preview_manual(self, callback: CallbackQuery, state: FSMContext) -> None:
        if not await self._require_callback_admin(callback):
            return
        await callback.answer()
        session = await self._repos()["sessions"].get_by_admin(callback.from_user.id)
        if not session:
            await callback.message.answer("Upload session not found.")
            return
        await self._repos()["sessions"].update(
            session.session_id, {"phase": "waiting_preview"}
        )
        await state.set_state(PrimaryBotStates.waiting_manual_preview)
        await callback.message.edit_text(
            "Send a photo to use as the preview.",
            reply_markup=get_cancel_keyboard(),
        )

    async def handle_manual_preview(self, message: Message, state: FSMContext) -> None:
        if not message.from_user or not await self._is_admin(message.from_user.id):
            return
        data = await state.get_data()
        replace_media_id = data.get("replace_media_id")
        if not message.photo:
            await message.answer("Please send a photo for the preview; videos aren't processed.")
            return
        log_admin_action(
            logger,
            message.from_user.id,
            "PREVIEW_MANUAL",
            "Admin sent manual preview photo"
        )
        preview = MediaFileModel(
            file_type=MediaType.PHOTO,
            file_id=message.photo[-1].file_id,
            width=message.photo[-1].width,
            height=message.photo[-1].height,
            file_size=message.photo[-1].file_size,
        )

        if replace_media_id:
            entry = await self._owned_entry(replace_media_id, message.from_user.id)
            if not entry:
                await state.clear()
                await message.answer("Media entry not found.")
                return
            await self._repos()["media"].update(
                entry.media_id,
                {
                    "preview_file_id": preview.file_id,
                    "preview_type": MediaType.PHOTO,
                    "preview_width": preview.width,
                    "preview_height": preview.height,
                    "preview_file_size": preview.file_size,
                    "publish_status": PublishStatus.PENDING,
                },
            )
            entry.preview_file_id = preview.file_id
            entry.preview_type = MediaType.PHOTO
            entry.preview_width = preview.width
            entry.preview_height = preview.height
            entry.preview_file_size = preview.file_size
            await state.set_state(PrimaryBotStates.waiting_media)
            await self._send_preview_confirmation(
                message, preview.file_id, entry.media_id, MediaType.PHOTO
            )
            return

        repos = self._repos()
        session = await repos["sessions"].get_by_admin(message.from_user.id)
        if not session:
            await state.clear()
            await message.answer("Upload session expired. Start again with /upload.")
            return
        media_id = await self._create_draft(
            message.from_user.id, session, preview.file_id, MediaType.PHOTO,
            preview.width, preview.height, preview.file_size,
        )
        await repos["sessions"].update(
            session.session_id, {"phase": "preview_confirmation"}
        )
        await state.set_state(PrimaryBotStates.waiting_media)
        await self._send_preview_confirmation(message, preview.file_id, media_id, MediaType.PHOTO)

    async def _send_preview_confirmation(
        self, message: Any, preview_file_id: str, media_id: str, preview_type: MediaType = MediaType.PHOTO
    ) -> None:
        if preview_type == MediaType.VIDEO:
            await message.answer_video(
                video=preview_file_id,
                caption="This is the preview. Continue to publish?",
                reply_markup=get_preview_confirm_keyboard(media_id),
            )
        else:
            await message.answer_photo(
                photo=preview_file_id,
                caption="This is the preview. Continue to publish?",
                reply_markup=get_preview_confirm_keyboard(media_id),
            )

    async def _create_draft(
        self,
        admin_id: int,
        session: UploadSessionModel,
        preview_file_id: str,
        preview_type: MediaType,
        width: Optional[int] = None,
        height: Optional[int] = None,
        file_size: Optional[int] = None,
    ) -> str:
        repos = self._repos()
        group = await self._active_group(repos)
        if not group:
            raise RuntimeError("Configure a destination group with /config first.")
        media_id = f"m{uuid.uuid4().hex[:20]}"
        files = sorted(session.collected_files, key=lambda item: item.order_index)
        entry = MediaEntryModel(
            media_id=media_id,
            caption=(
                session.caption
                if session.caption is not None
                else self._existing_upload_caption(session)
            ),
            files=files,
            is_album=session.is_album,
            preview_file_id=preview_file_id,
            preview_type=preview_type,
            preview_width=width,
            preview_height=height,
            preview_file_size=file_size,
            destination_group_id=group.group_id,
            created_by=admin_id,
        )
        await repos["media"].create(entry)
        await repos["sessions"].update(
            session.session_id,
            {
                "media_entry_id": media_id,
                "preview_confirmed": False,
                "phase": "preview_confirmation",
            },
        )
        session.media_entry_id = media_id
        return media_id

    async def cb_confirm_preview(
        self, callback: CallbackQuery, state: FSMContext
    ) -> None:
        if not await self._require_callback_admin(callback):
            return
        media_id = callback.data.split(":", 1)[1]
        entry = await self._owned_entry(media_id, callback.from_user.id)
        if (
            not entry
            or entry.status == MediaEntryStatus.DELETED
            or not entry.preview_file_id
        ):
            await callback.answer("Media or preview not found.", show_alert=True)
            return
        await callback.answer("Publishing…")
        log_admin_action(
            logger,
            callback.from_user.id,
            "PREVIEW_CONFIRM_PUBLISH",
            f"Admin confirmed and publishing media {entry.media_id}"
        )
        await self._publish_to_group(callback, entry, self._repos())
        await state.clear()

    async def cb_replace_preview(
        self, callback: CallbackQuery, state: FSMContext
    ) -> None:
        if not await self._require_callback_admin(callback):
            return
        media_id = callback.data.split(":", 1)[1]
        entry = await self._owned_entry(media_id, callback.from_user.id)
        if not entry:
            await callback.answer("Media not found.", show_alert=True)
            return
        await state.update_data(
            replace_media_id=media_id,
            original_preview_file_id=entry.preview_file_id,
            original_preview_type=entry.preview_type,
            original_preview_width=entry.preview_width,
            original_preview_height=entry.preview_height,
            original_preview_file_size=entry.preview_file_size,
        )
        await state.set_state(PrimaryBotStates.waiting_manual_preview)
        await self._edit_text_or_caption(
            callback.message,
            "Send a replacement preview photo.",
            reply_markup=get_cancel_preview_keyboard(media_id),
        )
        log_admin_action(logger, callback.from_user.id, "CB_REPLACE_PREVIEW", f"Admin requested preview replacement for media {media_id}")
        await callback.answer()

    async def cb_cancel_preview(
        self, callback: CallbackQuery, state: FSMContext
    ) -> None:
        if not await self._require_callback_admin(callback):
            return
        await callback.answer()
        entry = await self._owned_entry(
            callback.data.split(":", 1)[1], callback.from_user.id
        )
        data = await state.get_data()
        replacing_media_id = data.get("replace_media_id")
        if entry and replacing_media_id == entry.media_id:
            await self._repos()["media"].update(
                entry.media_id,
                {
                    "preview_file_id": data.get("original_preview_file_id"),
                    "preview_type": data.get("original_preview_type"),
                    "preview_width": data.get("original_preview_width"),
                    "preview_height": data.get("original_preview_height"),
                    "preview_file_size": data.get("original_preview_file_size"),
                },
            )
        elif entry and entry.status == MediaEntryStatus.DRAFT:
            await self._repos()["media"].delete(entry.media_id)
        if not replacing_media_id:
            await self._cancel_session(callback.from_user.id)
        await state.clear()
        log_admin_action(
            logger, callback.from_user.id, "CB_CANCEL_PREVIEW", "Admin cancelled preview operation"
        )
        current_text = (
            getattr(callback.message, "caption", None)
            if self._message_has_media(callback.message)
            else getattr(callback.message, "text", None)
        )
        if (
            current_text != "Preview cancelled."
            or getattr(callback.message, "reply_markup", None) is not None
        ):
            await self._edit_text_or_caption(callback.message, "Preview cancelled.")

    async def cb_cancel_upload(
        self, callback: CallbackQuery, state: FSMContext
    ) -> None:
        if not await self._require_callback_admin(callback):
            return
        await self._cancel_session(callback.from_user.id)
        await state.clear()
        await self._edit_text_or_caption(
            callback.message, "Upload cancelled.", reply_markup=None
        )
        await callback.answer()
        log_admin_action(logger, callback.from_user.id, "CB_CANCEL_UPLOAD", "Admin cancelled upload via callback")

    async def _owned_entry(self, media_id: str, user_id: int):
        entry = await self._repos()["media"].get_by_media_id(media_id)
        return entry if entry and entry.created_by == user_id else None

    async def cb_media_detail(self, callback: CallbackQuery) -> None:
        if not await self._require_callback_admin(callback):
            return
        media_id = callback.data.split(":", 1)[1]
        entry = await self._owned_entry(media_id, callback.from_user.id)
        if not entry:
            await callback.answer("Media not found.", show_alert=True)
            return
        await callback.message.edit_text(
            f"Media ID: {entry.media_id}\n"
            f"Title: {entry.title or 'Untitled'}\n"
            f"Status: {entry.status.value}\n"
            f"Album: {'yes' if entry.is_album else 'no'}\n"
            f"Files: {len(entry.files)}\n"
            f"Caption: {entry.caption or '(none)'}\n"
            f"Access link: {entry.deep_link or '(not published)'}",
            reply_markup=self._detail_keyboard(entry.media_id),
        )
        log_admin_action(
            logger, callback.from_user.id, "CB_MEDIA_DETAIL", f"Admin viewed details for media {entry.media_id}"
        )
        await callback.answer()

    @staticmethod
    def _detail_keyboard(media_id: str):
        from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

        return InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="Edit caption", callback_data=f"edit_caption:{media_id}")],
                [InlineKeyboardButton(text="Replace preview", callback_data=f"replace_preview:{media_id}")],
                [InlineKeyboardButton(text="Republish", callback_data=f"republish:{media_id}")],
                [InlineKeyboardButton(text="Delete", callback_data=f"delete_confirm:{media_id}")],
                [InlineKeyboardButton(text="Back", callback_data="admin_back")],
            ]
        )

    async def cb_edit_caption(
        self, callback: CallbackQuery, state: FSMContext
    ) -> None:
        if not await self._require_callback_admin(callback):
            return
        media_id = callback.data.split(":", 1)[1]
        if not await self._owned_entry(media_id, callback.from_user.id):
            await callback.answer("Media not found.", show_alert=True)
            return
        await state.update_data(edit_caption_media_id=media_id)
        await state.set_state(PrimaryBotStates.waiting_caption_edit)
        await callback.message.answer("Send the new group-post caption (up to 900 characters).")
        log_admin_action(
            logger, callback.from_user.id, "CB_EDIT_CAPTION", f"Admin started caption edit for media {media_id}"
        )
        await callback.answer()

    async def handle_caption_edit(self, message: Message, state: FSMContext) -> None:
        if not await self._require_admin(message):
            return
        caption = (message.text or "").strip()
        if len(caption) > 900:
            await message.answer("Caption is too long. Use at most 900 characters.")
            return
        data = await state.get_data()
        entry = await self._owned_entry(
            data.get("edit_caption_media_id", ""), message.from_user.id
        )
        if not entry:
            await state.clear()
            await message.answer("Media entry not found.")
            return
        await self._repos()["media"].update(entry.media_id, {"caption": caption})
        entry.caption = caption
        await state.clear()
        log_admin_action(
            logger, message.from_user.id, "CAPTION_EDITED", f"Caption updated for media {entry.media_id}"
        )
        await self._publish_to_group(message, entry, self._repos())

    async def cb_republish_button(self, callback: CallbackQuery) -> None:
        if not await self._require_callback_admin(callback):
            return
        entry = await self._owned_entry(
            callback.data.split(":", 1)[1], callback.from_user.id
        )
        if not entry or entry.status == MediaEntryStatus.DELETED:
            await callback.answer("Media not found.", show_alert=True)
            return
        await callback.answer("Publishing…")
        log_admin_action(
            logger, callback.from_user.id, "CB_REPUBLISH", f"Admin republished media {entry.media_id}"
        )
        await self._publish_to_group(callback, entry, self._repos())

    async def cb_delete_confirm(self, callback: CallbackQuery) -> None:
        if not await self._require_callback_admin(callback):
            return
        media_id = callback.data.split(":", 1)[1]
        entry = await self._owned_entry(media_id, callback.from_user.id)
        if not entry:
            await callback.answer("Media not found.", show_alert=True)
            return
        log_admin_action(
            logger, callback.from_user.id, "CB_DELETE_CONFIRM", f"Admin confirmed deletion of media {media_id}"
        )
        await self._repos()["media"].delete(media_id)
        await callback.message.edit_text("Media entry deleted.")
        await callback.answer()

    async def cb_delete_cancel(self, callback: CallbackQuery) -> None:
        if not await self._require_callback_admin(callback):
            return
        await callback.message.edit_text("Deletion cancelled.")
        await callback.answer()

    async def cb_config(self, callback: CallbackQuery, state: FSMContext) -> None:
        if await self._require_callback_admin(callback):
            await self.cmd_config(
                callback.message, state, admin_user_id=callback.from_user.id
            )
        await callback.answer()

    async def cb_upload(self, callback: CallbackQuery, state: FSMContext) -> None:
        if await self._require_callback_admin(callback):
            await self.cmd_upload(
                callback.message, state, admin_user_id=callback.from_user.id
            )
        await callback.answer()

    async def cb_status(self, callback: CallbackQuery) -> None:
        if await self._require_callback_admin(callback):
            await self.cmd_status(
                callback.message, admin_user_id=callback.from_user.id
            )
        await callback.answer()

    async def cb_media(self, callback: CallbackQuery) -> None:
        if await self._require_callback_admin(callback):
            await self.cmd_media(
                callback.message, admin_user_id=callback.from_user.id
            )
        await callback.answer()

    async def cb_delete(self, callback: CallbackQuery) -> None:
        if await self._require_callback_admin(callback):
            await self.cmd_delete(
                callback.message, admin_user_id=callback.from_user.id
            )
        await callback.answer()

    async def cb_help(self, callback: CallbackQuery) -> None:
        if await self._require_callback_admin(callback):
            await self.cmd_help(
                callback.message, admin_user_id=callback.from_user.id
            )
        await callback.answer()

    async def cb_back(self, callback: CallbackQuery, state: FSMContext) -> None:
        if await self._require_callback_admin(callback):
            await state.clear()
            await callback.message.edit_text(
                "Main menu", reply_markup=get_admin_main_keyboard()
            )
        await callback.answer()

    async def _publish_to_group(
        self, admin_message: Any, entry: MediaEntryModel, repos: dict[str, Any]
    ) -> None:
        try:
            if entry.status == MediaEntryStatus.DELETED:
                raise ValueError("Deleted media cannot be published.")
            group = (
                await repos["groups"].get_by_group_id(entry.destination_group_id)
                if entry.destination_group_id
                else None
            )
            if not group or not group.is_active:
                raise ValueError("The selected destination group is no longer active.")
            deep_link = generate_deep_link(entry.media_id)
            escaped_link = html.escape(deep_link, quote=True)
            caption_parts = []
            if entry.caption and entry.caption.strip():
                caption_parts.append(html.escape(entry.caption[:900]))
            caption_parts.append(f'<a href="{escaped_link}">{escaped_link}</a>')
            caption = "\n\n".join(caption_parts)
            sent = await self._send_group_preview(
                group.group_id, entry, caption
            )
            post = PublishedPostModel(
                post_id=sent.message_id,
                group_id=group.group_id,
                media_entry_id=entry.media_id,
                preview_message_id=sent.message_id,
                published_by=entry.created_by,
                published_at=sent.date,
                deep_link=deep_link,
                caption=caption,
            )
            await db_instance.record_publication(
                entry.media_id,
                {
                    "status": MediaEntryStatus.PUBLISHED,
                    "publish_status": PublishStatus.PUBLISHED,
                    "published_post_id": sent.message_id,
                    "published_at": sent.date,
                    "deep_link": deep_link,
                    "updated_at": sent.date,
                },
                post,
            )
            session = await repos["sessions"].get_by_admin(entry.created_by)
            if session and session.media_entry_id == entry.media_id:
                await repos["sessions"].complete(session.session_id)
            await self._notify_admin(
                admin_message,
                f"Published successfully.\nMedia ID: {entry.media_id}\n{deep_link}",
            )
            log_admin_action(
                logger,
                entry.created_by,
                "PUBLISH_SUCCESS",
                f"Published media {entry.media_id} to group {group.group_id} via @{settings.primary_bot_username} (post_id={sent.message_id})"
            )
        except (TelegramAPIError, ValueError, RuntimeError, PyMongoError) as exc:
            log_error(
                logger,
                "PUBLISH_FAILED",
                entry.created_by,
                f"Failed to publish media {entry.media_id}: {exc}",
            )
            logger.error(
                "Group publication failed for media %s (%s): %s",
                entry.media_id,
                type(exc).__name__,
                exc,
            )
            await repos["media"].update(
                entry.media_id, {"publish_status": PublishStatus.FAILED}
            )
            await self._notify_admin(
                admin_message,
                "Publishing failed. Verify the Primary Bot can post to the configured "
                "destination group, then use /republish MEDIA_ID to retry.",
            )

    async def _deliver_media(self, message: Message, media_id: str) -> None:
        entry = await MediaEntryRepository(get_db()).get_by_media_id(media_id)
        if not entry or entry.status != MediaEntryStatus.PUBLISHED:
            await message.answer("This media is unavailable or has been removed.")
            return
        if not entry.files:
            await message.answer("The original media is unavailable.")
            return
        if self.bot is None:
            raise RuntimeError("The Primary Bot is not initialized.")
        try:
            log_user_action(
                logger,
                message.from_user.id,
                "MEDIA_DELIVERY_START",
                f"Starting delivery of media {media_id} ({len(entry.files)} file(s))",
            )
            files = sorted(entry.files, key=lambda item: item.order_index)
            if entry.is_album and len(files) > 1:
                await self._send_original_album_to_user(message.chat.id, files)
            else:
                for media_file in files:
                    await self._send_original_to_user(message.chat.id, media_file)
            description = "\n".join(
                item for item in (entry.title, entry.description) if item
            )
            if description:
                await message.answer(description)
            log_user_action(
                logger,
                message.from_user.id,
                "MEDIA_DELIVERED",
                f"Delivered {len(entry.files)} original file(s) for media {media_id}",
            )
        except (TelegramAPIError, RuntimeError, ValueError, PyMongoError) as exc:
            log_error(
                logger,
                "MEDIA_DELIVERY_FAILED",
                message.from_user.id,
                f"Failed to deliver media {media_id}: {exc}",
            )
            await message.answer(
                "Media delivery failed. Please try again later or contact the administrator."
            )

    async def _send_original_album_to_user(
        self, chat_id: int, files: list[MediaFileModel]
    ) -> None:
        assert self.bot is not None

        file_types = {media_file.file_type for media_file in files}
        photo_video_types = {MediaType.PHOTO, MediaType.VIDEO}
        if not (
            file_types <= photo_video_types
            or file_types == {MediaType.DOCUMENT}
            or file_types == {MediaType.AUDIO}
        ):
            raise ValueError("Stored album contains an unsupported media combination.")

        media = []
        for media_file in files:
            common = {
                "media": media_file.file_id,
                "caption": media_file.caption,
            }
            if media_file.file_type == MediaType.PHOTO:
                media.append(InputMediaPhoto(**common))
            elif media_file.file_type == MediaType.VIDEO:
                media.append(
                    InputMediaVideo(
                        **common,
                        width=media_file.width,
                        height=media_file.height,
                        duration=media_file.duration,
                    )
                )
            elif media_file.file_type == MediaType.DOCUMENT:
                media.append(InputMediaDocument(**common))
            elif media_file.file_type == MediaType.AUDIO:
                media.append(
                    InputMediaAudio(**common, duration=media_file.duration)
                )

        await self.bot.send_media_group(chat_id=chat_id, media=media)

    async def _send_original_to_user(
        self, chat_id: int, media_file: MediaFileModel
    ) -> Message:
        assert self.bot is not None

        common: dict[str, Any] = {"chat_id": chat_id}
        if media_file.caption:
            common["caption"] = media_file.caption

        if media_file.file_type == MediaType.PHOTO:
            return await self.bot.send_photo(photo=media_file.file_id, **common)
        if media_file.file_type == MediaType.VIDEO:
            return await self.bot.send_video(
                video=media_file.file_id,
                width=media_file.width,
                height=media_file.height,
                duration=media_file.duration,
                **common,
            )
        if media_file.file_type == MediaType.DOCUMENT:
            return await self.bot.send_document(
                document=media_file.file_id, **common
            )
        if media_file.file_type in (MediaType.GIF, MediaType.ANIMATION):
            return await self.bot.send_animation(
                animation=media_file.file_id, **common
            )
        if media_file.file_type == MediaType.AUDIO:
            return await self.bot.send_audio(
                audio=media_file.file_id,
                duration=media_file.duration,
                **common,
            )
        if media_file.file_type == MediaType.VOICE:
            return await self.bot.send_voice(
                voice=media_file.file_id,
                duration=media_file.duration,
                **common,
            )
        if media_file.file_type == MediaType.VIDEO_NOTE:
            return await self.bot.send_video_note(
                chat_id=chat_id,
                video_note=media_file.file_id,
                duration=media_file.duration,
            )
        if media_file.file_type == MediaType.STICKER:
            return await self.bot.send_sticker(
                chat_id=chat_id,
                sticker=media_file.file_id,
            )
        raise ValueError(f"Unsupported stored media type: {media_file.file_type}")

    async def _send_group_preview(
        self, group_id: int, entry: MediaEntryModel, caption: str
    ):
        assert self.bot is not None

        async def send():
            if entry.preview_type == MediaType.PHOTO:
                return await self.bot.send_photo(
                    chat_id=group_id,
                    photo=entry.preview_file_id,
                    caption=caption,
                    parse_mode="HTML",
                )
            if entry.preview_type == MediaType.VIDEO:
                return await self.bot.send_video(
                    chat_id=group_id,
                    video=entry.preview_file_id,
                    caption=caption,
                    parse_mode="HTML",
                )
            raise ValueError("A photo or video preview is required.")

        try:
            return await send()
        except TelegramRetryAfter as exc:
            if exc.retry_after > 30:
                raise
            await asyncio.sleep(exc.retry_after)
            return await send()

    @staticmethod
    def _message_has_media(message: Any) -> bool:
        return any(
            getattr(message, attribute, None)
            for attribute in ("photo", "video", "animation", "document", "audio")
        )

    async def _edit_text_or_caption(
        self, message: Any, text: str, reply_markup: Any = None
    ) -> None:
        if self._message_has_media(message):
            await message.edit_caption(caption=text, reply_markup=reply_markup)
        else:
            await message.edit_text(text, reply_markup=reply_markup)

    async def _notify_admin(self, target: Any, text: str) -> None:
        if isinstance(target, CallbackQuery):
            await self._edit_text_or_caption(
                target.message, text, reply_markup=get_admin_main_keyboard()
            )
        else:
            await target.answer(text, reply_markup=get_admin_main_keyboard())


async def create_primary_bot() -> None:
    log_system_event(logger, "PRIMARY_BOT_START", "Starting primary bot service")
    primary = PrimaryBot()
    try:
        await primary.initialize()
        await primary.start_polling()
    finally:
        await primary.stop()
        log_system_event(logger, "PRIMARY_BOT_STOP", "Primary bot service stopped")
