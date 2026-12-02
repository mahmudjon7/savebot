"""Link handler for URL messages, processing video downloads and caching."""

import asyncio
import html
import logging
import tempfile
from typing import Any, Optional
from aiogram import F, Router
from aiogram.exceptions import TelegramRetryAfter
from aiogram.types import CallbackQuery, FSInputFile, InlineKeyboardButton, InlineKeyboardMarkup, Message

from app import texts
from app.config import settings
from app.db import record_download, upsert_user
from app.services.audio_links import recall, remember
from app.services.cache import get_cache_by_url, save_video_cache
from app.services.content_filter import get_filter
from app.services.downloader import (
    ContentBlockedError,
    DownloadFailedError,
    DownloadTimeoutError,
    PrivateOrLoginRequiredError,
    VideoTooLargeError,
    VideoTooLongError,
    download_audio,
    download_video,
    search_audio,
)
from app.services.limiter import UserBusyError, limiter
from app.services.referral import confirm_and_notify, video_branding
from app.services.subscription import check_user_subscriptions, get_subscription_keyboard
from app.services.urls import extract_first_url, normalize_url, resolve_redirects, validate_url

logger = logging.getLogger(__name__)
router = Router(name="link")


async def _send_video_with_retry(message: Message, **kwargs: Any) -> Message:
    """Send video with retry backoff on Telegram flood limits."""
    for k in ("duration", "width", "height"):
        val = kwargs.get(k)
        if val is not None:
            try:
                kwargs[k] = int(round(float(val)))
            except (ValueError, TypeError):
                kwargs[k] = None

    for attempt in range(3):
        try:
            return await message.answer_video(**kwargs)
        except TelegramRetryAfter as e:
            logger.warning("Telegram flood control, sleeping for %s seconds", e.retry_after)
            if attempt < 2:
                await asyncio.sleep(e.retry_after + 1)
            else:
                raise


