"""Discord bot: sits in a voice channel, transcribes (and translates) what people say.

Needs the app server running (start.bat) and a .env file next to this file:
    DISCORD_TOKEN=...        (Developer Portal > Bot > Reset Token)
    MYANMAR_API_KEY=...      (the app's API page > Issue key)
Every recording is saved as text in sessions/<id>/ (session.json + transcript.txt).
Run: start-bot.bat. In Discord: /record-start (start), /record-stop (stop).
"""
import asyncio
import collections
import io
import json
import logging
import threading
import time
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path

import davey
import discord
import numpy as np
import soundfile as sf
from discord import app_commands
from discord.ext import voice_recv
from discord.ext.voice_recv import opus as voice_recv_opus
from discord.ext.voice_recv import router as voice_recv_router

HERE = Path(__file__).parent
API = "http://127.0.0.1:7860"
BYTES_PER_SECOND = 48000 * 2 * 2  # Discord gives 48 kHz 16-bit stereo
PAUSE = 0.8  # seconds of silence that end a sentence
MAX_SECONDS = 12  # cut very long speech
EMPTY_SECONDS = 10  # leave when nobody has been in the voice channel for this long
SESSIONS = HERE / "sessions"
LANG_NAMES = {"mya": "Burmese", "jpn": "Japanese", "eng": "English"}
AUTO = "auto"  # the server detects Burmese, English or Japanese for every sentence


def read_env():
    env = {}
    path = HERE / ".env"
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                key, value = line.split("=", 1)
                env[key.strip()] = value.strip().strip('"').strip("'")
    return env


ENV = read_env()

# --- Discord encrypts voice end to end (DAVE). discord.py holds the keys, but the receiving
# --- extension does not use them, so every frame is decrypted here as soon as it arrives.
DAVE_MARKER = b"\xfa\xfa"  # encrypted frames end with this
OPUS_SILENCE = b"\xf8\xff\xfe"
OPUS_PAYLOAD = 120  # RTP payload type of Discord audio
stats = collections.Counter()


def decrypt_frame(vc, packet):
    """Return the plain opus frame. Frames that cannot be decrypted become silence."""
    data = bytes(packet.decrypted_data or b"")
    if packet.padding and data and not data.endswith(DAVE_MARKER):
        data = data[: -data[-1]] if 0 < data[-1] < len(data) else data
    if data == OPUS_SILENCE:
        stats["silence"] += 1
        return data
    if not data.endswith(DAVE_MARKER):
        stats["not encrypted"] += 1
        return data
    session = vc._connection.dave_session
    if session is None or not session.ready:
        stats["keys not ready"] += 1
        return OPUS_SILENCE
    known = vc._get_id_from_ssrc(packet.ssrc)
    # Speaker not announced yet: try everyone in the call, only the right key works.
    candidates = [known] if known else [int(u) for u in session.get_user_ids() if int(u) != vc.user.id]
    for user_id in candidates:
        try:
            frame = bytes(session.decrypt(user_id, davey.MediaType.audio, data))
        except Exception as e:
            stats[f"decrypt error: {e}"] += 1
            continue
        if not known:
            vc._add_ssrc(user_id, packet.ssrc)
        stats["decrypted"] += 1
        return frame
    return OPUS_SILENCE


_feed_rtp = voice_recv_router.PacketRouter.feed_rtp
_decode_packet = voice_recv_opus.PacketDecoder._decode_packet


def feed_rtp(self, packet):
    if packet.payload != OPUS_PAYLOAD:
        stats[f"ignored payload type {packet.payload}"] += 1
        return
    try:
        packet.decrypted_data = decrypt_frame(self.reader.voice_client, packet)
    except Exception as e:  # an exception here would stop receiving for good
        stats[f"error: {e!r}"] += 1
        packet.decrypted_data = OPUS_SILENCE
    _feed_rtp(self, packet)


def decode_packet(self, packet):
    try:
        return _decode_packet(self, packet)
    except discord.opus.OpusError as e:  # one bad frame must not stop the receiving thread
        stats[f"opus error: {e}"] += 1
        return packet, bytes(960 * 2 * 2)


