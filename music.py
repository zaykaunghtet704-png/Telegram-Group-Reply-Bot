"""Telegram group voice-chat music player.

Requires a separate Telegram user session. Secrets are read only from environment
variables and must never be committed to the repository.
"""
import asyncio
import json
import logging
import os
import shutil
import tempfile
import time
import urllib.parse
import urllib.request
from collections import defaultdict, deque
from pathlib import Path

from telegram import Update
from telegram.ext import CommandHandler, ContextTypes

log = logging.getLogger(__name__)

_API_ID = os.getenv("MUSIC_API_ID", "").strip()
_API_HASH = os.getenv("MUSIC_API_HASH", "").strip()
_SESSION = os.getenv("MUSIC_SESSION_STRING", "").strip()

_client = None
_calls = None
_queues = defaultdict(deque)
_current = {}
_locks = defaultdict(asyncio.Lock)


def music_ready():
    return bool(_API_ID and _API_HASH and _SESSION)


async def _warm_peer_cache(target_chat_id=None):
    """Load Telegram dialog peer/access-hash data into this in-memory Pyrogram session.

    A StringSession does not carry the account's full dialog peer cache. Since this
    client uses in_memory=True, refresh dialogs on every process start before
    PyTgCalls begins handling group updates.
    """
    if not _client:
        return False
    found_target = False
    count = 0
    async for dialog in _client.get_dialogs():
        count += 1
        if target_chat_id is not None and dialog.chat.id == int(target_chat_id):
            found_target = True
    log.info(
        "Music peer cache warmed: %s dialogs%s",
        count,
        f", target_found={found_target}" if target_chat_id is not None else "",
    )
    return found_target if target_chat_id is not None else True


async def start_music():
    """Start the assistant user account and its group-call client."""
    global _client, _calls
    if not music_ready():
        log.warning("Music disabled: MUSIC_API_ID / MUSIC_API_HASH / MUSIC_SESSION_STRING missing")
        return False
    try:
        from pyrogram import Client
        from pytgcalls import PyTgCalls
        _client = Client(
            "music_assistant",
            api_id=int(_API_ID),
            api_hash=_API_HASH,
            session_string=_SESSION,
            in_memory=True,
        )
        await _client.start()
        # This client uses a fresh in-memory peer database after every deploy.
        # Populate it from the assistant account's dialogs before call updates
        # are processed, otherwise Pyrogram can raise "Peer id invalid".
        await _warm_peer_cache()
        _calls = PyTgCalls(_client)
        from pytgcalls import filters as call_filters
        @_calls.on_update(call_filters.stream_end())
        async def _stream_finished(_, update):
            chat_id = update.chat_id
            try:
                async with _locks[chat_id]:
                    finished = _current.pop(chat_id, None)
                    _cleanup_track(finished)
                    track = await _play_next(chat_id)
                if track:
                    await _client.send_message(chat_id, f"🎶 နောက်သီချင်း: {track['title']}")
            except Exception:
                log.exception("Could not advance music queue for %s", chat_id)
        await _calls.start()
        log.info("Music Assistant connected")
        return True
    except Exception:
        log.exception("Music Assistant failed to start")
        _client = None
        _calls = None
        return False


async def stop_music():
    global _client, _calls
    try:
        if _calls:
            await _calls.stop()
    except Exception:
        log.exception("Error stopping PyTgCalls")
    try:
        if _client:
            await _client.stop()
    except Exception:
        log.exception("Error stopping Music Assistant")
    _client = None
    _calls = None


_ytmusic_search_cache = {}


