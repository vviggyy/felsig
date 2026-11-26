"""felsig: Telegram -> Obsidian capture bot.

Long-polls Telegram and appends every message from you to a note in your vault:
  plain text, /dn, !dn       -> today's daily note
  /idea, !idea               -> ideas inbox
  /learn, !learn             -> things to learn
  /todo, !todo               -> todo list, as a checkbox task
  /tweet, !tweet <link>      -> tweet.md, embedded so Obsidian shows the tweet itself
  voice notes               -> transcribed locally with whisper.cpp, then routed the same way
                                (start the recording with "idea", "learn" or "todo" to route it)
A target with `toc` set also keeps a table-of-contents note linking every note in that folder.
Targets live in config.toml (see config.example.toml).
"""
import asyncio
import json
import logging
import os
import re
import shutil
import sys
import tempfile
import tomllib
from pathlib import Path

import av
import httpx
from dotenv import load_dotenv
from telegram import BotCommand, Message, Update
from telegram.error import Conflict
from telegram.ext import Application, ContextTypes, MessageHandler, filters

ROOT = Path(__file__).resolve().parent
STATE_DIR = Path.home() / ".felsig"
PENDING = STATE_DIR / "pending.jsonl"  # entries that couldn't be written to the vault yet

logging.basicConfig(format="%(asctime)s %(levelname)s %(message)s", level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)  # otherwise every getUpdates poll is logged
log = logging.getLogger("felsig")

load_dotenv(ROOT / ".env")
CONFIG = tomllib.loads(Path(os.getenv("FELSIG_CONFIG", ROOT / "config.toml")).read_text())
VAULT = Path(CONFIG["vault"]).expanduser()
TARGETS: dict[str, dict] = CONFIG["targets"]
DEFAULT = CONFIG.get("default", "dn")
VOICE = CONFIG.get("voice", {})
ALIASES = {name: name for name in TARGETS} | {
    alias: name for name, t in TARGETS.items() for alias in t.get("aliases", [])
}
ALLOWED = {int(x) for x in os.getenv("ALLOWED_USER_ID", "").replace(",", " ").split()}

PREFIX = re.compile(r"[/!](\w+)(?:@\w+)?(?:\s+|$)(.*)", re.DOTALL)  # "/idea text", "!idea text", "/idea@bot text"
# "Idea, text" at the start of a transcript. Spaces/hyphens inside the keyword are optional,
# because whisper writes a spoken "todo" as "To do," or "To-do:". Tweet targets are left out:
# a voice note can't carry the link they need.
SPOKEN = re.compile(
    r"\W*(" + "|".join(
        r"[\s-]?".join(map(re.escape, a))
        for a in sorted(ALIASES, key=len, reverse=True) if not TARGETS[ALIASES[a]].get("tweet")
    ) + r")[\s,.:;!?-]+(.+)",
    re.DOTALL | re.IGNORECASE,
)
# A tweet link as X's "Copy link" gives it (https://x.com/user/status/123?s=46&t=...), or the
# twitter.com / mobile / fxtwitter-style variants. The query string and any /photo/1 tail are dropped.
TWEET_URL = re.compile(
    r"https?://(?:www\.|mobile\.)?(?:twitter|x|fxtwitter|vxtwitter|fixupx|fixvx)\.com"
    r"/(?:i/web/|(\w+)/)status(?:es)?/(\d+)\S*",
    re.IGNORECASE,
)
NON_SPEECH = re.compile(r"\[[A-Z_ ]+\]")  # whisper.cpp markers like [BLANK_AUDIO]
DATED_NOTE = re.compile(r"\d{4}-\d{2}(?:-\d{2})?\.md")  # what a toc links: 2026-11-26.md, or a month like 2023-11.md


# --- writing to the vault ---------------------------------------------------