voice_recv_router.PacketRouter.feed_rtp = feed_rtp
voice_recv_opus.PacketDecoder._decode_packet = decode_packet
# This logger writes a harmless line every second.
logging.getLogger("discord.ext.voice_recv").setLevel(logging.WARNING)


def to_wav(pcm: bytes) -> bytes | None:
    """48 kHz stereo 16-bit PCM -> 16 kHz mono WAV, or None if it is too short or silent."""
    samples = np.frombuffer(pcm[: len(pcm) // 4 * 4], dtype=np.int16).astype(np.float32) / 32768
    mono = samples.reshape(-1, 2).mean(axis=1)
    mono = mono[: len(mono) // 3 * 3].reshape(-1, 3).mean(axis=1)  # 48k -> 16k
    if len(mono) < 16000 * 0.4 or np.sqrt(np.mean(mono**2)) < 0.004:
        return None
    out = io.BytesIO()
    sf.write(out, mono, 16000, format="WAV", subtype="PCM_16")
    return out.getvalue()


def call_stt(wav: bytes, src: str, tgt: str) -> dict:
    request = urllib.request.Request(
        f"{API}/stt?src={src}&tgt={tgt}",
        data=wav,
        headers={"Authorization": "Bearer " + ENV.get("MYANMAR_API_KEY", "")},
    )
    with urllib.request.urlopen(request, timeout=300) as response:
        return json.loads(response.read().decode("utf-8"))


class Listener(voice_recv.AudioSink):
    """Collects each person's audio separately (Discord gives one stream per speaker)."""

    def __init__(self):
        super().__init__()
        self.lock = threading.Lock()
        self.people = {}  # audio stream id -> {"pcm", "last", "name"}

    def wants_opus(self):
        return False

    def write(self, user, data):  # runs on the receiving thread
        if not data.pcm:
            return
        ssrc = data.packet.ssrc
        with self.lock:
            person = self.people.setdefault(ssrc, {"pcm": bytearray(), "last": 0.0, "name": "?"})
            if user is not None:
                person["name"] = user.display_name
            person["pcm"] += data.pcm
            person["last"] = time.monotonic()

    def take_finished(self, everything=False):
        """Return (name, pcm) for everyone who paused or talked for too long."""
        done = []
        now = time.monotonic()
        with self.lock:
            for person in self.people.values():
                seconds = len(person["pcm"]) / BYTES_PER_SECOND
                if person["pcm"] and (everything or now - person["last"] > PAUSE or seconds >= MAX_SECONDS):
                    done.append((person["name"], bytes(person["pcm"])))
                    person["pcm"].clear()
        return done

    def cleanup(self):
        pass


class Session:
    """One recording. Saved while it runs, so another program can read or summarize it:
    sessions/<id>/session.json    status (recording, finished, interrupted), times, speakers
    sessions/<id>/transcript.txt  [time] name (language): text
                                  [time] * event, such as a person joining or leaving
    """

    def __init__(self, channel, voice_channel, src, tgt):
        self.channel, self.src, self.tgt = channel, src, tgt
        self.listener = Listener()
        self.queue = asyncio.Queue()
        self.tasks = []
        self.stopping = False
        now = datetime.now().astimezone()
        self.id = f"{now:%Y-%m-%d_%H-%M-%S}_{voice_channel.id}"
        self.folder = SESSIONS / self.id
        self.info = {
            "id": self.id, "status": "recording",
            "server": voice_channel.guild.name, "voice_channel": voice_channel.name,
            "started": now.isoformat(timespec="seconds"), "ended": None, "end_reason": None,
            "language": src, "translation": tgt or None, "speakers": [], "lines": 0,
        }
        self.folder.mkdir(parents=True)
        self.save()
        self.write(f"[{now:%H:%M:%S}] * Recording started. In the channel: {', '.join(names_in(voice_channel))}")

    def save(self):
        write_info(self.folder, self.info)

    def write(self, line):
        with open(self.folder / "transcript.txt", "a", encoding="utf-8") as f:
            f.write(line + "\n")

    async def add_event(self, emoji, text):
        """Note something with its time in the transcript and in Discord."""
        self.write(f"[{datetime.now():%H:%M:%S}] * {text}")
        await self.channel.send(f"{emoji} {discord_time()} {text}")

    def add_line(self, when, name, result):
        language = LANG_NAMES.get(result.get("lang"), "unknown")
        line = f"[{when:%H:%M:%S}] {name} ({language}): {result['text']}"
        if result.get("translation"):
            line += f"\n    {LANG_NAMES[self.tgt]}: {result['translation']}"
        self.write(line)
        self.info["lines"] += 1
        if name not in self.info["speakers"]:
            self.info["speakers"].append(name)
        self.save()

    async def queue_audio(self, everything=False):
        for name, pcm in self.listener.take_finished(everything):
            seconds = len(pcm) / BYTES_PER_SECOND
            when = datetime.now() - timedelta(seconds=seconds)
            wav = await asyncio.to_thread(to_wav, pcm)
            print(f"{seconds:.1f}s from {name}:", "transcribing" if wav else "skipped (silent or too short)")
            if wav:
                await self.queue.put((when, name, wav))

    async def collect(self):
        shown, next_report = None, 0
        while not self.stopping:
            await asyncio.sleep(0.3)
            if time.monotonic() > next_report and dict(stats) != shown:
                shown, next_report = dict(stats), time.monotonic() + 5
                print("audio frames:", shown)
            await self.queue_audio()

    async def transcribe(self):
        while True:
            when, name, wav = await self.queue.get()
            try:
                result = await asyncio.to_thread(call_stt, wav, self.src, self.tgt)
                if result.get("text"):
                    self.add_line(when, name, result)
                    text = f"**{name}**: {result['text']}"
                    if result.get("translation"):
                        text += f"\n> {result['translation']}"
                    await self.channel.send(text[:2000])
            except Exception as e:  # keep running even if one sentence fails
                print("Could not transcribe or post:", repr(e))
            finally:
                self.queue.task_done()

    def start(self):
        self.tasks = [asyncio.create_task(self.collect()), asyncio.create_task(self.transcribe())]

    async def finish(self, reason):
        """Transcribe what is still waiting, then close the session."""
        collector, transcriber = self.tasks
        self.stopping = True  # not cancel(): that could lose a sentence being converted
        await asyncio.gather(collector, return_exceptions=True)
        await self.queue_audio(everything=True)
        try:
            await asyncio.wait_for(self.queue.join(), timeout=120)
        except asyncio.TimeoutError:
            print("Gave up on the last sentences: the speech server is not answering")
        transcriber.cancel()
        ended = datetime.now().astimezone()
        self.write(f"[{ended:%H:%M:%S}] * Recording stopped: {reason}")
        self.info.update(status="finished", ended=ended.isoformat(timespec="seconds"), end_reason=reason)
        self.save()
        print(f"Session {self.id} finished: {reason}")


def write_info(folder, info):
    temporary = folder / "session.json.tmp"  # readers never see a half-written file
    temporary.write_text(json.dumps(info, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(folder / "session.json")


def close_interrupted():
    """Sessions still marked as recording at startup were cut off (bot closed or crashed)."""
    for path in SESSIONS.glob("*/session.json"):
        info = json.loads(path.read_text(encoding="utf-8"))
        if info["status"] == "recording":
            write_info(path.parent, info | {"status": "interrupted", "end_reason": "the bot was closed"})


async def end_session(guild, reason):
    """Leave the voice channel and save the session. Returns the session, or None if there was none."""
    session = sessions.pop(guild.id, None)
    if guild.voice_client:
        await guild.voice_client.disconnect(force=True)
    if session:
        await session.finish(reason)
    return session


def saved_message(session):
    started, ended = (datetime.fromisoformat(session.info[key]) for key in ("started", "ended"))
    return f"⏹️ {discord_time()} Recording stopped after {ended - started}: {session.info['end_reason']}. {session.info['lines']} lines saved as session `{session.id}`."


def discord_time():
    """Discord shows this as a clock time in each reader's own time zone."""
    return f"<t:{int(time.time())}:T>"


def names_in(voice_channel):
    """Names of the people (not bots) in a voice channel."""
    members = [voice_channel.guild.get_member(user_id) for user_id in voice_channel.voice_states]
    return [m.display_name if m else "?" for m in members if m is None or not m.bot]


async def open_thread(channel, message_id, name):
    """Start a thread under the bot's message, to keep the channel tidy. Falls back to the channel itself."""
    try:
        return await channel.get_partial_message(message_id).create_thread(name=f"{name} {datetime.now():%Y-%m-%d %H:%M}")
    except (discord.HTTPException, ValueError) as e:  # no permission, or already inside a thread
        print("Could not start a thread, posting in the channel instead:", e)
        return channel


intents = discord.Intents.default()
client = discord.Client(intents=intents)
tree = app_commands.CommandTree(client)
sessions = {}  # guild id -> Session


@tree.command(name="record-start", description="Join your voice channel and transcribe what people say")
async def record_start(interaction: discord.Interaction):
    voice = getattr(interaction.user, "voice", None)
    if not voice or not voice.channel:
        return await interaction.response.send_message("Join a voice channel first.", ephemeral=True)
    await interaction.response.defer()
    guild = interaction.guild
    await end_session(guild, "a new recording was started")
    vc = await voice.channel.connect(cls=voice_recv.VoiceRecvClient)
    message = await interaction.followup.send(
        f"🎙️ {discord_time()} Recording and transcribing **{voice.channel.name}** in Burmese, English and Japanese."
        " If you don't want to be recorded, please leave the channel. Use `/record-stop` to stop.",
        wait=True,
    )
    place = await open_thread(interaction.channel, message.id, voice.channel.name)
    session = Session(place, voice.channel, AUTO, "")  # no translation
    sessions[guild.id] = session
    stats.clear()
    vc.listen(session.listener)
    session.start()


@tree.command(name="record-stop", description="Stop transcribing and leave the voice channel")
async def record_stop(interaction: discord.Interaction):
    await interaction.response.defer()  # the last sentences can take a moment
    session = await end_session(interaction.guild, "stopped with /record-stop")
    if not session:
        return await interaction.followup.send("Nothing is being recorded.")
    await session.channel.send(saved_message(session))
    await interaction.followup.send(f"Recording stopped. Transcript: {session.channel.mention}")


@client.event
async def on_voice_state_update(member, before, after):
    guild = member.guild
    session, vc = sessions.get(guild.id), guild.voice_client
    if not session:
        return
    if member.id == client.user.id:
        if after.channel:
            return
        reason = "the bot was disconnected"
    else:
        if not vc or member.bot or before.channel == after.channel:  # muting also ends up here
            return
        if after.channel == vc.channel:
            return await session.add_event("➡️", f"{member.display_name} joined the voice channel")
        if before.channel != vc.channel:
            return
        await session.add_event("⬅️", f"{member.display_name} left the voice channel")
        if names_in(vc.channel):
            return
        await asyncio.sleep(EMPTY_SECONDS)  # someone may just be reconnecting
        if sessions.get(guild.id) is not session or names_in(vc.channel):
            return
        reason = "everyone left the voice channel"
    if await end_session(guild, reason):
        await session.channel.send(saved_message(session))


@client.event
async def on_ready():
    for guild in client.guilds:  # guild commands show up at once
        tree.copy_global_to(guild=guild)
        commands = await tree.sync(guild=guild)
        print(f"Commands in {guild.name}: " + ", ".join("/" + c.name for c in commands))
    print(f"Ready as {client.user}. Use /record-start in a voice channel.")


if __name__ == "__main__":
    if not ENV.get("DISCORD_TOKEN") or not ENV.get("MYANMAR_API_KEY"):
        raise SystemExit("Put DISCORD_TOKEN and MYANMAR_API_KEY in the .env file.")
    close_interrupted()
    client.run(ENV["DISCORD_TOKEN"])