def _fast_youtube_music_search(query):
    """Resolve a song name to one exact YouTube video ID without downloading."""
    key = " ".join(query.split()).casefold()
    now = time.monotonic()
    cached = _ytmusic_search_cache.get(key)
    if cached and cached[1] > now:
        return cached[0]

    target = f"ytsearch1:{query}"
    try:
        from ytmusicapi import YTMusic
        results = YTMusic().search(query, filter="songs", limit=1)
        if results:
            video_id = results[0].get("videoId")
            if video_id:
                target = f"https://www.youtube.com/watch?v={video_id}"
                log.info("YouTube Music search resolved a track")
    except Exception:
        log.warning("YouTube Music search failed; using yt-dlp search", exc_info=True)

    # Cache both successful resolutions and short-lived fallback results.
    _ytmusic_search_cache[key] = (target, now + (600 if not target.startswith("ytsearch1:") else 90))
    if len(_ytmusic_search_cache) > 200:
        oldest_key = next(iter(_ytmusic_search_cache))
        _ytmusic_search_cache.pop(oldest_key, None)
    return target


async def _resolve_youtube_target(query):
    try:
        return await asyncio.wait_for(
            asyncio.to_thread(_fast_youtube_music_search, query),
            timeout=6,
        )
    except asyncio.TimeoutError:
        log.warning("YouTube Music search exceeded 6 seconds; using yt-dlp search")
        return f"ytsearch1:{query}"


def _deezer_preview(query):
    """Find a licensed 30-second Deezer preview as a last-resort stream source."""
    try:
        encoded = urllib.parse.urlencode({"q": query, "limit": 8})
        request = urllib.request.Request(
            f"https://api.deezer.com/search?{encoded}",
            headers={"User-Agent": "Mozilla/5.0 MyAyeMusic/1.0"},
        )
        with urllib.request.urlopen(request, timeout=5) as response:
            payload = json.loads(response.read().decode("utf-8"))
        tracks = payload.get("data") or []
        for item in tracks:
            preview = item.get("preview")
            if not preview:
                continue
            artist = (item.get("artist") or {}).get("name") or ""
            title = item.get("title") or "Unknown"
            return {
                "title": f"{title} — {artist}".strip(" —"),
                "url": item.get("link") or "",
                "duration": 30,
                "stream_url": preview,
                "http_headers": {"User-Agent": "Mozilla/5.0"},
                "source": "Deezer Preview",
                "query": query,
                "preview_only": True,
            }
    except Exception as exc:
        log.warning("Deezer preview fallback failed: %s", str(exc)[:180])
    return None


async def _search_stream(query):
    """Resolve a playable remote audio URL for fast voice-chat playback."""
    import yt_dlp

    is_url = query.startswith(("https://", "http://"))
    is_youtube_url = "youtube.com" in query or "youtu.be" in query
    if is_url:
        sources = [("YouTube" if is_youtube_url else "Direct link", query)]
    else:
        target = await _resolve_youtube_target(query)
        sources = [("YouTube", target), ("SoundCloud", f"scsearch1:{query}")]

    def work():
        failures = []
        for source_name, source_query in sources:
            options = {
                "format": "bestaudio/best",
                "noplaylist": True,
                "quiet": True,
                "no_warnings": True,
                "skip_download": True,
                "retries": 1,
                "extractor_retries": 1,
                "fragment_retries": 1,
                "socket_timeout": 10,
            }
            if source_name == "YouTube":
                options["js_runtimes"] = {
                    "deno": {"path": "/opt/render/project/.deno/bin/deno"}
                }
                options["extractor_args"] = {
                    "youtubepot-bgutilhttp": {
                        "base_url": os.getenv(
                            "MUSIC_POT_PROVIDER_URL", "http://127.0.0.1:4416"
                        )
                    }
                }

            ydl = None
            try:
                ydl = yt_dlp.YoutubeDL(options)
                info = ydl.extract_info(source_query, download=False)
                if info and "entries" in info:
                    info = next((entry for entry in info["entries"] if entry), None)
                if not info:
                    raise ValueError("သီချင်းမတွေ့ပါ။")
                stream_url = info.get("url")
                if not stream_url:
                    raise ValueError("တိုက်ရိုက် Stream URL မရပါ။")
                return {
                    "title": info.get("title") or "Unknown",
                    "url": info.get("webpage_url") or "",
                    "duration": int(info.get("duration") or 0),
                    "stream_url": stream_url,
                    "http_headers": info.get("http_headers") or {},
                    "source": source_name,
                    "query": query,
                }
            except Exception as exc:
                failures.append(f"{source_name}: {str(exc)[:150]}")
                log.warning("Voice stream source %s failed: %s", source_name, str(exc)[:220])
            finally:
                if ydl:
                    ydl.close()
        # Deezer provides an official 30-second preview. Use it only after
        # YouTube and SoundCloud have both failed; never bypass DRM restrictions.
        preview = _deezer_preview(query) if not is_url else None
        if preview:
            log.info("Music stream fallback succeeded via Deezer 30-second preview")
            return preview
        raise RuntimeError("တိုက်ရိုက် Stream မရပါ။ " + " | ".join(failures))

    return await asyncio.to_thread(work)