def render(key: str, text: str, when) -> tuple[Path, str]:
    """Build the note path and the line(s) to append for a message sent at `when`."""
    target = TARGETS[key]
    fields = {}
    if target.get("tweet"):
        # ![](link) is Obsidian's tweet embed. twitter.com is the form its docs use, so normalize x.com to it.
        links = dict.fromkeys(f"https://twitter.com/{m[1] or 'i'}/status/{m[2]}" for m in TWEET_URL.finditer(text))
        if not links:
            raise ValueError(f"No tweet link in that. In X: Share → Copy link, then /{key} <link>.")
        fields["embed"] = "\n\n".join(f"![]({link})" for link in links)
        text = re.sub(r"[ \t]{2,}", " ", TWEET_URL.sub("", text))  # whatever else you typed stays as a note
    first, *rest = [line.rstrip() for line in text.strip().splitlines()] or [""]
    body = "\n".join([first] + [f"  {line}" if line else "" for line in rest])  # keep multi-line text in one bullet
    entry = target.get("entry", "- {text}").format(
        date=when.strftime("%Y-%m-%d"), time=when.strftime("%H:%M"), text=body, **fields
    )
    # an empty {text} would leave a trailing space
    return VAULT / when.strftime(target["path"]), "\n".join(line.rstrip() for line in entry.split("\n"))


