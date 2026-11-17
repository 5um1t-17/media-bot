import unittest
from datetime import datetime
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from bson import ObjectId
from pymongo.errors import OperationFailure

from src.deep_links import extract_media_id_from_deep_link, generate_deep_link
from src.database import Database
from src.models import (
    DestinationGroupModel,
    MediaEntryModel,
    MediaEntryStatus,
    MediaFileModel,
    MediaType,
    PublishedPostModel,
    UploadSessionModel,
)
from src.primary_bot import PrimaryBot, PrimaryBotStates
from src.media_processing import MediaProcessor


class DeepLinkTests(unittest.TestCase):
    def test_round_trip_and_reject_invalid_username_or_id(self):
        link = generate_deep_link("m0123456789abcdef", "@media_bot")
        self.assertEqual(
            extract_media_id_from_deep_link(link), "m0123456789abcdef"
        )
        self.assertIsNone(extract_media_id_from_deep_link("https://example.com/?start=x"))
        with self.assertRaises(ValueError):
            generate_deep_link("bad/id", "media_bot")


class PrimaryWorkflowTests(unittest.IsolatedAsyncioTestCase):
    async def test_initialize_constructs_primary_bot(self):
        primary = PrimaryBot()
        bot = SimpleNamespace(
            get_me=AsyncMock(return_value=SimpleNamespace(username="primary_bot")),
            session=SimpleNamespace(close=AsyncMock()),
        )

        with patch("src.primary_bot.settings.primary_bot_token", "123456:example"), patch(
            "src.primary_bot.create_bot", return_value=bot
        ) as create_bot:
            await primary.initialize()

        create_bot.assert_called_once_with("123456:example")
        bot.get_me.assert_awaited_once()
        self.assertEqual(primary.dp is not None, True)

    async def test_plain_start_rejects_non_admin_without_payload(self):
        primary = PrimaryBot()
        primary._is_admin = AsyncMock(return_value=False)
        message = SimpleNamespace(
            from_user=SimpleNamespace(id=7),
            answer=AsyncMock(),
        )

        await primary.cmd_start(message, _FakeState())

        message.answer.assert_awaited_once_with("Baka, you are not an admin.")

    async def test_config_saves_destination_group(self):
        primary = PrimaryBot()
        primary._is_admin = AsyncMock(return_value=True)
        primary.bot = SimpleNamespace(
            get_me=AsyncMock(return_value=SimpleNamespace(id=1)),
            get_chat=AsyncMock(
                return_value=SimpleNamespace(
                    title="Destination", username=None
                )
            ),
            get_chat_member=AsyncMock(
                return_value=SimpleNamespace(
                    status="administrator", can_post_messages=True
                )
            ),
        )
        message = SimpleNamespace(
            text="-1001",
            forward_from_chat=None,
            from_user=SimpleNamespace(id=7),
            answer=AsyncMock(),
        )
        state = _FakeState()
        groups = SimpleNamespace(
            get_by_group_id=AsyncMock(return_value=None),
            create=AsyncMock(),
            deactivate_others=AsyncMock(return_value=True),
        )
        primary._repos = lambda: {"groups": groups}

        await primary.handle_config_group(message, state)

        group = groups.create.await_args.args[0]
        self.assertEqual(group.group_id, -1001)
        self.assertEqual(group.title, "Destination")
        self.assertTrue(group.bot_can_post)
        groups.deactivate_others.assert_awaited_once_with(-1001)
        state.clear.assert_awaited_once()
        self.assertIn("configured for the Primary Bot", message.answer.await_args.args[0])

    async def test_upload_prompt_only_shows_cancel_before_media_arrives(self):
        primary = PrimaryBot()
        primary._require_admin = AsyncMock(return_value=True)
        primary._active_group = AsyncMock(
            return_value=DestinationGroupModel(group_id=-1001, bot_can_post=True)
        )
        sessions = SimpleNamespace(
            get_by_admin=AsyncMock(return_value=None),
            create=AsyncMock(),
        )
        primary._repos = lambda: {"sessions": sessions}
        message = SimpleNamespace(
            from_user=SimpleNamespace(id=7),
            answer=AsyncMock(),
        )

        await primary.cmd_upload(message, _FakeState())

        markup = message.answer.await_args.kwargs["reply_markup"]
        callbacks = [
            button.callback_data
            for row in markup.inline_keyboard
            for button in row
        ]
        self.assertEqual(callbacks, ["cancel_upload"])
        self.assertIn("Upload started", message.answer.await_args.args[0])

    async def test_media_is_saved_as_telegram_file_id_without_download(self):
        primary = PrimaryBot()
        primary._is_admin = AsyncMock(return_value=True)
        session = UploadSessionModel(
            session_id="s1", admin_user_id=7, phase="collecting"
        )
        receipt = SimpleNamespace(edit_text=AsyncMock())
        sessions = SimpleNamespace(
            get_by_admin=AsyncMock(return_value=session),
            get_by_session_id=AsyncMock(return_value=session),
        )

        async def add_file(_session_id, media_file, _media_group_id, _message_id):
            session.collected_files.append(media_file)
            return True

        sessions.add_file = AsyncMock(side_effect=add_file)
        primary._repos = lambda: {"sessions": sessions}
        message = SimpleNamespace(
            from_user=SimpleNamespace(id=7),
            photo=[
                SimpleNamespace(
                    file_id="photo-id",
                    file_unique_id="photo-unique",
                    file_size=20,
                    width=100,
                    height=80,
                )
            ],
            video=None,
            animation=None,
            document=None,
            audio=None,
            voice=None,
            video_note=None,
            sticker=None,
            caption=None,
            content_type="photo",
            media_group_id=None,
            message_id=10,
            answer=AsyncMock(return_value=receipt),
        )

        state = SimpleNamespace(get_state=AsyncMock(return_value=None))
        with patch("src.primary_bot.db_instance.store_file", new=AsyncMock()) as store_file, patch(
            "src.primary_bot.db_instance.copy_file_to_path", new=AsyncMock()
        ) as copy_file, self.assertLogs("src.primary_bot", level="INFO") as captured:
            await primary.handle_media(message, state)

        store_file.assert_not_awaited()
        copy_file.assert_not_awaited()
        self.assertNotIn("photo-id", "\n".join(captured.output))
        self.assertEqual(session.collected_files[0].file_id, "photo-id")
        self.assertIsNone(session.collected_files[0].blob_id)
        receipt.edit_text.assert_awaited_once()
        self.assertIn("Media received", receipt.edit_text.await_args.args[0])
        reply_markup = receipt.edit_text.await_args.kwargs["reply_markup"]
        self.assertEqual(
            reply_markup.inline_keyboard[0][0].callback_data,
            "upload_done",
        )
        self.assertEqual(
            reply_markup.inline_keyboard[1][0].callback_data,
            "cancel_upload",
        )

    async def test_album_updates_reuse_one_receipt_message(self):
        primary = PrimaryBot()
        primary._is_admin = AsyncMock(return_value=True)
        session = UploadSessionModel(
            session_id="s1", admin_user_id=7, phase="collecting"
        )
        receipt = SimpleNamespace(edit_text=AsyncMock())
        sessions = SimpleNamespace(
            get_by_admin=AsyncMock(return_value=session),
            get_by_session_id=AsyncMock(return_value=session),
        )

        async def add_file(_session_id, media_file, media_group_id, _message_id):
            session.collected_files.append(media_file)
            session.media_group_id = media_group_id
            session.is_album = bool(media_group_id)
            return True

        sessions.add_file = AsyncMock(side_effect=add_file)
        primary._repos = lambda: {"sessions": sessions}
        state = SimpleNamespace(get_state=AsyncMock(return_value=None))
        messages = []
        for message_id in range(10, 13):
            message = SimpleNamespace(
                from_user=SimpleNamespace(id=7),
                photo=[
                    SimpleNamespace(
                        file_id=f"photo-{message_id}",
                        file_unique_id=f"unique-{message_id}",
                        file_size=20,
                        width=100,
                        height=80,
                    )
                ],
                video=None,
                animation=None,
                document=None,
                audio=None,
                voice=None,
                video_note=None,
                sticker=None,
                caption=None,
                content_type="photo",
                media_group_id="album-1",
                message_id=message_id,
                answer=AsyncMock(return_value=receipt),
            )
            messages.append(message)

        for message in messages:
            await primary.handle_media(message, state)

        self.assertEqual(sum(message.answer.await_count for message in messages), 1)
        self.assertEqual(receipt.edit_text.await_count, 3)
        self.assertIn("Received 3 items", receipt.edit_text.await_args.args[0])

    async def test_unauthorized_start_gets_only_admin_denial(self):
        primary = PrimaryBot()
        primary._is_admin = AsyncMock(return_value=False)
        message = SimpleNamespace(
            from_user=SimpleNamespace(id=42),
            answer=AsyncMock(),
        )
        await primary.cmd_start(message, _FakeState())

        message.answer.assert_awaited_once_with("Baka, you are not an admin.")

    async def test_done_button_asks_whether_to_add_a_caption(self):
        primary = PrimaryBot()
        session = UploadSessionModel(
            session_id="s1",
            admin_user_id=7,
            collected_files=[
                MediaFileModel(file_type=MediaType.PHOTO, file_id="photo")
            ],
        )
        repos = _fake_repos(session)
        primary._repos = lambda: repos
        callback = _fake_callback()
        callback.data = "upload_done"

        async def get_by_admin(user_id):
            callback.answer.assert_awaited_once_with()
            return session

        repos["sessions"].get_by_admin.side_effect = get_by_admin

        await primary.cb_done(callback, _FakeState())

        repos["sessions"].update.assert_awaited_once_with(
            "s1", {"phase": "caption_choice"}
        )
        callback.message.edit_text.assert_awaited_once()
        self.assertIn(
            "add a caption",
            callback.message.edit_text.await_args.args[0],
        )
        self.assertEqual(
            [
                button.callback_data
                for row in callback.message.edit_text.await_args.kwargs[
                    "reply_markup"
                ].inline_keyboard
                for button in row
            ],
            ["upload_caption_yes", "upload_caption_no", "cancel_upload"],
        )

    async def test_done_button_offers_to_append_existing_caption(self):
        primary = PrimaryBot()
        session = UploadSessionModel(
            session_id="s1",
            admin_user_id=7,
            collected_files=[
                MediaFileModel(
                    file_type=MediaType.PHOTO,
                    file_id="photo",
                    caption="Original caption",
                )
            ],
        )
        repos = _fake_repos(session)
        primary._repos = lambda: repos
        callback = _fake_callback()
        callback.data = "upload_done"

        await primary.cb_done(callback, _FakeState())

        self.assertIn("Original caption", callback.message.edit_text.await_args.args[0])
        self.assertIn("append", callback.message.edit_text.await_args.args[0])
        labels = [
            button.text
            for row in callback.message.edit_text.await_args.kwargs[
                "reply_markup"
            ].inline_keyboard
            for button in row
        ]
        self.assertEqual(labels[:2], ["➕ Append caption", "Keep existing"])

    async def test_upload_caption_appends_to_original_caption(self):
        primary = PrimaryBot()
        session = UploadSessionModel(
            session_id="s1",
            admin_user_id=7,
            phase="waiting_caption",
            collected_files=[
                MediaFileModel(
                    file_type=MediaType.PHOTO,
                    file_id="photo",
                    caption="Original caption",
                )
            ],
        )
        repos = _fake_repos(session)
        primary._repos = lambda: repos
        message = SimpleNamespace(
            from_user=SimpleNamespace(id=7),
            text="Additional caption",
            answer=AsyncMock(),
        )
        state = _FakeState()

        await primary.handle_upload_caption(message, state)

        repos["sessions"].update.assert_awaited_once_with(
            "s1",
            {
                "caption": "Original caption\n\nAdditional caption",
                "phase": "preview_selection",
            },
        )
        state.set_state.assert_awaited_once_with(PrimaryBotStates.waiting_media)
        self.assertIn(
            "Caption saved",
            message.answer.await_args.args[0],
        )

    async def test_upload_button_uses_clicking_admin_not_bot_message_sender(self):
        primary = PrimaryBot()
        callback = _fake_callback()
        callback.message = SimpleNamespace(
            from_user=SimpleNamespace(id=999),
            answer=AsyncMock(),
        )
        sessions = SimpleNamespace(
            get_by_admin=AsyncMock(return_value=None),
            create=AsyncMock(),
        )
        primary._repos = lambda: {"sessions": sessions}
        primary._active_group = AsyncMock(return_value=object())

        async def is_admin(user_id):
            return user_id == 7

        primary._is_admin = AsyncMock(side_effect=is_admin)

        await primary.cb_upload(callback, _FakeState())

        created_session = sessions.create.await_args.args[0]
        self.assertEqual(created_session.admin_user_id, 7)
        callback.message.answer.assert_awaited_once()

    async def test_deleted_media_cannot_be_confirmed_for_publication(self):
        primary = PrimaryBot()
        primary._is_admin = AsyncMock(return_value=True)
        primary._owned_entry = AsyncMock(
            return_value=MediaEntryModel(
                media_id="m-deleted",
                status=MediaEntryStatus.DELETED,
                preview_file_id="preview",
                created_by=7,
            )
        )
        primary._publish_to_group = AsyncMock()
        callback = _fake_callback()
        callback.data = "confirm_preview:m-deleted"

        await primary.cb_confirm_preview(callback, _FakeState())

        callback.answer.assert_awaited_once_with(
            "Media or preview not found.", show_alert=True
        )
        primary._publish_to_group.assert_not_awaited()

    async def test_cancel_preview_skips_edit_when_already_cancelled(self):
        primary = PrimaryBot()
        primary._is_admin = AsyncMock(return_value=True)
        primary._owned_entry = AsyncMock(return_value=None)
        primary._cancel_session = AsyncMock()
        callback = _fake_callback()
        callback.data = "cancel_preview:m1"
        callback.message = SimpleNamespace(
            text="Preview cancelled.",
            reply_markup=None,
            edit_text=AsyncMock(),
        )
        state = SimpleNamespace(
            clear=AsyncMock(),
            get_data=AsyncMock(return_value={}),
        )

        await primary.cb_cancel_preview(callback, state)

        callback.answer.assert_awaited_once_with()
        callback.message.edit_text.assert_not_awaited()
        primary._cancel_session.assert_awaited_once_with(7)

    async def test_primary_extracts_original_metadata_for_supported_media(self):
        primary = PrimaryBot()
        photo_message = SimpleNamespace(
            photo=[
                SimpleNamespace(
                    file_id="photo-id",
                    file_unique_id="photo-unique",
                    file_size=20,
                    width=100,
                    height=80,
                )
            ],
            caption="photo caption",
        )
        photo = await primary._extract_media_file_info(photo_message)
        self.assertEqual(photo.file_type, MediaType.PHOTO)
        self.assertEqual(photo.file_id, "photo-id")

        media_specs = (
            ("video", MediaType.VIDEO, {"duration": 12, "width": 640, "height": 360}),
            ("animation", MediaType.ANIMATION, {"duration": 3, "width": 320, "height": 240}),
            ("document", MediaType.DOCUMENT, {"file_name": "report.pdf", "mime_type": "application/pdf"}),
            ("audio", MediaType.AUDIO, {"duration": 20, "file_name": "song.mp3"}),
            ("voice", MediaType.VOICE, {"duration": 4}),
            ("video_note", MediaType.VIDEO_NOTE, {"duration": 5, "width": 240, "height": 240}),
            ("sticker", MediaType.STICKER, {"width": 512, "height": 512}),
        )
        for attribute, expected_type, extra in media_specs:
            with self.subTest(attribute=attribute):
                item = SimpleNamespace(
                    file_id="primary-file-id",
                    file_unique_id="unique",
                    file_size=123,
                    thumbnail=SimpleNamespace(
                        file_id="thumbnail", width=90, height=60
                    ),
                    **extra,
                )
                message = SimpleNamespace(
                    photo=None,
                    caption="original caption",
                    **{name: item if name == attribute else None for name, _, _ in media_specs},
                )
                extracted = await primary._extract_media_file_info(message)
                self.assertEqual(extracted.file_type, expected_type)
                self.assertEqual(extracted.file_id, "primary-file-id")
                self.assertEqual(extracted.caption, "original caption")

    async def test_manual_video_preview_requires_photo_without_processing_video(self):
        primary = PrimaryBot()
        primary._is_admin = AsyncMock(return_value=True)
        primary._create_draft = AsyncMock(return_value="m-manual")
        message = SimpleNamespace(
            from_user=SimpleNamespace(id=7),
            photo=None,
            video=SimpleNamespace(file_id="preview-video"),
            answer=AsyncMock(),
        )

        await primary.handle_manual_preview(message, _FakeState())

        primary._create_draft.assert_not_awaited()
        self.assertIn("Please send a photo", message.answer.await_args.args[0])

    async def test_auto_preview_uses_photo_but_video_requires_manual_photo(self):
        for media_type in (MediaType.PHOTO, MediaType.VIDEO, MediaType.ANIMATION):
            with self.subTest(media_type=media_type):
                primary = PrimaryBot()
                item = MediaFileModel(
                    file_type=media_type,
                    file_id="original-primary-file-id",
                    thumbnail_file_id=(
                        "telegram-thumbnail-id"
                        if media_type != MediaType.PHOTO
                        else None
                    ),
                )
                session = UploadSessionModel(
                    session_id="s1", admin_user_id=7, collected_files=[item]
                )
                repos = _fake_repos(session)
                primary._repos = lambda: repos
                session.media_entry_id = "m123"
                primary._create_draft = AsyncMock(return_value="m123")

                callback = _fake_callback()
                if media_type == MediaType.PHOTO:
                    await primary.cb_preview_auto(callback, _FakeState())
                    self.assertEqual(
                        primary._create_draft.await_args.args[2],
                        "original-primary-file-id",
                    )
                    callback.message.edit_text.assert_awaited_once()
                    preview_args = callback.message.answer_photo.await_args.kwargs
                    self.assertEqual(
                        preview_args["photo"], "original-primary-file-id"
                    )
                    self.assertEqual(
                        preview_args["caption"],
                        "This is the preview. Continue to publish?",
                    )
                    self.assertEqual(
                        preview_args["reply_markup"].inline_keyboard[0][0].callback_data,
                        "confirm_preview:m123",
                    )
                else:
                    state = _FakeState()
                    await primary.cb_preview_auto(callback, state)
                    primary._create_draft.assert_not_awaited()
                    repos["sessions"].update.assert_awaited_once_with(
                        "s1", {"phase": "waiting_preview"}
                    )
                    state.set_state.assert_awaited_once_with(
                        PrimaryBotStates.waiting_manual_preview
                    )
                    self.assertIn(
                        "Send a photo",
                        callback.message.edit_text.await_args.args[0],
                    )

    async def test_manual_photo_preview_reuses_telegram_photo_file_id(self):
        primary = PrimaryBot()
        session = UploadSessionModel(
            session_id="s1",
            admin_user_id=7,
            phase="waiting_preview",
            collected_files=[
                MediaFileModel(file_type=MediaType.VIDEO, file_id="original")
            ],
        )
        primary._repos = lambda: _fake_repos(session)
        primary._create_draft = AsyncMock(return_value="m-photo")
        message = SimpleNamespace(
            from_user=SimpleNamespace(id=7),
            photo=[
                SimpleNamespace(
                    file_id="admin-photo-id",
                    width=100,
                    height=80,
                    file_size=20,
                )
            ],
            video=None,
            answer=AsyncMock(),
            answer_photo=AsyncMock(),
        )

        await primary.handle_manual_preview(message, _FakeState())

        primary._create_draft.assert_awaited_once()
        self.assertEqual(primary._create_draft.await_args.args[2], "admin-photo-id")
        self.assertEqual(primary._create_draft.await_args.args[3], MediaType.PHOTO)
        message.answer_photo.assert_awaited_once()
        self.assertEqual(
            message.answer_photo.await_args.kwargs["photo"], "admin-photo-id"
        )
        self.assertEqual(
            message.answer_photo.await_args.kwargs["caption"],
            "This is the preview. Continue to publish?",
        )

    async def test_replacement_preview_requires_confirmation_before_publishing(self):
        primary = PrimaryBot()
        primary._is_admin = AsyncMock(return_value=True)
        entry = MediaEntryModel(
            media_id="m-replace",
            created_by=7,
            status=MediaEntryStatus.PUBLISHED,
            preview_file_id="old-preview",
        )
        media_repo = SimpleNamespace(update=AsyncMock())
        primary._repos = lambda: {"media": media_repo}
        primary._owned_entry = AsyncMock(return_value=entry)
        primary._publish_to_group = AsyncMock()
        message = SimpleNamespace(
            from_user=SimpleNamespace(id=7),
            photo=[SimpleNamespace(file_id="new-preview", width=80, height=60, file_size=20)],
            answer=AsyncMock(),
            answer_photo=AsyncMock(),
        )
        state = _FakeState()
        state.clear = AsyncMock()
        state.data["replace_media_id"] = entry.media_id

        await primary.handle_manual_preview(message, state)

        media_repo.update.assert_awaited_once()
        self.assertEqual(
            media_repo.update.await_args.args[1]["preview_file_id"],
            "new-preview",
        )
        primary._publish_to_group.assert_not_awaited()
        self.assertEqual(
            message.answer_photo.await_args.kwargs["photo"], "new-preview"
        )
        reply_markup = message.answer_photo.await_args.kwargs["reply_markup"]
        self.assertEqual(
            reply_markup.inline_keyboard[0][0].callback_data,
            "confirm_preview:m-replace",
        )

    async def test_cancelled_replacement_restores_previous_preview(self):
        primary = PrimaryBot()
        primary._is_admin = AsyncMock(return_value=True)
        entry = MediaEntryModel(
            media_id="m-replace",
            created_by=7,
            status=MediaEntryStatus.PUBLISHED,
            preview_file_id="new-preview",
        )
        primary._owned_entry = AsyncMock(return_value=entry)
        media_repo = SimpleNamespace(update=AsyncMock())
        primary._repos = lambda: {"media": media_repo}
        primary._cancel_session = AsyncMock()
        callback = _fake_callback()
        callback.data = "cancel_preview:m-replace"
        callback.message = SimpleNamespace(
            photo=[object()],
            caption="This is the preview. Continue to publish?",
            reply_markup=object(),
            edit_caption=AsyncMock(),
        )
        state = _FakeState()
        state.clear = AsyncMock()
        state.data.update(
            replace_media_id="m-replace",
            original_preview_file_id="old-preview",
            original_preview_type=MediaType.PHOTO,
            original_preview_width=640,
            original_preview_height=480,
            original_preview_file_size=100,
        )

        await primary.cb_cancel_preview(callback, state)

        self.assertEqual(
            media_repo.update.await_args.args[1]["preview_file_id"],
            "old-preview",
        )
        primary._cancel_session.assert_not_awaited()
        callback.message.edit_caption.assert_awaited_once_with(
            caption="Preview cancelled.", reply_markup=None
        )

    async def test_album_auto_asks_to_use_an_album_photo_as_preview(self):
        primary = PrimaryBot()
        session = UploadSessionModel(
            session_id="s1",
            admin_user_id=7,
            is_album=True,
            collected_files=[
                MediaFileModel(
                    file_type=MediaType.VIDEO,
                    file_id="album-video",
                    order_index=1,
                ),
                MediaFileModel(
                    file_type=MediaType.PHOTO,
                    file_id="album-photo",
                    order_index=2,
                ),
            ],
        )
        repos = _fake_repos(session)
        primary._repos = lambda: repos
        primary._create_draft = AsyncMock()
        callback = _fake_callback()
        state = _FakeState()

        await primary.cb_preview_auto(callback, state)

        callback.message.answer_photo.assert_awaited_once()
        photo_call = callback.message.answer_photo.await_args.kwargs
        self.assertEqual(photo_call["photo"], "album-photo")
        self.assertEqual(
            [
                button.callback_data
                for row in photo_call["reply_markup"].inline_keyboard
                for button in row
            ],
            ["album_preview_yes", "album_preview_no", "cancel_upload"],
        )
        self.assertFalse(primary._create_draft.called)

    async def test_album_auto_without_photos_requests_a_manual_preview(self):
        primary = PrimaryBot()
        session = UploadSessionModel(
            session_id="s1",
            admin_user_id=7,
            is_album=True,
            collected_files=[
                MediaFileModel(file_type=MediaType.VIDEO, file_id="album-video")
            ],
        )
        repos = _fake_repos(session)
        primary._repos = lambda: repos
        callback = _fake_callback()
        state = _FakeState()

        await primary.cb_preview_auto(callback, state)

        repos["sessions"].update.assert_awaited_once_with(
            "s1", {"phase": "waiting_preview"}
        )
        self.assertIn(
            "no photo to use",
            callback.message.edit_text.await_args.args[0],
        )
        state.set_state.assert_awaited_once_with(
            PrimaryBotStates.waiting_manual_preview
        )

    async def test_album_preview_yes_uses_the_album_photo(self):
        primary = PrimaryBot()
        session = UploadSessionModel(
            session_id="s1",
            admin_user_id=7,
            is_album=True,
            collected_files=[
                MediaFileModel(
                    file_type=MediaType.PHOTO,
                    file_id="album-photo",
                    width=640,
                    height=480,
                    file_size=200,
                )
            ],
        )
        primary._repos = lambda: _fake_repos(session)
        primary._create_draft = AsyncMock(return_value="m-preview")
        callback = _fake_callback()
        callback.message.photo = [object()]
        callback.message.edit_caption = AsyncMock()
        state = _FakeState()

        await primary.cb_album_preview_yes(callback, state)

        primary._create_draft.assert_awaited_once_with(
            7, session, "album-photo", MediaType.PHOTO, 640, 480, 200
        )
        callback.message.edit_caption.assert_awaited_once()
        self.assertEqual(
            callback.message.edit_caption.await_args.kwargs["reply_markup"]
            .inline_keyboard[0][0]
            .callback_data,
            "confirm_preview:m-preview",
        )
        state.set_state.assert_awaited_once_with(PrimaryBotStates.waiting_media)

    async def test_album_preview_no_requests_a_manual_photo(self):
        primary = PrimaryBot()
        session = UploadSessionModel(
            session_id="s1",
            admin_user_id=7,
            is_album=True,
            collected_files=[
                MediaFileModel(file_type=MediaType.PHOTO, file_id="album-photo")
            ],
        )
        repos = _fake_repos(session)
        primary._repos = lambda: repos
        callback = _fake_callback()
        callback.data = "album_preview_no"
        callback.message.photo = [object()]
        callback.message.edit_caption = AsyncMock()
        state = _FakeState()

        await primary.cb_album_preview_no(callback, state)

        repos["sessions"].update.assert_awaited_once_with(
            "s1", {"phase": "waiting_preview"}
        )
        state.set_state.assert_awaited_once_with(
            PrimaryBotStates.waiting_manual_preview
        )
        self.assertIn(
            "Send a different photo",
            callback.message.edit_caption.await_args.kwargs["caption"],
        )

    async def test_document_auto_requests_manual_preview(self):
        primary = PrimaryBot()
        session = UploadSessionModel(
            session_id="s1",
            admin_user_id=7,
            collected_files=[
                MediaFileModel(file_type=MediaType.DOCUMENT, file_id="doc")
            ],
        )
        primary._repos = lambda: _fake_repos(session)
        callback = _fake_callback()

        await primary.cb_preview_auto(callback, _FakeState())

        self.assertIn(
            "separate photo preview",
            callback.message.edit_text.await_args.args[0],
        )

    async def test_group_publishing_links_to_primary_bot(self):
        primary = PrimaryBot()
        group = DestinationGroupModel(group_id=-1001, bot_can_post=True)
        repos = {
            "groups": SimpleNamespace(get_by_group_id=AsyncMock(return_value=group)),
            "media": SimpleNamespace(update=AsyncMock(return_value=True)),
            "sessions": SimpleNamespace(get_by_admin=AsyncMock(return_value=None)),
        }
        telegram_message = SimpleNamespace(message_id=42, date=datetime.now())
        primary.bot = SimpleNamespace(send_photo=AsyncMock(return_value=telegram_message))
        target = SimpleNamespace(answer=AsyncMock())
        entry = MediaEntryModel(
            media_id="m1234567890",
            title="Do not show this title",
            files=[MediaFileModel(file_type=MediaType.PHOTO, file_id="original")],
            preview_file_id="preview-file",
            preview_type=MediaType.PHOTO,
            destination_group_id=-1001,
            created_by=7,
        )

        with patch(
            "src.primary_bot.db_instance.record_publication",
            new=AsyncMock(),
        ) as record_publication, patch(
            "src.deep_links.settings.primary_bot_username", "media_bot"
        ):
            await primary._publish_to_group(target, entry, repos)

        send_args = primary.bot.send_photo.await_args.kwargs
        deep_link = "https://t.me/media_bot?start=m1234567890"
        self.assertEqual(primary.bot.send_photo.await_count, 1)
        self.assertEqual(send_args["photo"], "preview-file")
        self.assertEqual(send_args["chat_id"], -1001)
        self.assertEqual(send_args["caption"], f'<a href="{deep_link}">{deep_link}</a>')
        self.assertNotIn("Do not show this title", send_args["caption"])
        publication_args = record_publication.await_args.args
        self.assertEqual(publication_args[1]["deep_link"], deep_link)
        self.assertNotIn("storage_message_ids", publication_args[1])
        self.assertIn("Published successfully", target.answer.await_args.args[0])

    async def test_group_post_places_caption_before_access_link(self):
        primary = PrimaryBot()
        group = DestinationGroupModel(group_id=-1001, bot_can_post=True)
        repos = {
            "groups": SimpleNamespace(get_by_group_id=AsyncMock(return_value=group)),
            "media": SimpleNamespace(update=AsyncMock(return_value=True)),
            "sessions": SimpleNamespace(get_by_admin=AsyncMock(return_value=None)),
        }
        telegram_message = SimpleNamespace(message_id=42, date=datetime.now())
        primary.bot = SimpleNamespace(send_photo=AsyncMock(return_value=telegram_message))
        target = SimpleNamespace(answer=AsyncMock())
        entry = MediaEntryModel(
            media_id="m1234567890",
            caption="Post caption",
            files=[MediaFileModel(file_type=MediaType.PHOTO, file_id="original")],
            preview_file_id="preview-file",
            preview_type=MediaType.PHOTO,
            destination_group_id=-1001,
            created_by=7,
        )

        with patch(
            "src.primary_bot.db_instance.record_publication",
            new=AsyncMock(),
        ), patch("src.deep_links.settings.primary_bot_username", "media_bot"):
            await primary._publish_to_group(target, entry, repos)

        deep_link = "https://t.me/media_bot?start=m1234567890"
        self.assertEqual(
            primary.bot.send_photo.await_args.kwargs["caption"],
            f'Post caption\n\n<a href="{deep_link}">{deep_link}</a>',
        )

    async def test_publish_requires_active_destination_group(self):
        primary = PrimaryBot()
        repos = {
            "groups": SimpleNamespace(get_by_group_id=AsyncMock(return_value=None)),
            "media": SimpleNamespace(update=AsyncMock(return_value=True)),
        }
        primary.bot = SimpleNamespace(send_photo=AsyncMock())
        target = SimpleNamespace(answer=AsyncMock())
        entry = MediaEntryModel(
            media_id="m-no-group",
            preview_file_id="preview",
            preview_type=MediaType.PHOTO,
            destination_group_id=-1001,
            created_by=7,
        )

        with patch(
            "src.primary_bot.db_instance.record_publication", new=AsyncMock()
        ) as record_publication:
            await primary._publish_to_group(target, entry, repos)

        primary.bot.send_photo.assert_not_awaited()
        record_publication.assert_not_awaited()
        self.assertIn("Publishing failed", target.answer.await_args.args[0])


class PrimaryDeliveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_deep_link_delivers_album_as_one_ordered_media_group(self):
        entry = MediaEntryModel(
            media_id="m123",
            status=MediaEntryStatus.PUBLISHED,
            is_album=True,
            files=[
                MediaFileModel(
                    file_type=MediaType.VIDEO,
                    file_id="album-video",
                    caption="Video caption",
                    order_index=20,
                ),
                MediaFileModel(
                    file_type=MediaType.PHOTO,
                    file_id="album-photo",
                    caption="Photo caption",
                    order_index=10,
                ),
            ],
            created_by=7,
        )
        repo = SimpleNamespace(get_by_media_id=AsyncMock(return_value=entry))
        primary = PrimaryBot()
        primary.bot = SimpleNamespace(
            send_media_group=AsyncMock(),
            send_photo=AsyncMock(),
            send_video=AsyncMock(),
        )
        message = SimpleNamespace(
            chat=SimpleNamespace(id=8),
            from_user=SimpleNamespace(id=9),
            answer=AsyncMock(),
        )
        with patch(
            "src.primary_bot.MediaEntryRepository", return_value=repo
        ), patch("src.primary_bot.get_db", return_value=object()):
            await primary._deliver_media(message, "m123")

        primary.bot.send_media_group.assert_awaited_once()
        call = primary.bot.send_media_group.await_args.kwargs
        self.assertEqual(call["chat_id"], 8)
        media = call["media"]
        self.assertEqual([item.media for item in media], ["album-photo", "album-video"])
        self.assertEqual([item.caption for item in media], ["Photo caption", "Video caption"])
        primary.bot.send_photo.assert_not_awaited()
        primary.bot.send_video.assert_not_awaited()
        message.answer.assert_not_awaited()

    async def test_deep_link_delivers_originals_with_primary_bot_file_ids(self):
        entry = MediaEntryModel(
            media_id="m123",
            status=MediaEntryStatus.PUBLISHED,
            files=[
                MediaFileModel(
                    file_type=MediaType.DOCUMENT,
                    file_id="primary-file-1",
                    caption="First file",
                ),
                MediaFileModel(
                    file_type=MediaType.VIDEO,
                    file_id="primary-file-2",
                ),
            ],
            created_by=7,
            secondary_bot_id=99,
            storage_chat_id=-1002,
            storage_message_ids=[31, 32],
            secondary_bot_username="old_delivery_bot",
        )
        repo = SimpleNamespace(get_by_media_id=AsyncMock(return_value=entry))
        primary = PrimaryBot()
        primary.bot = SimpleNamespace(
            send_document=AsyncMock(),
            send_video=AsyncMock(),
        )
        message = SimpleNamespace(
            chat=SimpleNamespace(id=8),
            from_user=SimpleNamespace(id=9),
            answer=AsyncMock(),
        )
        with patch(
            "src.primary_bot.MediaEntryRepository", return_value=repo
        ), patch("src.primary_bot.get_db", return_value=object()):
            await primary._deliver_media(message, "m123")

        primary.bot.send_document.assert_awaited_once_with(
            chat_id=8, document="primary-file-1", caption="First file"
        )
        primary.bot.send_video.assert_awaited_once_with(
            chat_id=8,
            video="primary-file-2",
            width=None,
            height=None,
            duration=None,
        )
        message.answer.assert_not_awaited()

    async def test_deep_link_route_does_not_require_admin(self):
        primary = PrimaryBot()
        primary._is_admin = AsyncMock(return_value=False)
        primary._deliver_media = AsyncMock()
        message = SimpleNamespace(
            text="/start m123",
            from_user=SimpleNamespace(id=9),
            answer=AsyncMock(),
        )

        await primary.handle_deep_link_start(message)

        primary._deliver_media.assert_awaited_once_with(message, "m123")
        primary._is_admin.assert_not_awaited()