def _media_stream(track):
    from pytgcalls.types import MediaStream
    if track.get("stream_url"):
        return MediaStream(
            track["stream_url"],
            headers=track.get("http_headers") or {},
        )
    return MediaStream(track["path"])


async def _search_download(query, codec="opus"):
    """Fast metadata search, one PO-token-backed YouTube attempt, then SoundCloud."""
    import yt_dlp

    folder = tempfile.mkdtemp(prefix="myae_music_")
    base_options = {
        "format": "bestaudio/best",
        "outtmpl": str(Path(folder) / "%(id)s.%(ext)s"),
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "max_filesize": (48 if codec == "mp3" else 80) * 1024 * 1024,
        "match_filter": yt_dlp.utils.match_filter_func("duration <= 1800"),
        # Do not spend minutes retrying three different YouTube clients.
        # The local bgutil provider handles the current PO-token challenge.
        "retries": 1,
        "extractor_retries": 1,
        "fragment_retries": 2,
        "socket_timeout": 12,
        "js_runtimes": {
            "deno": {"path": "/opt/render/project/.deno/bin/deno"}
        },
        "extractor_args": {
            "youtubepot-bgutilhttp": {
                "base_url": os.getenv("MUSIC_POT_PROVIDER_URL", "http://127.0.0.1:4416")
            }
        },
    }

    # Voice-chat playback can decode the original source directly through
    # PyTgCalls/FFmpeg. Avoid an extra full-file transcode for /play.
    if codec == "mp3":
        base_options["postprocessors"] = [{
            "key": "FFmpegExtractAudio",
            "preferredcodec": "mp3",
            "preferredquality": "128",
        }]

    is_url = query.startswith(("https://", "http://"))
    is_youtube_url = "youtube.com" in query or "youtu.be" in query
    if is_url:
        sources = [("YouTube" if is_youtube_url else "Direct link", query)]
    else:
        youtube_target = await _resolve_youtube_target(query)
        sources = [("YouTube", youtube_target), ("SoundCloud", f"scsearch1:{query}")]

    def work():
        failures = []
        for source_name, source_query in sources:
            options = dict(base_options)
            if source_name != "YouTube":
                options.pop("js_runtimes", None)
                options.pop("extractor_args", None)

            ydl = None
            try:
                ydl = yt_dlp.YoutubeDL(options)
                info = ydl.extract_info(source_query, download=True)
                if info and "entries" in info:
                    info = next((entry for entry in info["entries"] if entry), None)
                if not info:
                    raise ValueError("သီချင်းမတွေ့ပါ။")

                files = [item for item in Path(folder).iterdir() if item.is_file()]
                preferred = [item for item in files if item.suffix.lower() == f".{codec}"]
                candidates = preferred or files
                if not candidates:
                    raise FileNotFoundError("yt-dlp က Audio ဖိုင်မထုတ်ပေးနိုင်ပါ။")

                audio_path = max(candidates, key=lambda item: item.stat().st_size)
                if audio_path.stat().st_size <= 0:
                    raise FileNotFoundError("ရရှိလာတဲ့ Audio ဖိုင်က ဗလာဖြစ်နေပါတယ်။")

                log.info("Music download succeeded via %s", source_name)
                return {
                    "title": info.get("title") or "Unknown",
                    "url": info.get("webpage_url") or "",
                    "duration": int(info.get("duration") or 0),
                    "path": str(audio_path),
                    "folder": folder,
                    "source": source_name,
                }
            except Exception as exc:
                failures.append(f"{source_name}: {str(exc)[:160]}")
                log.warning("Music source %s failed: %s", source_name, str(exc)[:240])
                for partial in Path(folder).iterdir():
                    if partial.is_file():
                        try:
                            partial.unlink()
                        except OSError:
                            pass
            finally:
                if ydl:
                    ydl.close()

        raise RuntimeError("သီချင်းရင်းမြစ် မအောင်မြင်ပါ။ " + " | ".join(failures))

    try:
        return await asyncio.to_thread(work)
    except Exception:
        shutil.rmtree(folder, ignore_errors=True)
        raise

