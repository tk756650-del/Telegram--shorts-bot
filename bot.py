import asyncio
import http.server
import os
import random
import shutil
import socketserver
import subprocess
import tempfile
import threading
from pathlib import Path

import edge_tts
import requests
from groq import Groq
from telegram import Update
from telegram.constants import ChatAction
from telegram.ext import ApplicationBuilder, CommandHandler, ContextTypes, MessageHandler, filters

TELEGRAM_BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"].strip()
GROQ_API_KEY = os.environ["GROQ_API_KEY"].strip()
PIXABAY_API_KEY = os.environ["PIXABAY_API_KEY"].strip()
GROQ_MODEL = os.getenv("GROQ_MODEL", "llama-3.1-8b-instant").strip()
TTS_VOICE = os.getenv("TTS_VOICE", "en-US-ChristopherNeural").strip()
PORT = int(os.getenv("PORT", "10000"))

groq_client = Groq(api_key=GROQ_API_KEY)

MODEL_FALLBACKS = [
    GROQ_MODEL,
    "llama-3.1-8b-instant",
]
HORROR_QUERIES = [
    "dark forest fog",
    "night lantern",
    "abandoned hallway",
    "shadowy door",
    "moonlit trees",
    "haunted house rain",
    "empty subway night",
    "candle flicker dark",
    "creepy cemetery mist",
    "old basement shadow",
]


def start_health_server() -> None:
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"OK")

        def log_message(self, format, *args):
            return

    def run():
        with socketserver.TCPServer(("0.0.0.0", PORT), Handler) as httpd:
            httpd.serve_forever()

    threading.Thread(target=run, daemon=True).start()


def make_script_and_query(user_text: str) -> tuple[str, str, str]:
    lower = user_text.lower()
    messages = [
        {
            "role": "system",
            "content": (
                "Convert the user's idea into a 25-second horror short narration. "
                "Start with a strong hook and short punchy sentences. "
                "Return only the narration text without titles or stage directions."
            ),
        },
        {"role": "user", "content": user_text},
    ]

    last_err = None
    used_model = GROQ_MODEL
    resp = None
    seen = set()
    for m in MODEL_FALLBACKS:
        m = m.strip()
        if not m or m in seen:
            continue
        seen.add(m)
        try:
            resp = groq_client.chat.completions.create(
                model=m,
                messages=messages,
                max_tokens=220,
                temperature=0.8,
            )
            used_model = m
            break
        except Exception as exc:
            last_err = exc

    if resp is None:
        raise RuntimeError(f"Groq model call failed: {last_err}")

    script = (resp.choices[0].message.content or "").strip()
    if not script:
        script = f"Something moved in the dark when {user_text.strip()} began. Do not look behind you."

    query = random.choice(HORROR_QUERIES)
    if any(word in lower for word in ("mirror", "room", "house", "bed")):
        query = "dark bedroom shadow"
    elif any(word in lower for word in ("road", "car", "highway", "night")):
        query = "night highway fog"
    return script, query, used_model


def fetch_pixabay_video(query: str, out_path: Path) -> None:
    params = {
        "key": PIXABAY_API_KEY,
        "q": query,
        "per_page": 10,
        "safesearch": "true",
    }
    res = requests.get("https://pixabay.com/api/videos/", params=params, timeout=30)
    res.raise_for_status()
    hits = res.json().get("hits") or []
    if not hits:
        res = requests.get(
            "https://pixabay.com/api/videos/",
            params={"key": PIXABAY_API_KEY, "q": "dark fog", "per_page": 10},
            timeout=30,
        )
        res.raise_for_status()
        hits = res.json().get("hits") or []
    if not hits:
        raise RuntimeError("Pixabay se koi video nahi mila.")

    video_url = None
    for hit in hits:
        videos = hit.get("videos") or {}
        for quality in ("tiny", "small", "medium", "large"):
            info = videos.get(quality) or {}
            if info.get("url"):
                video_url = info["url"]
                break
        if video_url:
            break

    if not video_url:
        raise RuntimeError("Pixabay video URL nahi mila.")

    with requests.get(video_url, stream=True, timeout=60) as dl:
        dl.raise_for_status()
        with open(out_path, "wb") as f:
            for chunk in dl.iter_content(chunk_size=1024 * 256):
                if chunk:
                    f.write(chunk)


async def generate_voice(text: str, out_path: Path) -> None:
    communicate = edge_tts.Communicate(text=text, voice=TTS_VOICE, rate="-8%")
    await communicate.save(str(out_path))


def render_short(bg_video: Path, audio_file: Path, out_video: Path) -> None:
    cmd = [
        "ffmpeg",
        "-y",
        "-threads",
        "1",
        "-stream_loop",
        "-1",
        "-i",
        str(bg_video),
        "-i",
        str(audio_file),
        "-vf",
        "scale=720:1280:force_original_aspect_ratio=increase,crop=720:1280,eq=brightness=-0.08:contrast=1.15",
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-crf",
        "28",
        "-maxrate",
        "1500k",
        "-bufsize",
        "3000k",
        "-c:a",
        "aac",
        "-b:a",
        "128k",
        "-shortest",
        "-movflags",
        "+faststart",
        str(out_video),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=240)
    if proc.returncode != 0:
        raise RuntimeError(f"FFmpeg failed: {proc.stderr[-500:]}")


async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.message:
        await update.message.reply_text(
            "Horror short idea ya prompt bhejo — main voice aur video bana kar dunga."
        )


async def handle_prompt(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.message.text:
        return

    prompt = update.message.text.strip()
    status_msg = await update.message.reply_text("Horror Short bana raha hoon...")
    await update.message.chat.send_action(ChatAction.UPLOAD_VIDEO)

    tmp_dir = Path(tempfile.mkdtemp(prefix="horror_short_"))
    try:
        script, query, used_model = await asyncio.to_thread(make_script_and_query, prompt)
        audio_path = tmp_dir / "voice.mp3"
        bg_path = tmp_dir / "bg.mp4"
        out_path = tmp_dir / "short.mp4"

        await asyncio.gather(
            generate_voice(script, audio_path),
            asyncio.to_thread(fetch_pixabay_video, query, bg_path),
        )
        await update.message.chat.send_action(ChatAction.UPLOAD_VIDEO)
        await asyncio.to_thread(render_short, bg_path, audio_path, out_path)

        caption = f"{script[:820]}\n\nModel: {used_model}"
        with open(out_path, "rb") as video_file:
            await update.message.reply_video(
                video=video_file,
                caption=caption[:900],
                supports_streaming=True,
                read_timeout=180,
                write_timeout=180,
            )
        if status_msg:
            try:
                await status_msg.delete()
            except Exception:
                pass
    except Exception as exc:
        await update.message.reply_text(f"Video banane mein error aaya: {exc}")
        raise
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    print(f"Bot error: {context.error}", flush=True)


def main() -> None:
    start_health_server()
    app = (
        ApplicationBuilder()
        .token(TELEGRAM_BOT_TOKEN)
        .read_timeout(60)
        .write_timeout(180)
        .build()
    )
    app.add_handler(CommandHandler("start", start_cmd))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_prompt))
    app.add_error_handler(error_handler)
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
