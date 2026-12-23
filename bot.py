"""Telegram bot: link in -> video/photos out. Works as a Business bot (any chat) and in DM with the bot."""
import asyncio
import logging
import os
import re
import tempfile
import json
from html import escape, unescape
from pathlib import Path
from urllib.parse import urlparse

import aiohttp
from aiogram import Bot, Dispatcher, F
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.types import FSInputFile, InputMediaPhoto, Message

OWNER = int(os.getenv("OWNER_ID", "0"))  # only this user can trigger downloads
TRIGGER = os.getenv("TRIGGER", ".d")  # business chats: send ".d <link>" so normal links are left alone
MAX_BYTES = 49 * 1024 * 1024  # Bot API upload limit is 50 MB
PHOTO_MAX = 10 * 1024 * 1024
PHOTO = {".jpg", ".jpeg", ".png", ".webp"}
VIDEO = {".mp4", ".mov"}
AUDIO = {".mp3", ".m4a", ".opus", ".ogg", ".flac"}
URL = re.compile(r"https?://\S+")
# supported sites (domain suffixes); add more here, yt-dlp/gallery-dl handle most of them
SITES = ("tiktok.com", "youtube.com", "youtu.be", "pinterest.com", "pin.it", "spotify.com")

# Optional HTTP proxy (e.g. a local VPN client) for networks where some sites or Telegram are blocked.
# Telegram API uses it (see main); downloads use it for VPN_HOSTS only, everything else goes direct.
PROXY = os.getenv("PROXY")  # e.g. http://127.0.0.1:10809
MEDIA_PROXY = os.getenv("MEDIA_PROXY")  # optional second, faster proxy: Telegram, TikTok, YouTube
MEDIA_HOSTS = ("youtube.com", "youtu.be", "tiktok.com")


def cap(h: int) -> str:
    """'up to h p' filter that also works for vertical video: 1080x1920 TikTok has height 1920, not 1080."""
    long_side = h * 16 // 9
    return f"[height<={long_side}][width<={long_side}]"


NOWM = "[format_id!=download]"  # TikTok's watermarked copy; the id exists only there
SIZE_FMT = "/".join(
    f"(bv*{cap(h)}+ba)[filesize_approx<?48M]" for h in (1080, 720, 480, 360)
) + f"/b{NOWM}[filesize_approx<?48M]/b{NOWM}"
YT = ("youtube.com", "youtu.be")  # via VPN; also skipped for auto-download of other people's links
# downloads from these go through PROXY when it is set
VPN_HOSTS = YT + ("tiktok.com", "spotify.com", "pinterest.com", "pin.it")
DL = asyncio.Semaphore(2)  # ponytail: no per-chat rate limit, only 2 parallel downloads (runs on a Raspberry Pi)

EMOJI_FILE = Path(os.getenv("EMOJI_FILE", "emoji.json"))  # relative to WorkingDirectory
CACHE_FILE = Path(os.getenv("CACHE_FILE", "sent.json"))  # link -> Telegram file_ids already sent

log = logging.getLogger("tgdl")
dp = Dispatcher()


def allowed(url: str) -> bool:
    u = urlparse(url)
    host = (u.hostname or "").lower()
    if not (host in SITES or host.endswith(tuple("." + s for s in SITES)) or re.search(r"(^|\.)pinterest\.[a-z.]+$", host)):
        return False
    return "/track/" in u.path if host.endswith("spotify.com") else True  # spotify: single tracks only


def parse(text: str, owner: bool, business: bool) -> tuple[list[str], bool]:
    """(urls, cmd). DM with the bot: owner's links, any site. Business chat: owner's ".d <link>" is a command
    (any site, incl. YouTube); every other business message (owner or interlocutor) is auto: non-YouTube links."""
    text = text.strip()
    if not business:
        return ([u for u in URL.findall(text) if allowed(u)], False) if owner else ([], False)
    if owner and text.startswith(TRIGGER):
        return [u for u in URL.findall(text[len(TRIGGER):]) if allowed(u)], True
    return [u for u in URL.findall(text) if allowed(u) and not (urlparse(u).hostname or "").endswith(YT)], False


