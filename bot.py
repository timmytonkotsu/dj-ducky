"""DJ Ducky: a private music bot (one server at a time)."""
import asyncio, hashlib, html, io, json, os, queue, re, shutil, subprocess, sys, threading, time, traceback, urllib.request
from pathlib import Path
from urllib.parse import urlparse

import discord
import yt_dlp
from discord import app_commands
from PIL import Image, ImageDraw, ImageFont

BASE = Path(__file__).parent
MUSIC = BASE / "music"
LIBRARY = BASE / "library.json"
TEMP = BASE / "temp"         # attached files that are played but not saved
PANEL = BASE / "panel.json"  # remembers where the player message is
AUDIO = {".mp3", ".mp4", ".m4a", ".wav", ".flac", ".ogg", ".opus", ".webm", ".aac"}
KEEP_DOWNLOADS = True  # True: downloads stay in music. False: they go in temp
PAGE = 10  # saved songs shown per page in /songs


def read_json(path, default):
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else default


def save_library(items):
    """Save the list, oldest first. Nothing is ever deleted."""
    items.sort(key=lambda s: s.get("added", 0))
    LIBRARY.write_text(json.dumps(items, indent=2), encoding="utf-8")


def songs():
    """Saved songs, oldest first, including files dropped into the music folder."""
    saved = read_json(LIBRARY, [])
    items = [s for s in saved if not s["src"].startswith("http")
             and s["src"].lower().endswith(".mp3") and Path(s["src"]).exists()]
    known = {s["src"] for s in items}
    new = [p for p in sorted(MUSIC.iterdir())
           if p.suffix.lower() == ".mp3" and str(p) not in known]
    items += [{"title": p.stem, "src": str(p), "added": time.time()} for p in new]
    if new or len(items) != len(saved):
        save_library(items)
    return items


def save_song(title, src):
    items = [s for s in songs() if s["src"] != src]
    items.append({"title": title, "src": src, "added": time.time()})
    save_library(items)


def browser():
    """Optional: a browser.txt file naming a browser (e.g. firefox) to sign in with."""
    path = BASE / "browser.txt"
    return path.read_text().strip().lower() if path.exists() else ""


def lookup(url, playlist=False):
    options = {"format": "bestaudio/best", "quiet": True, "noplaylist": not playlist}
    if playlist:
        options["extract_flat"] = "in_playlist"
    if browser():
        options["cookiesfrombrowser"] = (browser(),)
    with yt_dlp.YoutubeDL(options) as y:
        return y.extract_info(url, download=False)


def is_suno(url):
    return (urlparse(url).hostname or "") in ("suno.com", "www.suno.com")


def suno_lookup(url):
    """Turn a Suno song or share link into something ffmpeg can play."""
    def get(address, extra={}):
        request = urllib.request.Request(address, headers={"User-Agent": "Mozilla/5.0", **extra})
        return urllib.request.urlopen(request, timeout=15)

    with get(url) as r:  # short /s/ links redirect to the song page
        final, page = r.geturl(), r.read().decode("utf-8", "replace")
    found = re.search(r"/song/([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})", final)
    if not is_suno(final) or not found:
        raise ValueError("That isn't a Suno song link. Open one song and use Share.")

    def meta(name):
        for tag in re.findall(r"<meta\b[^>]*>", page):
            if f'"{name}"' in tag:
                value = re.search(r'content="([^"]*)"', tag)
                if value:
                    return html.unescape(value[1])

    audio = f"https://cdn1.suno.ai/{found[1]}.mp3"
    try:  # ask for one byte, so a private or blocked song fails here with a message
        get(audio, {"Range": "bytes=0-0"}).close()
    except OSError as e:
        raise ValueError(f"Suno wouldn't give out the audio for that song ({e}).")
    title = (meta("og:title") or "").removesuffix("| Suno").strip() or "Suno song"
    return {"title": title, "src": final, "audio": audio, "thumb": meta("og:image")}


STREAM_ONLY = ("youtube.com", "youtu.be", "soundcloud.com", "snd.sc")  # never downloaded


def stream_only(url):
    host = urlparse(url).hostname or ""
    return any(host == site or host.endswith("." + site) for site in STREAM_ONLY)


