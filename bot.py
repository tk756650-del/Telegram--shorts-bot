import asyncio
import http.server
import json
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
from telegram import Update
from telegram.constants import ChatAction
from telegram.ext import ApplicationBuilder, CommandHandler, ContextTypes, MessageHandler, filters

TELEGRAM_BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
GEMINI_API_KEY = os.environ["GEMINI_API_KEY"]
PIXABAY_API_KEY = os.environ["PIXABAY_API_KEY"]
TTS_VOICE = os.getenv("TTS_VOICE", "en-US-GuyNeural")
PORT = int(os.getenv("PORT", "10000"))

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


class HealthHandler(http.server.SimpleHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"OK")

    def log_message(self, format, *args):
        return


def start_health_server() -> None:
    server = socketserver.TCPServer(("0.0.0.0", PORT), HealthHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()


def _extract_json_object(text: str) -> dict:
    cleaned = text.strip()
    if cleaned.startswith("```"):
        lines = [ln for ln in cleaned.splitlines() if not ln.strip().startswith("```")]
        cleaned = "\n".join(lines).strip()
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start != -1 and end != -1:
        cleaned = cleaned[start : end + 1]
    return json.loads(cleaned)


def _get_gemini_models() -> list[str]:
    env_models = [m.strip() for m in os.getenv("GEMINI_MODELS", "").split(",") if m.strip()]
    if env_models:
        return env_models

    single = os.getenv("GEMINI_MODEL", "").strip()
    models = []
    if single:
        models.append(single)

    try:
        resp = requests.get(
            f"https://generativelanguage.googleapis.com/v1beta/models?key={GEMINI_API_KEY}",
            timeout=15,
        )
        if resp.status_code == 200:
            for item in resp.json().get("models", []):
                methods = item.get("supportedGenerationMethods") or []
                name = item.get("name", "")
                if "generateContent" in methods and name.startswith("models/"):
                    short = name.removeprefix("models/")
                    if "flash" in short and short not in models:
                        models.append(short)
            for item in resp.json().get("models", []):
                methods = item.get("supportedGenerationMethods") or []
                name = item.get("name", "")
                if "generateContent" in methods and name.startswith("models/"):
                    short = name.removeprefix("models/")
                    if short not in models:
                        models.append(short)
    except Exception:
        pass

    return models or ["gemini-2.0-flash", "gemini-1.5-flash"]


def make_script_and_query(topic: str) -> tuple[str, str]:
    prompt = (
        "Write a short, punchy 35-45 second vertical horror video narration script "
        f"for the topic: {topic!r}. Also provide a 2-4 word English stock video search query.\n"
        'Return ONLY valid JSON in this exact format: {"script": "...", "query": "..."}'
    )
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": 0.75},
    }
    errors = []
    for model in _get_gemini_models():
        url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
            f"?key={GEMINI_API_KEY}"
        )
        try:
            resp = requests.post(url, json=payload, timeout=30)
            if resp.status_code != 200:
                errors.append(f"{model}: HTTP {resp.status_code} {resp.text[:160]}")
                continue
            data = resp.json()
            candidates = data.get("candidates") or []
            parts = candidates[0].get("content", {}).get("parts", []) if candidates else []
            text = "".join(p.get("text", "") for p in parts).strip()
            parsed = _extract_json_object(text)
            script = str(parsed.get("script", "")).strip()
            query = str(parsed.get("query", "")).strip() or random.choice(HORROR_QUERIES)
            if script:
                return script, query
            errors.append(f"{model}: empty script")
        except Exception as exc:
            errors.append(f"{model}: {exc}")
    raise RuntimeError("Gemini model call failed: " + " | ".join(errors))