async def run(*cmd: str) -> tuple[int, str]:
    p = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
    )
    try:
        err, _ = await asyncio.wait_for(p.communicate(), 600)
    except asyncio.TimeoutError:
        p.kill()
        return 1, "timeout"
    return p.returncode, err.decode(errors="replace")[-500:]


def files(d: Path) -> list[Path]:
    return sorted(f for f in d.iterdir() if f.is_file() and f.suffix != ".part")


def vpn(url: str = "", media: bool = True) -> list[str]:
    """yt-dlp / gallery-dl args to route through a VPN proxy. No url = always (spotify's YouTube search).
    TikTok and YouTube downloads go through MEDIA_PROXY if set; ytdlp() falls back to PROXY when it fails."""
    host = urlparse(url).hostname or ""
    if url and not host.endswith(VPN_HOSTS):
        return []
    p = MEDIA_PROXY if media and MEDIA_PROXY and (not url or host.endswith(MEDIA_HOSTS)) else PROXY
    return ["--proxy", p] if p else []


# Through the VPN some connections just freeze while the next one is fast: give up on a frozen one early and reopen.
# --throttled-rate re-fetches a download that crawls below 100 KB/s (a frozen tunnel flow does ~30 KB/s, a good one MBs).
NET = ["--socket-timeout", "8", "--retries", "10", "--throttled-rate", "100K"]
STALL = re.compile(r"timed out|curl: \((?:28|35|52|56)\)|unable to download (?:webpage|api)|server disconnected|"
                   r"connection (?:reset|aborted)", re.I)


async def ytdlp(*args: str, done=None) -> tuple[int, str]:
    """run yt-dlp; a failure that looks like a frozen connection gets up to 3 more goes. done() overrides rc == 0."""
    for _ in range(4):
        rc, out = await run("yt-dlp", *NET, *args)
        if done() if done else rc == 0:
            break
        if MEDIA_PROXY and PROXY and MEDIA_PROXY in args:  # any failure: the extra server may be dead or expired
            log.warning("media proxy failed, using the main one: %s", out.strip()[-150:])
            args = tuple(PROXY if a == MEDIA_PROXY else a for a in args)
            continue
        if not STALL.search(out):
            break
        log.warning("yt-dlp stalled, retrying: %s", out.strip().splitlines()[-1][:150])
    return rc, out


async def http_get(url: str, headers: dict | None = None) -> bytes:
    """Small page / image through the proxy: short timeout, 4 tries."""
    for attempt in range(4):
        try:
            async with aiohttp.ClientSession(headers=headers, timeout=aiohttp.ClientTimeout(total=8)) as s:
                async with s.get(url, proxy=PROXY) as r:
                    r.raise_for_status()
                    return await r.read()
        except (asyncio.TimeoutError, aiohttp.ClientConnectionError, aiohttp.ClientPayloadError):
            if attempt == 3:
                raise


async def spotify_meta(url: str) -> tuple[str, str, str | None, int] | None:
    """(title, artist, cover_url, seconds or 0) from the public track page, no Spotify API (spotdl's shared key gets rate-limited)."""
    page = (await http_get(url, {"User-Agent": "Mozilla/5.0"})).decode("utf-8", errors="replace")
    t = re.search(r'property="og:title" content="([^"]*)"', page)
    a = re.search(r'name="music:musician_description" content="([^"]*)"', page)
    c = re.search(r'property="og:image" content="([^"]*)"', page)
    s = re.search(r'name="music:duration" content="(\d+)"', page)
    return (unescape(t[1]), unescape(a[1]), unescape(c[1]) if c else None, int(s[1]) if s else 0) if t and a else None


def spotify_searches(artist: str, title: str, seconds: int) -> list[tuple[str, list[str]]]:
    """(query, yt-dlp filter args) to try in order. Same length as on Spotify first (±5 s), then ±30 s.
    Very long titles get 0 hits with the extra word "audio" -> also the plain query and the title start
    (never "audio" + truncated title: that finds other songs of the artist)."""
    queries = [f"{artist} {title} audio", f"{artist} {title}", f"{artist} {' '.join(title.split()[:6])}"]
    if not seconds:
        return [(q, []) for q in queries]
    near = lambda s: ["--match-filters", f"duration>={seconds - s} & duration<={seconds + s}"]
    return [(q, near(5)) for q in queries] + [(queries[1], near(30))]


