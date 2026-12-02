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

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import CallbackQueryHandler, CommandHandler, ContextTypes

log = logging.getLogger(__name__)

_API_ID = os.getenv("MUSIC_API_ID", "").strip()
_API_HASH = os.getenv("MUSIC_API_HASH", "").strip()
_SESSION = os.getenv("MUSIC_SESSION_STRING", "").strip()

_client = None
_calls = None
_music_start_error = ""
_queues = defaultdict(deque)
_current = {}
_volumes = defaultdict(lambda: 100)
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
    global _client, _calls, _music_start_error
    _music_start_error = ""
    if not music_ready():
        _music_start_error = "MUSIC_API_ID, MUSIC_API_HASH သို့မဟုတ် MUSIC_SESSION_STRING မပြည့်စုံပါ။"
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
    except Exception as exc:
        _music_start_error = f"{type(exc).__name__}: {str(exc)[:220]}"
        log.exception("Music Assistant failed to start")
        try:
            if _client:
                await _client.stop()
        except Exception:
            log.exception("Could not clean up failed Music Assistant session")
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


def _has_myanmar_text(value):
    """Return True when text contains Myanmar Unicode characters."""
    return any("\u1000" <= char <= "\u109f" or "\uaa60" <= char <= "\uaa7f" for char in str(value or ""))


def _fast_youtube_music_search(query):
    """Resolve a track, prioritizing Myanmar-script results for Burmese queries."""
    key = " ".join(query.split()).casefold()
    now = time.monotonic()
    cached = _ytmusic_search_cache.get(key)
    if cached and cached[1] > now:
        return cached[0]

    target = f"ytsearch1:{query}"
    try:
        from ytmusicapi import YTMusic
        # Burmese is not a supported ytmusicapi UI language or catalogue
        # region, but the search endpoint accepts Burmese-script queries.
        ytm = YTMusic()
        queries = [query]
        if _has_myanmar_text(query):
            queries.extend([f"{query} မြန်မာသီချင်း", f"{query} Myanmar song"])
        for search_term in queries:
            results = ytm.search(search_term, filter="songs", limit=5)
            if not results:
                continue
            if _has_myanmar_text(query):
                # Avoid silently returning an unrelated English result for a
                # Burmese-script request. Prefer a Burmese title/artist match.
                results.sort(
                    key=lambda item: (
                        _has_myanmar_text(item.get("title")),
                        _has_myanmar_text(", ".join(item.get("artists") or [])),
                    ),
                    reverse=True,
                )
                best = next(
                    (item for item in results
                     if _has_myanmar_text(item.get("title"))
                     or _has_myanmar_text(", ".join(item.get("artists") or []))),
                    None,
                )
                if not best:
                    continue
            else:
                best = results[0]
            video_id = best.get("videoId")
            if video_id:
                target = f"https://www.youtube.com/watch?v={video_id}"
                log.info("YouTube Music search resolved a track")
                break
    except Exception:
        log.warning("YouTube Music search failed; using yt-dlp search", exc_info=True)

    _ytmusic_search_cache[key] = (target, now + (600 if not target.startswith("ytsearch1:") else 90))
    if len(_ytmusic_search_cache) > 200:
        _ytmusic_search_cache.pop(next(iter(_ytmusic_search_cache)), None)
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
                "thumbnail": (item.get("album") or {}).get("cover_big") or (item.get("album") or {}).get("cover") or "",
                "artist": artist,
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
        # Ask SoundCloud for several matches rather than a single result.
        sources = [("YouTube", target), ("SoundCloud", f"scsearch5:{query}")]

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
                    "thumbnail": info.get("thumbnail") or next((item.get("url") for item in sorted(info.get("thumbnails") or [], key=lambda item: (item.get("width") or 0) * (item.get("height") or 0), reverse=True) if item.get("url")), ""),
                    "artist": info.get("artist") or info.get("creator") or info.get("uploader") or "",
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