def download(song):
    """Download a link's audio before playing, so playing can't stutter."""
    folder = MUSIC if KEEP_DOWNLOADS else TEMP
    folder.mkdir(exist_ok=True)
    title = re.sub(r'[\\/:*?"<>|%\x00-\x1f]', "", song["title"])[:60].strip() or "song"
    name = f"{title} [{hashlib.sha1(song['src'].encode()).hexdigest()[:6]}]"
    if song.get("audio"):  # Suno already provides an MP3, so keep it exactly as it is
        path, part = folder / f"{name}.mp3", folder / f"{name}.part"
        if not path.exists():
            request = urllib.request.Request(song["audio"], headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(request, timeout=30) as r, part.open("wb") as f:
                shutil.copyfileobj(r, f)
            part.replace(path)
    else:  # other sites: best audio in its original format (converting would lose quality)
        options = {"format": "bestaudio/best", "quiet": True, "noplaylist": True,
                   "outtmpl": str(folder / f"{name}.%(ext)s")}
        if browser():
            options["cookiesfrombrowser"] = (browser(),)
        with yt_dlp.YoutubeDL(options) as y:
            info = y.extract_info(song["src"], download=True)
            path = Path(info.get("requested_downloads", [{}])[0].get("filepath")
                        or y.prepare_filename(info))
    return {**song, "file": str(path)}


async def fetch_link(song):
    """Download one link, and list it in saved songs if it was kept as an MP3."""
    song = await asyncio.to_thread(download, song)
    path = Path(song["file"])
    if KEEP_DOWNLOADS and path.suffix.lower() == ".mp3":
        save_song(song["title"], str(path))
    return song


class Buffered(discord.AudioSource):
    """Reads audio ahead, so a slow moment doesn't stall and then rush the song."""

    def __init__(self, source):
        self.source = source
        self.frames = queue.Queue(maxsize=15000)  # up to 5 minutes (20 ms each)
        self.finished = self.closed = False
        threading.Thread(target=self.fill, daemon=True).start()

    def fill(self):
        try:
            while not self.closed:
                frame = self.source.read()
                if not frame:
                    break
                while not self.closed:
                    try:
                        self.frames.put(frame, timeout=0.5)
                        break
                    except queue.Full:
                        pass
        finally:
            self.finished = True

    async def ready(self):
        """Wait for about 2 seconds of audio before starting."""
        for _ in range(300):
            if self.finished or self.frames.qsize() >= 100:
                return
            await asyncio.sleep(0.1)

    def read(self):
        finished = self.finished
        try:
            return self.frames.get_nowait()
        except queue.Empty:
            return b"" if finished else bytes(3840)  # brief silence, not a stall

    def cleanup(self):
        self.closed = True
        self.source.cleanup()


class Player:
    def __init__(self):
        self.now = None       # the current song
        self.history = []
        self.prepared = {}    # next songs, already loading
        self.upcoming = []    # this session's line, first come first served
        self.loading = None    # token of the song being loaded
        self.flash = None     # title shown briefly as "Added to Queue"
        self.vc = None
        self.status = (None, None)  # (voice channel, text) last set
        self.presence = None  # text under the bot's name in the member list
        self.locked = False
        self.token = 0        # ignores "song ended" from replaced songs
        self.panel = None
        self.note = ""

    def stop(self, vc=None):
        """Forget this session's songs. Saved MP3s are not touched."""
        self.token += 1
        self.now, self.flash = None, None
        self.upcoming, self.history = [], []
        self.prefetch()  # nothing is waiting, so drop what was loaded
        if vc:
            vc.stop()

    async def play(self, vc, song, remember=True):
        self.vc = vc
        self.token += 1
        token = self.loading = self.token
        try:
            await self.start(vc, song, token, remember)
        finally:
            if self.loading == token:
                self.loading = None

    def busy(self, vc):
        return vc.is_playing() or vc.is_paused() or self.loading == self.token

    async def start(self, vc, song, token, remember):
        ready = self.prepared.pop(id(song), None)
        source, feeder = ready or self.prepare(song)
        vc.stop()
        loop = asyncio.get_running_loop()
        started = time.monotonic()

        def done(error):
            failed = bool(error)
            if feeder:
                try:
                    failed = failed or feeder.wait(timeout=2) != 0
                except subprocess.TimeoutExpired:
                    feeder.kill()
            elif time.monotonic() - started < 1:
                failed = True
            asyncio.run_coroutine_threadsafe(self.ended(vc, token, error, failed), loop)

        await source.ready()
        if token != self.token or not vc.is_connected():
            source.cleanup()
            if feeder:
                feeder.kill()
            return
        vc.stop()
        vc.play(source, after=done)
        if remember and self.now:
            self.history.append(self.now)
        self.now = song

    async def enqueue(self, song):
        self.upcoming.append(song)
        self.flash = song
        await self.refresh()
        asyncio.create_task(self.clear_flash(song))

    async def clear_flash(self, song):
        await asyncio.sleep(8)
        if self.flash is song:
            self.flash = None
            await self.refresh()

    def prepare(self, song):
        """Start loading a song. Nothing is written to disk."""
        src, feeder = song["src"], None
        if song.get("file") and Path(song["file"]).exists():  # downloaded link
            audio = discord.FFmpegPCMAudio(song["file"], options="-vn")
        elif song.get("audio"):  # Suno: ffmpeg streams it directly
            audio = discord.FFmpegPCMAudio(
                song["audio"], options="-vn",
                before_options="-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5")
        elif src.startswith("http"):
            feeder = subprocess.Popen(
                [sys.executable, "-m", "yt_dlp", "-f", "bestaudio/best", "--no-playlist",
                 "--quiet", "--no-part", "-o", "-",
                 *(["--cookies-from-browser", browser()] if browser() else []), src],
                stdout=subprocess.PIPE)
            audio = discord.FFmpegPCMAudio(feeder.stdout, pipe=True, options="-vn")
        else:
            audio = discord.FFmpegPCMAudio(src, options="-vn")
        return Buffered(audio), feeder

    def prefetch(self):
        """Keep the next 3 songs loading, and drop any that are no longer next."""
        wanted = {id(song): song for song in self.upcoming[:3]}
        for key in list(self.prepared):
            if key not in wanted:
                source, feeder = self.prepared.pop(key)
                if feeder:
                    feeder.kill()
                source.cleanup()
        for key, song in wanted.items():
            if key not in self.prepared:
                try:
                    self.prepared[key] = self.prepare(song)
                except Exception as e:
                    print("Could not load the next song early:", e)

    async def ended(self, vc, token, error, failed):
        if token != self.token or not vc.is_connected():
            return
        if failed:  # don't race through the list when something is broken
            print("Playback stopped early:", error)
            self.now = None
            self.note = "⚠️ The sound stopped right away. Check the black bot window."
        else:
            try:
                await self.skip(vc)
            except Exception as e:
                self.fail(e)
        await self.refresh()

    def fail(self, e):
        traceback.print_exception(e)
        self.note = f"⚠️ Couldn't play: {str(e)[:300]}"

    async def skip(self, vc):
        """Play the next song in line. Nothing is ever added automatically."""
        failures = 0
        while self.upcoming:
            song = self.upcoming.pop(0)
            try:
                return await self.play(vc, song)
            except Exception as e:  # e.g. a private video inside a playlist
                failures += 1
                if failures == 5 or not self.upcoming:
                    raise
                print("Skipping a song that wouldn't load:", e)
        self.token += 1
        self.now = None
        vc.stop()

    async def update_status(self):
        """Show the song under the voice channel name, only while it plays."""
        vc = self.vc
        channel = vc.channel if vc and vc.is_connected() else None
        text = None
        if channel and self.now and not vc.is_paused():
            text = f"🎵 {self.now['title']}"[:500]
        under_name = text[:128] if text else None
        if under_name != self.presence:
            self.presence = under_name
            try:
                await bot.change_presence(
                    activity=discord.CustomActivity(name=under_name) if under_name else None)
            except Exception as e:
                print("Could not update the member list text:", e)
        old_channel, old_text = self.status
        if (channel, text) == (old_channel, old_text):
            return
        try:
            if old_text and old_channel != channel:
                await old_channel.edit(status=None)
            if channel and (text or old_text):
                await channel.edit(status=text)
            self.status = (channel, text)
        except discord.HTTPException as e:
            print("Could not set the channel status (check the permission):", e)

    async def refresh(self):
        self.prefetch()
        await self.update_status()
        await load_thumbnail(self.now)
        if self.panel:
            try:
                await self.panel.edit(**screen())
            except discord.HTTPException as e:
                print("Could not update the song list:", e)


player = Player()


FONT = BASE / "Handjet.ttf"
FONT_URL = ("https://raw.githubusercontent.com/google/fonts/main/ofl/handjet/"
            "Handjet%5BELGR%2CELSH%2Cwght%5D.ttf")


def get_font_file():
    """Download the banner font once. The bot still works if this fails."""
    if not FONT.exists():
        try:
            with urllib.request.urlopen(FONT_URL, timeout=15) as r:
                FONT.write_bytes(r.read())
        except OSError as e:
            print("Could not download the banner font:", e)


def font(size, bold=False):
    try:
        f = ImageFont.truetype(str(FONT), size)
        # Handjet holds every weight in one file, so pick the weight here
        f.set_variation_by_axes([(800 if bold else 400) if b"eight" in a["name"] else a["default"]
                                 for a in f.get_variation_axes()])
        return f
    except OSError:
        pass
    try:
        return ImageFont.truetype("segoeuib.ttf" if bold else "segoeui.ttf", size)
    except OSError:
        return ImageFont.load_default(size)


def emblem(img, d, src):
    """YouTube or SoundCloud icon, a computer for files, else a music note."""
    site = "youtube" if "youtu" in src else "soundcloud" if "soundcloud" in src else None
    if not src:
        site = "duck"  # nothing playing
    path = BASE / "icons" / f"{site}.png"
    if site and path.exists():
        icon = Image.open(path).convert("RGBA")
        img.alpha_composite(icon, (32 - icon.width // 2, 26 - icon.height // 2))
    elif src and not src.startswith("http"):
        d.rounded_rectangle((14, 10, 50, 35), 3, outline="#ffe7a8", width=3)
        d.rectangle((29, 35, 35, 40), fill="#ffe7a8")
        d.rectangle((22, 40, 42, 43), fill="#ffe7a8")
    else:
        d.ellipse((19, 31, 31, 42), fill="#ffe7a8")
        d.line((30, 37, 30, 11, 44, 16), fill="#ffe7a8", width=4)


def banner():
    """A tiny blue and gold strip: source icon, status and song name."""
    img = Image.new("RGBA", (900, 52), (0, 0, 0, 0))  # clear space keeps it small
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((0, 0, 639, 51), 12, fill="#0f1f4d")
    song = player.flash or player.now
    emblem(img, d, song["src"] if song else "")
    if player.flash:
        label, name = "Added to Queue: ", song["title"]
    elif song:
        label, name = "Now Playing: ", song["title"]
    else:
        label, name = "Click: ", "to Start Jammin'"
    bold, normal = font(26, bold=True), font(26)
    d.text((64, 26), label, font=bold, fill="#ffe7a8", anchor="lm")
    x = 64 + d.textlength(label, font=bold)
    if not song:  # a drawing of the green + button
        d.rounded_rectangle((x, 12, x + 28, 40), 6, fill="#248046")
        d.line((x + 7, 26, x + 21, 26), fill="white", width=4)
        d.line((x + 14, 19, x + 14, 33), fill="white", width=4)
        x += 36
    if d.textlength(name, font=normal) > 624 - x:
        while name and d.textlength(name + "...", font=normal) > 624 - x:
            name = name[:-1]
        name += "..."
    d.text((x, 26), name, font=normal, fill="#f2c14e", anchor="lm")
    data = io.BytesIO()
    img.save(data, "PNG")
    data.seek(0)
    return discord.File(data, "now.png")


thumbs = {}  # picture address -> downloaded picture


async def load_thumbnail(song):
    url = thumbnail(song) if song and song["src"].startswith("http") else None
    if not url or url in thumbs:
        return

    def fetch():
        with urllib.request.urlopen(url, timeout=8) as r:
            picture = Image.open(io.BytesIO(r.read())).convert("RGBA")
        picture.thumbnail((240, 135))
        return picture

    try:
        thumbs[url] = await asyncio.to_thread(fetch)
    except Exception as e:
        print("Could not load the thumbnail:", e)


def pictures():
    """The banner, plus the thumbnail when a link is playing."""
    files = [banner()]
    song = player.now
    picture = thumbs.get(thumbnail(song)) if song and song["src"].startswith("http") else None
    if picture:
        # clear space on the right keeps the picture small and on the left
        canvas = Image.new("RGBA", (900, picture.height), (0, 0, 0, 0))
        canvas.alpha_composite(picture, (0, 0))
        data = io.BytesIO()
        canvas.save(data, "PNG")
        data.seek(0)
        files.append(discord.File(data, "thumb.png"))
    return files


def screen():
    return {"view": Panel(), "attachments": pictures()}


def is_owner(i):
    return i.user.id == i.guild.owner_id


async def allowed(i):
    if is_owner(i) or not player.locked:
        return True
    await i.response.defer()  # silently ignore; the panel shows the lock
    return False


async def voice_for(i):
    """Return the voice connection, joining the user's channel if needed."""
    vc = i.guild.voice_client
    if is_owner(i) and vc and not i.user.voice:
        return vc
    if not i.user.voice:
        player.note = "Join a voice channel first."
        return None
    if not vc:
        return await i.user.voice.channel.connect()
    if vc.channel != i.user.voice.channel:
        if not is_owner(i) and any(m.id == i.guild.owner_id for m in vc.channel.members):
            player.note = "DJ Ducky is playing for the server owner."
            return None
        await vc.move_to(i.user.voice.channel)
    return vc


async def play_or_queue(vc, found):
    """Add to the end of the line, and start it if nothing is playing."""
    busy = player.busy(vc)
    player.upcoming.extend(found)
    if busy:
        player.flash = found[0]
        asyncio.create_task(player.clear_flash(found[0]))
    else:
        await player.skip(vc)


async def from_link(url):
    """Look a link up. Nothing from links is ever saved or downloaded."""
    if not re.match(r"https?://", url):
        raise ValueError("That isn't a web link.")
    if is_suno(url):
        song = await asyncio.to_thread(suno_lookup, url)
        return [await fetch_link(song)]
    mix = "list=RD" in url  # YouTube's auto "Mix": just play the one video
    is_list = not mix and bool(re.search(r"[?&]list=|/playlist|/sets/|/album/", url))
    info = await asyncio.to_thread(lookup, url, is_list)
    if "entries" not in info:
        song = {"title": info.get("title") or url, "src": url, "thumb": info.get("thumbnail")}
        if not stream_only(url) and not info.get("is_live"):
            song = await fetch_link(song)
        return [song]
    found = [{"title": e.get("title") or "Playlist song", "src": e.get("url") or e.get("webpage_url"),
              "thumb": (e.get("thumbnails") or [{}])[-1].get("url")}
             for e in info["entries"] if e]
    return [s for s in found if str(s["src"]).startswith("http")]


async def from_file(f):
    """MP3s are saved once. Other audio files are only played."""
    name = Path(f.filename).name
    kind = Path(name).suffix.lower()
    if kind not in AUDIO:
        raise ValueError(f"{name} isn't an audio or video type I know.")
    data = await f.read()
    if kind == ".mp3":
        for old in songs():  # same file already saved?
            path = Path(old["src"])
            if path.stat().st_size == len(data) and path.read_bytes() == data:
                return old
    folder = MUSIC if kind == ".mp3" else TEMP
    path, n = folder / name, 2
    while path.exists():
        path, n = folder / f"{Path(name).stem} ({n}){kind}", n + 1
    path.write_bytes(data)
    if kind == ".mp3":
        save_song(Path(name).stem, str(path))
    return {"title": Path(name).stem, "src": str(path)}


class AddSong(discord.ui.Modal, title="Add link / file"):
    link = discord.ui.Label(text="Link", component=discord.ui.TextInput(
        placeholder="Add link here", required=False))
    upload = discord.ui.Label(text="Or attach a file", description="Only MP3s are saved",
                              component=discord.ui.FileUpload(required=False, max_values=1))

    def __init__(self):
        super().__init__()
        self.saved = songs()[::-1][:75]  # newest first
        self.picks = []
        # a pop-up fits 3 more boxes, and a dropdown holds 25 choices
        for start in range(0, len(self.saved), 25):
            chunk = self.saved[start:start + 25]
            menu = discord.ui.Select(required=False, placeholder="Pick a saved song", options=[
                discord.SelectOption(label=song["title"][:100], value=str(start + n))
                for n, song in enumerate(chunk)])
            self.picks.append(menu)
            self.add_item(discord.ui.Label(
                text=f"Saved songs {start + 1}-{start + len(chunk)}", component=menu))

    async def on_submit(self, i):
        if not await allowed(i):
            return
        await i.response.defer()
        player.note = ""
        url = self.link.component.value.strip()
        files = self.upload.component.values
        try:
            found = [await from_file(f) for f in files]
            if url:
                found += await from_link(url)
            found += [self.saved[int(v)] for menu in self.picks for v in menu.values]
            if found:
                vc = await voice_for(i)
                if vc:
                    await play_or_queue(vc, found)
        except Exception as e:
            player.fail(e)
        await player.refresh()


def thumbnail(song):
    """The picture for a link: YouTube's by video ID, otherwise what the site gave."""
    video = re.search(r"(?:youtu\.be/|[?&]v=|/shorts/|/live/)([\w-]{11})", song["src"])
    if video and "youtu" in song["src"]:
        return f"https://i.ytimg.com/vi/{video[1]}/mqdefault.jpg"
    return song.get("thumb")


def button(label, callback, custom_id=None, style=discord.ButtonStyle.secondary, emoji=None):
    b = discord.ui.Button(label=label, style=style, emoji=emoji, **({"custom_id": custom_id} if custom_id else {}))
    b.callback = callback
    return b


class Panel(discord.ui.LayoutView):
    """The banner and its five buttons."""

    def __init__(self):
        super().__init__(timeout=None)
        style = discord.ButtonStyle
        self.add_item(discord.ui.MediaGallery(discord.MediaGalleryItem("attachment://now.png")))
        src = player.now["src"] if player.now else ""
        if src.startswith("http"):
            site = ("Suno" if is_suno(src) else
                    "YouTube" if "youtu" in src else
                    "SoundCloud" if "soundcloud" in src else "the website")
            self.add_item(discord.ui.TextDisplay(f"[Open on {site}](<{src}>)"))
            if thumbs.get(thumbnail(player.now)):  # left aligned, just above the buttons
                self.add_item(discord.ui.MediaGallery(discord.MediaGalleryItem("attachment://thumb.png")))
        self.add_item(discord.ui.ActionRow(
            button(None, self.prev, "prev", emoji="⏮️"),
            button(None, self.pause, "pause", style.primary, emoji="⏯️"),
            button(None, self.next, "skip", emoji="⏭️")))
        bottom = discord.ui.ActionRow(
            button(None, self.add, "add", style.success, emoji="➕"),
            button("Disconnect", self.leave, "leave", style.danger),
            button(None, self.lock, "lock", emoji="🔒" if player.locked else "🔓"))
        self.add_item(bottom)
        if player.note:
            self.add_item(discord.ui.TextDisplay(player.note))

    async def interaction_check(self, i):
        return await allowed(i)

    async def add(self, i):
        player.panel = i.message
        await i.response.send_modal(AddSong())

    async def run(self, i, action):
        await i.response.defer()
        player.panel, player.note = i.message, ""
        try:
            vc = await voice_for(i)
            if not vc:
                return
            await action(vc)
        except Exception as e:
            player.fail(e)
        await player.refresh()

    async def prev(self, i):
        async def back(vc):
            if player.history:
                if player.now:  # it plays again after the previous one
                    player.upcoming.insert(0, player.now)
                await player.play(vc, player.history.pop(), remember=False)
        await self.run(i, back)

    async def pause(self, i):
        async def toggle(vc):
            if vc.is_paused():
                vc.resume()
            elif vc.is_playing():
                vc.pause()
            else:
                await player.skip(vc)
        await self.run(i, toggle)

    async def next(self, i):
        await self.run(i, player.skip)

    async def leave(self, i):
        await i.response.defer()  # answer first: leaving can take a few seconds
        player.panel, player.note = i.message, ""
        player.stop()
        shutil.rmtree(TEMP, ignore_errors=True)  # this session's temporary files
        TEMP.mkdir(exist_ok=True)
        await player.update_status()  # clear it while still connected
        try:
            if i.guild.voice_client:
                await i.guild.voice_client.disconnect(force=True)
            # also clears a connection left over from before a restart
            await i.guild.change_voice_state(channel=None)
        except Exception as e:
            player.fail(e)
        await player.refresh()

    async def lock(self, i):
        if not is_owner(i):
            return await i.response.defer()
        player.locked = not player.locked
        await i.response.edit_message(**screen())


class SongList(discord.ui.LayoutView):
    """Private list of saved songs, 8 per page."""

    def __init__(self, page=0):
        super().__init__(timeout=600)
        items = songs()[::-1]  # newest first
        pages = max(1, -(-len(items) // PAGE))
        self.page = page % pages
        self.add_item(discord.ui.TextDisplay(f"**Saved songs** • page {self.page + 1}/{pages}"
                                             if items else "No saved songs yet. Press **➕** and attach an MP3."))
        start = self.page * PAGE
        for n, song in enumerate(items[start:start + PAGE], start + 1):
            self.add_item(discord.ui.ActionRow(
                button(f"{n}. {song['title'][:70]}", self.pick(song)),
                button(None, self.download(song), emoji="⬇️")))
        if pages > 1:
            self.add_item(discord.ui.ActionRow(button("‹ Page", self.turn(-1)), button("Page ›", self.turn(1))))

    def download(self, song):
        async def press(i):
            await i.response.defer(ephemeral=True, thinking=True)
            path = Path(song["src"])
            if not path.exists():
                await i.followup.send("That MP3 is no longer saved.", ephemeral=True)
            elif path.stat().st_size > i.guild.filesize_limit:
                await i.followup.send("This MP3 is too big for Discord to send here.", ephemeral=True)
            else:  # only the person who clicked sees this
                await i.followup.send(file=discord.File(path), ephemeral=True)
        return press

    def turn(self, step):
        async def press(i):
            await i.response.edit_message(view=SongList(self.page + step))
        return press

    def pick(self, song):
        async def press(i):
            if not await allowed(i):
                return
            await i.response.defer()
            player.note = ""
            try:
                vc = await voice_for(i)
                if vc:
                    await play_or_queue(vc, [song])
            except Exception as e:
                player.fail(e)
            await i.delete_original_response()
            await player.refresh()
        return press


class Ducky(discord.Client):
    def __init__(self):
        super().__init__(intents=discord.Intents.default())
        self.tree = app_commands.CommandTree(self)

    async def on_voice_state_update(self, member, before, after):
        """Tidy up if someone else removes the bot from the channel."""
        if member.id == self.user.id and before.channel and not after.channel:
            await asyncio.sleep(5)  # ignore brief reconnects
            if not member.guild.me.voice:
                player.stop()
                await player.refresh()

    async def setup_hook(self):
        MUSIC.mkdir(exist_ok=True)
        shutil.rmtree(TEMP, ignore_errors=True)
        TEMP.mkdir(exist_ok=True)
        self.add_view(Panel())  # old buttons work after a restart
        await self.tree.sync()


bot = Ducky()


@bot.tree.command(description="Post the DJ Ducky player here")
@app_commands.guild_only()
async def panel(i: discord.Interaction):
    await i.response.defer()
    await load_thumbnail(player.now)
    await i.followup.send(view=Panel(), files=pictures())
    new = await i.original_response()
    player.panel = await i.channel.fetch_message(new.id)
    old = read_json(PANEL, None)
    PANEL.write_text(json.dumps([i.channel_id, new.id]))
    try:
        if old and old[0] != i.channel_id:
            await bot.get_partial_messageable(old[0]).get_partial_message(old[1]).delete()
        async for message in i.channel.history(limit=100):
            if message.author == bot.user and message.id != new.id:
                await message.delete()
    except discord.HTTPException as e:
        print("Could not tidy old messages:", e)


@bot.tree.command(name="songs", description="Pick from your saved songs")
@app_commands.guild_only()
async def song_list(i: discord.Interaction):
    await i.response.send_message(view=SongList(), ephemeral=True)


get_font_file()

for program in ("ffmpeg", "deno"):
    if not shutil.which(program):
        print(f"WARNING: {program} was not found. Some or all songs will not play.")

for lib in ("/opt/homebrew/lib/libopus.dylib", "/usr/local/lib/libopus.dylib"):
    if not discord.opus.is_loaded() and os.path.exists(lib):
        discord.opus.load_opus(lib)

token_file = BASE / "token.txt"
token = os.environ.get("DISCORD_TOKEN") or (token_file.read_text().strip() if token_file.exists() else "")
if not token:
    token = input("Paste your bot token, then press Enter: ").strip()
    token_file.write_text(token)
bot.run(token)