def _cleanup_track(track):
    if track and track.get("folder"):
        shutil.rmtree(track["folder"], ignore_errors=True)


async def _play_next(chat_id):
    if not _calls:
        raise RuntimeError("Music Assistant မချိတ်ဆက်ရသေးပါ။ Render Environment Variables စစ်ပါ။")
    queue = _queues[chat_id]
    if not queue:
        _current.pop(chat_id, None)
        return None
    track = queue.popleft()
    # Re-resolve queued remote URLs when their turn arrives; YouTube URLs expire.
    if track.get("query") and not track.get("path"):
        track = await _search_stream(track["query"])
    await _calls.play(chat_id, _media_stream(track))
    _current[chat_id] = track
    return track


async def _ensure_assistant_in_group(update, context):
    """Ensure the Pyrogram assistant joins the group, like established VC bots.

    Public groups: assistant joins by @username.
    Private groups: the Bot API exports an invite link and the assistant joins it.
    """
    if not _client:
        raise RuntimeError("Music Assistant account is not connected.")

    chat = update.effective_chat
    assistant = await _client.get_me()

    # First resolve the assistant's membership through Bot API. If the Bot API
    # cannot resolve the peer yet, try the normal join flow below.
    try:
        member = await context.bot.get_chat_member(chat.id, assistant.id)
        if member.status in ("member", "administrator", "creator"):
            if not await _warm_peer_cache(chat.id):
                log.info("Assistant is a member; refreshing Pyrogram peer cache")
                await _client.get_chat(chat.id)
            return
        if member.status == "kicked":
            raise RuntimeError(
                "Music Assistant ကို Group မှာ Ban ထားပါတယ်။ Unban လုပ်ပြီး ပြန်စမ်းပါ။"
            )
    except RuntimeError:
        raise
    except Exception as exc:
        log.info("Bot API could not confirm assistant membership; trying auto-join: %s", exc)

    try:
        if chat.username:
            # Public supergroups/channels can be joined directly by username.
            await _client.join_chat(chat.username)
        else:
            # For private groups, the bot must be an admin allowed to invite users.
            bot_identity = await context.bot.get_me()
            bot_member = await context.bot.get_chat_member(chat.id, bot_identity.id)
            if bot_member.status not in ("administrator", "creator"):
                raise RuntimeError("Private Group မှာ Bot ကို Admin ပေးပါ။")
            if not getattr(bot_member, "can_invite_users", False):
                raise RuntimeError("Bot ရဲ့ Invite Users permission ကို ဖွင့်ပေးပါ။")
            invite_link = await context.bot.export_chat_invite_link(chat.id)
            await _client.join_chat(invite_link)
    except Exception as exc:
        error_name = type(exc).__name__
        if error_name not in ("UserAlreadyParticipant", "AlreadyParticipant"):
            log.exception("Music Assistant auto-join failed for chat %s", chat.id)
            if isinstance(exc, RuntimeError):
                raise
            raise RuntimeError(
                "Assistant Auto-Join မအောင်မြင်ပါ။ "
                "Public Group ဆိုရင် username နဲ့ ဝင်ကြည့်ပါ။ "
                "Private Group ဆိုရင် Bot ကို Admin + Invite Users ခွင့်ပေးပါ။ "
                f"Telegram error: {str(exc)[:140]}"
            ) from exc

    # Refresh the assistant's dialog cache so PyTgCalls can resolve the group peer.
    await asyncio.sleep(1)
    if not await _warm_peer_cache(chat.id):
        await _client.get_chat(chat.id)
    log.info("Music Assistant joined group %s", chat.id)