def _with_audio_button(markup: Optional[InlineKeyboardMarkup], url_key: str) -> Optional[InlineKeyboardMarkup]:
    """Add the "Audioni yuklab olish" button under the video (when audio downloads are enabled)."""
    if not settings.audio_enabled:
        return markup
    rows = list(markup.inline_keyboard) if markup else []
    rows.insert(0, [InlineKeyboardButton(text=texts.AUDIO_BTN, callback_data=f"aud:{remember(url_key)}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


@router.message(F.text)
async def handle_link_message(message: Message) -> None:
    """Detect URLs in message text, download video, and reply inline."""
    if not message.text or not message.from_user:
        return

    # Extract first URL
    raw_url = extract_first_url(message.text)
    if not raw_url:
        # No link: in a private chat the text is an audio name to search for (groups: stay silent)
        if message.chat.type == "private" and settings.audio_enabled and not message.text.startswith("/"):
            await _search_by_name(message)
        return

    user_id = message.from_user.id
    username = message.from_user.username

    # Only people who talk to the bot in a private chat are "users" (we can message them).
    # Someone who just posted a link in a group is not registered.
    is_private = message.chat.type == "private"
    if is_private:
        await upsert_user(settings.db_path, user_id=user_id, username=username)

    # Check sponsor channel subscription
    is_sub, unsub = await check_user_subscriptions(
        bot=message.bot,
        user_id=user_id,
        db_path=settings.db_path,
    )
    if not is_sub:
        keyboard = get_subscription_keyboard(unsub)
        await message.reply(texts.SUB_REQUIRED, reply_markup=keyboard, parse_mode="HTML")
        return

    # A user who got through the subscription check counts as a confirmed referral
    await confirm_and_notify(message.bot, settings.db_path, user_id)

    # Validate URL against allowlist and SSRF checks
    is_valid, reason = validate_url(raw_url, settings.allowed_domains)
    if not is_valid:
        logger.info("URL validation rejected for user %s: %s (reason: %s)", user_id, raw_url, reason)
        if is_private:  # stay silent in groups: unsupported links (e.g. t.me ads) are not our business
            await message.reply(texts.ERR_NOT_ALLOWED)
        await record_download(settings.db_path, user_id, raw_url, "rejected", reason)
        return

    # Content policy, step 1: the user's own text and the link words (no network needed)
    content_filter = get_filter()
    if content_filter:
        verdict = content_filter.check_text(message.text)
        if verdict.blocked:
            logger.warning("Content blocked (message) for user %s: %s [%s]", user_id, raw_url, verdict.category)
            await message.reply(texts.ERR_CONTENT_BLOCKED)
            await record_download(settings.db_path, user_id, raw_url, "blocked", f"content:{verdict.category}")
            return

    # Follow mobile redirects if needed (e.g. facebook.com/share/v/..., fb.watch/...)
    resolved_url = await resolve_redirects(raw_url)
    if resolved_url != raw_url:
        is_valid_res, _ = validate_url(resolved_url, settings.allowed_domains)
        if is_valid_res:
            raw_url = resolved_url

    # Normalize URL to canonical form
    url_key = normalize_url(raw_url)

    # Cache lookup
    # Cache is off by default: nothing about sent videos is kept in the DB.
    cached = await get_cache_by_url(settings.db_path, url_key) if settings.media_cache_enabled else None
    if cached and cached.video_file_id:
        logger.info("Cache hit for user %s: %s", user_id, url_key)
        try:
            await message.bot.send_chat_action(chat_id=message.chat.id, action="upload_video")
            caption, share_markup = await video_branding(message.bot, user_id, cached.platform)
            await _send_video_with_retry(
                message=message,
                video=cached.video_file_id,
                caption=caption,
                reply_markup=_with_audio_button(share_markup, url_key),
                supports_streaming=True,
            )
            await record_download(settings.db_path, user_id, url_key, "cache_hit")
            return
        except Exception as e:
            logger.warning("Failed to send cached file_id, will re-download: %s", e)

    # Acquire rate limiter
    try:
        async with limiter.throttle(user_id):
            status_msg = await message.reply(texts.STATUS_DOWNLOADING)

            # Inform user of chat action
            await message.bot.send_chat_action(chat_id=message.chat.id, action="upload_video")

            # Temporary directory for video download and optional re-encoding
            with tempfile.TemporaryDirectory() as temp_dir:
                try:
                    video_res = await download_video(
                        url=url_key,
                        output_dir=temp_dir,
                        max_file_mb=settings.max_file_mb,
                        max_duration_sec=settings.max_duration_sec,
                        timeout_sec=settings.download_timeout_sec,
                        cookies_file=settings.cookies_file,
                        content_check=content_filter.check_info if content_filter else None,
                    )

                    # Send video to user, branded with the bot name and a share button
                    caption, share_markup = await video_branding(message.bot, user_id, video_res.platform)
                    sent_msg = await _send_video_with_retry(
                        message=message,
                        video=FSInputFile(video_res.file_path),
                        width=video_res.width,
                        height=video_res.height,
                        duration=video_res.duration,
                        caption=caption,
                        reply_markup=_with_audio_button(share_markup, url_key),
                        supports_streaming=True,
                    )

                    # Store Telegram file_id in cache
                    if settings.media_cache_enabled and sent_msg.video:
                        await save_video_cache(
                            db_path=settings.db_path,
                            url_key=url_key,
                            platform=video_res.platform,
                            video_file_id=sent_msg.video.file_id,
                        )

                    # Delete progress message on success
                    try:
                        await status_msg.delete()
                    except Exception:
                        pass

                    await record_download(settings.db_path, user_id, url_key, "ok")
                    logger.info("Successfully downloaded and sent video for user %s", user_id)

                except ContentBlockedError as e:
                    logger.warning("Content blocked (metadata) for user %s (%s): %s", user_id, url_key, e)
                    await status_msg.edit_text(texts.ERR_CONTENT_BLOCKED)
                    await record_download(settings.db_path, user_id, url_key, "blocked", f"content:{e.category}")
                except VideoTooLargeError:
                    logger.warning("Video too large for user %s (%s)", user_id, url_key)
                    await status_msg.edit_text(texts.ERR_TOO_LARGE)
                    await record_download(settings.db_path, user_id, url_key, "failed", "too_large")
                except VideoTooLongError:
                    logger.warning("Video too long for user %s (%s)", user_id, url_key)
                    await status_msg.edit_text(texts.ERR_TOO_LONG)
                    await record_download(settings.db_path, user_id, url_key, "failed", "too_long")
                except PrivateOrLoginRequiredError:
                    logger.warning("Private/login required for user %s (%s)", user_id, url_key)
                    await status_msg.edit_text(texts.ERR_PRIVATE_OR_LOGIN)
                    await record_download(settings.db_path, user_id, url_key, "failed", "private")
                except DownloadTimeoutError:
                    logger.warning("Download timeout for user %s (%s)", user_id, url_key)
                    await status_msg.edit_text(texts.ERR_TIMEOUT)
                    await record_download(settings.db_path, user_id, url_key, "failed", "timeout")
                except Exception as e:
                    logger.error("Download error for user %s (%s): %s", user_id, url_key, e)
                    await status_msg.edit_text(texts.ERR_GENERAL)
                    await record_download(settings.db_path, user_id, url_key, "failed", str(e))

    except UserBusyError:
        await message.reply(texts.ERR_ALREADY_DOWNLOADING)


def _fmt_duration(sec: Optional[int]) -> str:
    if not sec:
        return ""
    h, rest = divmod(int(sec), 3600)
    m, s = divmod(rest, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


async def _search_by_name(message: Message) -> None:
    """Audio name typed in a private chat: show up to 5 YouTube results as buttons.

    The same content policy as for downloads: a blocked query is refused without searching,
    blocked results (hymns, MiyaGi, 18+...) are hidden, and the chosen one is checked again
    with full metadata before its audio is downloaded."""
    query = " ".join((message.text or "").split())[:100]
    if len(query) < 2 or not message.from_user:
        return
    user_id = message.from_user.id
    await upsert_user(settings.db_path, user_id=user_id, username=message.from_user.username)

    is_sub, unsub = await check_user_subscriptions(bot=message.bot, user_id=user_id, db_path=settings.db_path)
    if not is_sub:
        await message.reply(texts.SUB_REQUIRED, reply_markup=get_subscription_keyboard(unsub), parse_mode="HTML")
        return
    await confirm_and_notify(message.bot, settings.db_path, user_id)

    content_filter = get_filter()
    if content_filter and content_filter.check_text(query).blocked:
        logger.warning("Search blocked for user %s: %r", user_id, query)
        await message.reply(texts.SEARCH_BLOCKED)
        return

    status_msg = await message.reply(texts.SEARCH_STATUS)
    try:
        hits = await search_audio(
            query,
            limit=5,
            max_duration_sec=settings.max_audio_duration_sec,
            content_check=content_filter.check_info if content_filter else None,
        )
    except Exception as e:
        logger.warning("Search failed for user %s (%r): %s", user_id, query, e)
        await status_msg.edit_text(texts.SEARCH_FAILED)
        return
    if not hits:
        await status_msg.edit_text(texts.SEARCH_NONE)
        return
    rows = []
    for i, h in enumerate(hits, 1):
        dur = _fmt_duration(h.duration)
        label = f"{i}. {h.title}"
        label = (label[:55] + "…" if len(label) > 56 else label) + (f" ({dur})" if dur else "")
        rows.append([InlineKeyboardButton(text=label, callback_data=f"aud:{remember(h.url)}")])
    await status_msg.edit_text(
        texts.SEARCH_RESULTS.format(query=html.escape(query)),
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        parse_mode="HTML",
    )


@router.callback_query(F.data.startswith("aud:"))
async def handle_audio_button(call: CallbackQuery) -> None:
    """"Audioni yuklab olish" (under a video or a search result): download only the sound, with the SAME content policy as videos
    (18+, other religions' hymns, blocked artists such as MiyaGi...) checked before downloading."""
    if not settings.audio_enabled or not call.from_user or not call.message:
        await call.answer()
        return
    url_key = recall((call.data or "")[4:])
    if not url_key:
        await call.answer(texts.ERR_AUDIO_EXPIRED, show_alert=True)
        return
    user_id = call.from_user.id
    message = call.message

    # Same gates as for videos: sponsor subscription, then the link words themselves
    is_sub, unsub = await check_user_subscriptions(bot=call.bot, user_id=user_id, db_path=settings.db_path)
    if not is_sub:
        await call.answer()
        await message.answer(texts.SUB_REQUIRED, reply_markup=get_subscription_keyboard(unsub), parse_mode="HTML")
        return
    content_filter = get_filter()
    if content_filter and content_filter.check_text(url_key).blocked:
        await call.answer(texts.ERR_AUDIO_BLOCKED, show_alert=True)
        await record_download(settings.db_path, user_id, url_key, "blocked", "content:audio_url")
        return

    try:
        async with limiter.throttle(user_id):
            await call.answer()
            status_msg = await message.answer(texts.STATUS_AUDIO)
            await call.bot.send_chat_action(chat_id=message.chat.id, action="upload_voice")
            with tempfile.TemporaryDirectory() as temp_dir:
                try:
                    res = await download_audio(
                        url=url_key,
                        output_dir=temp_dir,
                        max_file_mb=settings.max_file_mb,
                        max_duration_sec=settings.max_audio_duration_sec,
                        timeout_sec=settings.download_timeout_sec,
                        cookies_file=settings.cookies_file,
                        content_check=content_filter.check_info if content_filter else None,
                    )
                    caption, share_markup = await video_branding(call.bot, user_id, res.platform)
                    await message.answer_audio(
                        audio=FSInputFile(res.file_path),
                        title=(res.title or "")[:64] or None,
                        performer=(res.performer or "")[:64] or None,
                        duration=res.duration,
                        caption=caption,
                        reply_markup=share_markup,
                    )
                    try:
                        await status_msg.delete()
                    except Exception:
                        pass
                    await record_download(settings.db_path, user_id, url_key, "ok", "audio")
                except ContentBlockedError as e:
                    logger.warning("Audio blocked for user %s (%s): %s", user_id, url_key, e)
                    await status_msg.edit_text(texts.ERR_AUDIO_BLOCKED)
                    await record_download(settings.db_path, user_id, url_key, "blocked", f"content:{e.category}")
                except VideoTooLongError:
                    await status_msg.edit_text(texts.ERR_AUDIO_TOO_LONG)
                    await record_download(settings.db_path, user_id, url_key, "failed", "audio_too_long")
                except VideoTooLargeError:
                    await status_msg.edit_text(texts.ERR_AUDIO_TOO_LARGE)
                    await record_download(settings.db_path, user_id, url_key, "failed", "audio_too_large")
                except PrivateOrLoginRequiredError:
                    await status_msg.edit_text(texts.ERR_PRIVATE_OR_LOGIN)
                    await record_download(settings.db_path, user_id, url_key, "failed", "private")
                except DownloadTimeoutError:
                    await status_msg.edit_text(texts.ERR_TIMEOUT)
                    await record_download(settings.db_path, user_id, url_key, "failed", "timeout")
                except Exception as e:
                    logger.error("Audio download error for user %s (%s): %s", user_id, url_key, e)
                    await status_msg.edit_text(texts.ERR_GENERAL)
                    await record_download(settings.db_path, user_id, url_key, "failed", f"audio: {e}")
    except UserBusyError:
        await call.answer(texts.ERR_ALREADY_DOWNLOADING, show_alert=True)