async def get_file(url: str, path: Path) -> bool:
    try:
        path.write_bytes(await http_get(url))
        return True
    except Exception as e:  # cover is optional
        log.warning("cover download failed: %r", e)
        return False


async def fetch_spotify(url: str, d: Path) -> str | None:
    # spotify audio is DRM-protected: find the same track on YouTube, tag it with spotify's name/artist
    # ponytail: matched by name and length only, may still be a re-upload rather than the original
    meta = await spotify_meta(url)
    if not meta:
        return "spotify: cannot read track page"
    title, artist, cover_url, seconds = meta
    # sidecar dir is invisible to files(): holds the square Spotify album art, the 320px Telegram thumb and tags for send()
    side = d / ".meta"
    side.mkdir(exist_ok=True)  # fetch_retry may run this twice in the same dir
    cover = side / "cover.jpg"
    cover_task = asyncio.create_task(get_file(cover_url, cover)) if cover_url else None  # runs while yt-dlp works
    raw = d / "raw.m4a"
    for q, only in spotify_searches(artist, title, seconds):
        # first of 5 hits that downloads: age-restricted / removed ones are skipped (--ignore-errors);
        # exit code is non-zero then and also on --max-downloads, so only the file counts
        _, err = await ytdlp(
            *vpn(), "--no-playlist", "--ignore-errors", "--max-downloads", "1", *only,
            "-f", "bestaudio[ext=m4a]/bestaudio", "-x", "--audio-format", "m4a",  # native AAC: no slow mp3 transcode
            "-o", str(d / "raw.%(ext)s"), f"ytsearch5:{q}",
            done=raw.exists,
        )
        if raw.exists():
            break
    if not raw.exists():
        if cover_task:
            cover_task.cancel()
        return f"yt-dlp: {err.strip()}"
    has_cover = bool(cover_task) and await cover_task
    out = d / (re.sub(r'[\\/:*?"<>|]+', "", f"{artist} - {title}")[:80] + ".m4a")  # Linux name limit is 255 bytes, cyrillic/jp = 2-3 each
    rc, err = await run(
        "ffmpeg", "-y", "-i", str(raw), *(["-i", str(cover)] if has_cover else []),
        "-map", "0:a", *(["-map", "1:v", "-disposition:v:0", "attached_pic"] if has_cover else []), "-c", "copy",
        "-metadata", f"title={title}", "-metadata", f"artist={artist}", str(out),
    )
    raw.unlink()
    if has_cover:  # Telegram wants a JPEG thumb <= 320x320 and < 200 kB for the player cover
        await run("ffmpeg", "-y", "-i", str(cover), "-vf", "scale=320:320", "-q:v", "5", str(side / "thumb.jpg"))
    # Telegram shows 0:00 when it cannot read the length from the file, so tell it explicitly
    _, probe = await run("ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(out))
    try:
        dur = round(float(probe.strip().splitlines()[-1]))
    except (ValueError, IndexError):
        dur = None
    (side / "audio.json").write_text(json.dumps({"title": title, "artist": artist, "duration": dur}))
    return None if rc == 0 and out.exists() else f"ffmpeg: {err.strip()}"


async def finalize_video(p: Path) -> None:
    """TikTok gives fragmented HEVC mp4: no total length in the header, Telegram shows 0:00 and no preview.
    Remux to a regular mp4 (no re-encode, seconds), then store size/length and a <=320px preview for send()."""
    fixed = p.with_name(p.stem + ".fix.mp4")
    rc, _ = await run("ffmpeg", "-y", "-i", str(p), "-c", "copy", "-movflags", "+faststart", str(fixed))
    if rc == 0 and fixed.exists() and fixed.stat().st_size > 0:
        fixed.replace(p)
    else:
        fixed.unlink(missing_ok=True)
    side = p.parent / ".meta"
    side.mkdir(exist_ok=True)
    info = {}
    try:
        _, out = await run(
            "ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height:format=duration",
            "-of", "json", str(p),
        )
        j = json.loads(out[out.index("{"):])
        info = {"width": j["streams"][0]["width"], "height": j["streams"][0]["height"],
                "duration": round(float(j["format"]["duration"]))}
    except Exception as e:  # send() still works without them
        log.warning("ffprobe %s: %r", p.name, e)
    (side / f"{p.name}.json").write_text(json.dumps(info))
    for ss in ("1", "0"):  # second 1, or the first frame for clips shorter than that
        await run("ffmpeg", "-y", "-ss", ss, "-i", str(p), "-frames:v", "1",
                  "-vf", "scale=320:320:force_original_aspect_ratio=decrease", "-q:v", "5", str(side / f"{p.name}.jpg"))
        if (side / f"{p.name}.jpg").exists():
            break


async def has_audio(p: Path) -> bool:
    rc, out = await run("ffprobe", "-v", "error", "-select_streams", "a", "-show_entries", "stream=codec_name", "-of", "csv=p=0", str(p))
    return rc == 0 and bool(out.strip())


async def fetch_tiktok(url: str, d: Path) -> bool:
    """TikTok puts the sound only into the 540p h264 file; its 720p/1080p HEVC files are video-only.
    Download the best video and the smallest file with sound separately (one extraction), mux without re-encoding."""
    rc, _ = await ytdlp(
        *vpn(url), "--no-playlist", "-N", "4",
        # format "download" is TikTok's watermarked copy (no height, so "worst" would pick it): never use it
        "-f", f"bv*{cap(1080)}{NOWM},w[acodec!=none]{NOWM}", "-S", "res", "-o", str(d / "%(format_id)s.%(ext)s"), url,
    )
    got = files(d)
    voices = [f for f in got if await has_audio(f)]
    ok = rc == 0 and bool(voices)
    if ok:
        silent = [f for f in got if f not in voices]
        if silent:
            out = d / "tiktok.mp4"
            rc, _ = await run(
                "ffmpeg", "-y", "-i", str(silent[0]), "-i", str(voices[0]), "-map", "0:v:0", "-map", "1:a:0",
                "-c", "copy", "-movflags", "+faststart", str(out),
            )
            ok = rc == 0 and out.exists() and out.stat().st_size > 0
        else:  # best video already has sound
            out = max(voices, key=lambda f: f.stat().st_size)
    for f in files(d):
        if not ok or f != out:
            f.unlink()
    return ok


async def fetch(url: str, d: Path) -> str | None:
    """Download into d. Returns error text or None."""
    err = ""
    host = urlparse(url).hostname or ""
    if host.endswith("spotify.com"):
        return await fetch_spotify(url, d)
    if host.endswith("tiktok.com") and await fetch_tiktok(url, d):
        for f in files(d):
            await finalize_video(f)
        return None
    # yt-dlp first (video from ~1800 sites + direct links). One extraction picks the best quality that fits 50 MB
    # (a YouTube extraction is slow on small machines, so no download-then-retry); sources with unknown sizes
    # (filesize_approx<?..) take the top quality and, if still too big, fall back to plain 480p / 360p.
    for fmt in (SIZE_FMT, f"bv*{cap(480)}+ba/b{cap(480)}/b", f"bv*{cap(360)}+ba/b{cap(360)}/b"):
        for f in files(d):
            f.unlink()
        rc, err = await ytdlp(
            *vpn(url), "--no-playlist", "-N", "4",
            "-f", fmt,
            "-S", "vcodec:h264,acodec:aac", "--merge-output-format", "mp4",
            "-o", str(d / "%(id)s.%(ext)s"), url,
        )
        if rc != 0:
            break
        if all(f.stat().st_size <= MAX_BYTES for f in files(d)):
            for f in files(d):
                if f.suffix.lower() in VIDEO:
                    await finalize_video(f)
            return None
    else:
        return "video bigger than 50 MB even at 360p"
    # photos / galleries (instagram, twitter, pinterest, direct image links...)
    for f in files(d):
        f.unlink()
    rc2, err2 = await run("gallery-dl", *vpn(url, media=False), "-o", "timeout=10", "-D", str(d), url)
    if rc2 == 0 and files(d):  # TikTok falls back here when yt-dlp is blocked: same fragmented mp4, same fix
        if host.endswith("tiktok.com"):  # gallery-dl gets the video-only HEVC file: a silent video is worse than an error
            for f in files(d):
                if f.suffix.lower() in VIDEO and not await has_audio(f):
                    return "tiktok: only a silent video is available (yt-dlp blocked)"
        for f in files(d):
            if f.suffix.lower() in VIDEO:
                await finalize_video(f)
        return None
    return f"yt-dlp: {err.strip()}\ngallery-dl: {err2.strip()}"


TRANSIENT = re.compile(r"resolv|name or service|timed out|temporary failure|connection", re.I)


async def fetch_retry(url: str, d: Path) -> str | None:
    """fetch() with up to 3 tries on network errors: DNS or a proxy may time out now and then."""
    err = ""
    for _ in range(3):
        for f in files(d):
            f.unlink()
        try:
            err = await fetch(url, d)
        except Exception as e:
            log.warning("fetch %s: %r", url, e)
            err = repr(e)
        if err is None or not TRANSIENT.search(err):
            return err
        await asyncio.sleep(3)
    return err


def cache_key(url: str) -> str:
    """Same link -> same key. Query is tracking noise everywhere except YouTube (?v=...)."""
    u = urlparse(url)
    return u._replace(fragment="", query=u.query if (u.hostname or "").endswith(YT) else "").geturl()


def cache_get(url: str) -> list | None:
    try:
        return json.loads(CACHE_FILE.read_text()).get(cache_key(url))
    except Exception:
        return None


def cache_put(url: str, sent: list) -> None:
    """Remember Telegram file_ids of what we sent: the same link again is answered in under a second."""
    if not sent:
        return
    try:
        try:
            c = json.loads(CACHE_FILE.read_text())
        except Exception:
            c = {}
        c.pop(cache_key(url), None)
        c[cache_key(url)] = sent
        while len(c) > 300:  # ponytail: oldest-first trim, plain json file is plenty for a personal bot
            c.pop(next(iter(c)))
        CACHE_FILE.write_text(json.dumps(c))
    except Exception:
        log.warning("cannot write cache")


async def send_cached(m: Message, items: list, reply: bool) -> None:
    say = lambda kind: getattr(m, ("reply_" if reply else "answer_") + kind)
    photos = [i for k, i in items if k == "photo"]
    if len(photos) == 1:
        await say("photo")(photos[0])
    elif photos:
        await say("media_group")([InputMediaPhoto(media=i) for i in photos])
    for k, i in items:
        if k == "video":
            await say("video")(i, supports_streaming=True)
        elif k in ("audio", "document"):
            await say(k)(i)


async def send(m: Message, paths: list[Path], reply: bool) -> list:
    """reply=True: media is a reply to the (interlocutor's) link message, else a plain message in the chat.
    Returns [[kind, file_id], ...] of what was sent, for the cache."""
    say = lambda kind: getattr(m, ("reply_" if reply else "answer_") + kind)
    sent: list = []
    fid = lambda msg, kind: sent.append([kind, (getattr(msg, "photo", None) or [msg])[-1].file_id if kind == "photo"
                                         else getattr(msg, kind).file_id])
    photos = [p for p in paths if p.suffix.lower() in PHOTO and p.stat().st_size <= PHOTO_MAX]
    for i in range(0, len(photos), 10):
        chunk = photos[i:i + 10]
        if len(chunk) == 1:
            fid(await say("photo")(FSInputFile(chunk[0])), "photo")
        else:
            for msg in await say("media_group")([InputMediaPhoto(media=FSInputFile(p)) for p in chunk]):
                fid(msg, "photo")
    for p in paths:
        if p in photos or p.stat().st_size > MAX_BYTES:
            continue
        if p.suffix.lower() in AUDIO:
            tags, kw, name = p.parent / ".meta" / "audio.json", {}, p.name
            if tags.exists():  # spotify track: title/artist/cover shown by Telegram, file name without extension
                j = json.loads(tags.read_text())
                kw = {"title": j["title"], "performer": j["artist"], "duration": j.get("duration")}
                if (tags.parent / "thumb.jpg").exists():
                    kw["thumbnail"] = FSInputFile(tags.parent / "thumb.jpg")
                name = p.stem
            fid(await say("audio")(FSInputFile(p, filename=name), **kw), "audio")
        elif p.suffix.lower() in VIDEO:
            kw, side = {}, p.parent / ".meta"
            if (side / f"{p.name}.json").exists():
                kw = {k: v for k, v in json.loads((side / f"{p.name}.json").read_text()).items() if v}
            if (side / f"{p.name}.jpg").exists():
                kw["thumbnail"] = FSInputFile(side / f"{p.name}.jpg")
            fid(await say("video")(FSInputFile(p), supports_streaming=True, **kw), "video")
        else:
            fid(await say("document")(FSInputFile(p)), "document")
    return sent


def load_emoji() -> list[list[str]]:
    """[[custom_emoji_id, fallback_char], ...] the owner sent to the bot in DM; first = progress, last = done."""
    try:
        return json.loads(EMOJI_FILE.read_text())
    except Exception:
        return []


class Status:
    """Progress line with the owner's premium emoji (no animation loop).
    Business chat: edits the owner's own ".d <link>" message. DM: one bot message."""

    def __init__(self, m: Message, mode: str):
        # mode: "dm" bot message in DM | "edit" owner's own ".d" message | "reply" bot's reply under someone's link
        self.m, self.mode, self.msg, self.plain = m, mode, None, False

    def _line(self, text: str, done: bool = False) -> str:
        em = load_emoji()
        if em and not self.plain:
            eid, ch = em[-1 if done else 0]
            return f'<tg-emoji emoji-id="{eid}">{ch}</tg-emoji> {escape(text)}'
        return f"{'✅' if done else '⏳'} {escape(text)}"

    async def _send(self, text: str, html: bool = True) -> None:
        m, conn = self.m, self.m.business_connection_id
        pm = "HTML" if html else None
        if self.mode == "edit":
            await m.bot.edit_message_text(
                text, business_connection_id=conn, chat_id=m.chat.id, message_id=m.message_id, parse_mode=pm
            )
        elif self.msg is None:
            self.msg = await (m.reply(text, parse_mode=pm) if self.mode == "reply" else m.answer(text, parse_mode=pm))
        else:
            await m.bot.edit_message_text(
                text, business_connection_id=conn, chat_id=m.chat.id, message_id=self.msg.message_id, parse_mode=pm
            )

    async def _show(self, text: str, done: bool = False) -> None:
        try:
            await self._send(self._line(text, done))
        except Exception as e:  # cosmetic; premium emoji may be refused for bots -> fall back to plain emoji
            if "not modified" in str(e) or self.plain:
                return
            log.warning("custom emoji refused (%s), using plain emoji", e)
            self.plain = True
            try:
                await self._send(self._line(text, done))
            except Exception:
                pass

    async def clear(self) -> None:
        """Remove the status reply (business "reply" mode) so only the media stays in the chat."""
        if self.mode == "reply" and self.msg:
            try:
                await self.m.bot.delete_business_messages(self.m.business_connection_id, [self.msg.message_id])
            except Exception:
                log.warning("cannot delete status message")

    async def set(self, stage: str) -> None:
        await self._show(stage)

    async def done(self, text: str) -> None:
        if self.mode == "reply":
            await self.clear()
        else:
            await self._show(text, done=True)

    async def fail(self) -> None:
        if self.mode == "reply":
            await self.clear()
        elif self.mode == "edit":  # put the owner's original ".d <link>" text back
            try:
                await self._send(self.m.text, html=False)
            except Exception:
                pass
        else:
            await self._show("Не вышло, детали пришлю отдельно")


@dp.message(F.chat.type == "private", F.entities.func(lambda es: any(e.type == "custom_emoji" for e in es or [])))
async def save_emoji(m: Message) -> None:
    """Owner sends premium emoji to the bot in DM -> remember them for the status line."""
    if not m.from_user or m.from_user.id != OWNER:
        return
    if URL.search(m.text or ""):  # a link with an emoji in it is a normal download request
        return await handle(m)
    em = [[e.custom_emoji_id, e.extract_from(m.text) or "⏳"] for e in m.entities if e.type == "custom_emoji"]
    EMOJI_FILE.write_text(json.dumps(em[:2]))
    st = Status(m, "dm")
    await st._show("Запомнил эмодзи: так будет выглядеть статус", done=False)
    if st.plain:
        await m.answer("Telegram не даёт боту слать премиум-эмодзи в личке, там будет обычный ⏳. В business-чатах попробую.")


@dp.message(F.chat.type == "private", F.text == "/start")
async def start(m: Message) -> None:
    if m.from_user and m.from_user.id == OWNER:
        await m.answer("Кинь ссылку — пришлю видео/фото.")


@dp.message(F.chat.type == "private")
@dp.business_message()
async def handle(m: Message) -> None:
    if not m.from_user or not m.text:
        return
    biz = bool(m.business_connection_id)
    owner = m.from_user.id == OWNER
    urls, cmd = parse(m.text, owner, biz)
    if not urls:
        if owner and not biz and URL.search(m.text):
            await m.answer("Поддерживаю: TikTok, YouTube, Pinterest, Spotify (трек).")
        return
    # progress text: DM -> bot message; ".d" -> edits the owner's own message; any other business link
    # (interlocutor's or owner's plain one) -> bot replies under it, then removes that reply when the media is sent.
    # Other people's messages are never edited or deleted; errors are reported to the owner only for own commands.
    own = not biz or cmd
    ok = True
    st = Status(m, "dm" if not biz else "edit" if cmd else "reply")
    for url in urls:
        async with DL:
            with tempfile.TemporaryDirectory() as tmp:
                d = Path(tmp)
                try:
                    reply, label = biz and not cmd, "Готово"
                    hit = cache_get(url)
                    if hit:  # seen before: resend by Telegram file_id, no download at all
                        await st.set("Отправляем…")
                        try:
                            await send_cached(m, hit, reply)
                            err = None
                        except Exception:  # stale file_id -> download again
                            log.warning("cached file_id rejected for %s", url)
                            hit = None
                    if not hit:
                        await st.set("Ищем ваш трек…" if "spotify" in url else "Скачиваем…")
                        err = await fetch_retry(url, d)
                        if err is None:
                            await st.set("Отправляем…")
                            cache_put(url, await send(m, files(d), reply))
                            label = "Готово: " + files(d)[0].stem
                    if err is None:
                        await st.done(label)
                except Exception as e:  # keep the bot alive, report to owner
                    log.exception("failed %s", url)
                    err = repr(e)
        if err:
            ok = False
            log.warning("failed %s: %s", url, err[-200:])
            await st.fail()
            if own:
                # errors go to the owner's DM with the bot, never into the business chat
                try:
                    await m.bot.send_message(OWNER, f"{url}\n{err}"[:4000])
                except Exception:
                    log.warning("owner has not started the bot, cannot report error")
    if ok and cmd:
        try:  # remove the ".d <link>" command so only the media stays in the chat
            await m.bot.delete_business_messages(m.business_connection_id, [m.message_id])
        except Exception:
            log.warning("cannot delete trigger message (needs 'delete sent messages' right)")


async def watchdog(bot: Bot, interval: float = 60, timeout: float = 30, limit: int = 3) -> None:
    """A connection through a dead proxy can hang forever without raising (seen after a reboot with the VPN down),
    so systemd never restarts us. Ping Telegram every minute; after `limit` failures in a row exit and let it."""
    fails = 0
    while True:
        await asyncio.sleep(interval)
        try:
            await asyncio.wait_for(bot.get_me(), timeout)
            fails = 0
        except Exception:
            fails += 1
            log.warning("telegram ping failed (%d/%d)", fails, limit)
            if fails >= limit:
                log.error("telegram unreachable, exiting for systemd restart")
                os._exit(1)
                return


async def main() -> None:
    logging.basicConfig(level=logging.INFO)
    if not OWNER:
        raise SystemExit("set OWNER_ID (your numeric Telegram id)")
    tg = MEDIA_PROXY or PROXY  # the faster proxy wins if set
    bot = Bot(os.environ["BOT_TOKEN"], session=AiohttpSession(proxy=tg) if tg else None)
    asyncio.create_task(watchdog(bot))
    await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())


if __name__ == "__main__":
    asyncio.run(main())
