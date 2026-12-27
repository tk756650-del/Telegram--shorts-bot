import os
import random
import subprocess
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import edge_tts
import requests
from groq import Groq
from telegram import Update
from telegram.ext import ApplicationBuilder, ContextTypes, MessageHandler, filters

BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
GROQ_API_KEY = os.environ["GROQ_API_KEY"]
PIXABAY_API_KEY = os.environ["PIXABAY_API_KEY"]
VOICE = os.environ.get("TTS_VOICE", "hi-IN-MadhurNeural")

groq_client = Groq(api_key=GROQ_API_KEY)

HORROR_HINTS = (
    "bhoot",
    "gaon",
    "raat",
    "chudail",
    "kuaan",
    "jangal",
    "horror",
    "dar",
    "saya",
)


def make_script_and_query(user_text: str) -> tuple[str, str]:
    lower = user_text.lower()
    script_resp = groq_client.chat.completions.create(
        model="llama-3.3-70b-versatile",
        messages=[
            {
                "role": "system",
                "content": (
                    "Convert the user's idea into a 25-40 second Hindi/Hinglish YouTube Short narration. "
                    "Start with a strong hook, use short dramatic lines with '...' pauses, and end with an eerie twist. "
                    "Return only the narration text."
                ),
            },
            {"role": "user", "content": user_text},
        ],
        max_tokens=220,
    )
    script = (script_resp.choices[0].message.content or user_text).strip()

    if any(w in lower for w in HORROR_HINTS):
        query = random.choice(
            ["dark forest fog", "night lantern", "abandoned road", "misty trees"]
        )
    else:
        q_resp = groq_client.chat.completions.create(
            model="llama-3.3-70b-versatile",
            messages=[
                {
                    "role": "system",
                    "content": "Return 2-3 English visual keywords for stock video search. Only keywords.",
                },
                {"role": "user", "content": user_text},
            ],
            max_tokens=15,
        )
        query = (q_resp.choices[0].message.content or "dark forest fog").strip()

    return script, query


def fetch_pixabay_video(query: str, out_path: str) -> bool:
    url = "https://pixabay.com/api/videos/"
    for q in (query, "dark forest fog", "night"):
        r = requests.get(
            url, params={"key": PIXABAY_API_KEY, "q": q, "per_page": 10}, timeout=20
        )
        if not r.ok:
            continue
        hits = r.json().get("hits", [])
        if not hits:
            continue
        hit = random.choice(hits)
        videos = hit.get("videos", {})
        for size in ("medium", "small", "large"):
            v_url = videos.get(size, {}).get("url")
            if v_url:
                vid = requests.get(v_url, timeout=60)
                vid.raise_for_status()
                with open(out_path, "wb") as f:
                    f.write(vid.content)
                return True
    return False


async def make_tts(text: str, out_mp3: str):
    communicate = edge_tts.Communicate(text, voice=VOICE, rate="-8%", pitch="-10Hz")
    await communicate.save(out_mp3)


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    status = await update.message.reply_text("Horror Short bana raha hoon...")

    with tempfile.TemporaryDirectory() as tmp:
        audio_path = os.path.join(tmp, "voice.mp3")
        bg_path = os.path.join(tmp, "bg.mp4")
        out_path = os.path.join(tmp, "short.mp4")

        script, query = make_script_and_query(update.message.text)
        await make_tts(script, audio_path)

        if not fetch_pixabay_video(query, bg_path):
            await status.edit_text("Background video nahi mili, thodi der baad try karein.")
            return

        vf = (
            "scale=1080:1920:force_original_aspect_ratio=increase,"
            "crop=1080:1920,"
            "hue=s=0.35,"
            "eq=brightness=-0.16:contrast=1.22,"
            "vignette=PI/4"
        )
        subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-stream_loop",
                "-1",
                "-i",
                bg_path,
                "-i",
                audio_path,
                "-vf",
                vf,
                "-map",
                "0:v:0",
                "-map",
                "1:a:0",
                "-shortest",
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                "-crf",
                "23",
                "-pix_fmt",
                "yuv420p",
                "-c:a",
                "aac",
                "-b:a",
                "128k",
                out_path,
            ],
            check=True,
        )

        with open(out_path, "rb") as f:
            await update.message.reply_video(video=f, caption=f"Scene: {query}")
        await status.delete()


class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"OK")

    def log_message(self, format, *args):
        pass


def start_health_server():
    port = int(os.environ.get("PORT", 10000))
    server = HTTPServer(("0.0.0.0", port), HealthHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()


def main():
    start_health_server()
    app = ApplicationBuilder().token(BOT_TOKEN).build()
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))
    app.run_polling()


if __name__ == "__main__":
    main()
