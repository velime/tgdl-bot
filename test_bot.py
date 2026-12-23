from bot import parse

yt = "https://www.youtube.com/watch?v=abc"
tt = "https://vm.tiktok.com/Z1/"
# DM with the bot: owner only, any site
assert parse(yt, owner=True, business=False) == ([yt], False)
assert parse(yt, owner=False, business=False) == ([], False)
# business chat, owner command: any site incl. YouTube
assert parse(f".d {yt} {tt}", owner=True, business=True) == ([yt, tt], True)
assert parse(f".d {yt}", owner=False, business=True) == ([], False)  # stranger cannot use the command
# business chat, auto (owner or stranger): everything except YouTube
assert parse(yt, owner=False, business=True) == ([], False)
assert parse(f"смотри {tt} и {yt}", owner=False, business=True) == ([tt], False)
assert parse(tt, owner=True, business=True) == ([tt], False)
# site filter
assert parse("https://youtu.be/abc https://pin.it/xyz https://ru.pinterest.com/pin/1/", True, False)[0] == [
    "https://youtu.be/abc", "https://pin.it/xyz", "https://ru.pinterest.com/pin/1/"]
assert parse("https://open.spotify.com/track/1?si=2", False, True) == (["https://open.spotify.com/track/1?si=2"], False)
assert parse("https://open.spotify.com/playlist/1", True, False) == ([], False)  # tracks only
assert parse("https://evil-tiktok.com/x https://example.com", True, False) == ([], False)
assert parse(".d hello", True, True) == ([], True)

# file_id cache: same link -> same key; youtube keeps ?v=, the rest drops tracking query/fragment
import tempfile
from pathlib import Path

import bot

assert bot.cache_key("https://www.youtube.com/watch?v=abc#t=1") == "https://www.youtube.com/watch?v=abc"
assert bot.cache_key("https://www.tiktok.com/@a/video/1?utm=x") == "https://www.tiktok.com/@a/video/1"
assert bot.cache_key("https://open.spotify.com/track/1?si=2") == "https://open.spotify.com/track/1"
bot.CACHE_FILE = Path(tempfile.mkdtemp()) / "sent.json"
assert bot.cache_get(tt) is None
bot.cache_put(tt + "?x=1", [["video", "FID"]])
assert bot.cache_get(tt + "?y=2") == [["video", "FID"]]  # other tracking query -> still a hit
bot.cache_put(tt, [])  # nothing sent -> nothing cached over the good entry
assert bot.cache_get(tt) == [["video", "FID"]]
assert "filesize_approx<?48M" in bot.SIZE_FMT and bot.SIZE_FMT.index("1920") < bot.SIZE_FMT.index("640")  # best first
# spotify links with ?si=...&utm_source=... are fine
assert bot.parse("https://open.spotify.com/track/1?si=x&utm_source=copy-link", True, False)[0]
# "up to 1080p" must let vertical 1080x1920 through and keep 4K out
assert bot.cap(1080) == "[height<=1920][width<=1920]" and bot.cap(720) == "[height<=1280][width<=1280]"
# watchdog: a hung Telegram call (never raises) must end in exit(1) after 3 failed pings; a healthy bot must not exit
import asyncio


class Hung:
    async def get_me(self):
        await asyncio.sleep(3600)


class Fine:
    async def get_me(self):
        return "me"


calls = []
real_exit, bot.os._exit = bot.os._exit, calls.append
try:
    asyncio.run(bot.watchdog(Hung(), interval=0.01, timeout=0.01, limit=3))
    assert calls == [1]
    calls.clear()
    try:
        asyncio.run(asyncio.wait_for(bot.watchdog(Fine(), interval=0.01, timeout=0.01, limit=3), 0.2))
    except asyncio.TimeoutError:
        pass  # loops forever when healthy, that is the point
    assert calls == []
finally:
    bot.os._exit = real_exit
# spotify search: track length from the page narrows the candidates, tight first, then loose
s = bot.spotify_searches("A", "one two three four five six seven", 102)
assert s[0] == ("A one two three four five six seven audio", ["--match-filters", "duration>=97 & duration<=107"])
assert s[2][0] == "A one two three four five six" and s[-1][1] == ["--match-filters", "duration>=72 & duration<=132"]
assert all(f == [] for _, f in bot.spotify_searches("A", "t", 0))  # page without a length: no filter
# yt-dlp: a frozen connection is retried, a real error is not, done() beats a non-zero exit code
def fake(*answers):
    seen = []

    async def run(*cmd):
        seen.append(cmd)
        return answers[min(len(seen), len(answers)) - 1]

    return run, seen


real_run = bot.run
try:
    stall = (1, "ERROR: [TikTok] 1: Unable to download webpage: Failed to perform, curl: (28) Connection timed out")
    bot.run, seen = fake(stall, stall, (0, ""))
    assert asyncio.run(bot.ytdlp("u")) == (0, "") and len(seen) == 3 and "--throttled-rate" in seen[0]
    bot.run, seen = fake(stall)
    assert asyncio.run(bot.ytdlp("u"))[0] == 1 and len(seen) == 4  # gives up
    bot.run, seen = fake((1, "ERROR: Unsupported URL"))
    assert asyncio.run(bot.ytdlp("u"))[0] == 1 and len(seen) == 1
    bot.run, seen = fake((101, "read timed out on hit 1; Maximum number of downloads reached"))
    assert asyncio.run(bot.ytdlp("u", done=lambda: True))[0] == 101 and len(seen) == 1
finally:
    bot.run = real_run
# media proxy: only TikTok/YouTube (and spotify's YouTube search) use it; any failure falls back to the main one
saved = bot.PROXY, bot.MEDIA_PROXY, bot.run
try:
    bot.PROXY, bot.MEDIA_PROXY = "http://main", "http://media"
    assert bot.vpn("https://vt.tiktok.com/x") == ["--proxy", "http://media"] == bot.vpn() == bot.vpn("https://youtu.be/x")
    assert bot.vpn("https://pin.it/x") == ["--proxy", "http://main"] == bot.vpn("https://youtu.be/x", media=False)
    bot.run, seen = fake((1, "ERROR: Unable to connect to proxy"), (0, ""))
    assert asyncio.run(bot.ytdlp("--proxy", "http://media", "u")) == (0, "")
    assert "http://media" in seen[0] and "http://main" in seen[1] and "http://media" not in seen[1]
    bot.MEDIA_PROXY = None
    assert bot.vpn("https://vt.tiktok.com/x") == ["--proxy", "http://main"]
finally:
    bot.PROXY, bot.MEDIA_PROXY, bot.run = saved
print("ok")