def append(path: Path, entry: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("ab+") as f:
        size = f.seek(0, os.SEEK_END)
        needs_newline = size > 0 and (f.seek(-1, os.SEEK_END), f.read(1))[1] != b"\n"
        f.write((("\n" if needs_newline else "") + entry + "\n").encode())


def sync_toc(key: str) -> bool:
    """Rewrite target `key`'s toc note to link every dated note in its folder, oldest first,
    so it sits at the center of the graph view. Other notes in the folder are left out. Rebuilt from the folder each time, so notes
    made in Obsidian get linked too and deleted ones drop out. Returns True if the toc changed."""
    toc = VAULT / TARGETS[key]["toc"]
    folder = toc.parent
    if not folder.is_dir():  # no notes yet
        return False
    # os.listdir raises on a folder it can't read (where Path.glob would return nothing),
    # so a permissions problem can't wipe the toc
    notes = sorted(
        name[:-3] for name in os.listdir(folder)
        if DATED_NOTE.fullmatch(name) and (folder / name).is_file()
    )
    text = "".join(f"[[{n}]]\n" for n in notes)
    if toc.exists() and toc.read_text() == text:
        return False
    tmp = toc.with_name(f".{toc.name}.tmp")  # swap in whole, so Obsidian never reads a half-written toc
    tmp.write_text(text)
    tmp.replace(toc)
    log.info("toc %s now links %d notes", toc.relative_to(VAULT), len(notes))
    return True


async def sync_tocs(context: ContextTypes.DEFAULT_TYPE):
    """Periodic job: picks up notes created in Obsidian rather than through the bot."""
    for key, target in TARGETS.items():
        if "toc" in target:
            try:
                sync_toc(key)
            except OSError:
                log.exception("couldn't update toc %s", target["toc"])


def queue(path: Path, entry: str):
    STATE_DIR.mkdir(exist_ok=True)
    with PENDING.open("a") as f:
        f.write(json.dumps({"path": str(path), "entry": entry}) + "\n")


def flush_pending():
    """Write queued entries to the vault; whatever still fails stays queued."""
    if not PENDING.exists():
        return
    try:
        left = []
        for line in PENDING.read_text().splitlines():
            item = json.loads(line)
            try:
                append(Path(item["path"]), item["entry"])
            except OSError:
                left.append(line)
        if left:
            PENDING.write_text("\n".join(left) + "\n")
        else:
            PENDING.unlink()
            log.info("flushed retry queue")
    except OSError:
        log.exception("couldn't flush retry queue")


async def store(msg: Message, key: str, text: str) -> str:
    """Save text to target `key`, dated by when the message was sent. Returns a reply for the chat."""
    try:
        path, entry = render(key, text, msg.date.astimezone())
    except ValueError as e:
        return f"⚠️ {e}\nNothing was saved."
    flush_pending()  # older queued entries first, so notes stay in order
    try:
        append(path, entry)
    except OSError as e:
        log.exception("vault write failed")
        if isinstance(e, PermissionError):
            problem = (
                "macOS blocked writing to the vault. Give Full Disk Access to "
                f"{os.path.realpath(sys.executable)} (./felsig.sh permissions), then ./felsig.sh restart."
            )
        else:
            problem = f"Couldn't write to the vault ({e.strerror})."
        try:
            queue(path, entry)
        except OSError:
            log.exception("couldn't queue the entry either")
            return f"⚠️ {problem}\nNOT saved. Resend it once that's fixed."
        return f"⚠️ {problem}\nQueued; it gets written automatically after that (on your next message or a restart)."
    log.info("saved to %s", path.relative_to(VAULT))
    reply = f"✓ {TARGETS[key].get('label', key)}"
    if toc := TARGETS[key].get("toc"):
        try:
            sync_toc(key)
        except OSError as e:  # the note itself is saved; the toc is rebuilt on the next sync
            log.exception("couldn't update toc %s", toc)
            reply += f"\n(couldn't update {toc}: {e.strerror}; it retries every 10 min)"
    return reply


# --- voice ------------------------------------------------------------------

def to_wav(src: Path, dst: Path):
    """Decode any audio (Telegram voice notes are OGG/Opus) to the 16 kHz mono WAV whisper.cpp expects."""
    resampler = av.AudioResampler(format="s16", layout="mono", rate=16000)
    with av.open(str(src)) as inp, av.open(str(dst), "w", format="wav") as out:
        stream = out.add_stream("pcm_s16le", rate=16000, layout="mono")
        for frame in inp.decode(audio=0):
            for f in resampler.resample(frame):
                out.mux(stream.encode(f))
        for f in resampler.resample(None):
            out.mux(stream.encode(f))
        out.mux(stream.encode(None))


async def transcribe(audio: Path) -> str:
    cli = shutil.which("whisper-cli", path=os.environ.get("PATH", "") + ":/opt/homebrew/bin:/usr/local/bin")
    model = Path(VOICE.get("model", "~/.felsig/models/ggml-large-v3-turbo-q5_0.bin")).expanduser()
    if not cli or not model.exists():
        raise RuntimeError("voice isn't set up yet, run ./felsig.sh voice")
    wav = audio.with_suffix(".wav")
    await asyncio.to_thread(to_wav, audio, wav)
    proc = await asyncio.create_subprocess_exec(
        cli, "-m", str(model), "-f", str(wav), "-l", VOICE.get("language", "en"), "-nt", "-np",
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    out, err = await proc.communicate()
    if proc.returncode:
        raise RuntimeError(f"whisper-cli exited {proc.returncode}: {err.decode()[-300:]}")
    # whisper sometimes starts segments with subtitle-style dialogue dashes ("- Idea, ...")
    lines = (line.strip().lstrip("-–— ") for line in NON_SPEECH.sub("", out.decode()).splitlines())
    return " ".join(" ".join(lines).split())


def route_spoken(text: str) -> tuple[str, str]:
    """'Idea, an app that ...' -> ('idea', 'An app that ...'); anything else goes to the default target."""
    if m := SPOKEN.match(text):
        body = m[2].strip()
        return ALIASES[re.sub(r"[\s-]", "", m[1].lower())], body[:1].upper() + body[1:]
    return DEFAULT, text


# --- telegram handlers ------------------------------------------------------

def help_text() -> str:
    lines = ["Send me text or a voice note.", ""]
    for name, t in TARGETS.items():
        cmds = ", ".join(f"/{a} !{a}" for a in [name, *t.get("aliases", [])])
        lines.append(f"{cmds} → {t['path']}" + ("  (default)" if name == DEFAULT else ""))
    spoken = " / ".join(f'"{name}"' for name, t in TARGETS.items() if name != DEFAULT and not t.get("tweet"))
    lines += ["", f"Plain text goes to the default. Start a voice note with {spoken} to route it."]
    return "\n".join(lines)


async def allowed(update: Update) -> bool:
    uid = update.effective_user.id
    if uid in ALLOWED:
        return True
    if not ALLOWED:
        await update.message.reply_text(
            f"Your Telegram user ID is {uid}.\n"
            f"Add ALLOWED_USER_ID={uid} to .env and run ./felsig.sh restart. Nothing is saved until then."
        )
    else:
        log.warning("ignoring message from user %s", uid)
    return False


async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    if not await allowed(update):
        return
    m = PREFIX.match(msg.text)
    cmd = m[1].lower() if m else None
    if cmd in ("start", "help"):
        await msg.reply_text(help_text())
        return
    if cmd in ALIASES:
        key, body = ALIASES[cmd], m[2]
    elif m and msg.text.startswith("/"):
        await msg.reply_text(f"Unknown command /{cmd}.\n\n{help_text()}")
        return
    else:  # plain text, or "!word" that isn't a target
        key, body = DEFAULT, msg.text
    if not body.strip():
        await msg.reply_text(f"Nothing to save. Usage: /{key} <text>")
        return
    await msg.reply_text(await store(msg, key, body))


async def on_voice(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    if not await allowed(update):
        return
    media = msg.voice or msg.audio or msg.video_note
    status = await msg.reply_text("🎙 transcribing…")
    try:
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "audio"
            await (await media.get_file()).download_to_drive(src)
            text = await transcribe(src)
    except Exception as e:
        log.exception("transcription failed")
        await status.edit_text(f"⚠️ Couldn't transcribe: {e}\nNothing was saved; resend it once fixed.")
        return
    if not text:
        await status.edit_text("🤷 Didn't catch any speech, nothing saved.")
        return
    m = PREFIX.match(msg.caption or "")  # forwarded audio can carry a "/idea" caption
    key, body = (ALIASES[m[1].lower()], text) if m and m[1].lower() in ALIASES else route_spoken(text)
    reply = await store(msg, key, VOICE.get("prefix", "🎙 ") + body)
    await status.edit_text(f"{reply}\n\n{body}"[:4000])


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE):
    if isinstance(context.error, Conflict):
        log.error("another copy of this bot is polling with the same token (./felsig.sh run and start at once?)")
        return
    log.error("unhandled error", exc_info=context.error)
    if isinstance(update, Update) and update.message:  # never fail silently on one of your messages
        await update.message.reply_text(f"⚠️ Something went wrong and this wasn't saved: {context.error}")


async def heartbeat(context: ContextTypes.DEFAULT_TYPE):
    """Check in with an external monitor (healthchecks.io), which alerts you if the bot goes quiet."""
    try:
        async with httpx.AsyncClient() as client:
            await client.get(context.job.data, timeout=10)
    except httpx.HTTPError as e:
        log.warning("heartbeat ping failed: %s", e)


async def post_init(app: Application):
    commands = [BotCommand(name, t.get("label", t["path"])) for name, t in TARGETS.items()]
    await app.bot.set_my_commands(commands + [BotCommand("help", "what goes where")])
    flush_pending()


def main():
    token = os.getenv("TELEGRAM_TOKEN") or os.getenv("API_KEY")
    if not token:
        sys.exit("TELEGRAM_TOKEN missing from .env")
    app = Application.builder().token(token).post_init(post_init).build()
    app.add_handler(MessageHandler(filters.TEXT, on_text))
    app.add_handler(MessageHandler(filters.VOICE | filters.AUDIO | filters.VIDEO_NOTE, on_voice))
    app.add_error_handler(on_error)
    if any("toc" in t for t in TARGETS.values()):
        app.job_queue.run_repeating(
            sync_tocs, interval=600, first=1,
            job_kwargs={"misfire_grace_time": None, "coalesce": True},
        )
    if url := os.getenv("HEARTBEAT_URL"):
        # no misfire limit: after the Mac wakes, ping right away instead of waiting for the next slot
        app.job_queue.run_repeating(
            heartbeat, interval=600, first=5, data=url,
            job_kwargs={"misfire_grace_time": None, "coalesce": True},
        )
    log.info("felsig polling, vault=%s", VAULT)
    # Only new messages (not edits). Telegram holds unread messages for 24h, so anything
    # sent while the Mac was asleep arrives on wake.
    app.run_polling(allowed_updates=[Update.MESSAGE])


if __name__ == "__main__":
    main()