def _fake_repos(session):
    return {
        "admins": SimpleNamespace(is_admin=AsyncMock(return_value=True)),
        "sessions": SimpleNamespace(
            get_by_admin=AsyncMock(return_value=session),
            update=AsyncMock(return_value=True),
        )
    }


def _fake_callback():
    return SimpleNamespace(
        from_user=SimpleNamespace(id=7),
        data="preview_auto",
        message=SimpleNamespace(
            edit_text=AsyncMock(),
            answer_photo=AsyncMock(),
        ),
        answer=AsyncMock(),
    )


class _FakeState:
    def __init__(self):
        self.set_state = AsyncMock()
        self.clear = AsyncMock()
        self.data = {}

    async def get_data(self):
        return self.data

    async def update_data(self, **kwargs):
        self.data.update(kwargs)


class MediaProcessingTests(unittest.IsolatedAsyncioTestCase):
    async def test_extracts_a_frame_from_a_real_video(self):
        import imageio_ffmpeg

        with tempfile.TemporaryDirectory() as directory:
            source = str(Path(directory) / "source.mp4")
            output = str(Path(directory) / "frame.jpg")
            subprocess.run(
                [
                    imageio_ffmpeg.get_ffmpeg_exe(),
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "color=c=red:s=64x64:d=2",
                    "-pix_fmt",
                    "yuv420p",
                    "-y",
                    source,
                ],
                check=True,
                capture_output=True,
            )
            self.assertTrue(
                await MediaProcessor().extract_video_frame(source, output)
            )
            self.assertGreater(Path(output).stat().st_size, 0)