def fetch_pixabay_videos(query: str, out_dir: Path, count: int = 1) -> list[Path]:
    queries = [query, random.choice(HORROR_QUERIES), "dark forest fog"]
    videos = []
    for q in queries:
        try:
            resp = requests.get(
                "https://pixabay.com/api/videos/",
                params={"key": PIXABAY_API_KEY, "q": q, "per_page": 10, "safesearch": "true"},
                timeout=25,
            )
            if resp.status_code != 200:
                continue
            hits = resp.json().get("hits", [])
            random.shuffle(hits)
            for hit in hits:
                v_files = hit.get("videos", {})
                candidate = (
                    v_files.get("medium", {}).get("url")
                    or v_files.get("small", {}).get("url")
                    or v_files.get("large", {}).get("url")
                )
                if not candidate:
                    continue
                idx = len(videos) + 1
                dest = out_dir / f"clip_{idx}.mp4"
                dl = requests.get(candidate, timeout=45)
                if dl.status_code == 200 and dl.content:
                    dest.write_bytes(dl.content)
                    videos.append(dest)
                if len(videos) >= count:
                    return videos
        except Exception:
            continue
    return videos


async def generate_voice(script: str, audio_path: Path) -> None:
    communicate = edge_tts.Communicate(script, voice=TTS_VOICE, rate="-8%")
    await communicate.save(str(audio_path))


def get_media_duration(path: Path) -> float:
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-show_entries",
        "format=duration",
        "-of",
        "default=noprint_wrappers=1:nokey=1",
        str(path),
    ]
    out = subprocess.check_output(cmd, text=True).strip()
    return max(1.0, float(out))


def build_short_video(clips: list[Path], audio_path: Path, output_path: Path, work_dir: Path) -> None:
    duration = get_media_duration(audio_path)
    normalized = []
    if clips:
        per_clip = max(3.0, duration / len(clips))
        for i, clip in enumerate(clips):
            norm = work_dir / f"norm_{i}.mp4"
            cmd = [
                "ffmpeg",
                "-y",
                "-stream_loop",
                "-1",
                "-i",
                str(clip),
                "-t",
                f"{per_clip:.2f}",
                "-vf",
                "scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,fps=30,eq=brightness=-0.06:contrast=1.15",
                "-an",
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                "-crf",
                "26",
                "-pix_fmt",
                "yuv420p",
                str(norm),
            ]
            subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            normalized.append(norm)
    else:
        bg = work_dir / "bg.mp4"
        cmd = [
            "ffmpeg",
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"color=c=0x090a0f:s=1080x1920:r=30:d={duration:.2f}",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "26",
            "-pix_fmt",
            "yuv420p",
            str(bg),
        ]
        subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        normalized.append(bg)

    concat_list = work_dir / "clips.txt"
    concat_list.write_text("\n".join(f"file '{p.as_posix()}'" for p in normalized), encoding="utf-8")

    merged_video = work_dir / "merged.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            str(concat_list),
            "-t",
            f"{duration:.2f}",
            "-c:v",
            "copy",
            str(merged_video),
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-i",
            str(merged_video),
            "-i",
            str(audio_path),
            "-map",
            "0:v:0",
            "-map",
            "1:a:0",
            "-c:v",
            "copy",
            "-c:a",
            "aac",
            "-b:a",
            "128k",
            "-shortest",
            str(output_path),
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(
        "Horror Shorts bot ready hai. Koi bhi horror topic bhejein (jaise: Dark forest fog)."
    )


async def handle_topic(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.message.text:
        return
    topic = update.message.text.strip()
    status_msg = await update.message.reply_text("Horror Short bana raha hoon...")
    await context.bot.send_chat_action(chat_id=update.effective_chat.id, action=ChatAction.UPLOAD_VIDEO)

    temp_dir = Path(tempfile.mkdtemp(prefix="short_"))
    try:
        script, query = await asyncio.to_thread(make_script_and_query, topic)
        audio_path = temp_dir / "voice.mp3"
        await generate_voice(script, audio_path)

        clips = await asyncio.to_thread(fetch_pixabay_videos, query, temp_dir, 3)
        output_path = temp_dir / "horror_short.mp4"
        await asyncio.to_thread(build_short_video, clips, audio_path, output_path, temp_dir)

        caption = f"Topic: {topic}\nQuery: {query}\n\n{script[:900]}"
        with output_path.open("rb") as video_file:
            await update.message.reply_video(video=video_file, caption=caption, supports_streaming=True)
        await status_msg.delete()
    except Exception as exc:
        await status_msg.edit_text(f"Error aaya: {str(exc)[:500]}")
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


def main() -> None:
    start_health_server()
    app = ApplicationBuilder().token(TELEGRAM_BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start_cmd))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_topic))
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