def _internet_archive_download(query, folder, codec="opus"):
    """Search Internet Archive's public API for downloadable, openly licensed audio.

    Only accepts Public Domain, CC0, CC BY and CC BY-SA records. No API key,
    scraping, login cookies, or third-party download service is used.
    """
    if query.startswith(("https://", "http://")):
        return None

    headers = {
        "User-Agent": "MyaeTelegramMusic/1.0 (open audio search)",
        "Accept": "application/json",
    }
    search_params = urllib.parse.urlencode({
        "q": f'mediatype:audio AND title:"{query.replace(chr(34), "")}"',
        "fl[]": ["identifier", "title", "creator", "licenseurl"],
        "rows": 5,
        "page": 1,
        "output": "json",
    }, doseq=True)
    search_request = urllib.request.Request(
        "https://archive.org/advancedsearch.php?" + search_params,
        headers=headers,
    )
    with urllib.request.urlopen(search_request, timeout=8) as response:
        payload = json.loads(response.read().decode("utf-8"))
    docs = (payload.get("response") or {}).get("docs") or []
    if not docs:
        return None

    allowed_license_markers = (
        "creativecommons.org/publicdomain/zero/",
        "creativecommons.org/publicdomain/mark/",
        "creativecommons.org/licenses/by/",
        "creativecommons.org/licenses/by-sa/",
    )
    max_bytes = (48 if codec == "mp3" else 150) * 1024 * 1024

    for doc in docs:
        identifier = str(doc.get("identifier") or "").strip()
        if not identifier:
            continue
        license_url = str(doc.get("licenseurl") or "").lower()
        if not any(marker in license_url for marker in allowed_license_markers):
            continue

        metadata_request = urllib.request.Request(
            "https://archive.org/metadata/" + urllib.parse.quote(identifier, safe=""),
            headers=headers,
        )
        try:
            with urllib.request.urlopen(metadata_request, timeout=8) as response:
                metadata_payload = json.loads(response.read().decode("utf-8"))
            metadata = metadata_payload.get("metadata") or {}
            files = metadata_payload.get("files") or []
            # Require an explicit open license at item level as well.
            item_license = str(metadata.get("licenseurl") or license_url).lower()
            if not any(marker in item_license for marker in allowed_license_markers):
                continue

            candidates = []
            for item in files:
                name = str(item.get("name") or "")
                ext = Path(name).suffix.lower()
                if ext not in (".mp3", ".m4a", ".ogg", ".opus", ".flac", ".wav"):
                    continue
                if item.get("source") not in (None, "original"):
                    continue
                try:
                    size = int(item.get("size") or 0)
                except (TypeError, ValueError):
                    size = 0
                if size and size <= max_bytes:
                    candidates.append((size, name))
            if not candidates:
                continue

            # Prefer a reasonably sized original MP3, then other audio originals.
            _, filename = max(
                candidates,
                key=lambda pair: (
                    Path(pair[1]).suffix.lower() == ".mp3",
                    pair[0],
                ),
            )
            media_url = (
                "https://archive.org/download/"
                + urllib.parse.quote(identifier, safe="")
                + "/"
                + urllib.parse.quote(filename, safe="")
            )
            request = urllib.request.Request(media_url, headers=headers)
            suffix = Path(filename).suffix.lower()
            audio_path = Path(folder) / f"archive_{identifier}{suffix}"
            total = 0
            with urllib.request.urlopen(request, timeout=12) as response, open(audio_path, "wb") as output:
                while True:
                    chunk = response.read(256 * 1024)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > max_bytes:
                        raise RuntimeError("Internet Archive audio file exceeds the size limit")
                    output.write(chunk)
            if not audio_path.exists() or audio_path.stat().st_size == 0:
                continue

            # PyTgCalls/FFmpeg can decode the common source formats directly.
            title = metadata.get("title") or doc.get("title") or query
            creator = metadata.get("creator") or doc.get("creator") or ""
            if isinstance(creator, list):
                creator = ", ".join(str(value) for value in creator[:3])
            log.info("Music download succeeded via Internet Archive (%s)", identifier)
            raw_length = metadata.get("length") or 0
            try:
                duration = int(float(str(raw_length).split()[0]))
            except (TypeError, ValueError):
                duration = 0
            return {
                "title": str(title),
                "url": f"https://archive.org/details/{identifier}",
                "duration": duration,
                "path": str(audio_path),
                "folder": folder,
                "source": "Internet Archive (open license)",
                "thumbnail": "",
                "artist": str(creator),
                "license": item_license,
            }
        except Exception as exc:
            log.warning("Internet Archive item %s failed: %s", identifier, str(exc)[:180])
            continue
    return None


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
        "max_filesize": (48 if codec == "mp3" else 150) * 1024 * 1024,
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
        # Search several SoundCloud candidates so one unavailable/DRM track
        # does not prevent trying the next result.
        sources = [("YouTube", youtube_target), ("SoundCloud", f"scsearch5:{query}")]

    def work():
        failures = []
        # First try the Internet Archive's official, unauthenticated APIs.
        # Only Public Domain / CC0 / CC BY / CC BY-SA full audio files are used.
        if not is_url:
            try:
                # Burmese-script queries are allowed too; returned items still
                # require an explicit open license before download.
                archive_track = _internet_archive_download(query, folder, codec)
                if archive_track:
                    return archive_track
                failures.append("Internet Archive: no matching openly licensed full track")
            except Exception as exc:
                failures.append(f"Internet Archive: {str(exc)[:180]}")
                log.warning("Internet Archive search/download failed: %s", str(exc)[:300])

        for source_name, source_query in sources:
            options = dict(base_options)
            if source_name == "YouTube":
                args = dict(options.get("extractor_args") or {})
                args["youtube"] = {"player_client": ["tv", "mweb", "ios_producer"]}
                options["extractor_args"] = args
            else:
                options.pop("js_runtimes", None)
                options.pop("extractor_args", None)

            search_ydl = None
            try:
                # Resolve search results first, then download each candidate
                # independently. This is important for SoundCloud: result 1
                # may be DRM-protected while later results are playable.
                search_options = dict(options)
                # Keep the complete search result list so failed/DRM entries
                # can be skipped one by one below.
                search_options.pop("noplaylist", None)
                search_options["skip_download"] = True
                search_ydl = yt_dlp.YoutubeDL(search_options)
                search_info = search_ydl.extract_info(source_query, download=False)
                if not search_info:
                    raise ValueError("သီချင်းရှာမတွေ့ပါ။")
                entries = search_info.get("entries") if isinstance(search_info, dict) else None
                candidates = [item for item in (entries or []) if item][:5]
                if not candidates:
                    candidates = [search_info]

                candidate_failures = []
                for candidate in candidates:
                    candidate_url = (
                        candidate.get("webpage_url")
                        or candidate.get("original_url")
                        or candidate.get("url")
                        or source_query
                    )
                    files_before = {
                        item.resolve() for item in Path(folder).iterdir()
                        if item.is_file()
                    }
                    download_ydl = None
                    try:
                        download_ydl = yt_dlp.YoutubeDL(options)
                        downloaded = download_ydl.extract_info(candidate_url, download=True)
                        if downloaded and downloaded.get("entries"):
                            downloaded = next(
                                (entry for entry in downloaded["entries"] if entry),
                                downloaded,
                            )
                        if not downloaded:
                            raise ValueError("သီချင်းဖိုင် မရရှိပါ။")
                        files = [
                            item for item in Path(folder).iterdir()
                            if item.is_file() and item.resolve() not in files_before
                        ]
                        preferred = [
                            item for item in files
                            if item.suffix.lower() == f".{codec}"
                        ]
                        candidates_files = preferred or files
                        if not candidates_files:
                            raise FileNotFoundError("Audio ဖိုင် မထုတ်ပေးနိုင်ပါ။")
                        audio_path = max(
                            candidates_files, key=lambda item: item.stat().st_size
                        )
                        if audio_path.stat().st_size <= 0:
                            raise FileNotFoundError("Audio ဖိုင် ဗလာဖြစ်နေပါတယ်။")

                        log.info("Music download succeeded via %s", source_name)
                        return {
                            "title": downloaded.get("title") or candidate.get("title") or "Unknown",
                            "url": downloaded.get("webpage_url") or candidate.get("webpage_url") or "",
                            "duration": int(downloaded.get("duration") or candidate.get("duration") or 0),
                            "path": str(audio_path),
                            "folder": folder,
                            "source": source_name,
                            "thumbnail": downloaded.get("thumbnail") or candidate.get("thumbnail") or "",
                            "artist": downloaded.get("artist") or downloaded.get("creator") or downloaded.get("uploader") or "",
                        }
                    except Exception as exc:
                        candidate_error = str(exc)[:180]
                        candidate_failures.append(candidate_error)
                        log.warning(
                            "Music candidate failed via %s (%s): %s",
                            source_name,
                            candidate.get("id") or candidate.get("title") or "unknown",
                            candidate_error,
                        )
                        # Remove incomplete output before attempting the next
                        # candidate, while keeping files from other providers isolated.
                        for partial in Path(folder).iterdir():
                            if partial.is_file() and partial.resolve() not in files_before:
                                try:
                                    partial.unlink()
                                except OSError:
                                    pass
                    finally:
                        if download_ydl:
                            download_ydl.close()

                raise RuntimeError(
                    f"{source_name}: ရှာတွေ့သော သီချင်း {len(candidates)} ပုဒ်လုံး မရပါ။ "
                    + " | ".join(candidate_failures[:3])
                )
            except Exception as exc:
                failures.append(f"{source_name}: {str(exc)[:220]}")
                log.warning("Music source %s failed: %s", source_name, str(exc)[:500])
                for partial in Path(folder).iterdir():
                    if partial.is_file():
                        try:
                            partial.unlink()
                        except OSError:
                            pass
            finally:
                if search_ydl:
                    search_ydl.close()

        # Do not call the previously configured JioSaavn API here: it returned
        # HTTP 402 and only added another long timeout to every failed search.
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
        detail = _music_start_error or "Music Assistant စတင်ချိတ်ဆက်မှု မအောင်မြင်ပါ။ Render Logs ကို စစ်ဆေးပါ။"
        await msg.reply_text(
            "🎧 Music Assistant မချိတ်ဆက်နိုင်သေးပါ။\n"
            f"အသေးစိတ်: {detail}"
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
    status = await msg.reply_text("🔎 သီချင်းအပြည့်ကို YouTube / SoundCloud မှာ ရှာပြီး ပြင်ဆင်နေပါတယ်...")
    track = None
    stage = "search"
    try:
        # Download the complete audio file before starting playback. Remote
        # preview URLs (for example Deezer's 30-second preview) must not be
        # used for /play because they end before the full song.
        track = await _search_download(query, codec="opus")
        stage = "voice_chat"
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
                await _send_player_card(context.bot, chat.id, status, track, update.effective_user)
    except Exception as exc:
        _cleanup_track(track)
        log.exception("Music play failed")
        reason = (
            "သီချင်းရင်းမြစ်က Audio ဖိုင် မပေးနိုင်ပါ။"
            if stage == "search"
            else "Voice Chat မှာ ဖွင့်မရပါ။ Voice Chat ဖွင့်ထားပြီး Assistant ရဲ့ Group ဝင်ခွင့်/ခွင့်ပြုချက်ကို စစ်ပါ။"
        )
        await status.edit_text(f"❌ {reason}\n{str(exc)[:250]}")


def _format_duration(seconds):
    seconds = max(0, int(seconds or 0))
    return f"{seconds // 60:02d}:{seconds % 60:02d}"


def _player_caption(track, requester=None, paused=False):
    title = str(track.get("title") or "Unknown Track")
    artist = str(track.get("artist") or "မြအေး Music")
    duration = _format_duration(track.get("duration"))
    state = "⏸️ PAUSED" if paused else "🔊 NOW PLAYING"
    who = getattr(requester, "mention_html", None)
    requested = who() if callable(who) else "Group Member"
    return (
        "╭━━━ 💜 𝐌𝐘𝐀𝐘𝐄 𝐌𝐔𝐒𝐈𝐂 ━━━╮\n"
        f"┃ {state}\n"
        f"┃ 🎵 <b>{title[:120]}</b>\n"
        f"┃ 🎤 {artist[:80]}\n"
        f"┃ ⏱️ {duration}  •  🎚️ {_volumes_placeholder(track)}\n"
        f"┃ 🌐 {track.get('source', 'Music')}\n"
        f"┃ 👤 Requested by {requested}\n"
        "╰━━━━━━━━━━━━━━━━━━━━╯\n"
        "💗 <i>မြအေးနဲ့အတူ သီချင်းနားဆင်လိုက်ပါ</i>"
    )


def _volumes_placeholder(track):
    return "Live"


def _player_keyboard(paused=False):
    first = [
        InlineKeyboardButton("▶️ Resume" if paused else "⏸ Pause", callback_data="music:resume" if paused else "music:pause"),
        InlineKeyboardButton("⏭ Skip", callback_data="music:skip"),
    ]
    second = [
        InlineKeyboardButton("🔉 Vol −", callback_data="music:vol_down"),
        InlineKeyboardButton("🔊 Vol +", callback_data="music:vol_up"),
        InlineKeyboardButton("⏹ Stop", callback_data="music:stop"),
    ]
    third = [
        InlineKeyboardButton("📜 Queue", callback_data="music:queue"),
        InlineKeyboardButton("🎵 Current", callback_data="music:current"),
    ]
    return InlineKeyboardMarkup([first, second, third])


async def _send_player_card(bot, chat_id, status_message, track, requester=None):
    caption = _player_caption(track, requester)
    keyboard = _player_keyboard()
    thumbnail = track.get("thumbnail")
    if thumbnail:
        try:
            await bot.send_photo(
                chat_id=chat_id,
                photo=thumbnail,
                caption=caption,
                parse_mode="HTML",
                reply_markup=keyboard,
            )
            await status_message.delete()
            return
        except Exception:
            log.warning("Could not send music cover; using text player card", exc_info=True)
    await status_message.edit_text(
        caption, parse_mode="HTML", reply_markup=keyboard, disable_web_page_preview=True
    )


async def music_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    action = query.data.split(":", 1)[1]
    chat_id = query.message.chat_id
    track = _current.get(chat_id)
    if action == "queue":
        waiting = list(_queues[chat_id])
        lines = ["📜 <b>𝐌𝐔𝐒𝐈𝐂 𝐐𝐔𝐄𝐔𝐄</b>"]
        if track:
            lines.append(f"▶️ {track.get('title', 'Unknown')}")
        lines.extend(f"{i}. {item.get('title', 'Unknown')}" for i, item in enumerate(waiting, 1))
        if not waiting:
            lines.append("Queue ထဲမှာ သီချင်းမရှိသေးပါ။")
        await query.message.reply_text("\n".join(lines), parse_mode="HTML")
        await query.answer("Queue ပြထားပါတယ်")
        return
    if action == "current":
        if track:
            await query.answer(f"🎵 {track.get('title', 'Unknown')}", show_alert=True)
        else:
            await query.answer("လက်ရှိသီချင်း မရှိပါ။", show_alert=True)
        return
    if not _calls:
        await query.answer("Music Assistant မချိတ်ဆက်ရသေးပါ။", show_alert=True)
        return
    try:
        if action == "pause":
            await _calls.pause(chat_id)
            await query.message.edit_caption(
                caption=_player_caption(track, paused=True),
                parse_mode="HTML", reply_markup=_player_keyboard(paused=True)
            ) if query.message.photo else await query.message.edit_text(
                _player_caption(track, paused=True), parse_mode="HTML",
                reply_markup=_player_keyboard(paused=True)
            )
            await query.answer("⏸ သီချင်းခဏရပ်ပါပြီ")
        elif action == "resume":
            await _calls.resume(chat_id)
            await query.message.edit_caption(
                caption=_player_caption(track),
                parse_mode="HTML", reply_markup=_player_keyboard()
            ) if query.message.photo else await query.message.edit_text(
                _player_caption(track), parse_mode="HTML", reply_markup=_player_keyboard()
            )
            await query.answer("▶️ ပြန်ဖွင့်နေပါပြီ")
        elif action == "skip":
            async with _locks[chat_id]:
                await _calls.leave_call(chat_id)
                old = _current.pop(chat_id, None)
                _cleanup_track(old)
                next_track = await _play_next(chat_id)
            if next_track:
                text = f"⏭️ နောက်သီချင်းဖွင့်နေပါပြီ\n🎵 {next_track['title']}"
            else:
                text = "⏭️ Queue ကုန်သွားပါပြီ။"
            await query.message.reply_text(text)
            await query.answer("Skip လုပ်ပြီးပါပြီ")
        elif action == "stop":
            await _calls.leave_call(chat_id)
            old = _current.pop(chat_id, None)
            _cleanup_track(old)
            for queued in list(_queues[chat_id]):
                _cleanup_track(queued)
            _queues[chat_id].clear()
            if query.message.photo:
                await query.message.edit_caption("⏹️ <b>မြအေး Music ရပ်လိုက်ပါပြီ</b>", parse_mode="HTML", reply_markup=None)
            else:
                await query.message.edit_text("⏹️ <b>မြအေး Music ရပ်လိုက်ပါပြီ</b>", parse_mode="HTML", reply_markup=None)
            await query.answer("Music stopped")
        elif action in ("vol_up", "vol_down"):
            delta = 10 if action == "vol_up" else -10
            _volumes[chat_id] = max(1, min(200, _volumes[chat_id] + delta))
            await _calls.change_volume_call(chat_id, _volumes[chat_id])
            await query.answer(f"🔊 Volume { _volumes[chat_id] }%")
    except Exception as exc:
        log.exception("Music player button failed: %s", action)
        await query.answer(f"လုပ်ဆောင်မရပါ: {str(exc)[:120]}", show_alert=True)


async def audio_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Send a searched track as a regular Telegram audio message."""
    msg = update.effective_message
    query = " ".join(context.args).strip()
    if not query:
        await msg.reply_text("အသုံးပြုပုံ: /audio သီချင်းအမည်")
        return

    status = await msg.reply_text("🎧 Chat Audio အတွက် သီချင်းရှာနေပါတယ်...")
    track = None
    stage = "search"
    try:
        track = await _search_download(query, codec="mp3")
        stage = "send"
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
        reason = (
            "သီချင်းရင်းမြစ်က MP3 မရရှိပါ။"
            if stage == "search"
            else "Telegram ထဲ MP3 ပို့မရပါ။ ဖိုင်အရွယ်အစားနဲ့ Telegram connection ကို စစ်ပါ။"
        )
        await status.edit_text(f"❌ {reason}\n{str(exc)[:200]}")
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
        CallbackQueryHandler(music_callback, pattern=r"^music:"),
    ]