class GridFSAdapterTests(unittest.IsolatedAsyncioTestCase):
    async def test_create_indexes_removes_legacy_secondary_bot_index(self):
        indexes_cursor = SimpleNamespace(
            to_list=AsyncMock(
                return_value=[
                    {
                        "key": {"secondary_bot_username": 1},
                        "name": "secondary_bot_username_1",
                    }
                ]
            )
        )
        media_entries = SimpleNamespace(
            create_index=AsyncMock(),
            list_indexes=AsyncMock(return_value=indexes_cursor),
            drop_index=AsyncMock(),
        )
        database = Database()
        database.db = SimpleNamespace(
            admins=SimpleNamespace(create_index=AsyncMock()),
            groups=SimpleNamespace(create_index=AsyncMock()),
            media_entries=media_entries,
            upload_sessions=SimpleNamespace(create_index=AsyncMock()),
            published_posts=SimpleNamespace(create_index=AsyncMock()),
        )

        await database._create_indexes()

        media_entries.create_index.assert_any_await("media_id", unique=True)
        media_entries.create_index.assert_any_await("status")
        media_entries.drop_index.assert_awaited_once_with(
            "secondary_bot_username_1"
        )

    async def test_standalone_mongodb_publication_fallback_is_recorded(self):
        class UnsupportedTransaction:
            async def __aenter__(self):
                raise OperationFailure("transactions unsupported", code=20)

            async def __aexit__(self, exc_type, exc_value, traceback):
                return (
                    exc_type is None
                    and exc_value is None
                    and traceback is None
                )

        class FakeSession:
            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc_value, traceback):
                return (
                    exc_type is None
                    and exc_value is None
                    and traceback is None
                )

            async def start_transaction(self):
                return UnsupportedTransaction()

        class AsyncDatabaseStub:
            def __init__(self, media_entries, published_posts):
                self.media_entries = media_entries
                self.published_posts = published_posts

            def __bool__(self):
                raise NotImplementedError("Async databases cannot be truth-tested.")

        media_collection = SimpleNamespace(
            update_one=AsyncMock(return_value=SimpleNamespace(matched_count=1))
        )
        post_collection = SimpleNamespace(insert_one=AsyncMock())
        database = Database()
        database.client = SimpleNamespace(
            start_session=lambda: FakeSession()
        )
        database.db = AsyncDatabaseStub(
            media_entries=media_collection,
            published_posts=post_collection,
        )
        post = PublishedPostModel(
            post_id=1,
            group_id=-1001,
            media_entry_id="m1",
            published_by=7,
            deep_link="https://t.me/media_bot?start=m1",
        )

        await database.record_publication("m1", {"status": "published"}, post)

        media_collection.update_one.assert_awaited_once()
        post_collection.insert_one.assert_awaited_once()

    async def test_store_read_and_delete_file_bytes(self):
        stored_id = ObjectId("507f1f77bcf86cd799439011")
        full_stream = SimpleNamespace(
            read=AsyncMock(return_value=b"original-bytes"),
            close=AsyncMock(),
        )
        chunked_stream = SimpleNamespace(
            read=AsyncMock(side_effect=[b"original-", b"bytes", b""]),
            close=AsyncMock(),
        )
        bucket = SimpleNamespace(
            upload_from_stream=AsyncMock(return_value=stored_id),
            open_download_stream=AsyncMock(
                side_effect=[full_stream, chunked_stream]
            ),
            delete=AsyncMock(),
        )
        database = Database()
        database.files = bucket

        blob_id = await database.store_file("original.bin", b"original-bytes", {})
        data = await database.read_file(blob_id)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "copy.bin"
            await database.copy_file_to_path(blob_id, str(path))
            copied = path.read_bytes()
        await database.delete_file(blob_id)

        self.assertEqual(blob_id, str(stored_id))
        self.assertEqual(data, b"original-bytes")
        self.assertEqual(copied, b"original-bytes")
        full_stream.close.assert_awaited_once()
        chunked_stream.close.assert_awaited_once()
        bucket.upload_from_stream.assert_awaited_once()
        bucket.delete.assert_awaited_once_with(stored_id)