async def play_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    chat = update.effective_chat
    if not chat or chat.type not in ("group", "supergroup"):
        await msg.reply_text("🎵 ဒီ Command ကို Group ထဲမှာ အသုံးပြုပါ။")
        return
    if not _calls:
        await msg.reply_text(
            "🎧 Music Assistant မချိတ်ဆက်ရသေးပါ။\n"
            "Owner က Render မှာ MUSIC_API_ID, MUSIC_API_HASH, MUSIC_SESSION_STRING ထည့်ပေးပါ။"
        )
        return
    try:
        await _ensure_assistant_in_group(update, context)
    except Exception as exc:
        log.exception("Could not invite/resolve Music Assistant in group %s", chat.id)
        await msg.reply_text(f"❌ Music Assistant ကို Group ထဲဝင်ခွင့်မပေးနိုင်ပါ။\n{str(exc)[:220]}")
        return
    query = " ".join(context.args).strip()
    if not query:
        await msg.reply_text("အသုံးပြုပုံ: /play သီချင်းအမည်")
        return
    status = await msg.reply_text("🔎 YouTube / SoundCloud မှာ သီချင်းရှာနေပါတယ်...")
    track = None
    try:
        track = await _search_stream(query)
        async with _locks[chat.id]:
            if chat.id in _current:
                _queues[chat.id].append(track)
                position = len(_queues[chat.id])
                await status.edit_text(
                    f"🎶 Queue ထဲထည့်ပြီးပါပြီ\n"
                    f"🎵 {track['title']}\n📌 နေရာ: {position}"
                )
            else:
                await _calls.play(chat.id, _media_stream(track))
                _current[chat.id] = track
                await status.edit_text(f"▶️ ဖွင့်နေပါပြီ\n🎵 {track['title']}")
    except Exception as exc:
        _cleanup_track(track)
        log.exception("Music play failed")
        await status.edit_text(f"❌ သီချင်းဖွင့်မရပါ။ Voice Chat ဖွင့်ထားပြီး Assistant ကို Group ထဲထည့်ထားပါ။\n{str(exc)[:250]}")


