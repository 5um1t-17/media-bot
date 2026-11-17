"""Inline keyboard utilities for bot interfaces"""

from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton


def get_preview_selection_keyboard() -> InlineKeyboardMarkup:
    """Preview selection: AUTO or MANUAL"""
    keyboard = [
        [
            InlineKeyboardButton(text="🖼️ AUTO PREVIEW", callback_data="preview_auto"),
            InlineKeyboardButton(text="📸 MANUAL PREVIEW", callback_data="preview_manual"),
        ],
        [
            InlineKeyboardButton(text="❌ Cancel", callback_data="cancel_upload"),
        ]
    ]
    return InlineKeyboardMarkup(inline_keyboard=keyboard)


def get_upload_photo_choice_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="✅ Yes, use this photo", callback_data="upload_photo_preview_yes"
                ),
                InlineKeyboardButton(
                    text="❌ No", callback_data="upload_photo_preview_no"
                ),
            ],
            [InlineKeyboardButton(text="Cancel", callback_data="cancel_upload")],
        ]
    )


def get_upload_caption_choice_keyboard(has_caption: bool) -> InlineKeyboardMarkup:
    if has_caption:
        choices = [
            InlineKeyboardButton(text="➕ Append caption", callback_data="upload_caption_yes"),
            InlineKeyboardButton(text="Keep existing", callback_data="upload_caption_no"),
        ]
    else:
        choices = [
            InlineKeyboardButton(text="✅ Add caption", callback_data="upload_caption_yes"),
            InlineKeyboardButton(text="No caption", callback_data="upload_caption_no"),
        ]
    return InlineKeyboardMarkup(
        inline_keyboard=[
            choices,
            [InlineKeyboardButton(text="❌ Cancel", callback_data="cancel_upload")],
        ]
    )


def get_preview_confirm_keyboard(media_id: str) -> InlineKeyboardMarkup:
    """Preview confirmation buttons"""
    keyboard = [
        [
            InlineKeyboardButton(text="✅ Confirm Preview", callback_data=f"confirm_preview:{media_id}"),
            InlineKeyboardButton(text="🔄 Replace Preview", callback_data=f"replace_preview:{media_id}"),
        ],
        [
            InlineKeyboardButton(text="❌ Cancel", callback_data=f"cancel_preview:{media_id}"),
        ]
    ]
    return InlineKeyboardMarkup(inline_keyboard=keyboard)


def get_cancel_preview_keyboard(media_id: str) -> InlineKeyboardMarkup:
    """Cancel replacing a media entry's preview."""
    keyboard = [
        [InlineKeyboardButton(text="❌ Cancel", callback_data=f"cancel_preview:{media_id}")]
    ]
    return InlineKeyboardMarkup(inline_keyboard=keyboard)


def get_admin_main_keyboard() -> InlineKeyboardMarkup:
    """Main admin menu keyboard"""
    keyboard = [
        [
            InlineKeyboardButton(text="⚙️ Configure", callback_data="admin_config"),
            InlineKeyboardButton(text="📤 Upload", callback_data="admin_upload"),
        ],
        [
            InlineKeyboardButton(text="📋 Status", callback_data="admin_status"),
            InlineKeyboardButton(text="📦 Media", callback_data="admin_media"),
        ],
        [
            InlineKeyboardButton(text="🗑️ Delete Media", callback_data="admin_delete"),
            InlineKeyboardButton(text="❓ Help", callback_data="admin_help"),
        ]
    ]
    return InlineKeyboardMarkup(inline_keyboard=keyboard)


def get_cancel_keyboard() -> InlineKeyboardMarkup:
    """Simple cancel button"""
    keyboard = [
        [InlineKeyboardButton(text="❌ Cancel", callback_data="cancel_upload")]
    ]
    return InlineKeyboardMarkup(inline_keyboard=keyboard)


def get_upload_controls_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="✅ Done", callback_data="upload_done")],
            [InlineKeyboardButton(text="❌ Cancel", callback_data="cancel_upload")],
        ]
    )


def get_delete_confirm_keyboard(media_id: str) -> InlineKeyboardMarkup:
    """Delete confirmation keyboard"""
    keyboard = [
        [
            InlineKeyboardButton(text="✅ Yes, Delete", callback_data=f"delete_confirm:{media_id}"),
            InlineKeyboardButton(text="❌ No, Keep", callback_data=f"delete_cancel:{media_id}"),
        ]
    ]
    return InlineKeyboardMarkup(inline_keyboard=keyboard)


def get_media_list_keyboard(media_entries: list) -> InlineKeyboardMarkup:
    """Keyboard for listing media entries with delete options"""
    keyboard = []
    for entry in media_entries[:10]:  # Limit to 10 buttons
        short_id = entry.get("media_id", "unknown")[:8]
        keyboard.append([
            InlineKeyboardButton(
                text=f"🗑️ {short_id}...",
                callback_data=f"media_detail:{entry.get('media_id', '')}"
            )
        ])
    keyboard.append([InlineKeyboardButton(text="⬅️ Back", callback_data="admin_back")])
    return InlineKeyboardMarkup(inline_keyboard=keyboard)