async def audio_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Send a searched track as a regular Telegram audio message."""
    msg = update.effective_message
    query = " ".join(context.args).strip()
    if not query:
        await msg.reply_text("အသုံးပြုပုံ: /audio သီချင်းအမည်")
        return

    status = await msg.reply_text("🎧 Chat Audio အတွက် သီချင်းရှာနေပါတယ်...")
    track = None
    try:
        track = await _search_download(query, codec="mp3")
        await msg.reply_audio(
            audio=track["path"],
            title=track["title"][:64],
            performer="မြအေး Music",
            duration=track["duration"] or None,
            caption=f"🎵 {track['title']}\n💜 မြအေး Music",
            read_timeout=120,
            write_timeout=120,
            connect_timeout=30,
            pool_timeout=30,
        )
        await status.delete()
    except Exception as exc:
        log.exception("Chat audio send failed")
        await status.edit_text(
            f"❌ Chat Audio ပို့မရပါ။ ခဏနေပြန်စမ်းပါ။\n{str(exc)[:200]}"
        )
    finally:
        _cleanup_track(track)


async def pause_command(update, context):
    if not _calls:
        await update.effective_message.reply_text("Music Assistant မချိတ်ဆက်ရသေးပါ။")
        return
    try:
        await _calls.pause(update.effective_chat.id)
        await update.effective_message.reply_text("⏸️ သီချင်းခဏရပ်ထားပါပြီ။")
    except Exception as exc:
        await update.effective_message.reply_text(f"ခဏရပ်မရပါ: {str(exc)[:180]}")


async def resume_command(update, context):
    if not _calls:
        await update.effective_message.reply_text("Music Assistant မချိတ်ဆက်ရသေးပါ။")
        return
    try:
        await _calls.resume(update.effective_chat.id)
        await update.effective_message.reply_text("▶️ ပြန်ဖွင့်နေပါပြီ။")
    except Exception as exc:
        await update.effective_message.reply_text(f"ပြန်ဖွင့်မရပါ: {str(exc)[:180]}")


async def skip_command(update, context):
    chat_id = update.effective_chat.id
    if not _calls:
        await update.effective_message.reply_text("Music Assistant မချိတ်ဆက်ရသေးပါ။")
        return
    try:
        async with _locks[chat_id]:
            await _calls.leave_call(chat_id)
            old = _current.pop(chat_id, None)
            _cleanup_track(old)
            track = await _play_next(chat_id)
        await update.effective_message.reply_text(
            f"⏭️ နောက်သီချင်း: {track['title']}" if track else "Queue ကုန်သွားပါပြီ။"
        )
    except Exception as exc:
        await update.effective_message.reply_text(f"Skip မလုပ်နိုင်ပါ: {str(exc)[:180]}")


async def stop_command(update, context):
    chat_id = update.effective_chat.id
    try:
        if _calls:
            await _calls.leave_call(chat_id)
        old = _current.pop(chat_id, None)
        _cleanup_track(old)
        for queued in list(_queues[chat_id]):
            _cleanup_track(queued)
        _queues[chat_id].clear()
        await update.effective_message.reply_text("⏹️ Music ရပ်ပြီး Queue ရှင်းလိုက်ပါပြီ။")
    except Exception as exc:
        await update.effective_message.reply_text(f"ရပ်မရပါ: {str(exc)[:180]}")


async def queue_command(update, context):
    chat_id = update.effective_chat.id
    current = _current.get(chat_id)
    waiting = list(_queues[chat_id])
    lines = ["🎧 **Music Queue**"]
    if current:
        lines.append(f"▶️ Now: {current['title']}")
    else:
        lines.append("▶️ လက်ရှိဖွင့်နေသော သီချင်းမရှိပါ။")
    lines.extend(f"{i}. {item['title']}" for i, item in enumerate(waiting, 1))
    await update.effective_message.reply_text("\n".join(lines))


async def volume_command(update, context):
    if not _calls:
        await update.effective_message.reply_text("Music Assistant မချိတ်ဆက်ရသေးပါ။")
        return
    if not context.args or not context.args[0].isdigit():
        await update.effective_message.reply_text("အသုံးပြုပုံ: /volume 1-200")
        return
    volume = int(context.args[0])
    if not 1 <= volume <= 200:
        await update.effective_message.reply_text("Volume ကို 1 မှ 200 အတွင်း သတ်မှတ်ပါ။")
        return
    try:
        await _calls.change_volume_call(update.effective_chat.id, volume)
        await update.effective_message.reply_text(f"🔊 Volume: {volume}%")
    except Exception as exc:
        await update.effective_message.reply_text(f"Volume ပြောင်းမရပါ: {str(exc)[:180]}")


async def song_command(update, context):
    track = _current.get(update.effective_chat.id)
    if not track:
        await update.effective_message.reply_text("လက်ရှိ သီချင်းဖွင့်မထားပါ။")
        return
    await update.effective_message.reply_text(
        f"🎵 {track['title']}\n"
        f"⏱️ {track['duration']} sec\n"
        f"🔗 {track['url']}"
    )


def music_handlers():
    return [
        CommandHandler("play", play_command),
        CommandHandler("audio", audio_command),
        CommandHandler("pause", pause_command),
        CommandHandler("resume", resume_command),
        CommandHandler("skip", skip_command),
        CommandHandler("stop", stop_command),
        CommandHandler("queue", queue_command),
        CommandHandler("song", song_command),
        CommandHandler("volume", volume_command),
    ]
