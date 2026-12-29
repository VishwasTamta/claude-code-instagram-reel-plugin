# /// script
# requires-python = ">=3.10,<3.13"
# dependencies = [
#   "yt-dlp",
#   "imageio-ffmpeg>=0.6",
#   "av>=14,<16",  # newer PyAV breaks faster-whisper's audio loading
#   "numpy>=1.26",
#   "pillow>=11",
#   "rapidocr-onnxruntime==1.4.4",
#   "faster-whisper>=1.1,<2",
# ]
# ///
"""Heavy half of reel-reader: download -> frames -> OCR -> transcript.

Run by server.py as a subprocess, so the MCP server itself starts instantly
and library chatter can never corrupt the MCP stdio stream.

Writes into --out: video file, meta.json, frames/*.jpg, analysis.json.
Prints one JSON progress object per line on stdout.
Exit code 3 means the download failed.
"""

from __future__ import annotations

import argparse
import difflib
import json
import os
import re
import shutil
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

PROTOCOL = sys.stdout
sys.stdout = sys.stderr  # anything a library prints goes to stderr

VIDEO_EXTS = {".mp4", ".mov", ".webm", ".mkv", ".m4v"}
MAX_DURATION = 20 * 60


def progress(done: float, message: str) -> None:
    print(json.dumps({"progress": done, "message": message}), file=PROTOCOL, flush=True)


def write_json(path: Path, data) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


# ---------------------------------------------------------------- download


def find_video(out: Path) -> Path | None:
    return next((p for p in sorted(out.glob("video.*")) if p.suffix in VIDEO_EXTS), None)


def download(url: str, out: Path) -> Path:
    import yt_dlp

    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        import imageio_ffmpeg

        ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()

    opts = {
        "outtmpl": str(out / "video.%(ext)s"),
        # 1080p keeps small on-screen text readable; more only costs time.
        "format": "bv*[width<=1080]+ba/b[width<=1080]/bv*+ba/b",
        "merge_output_format": "mp4",
        "ffmpeg_location": ffmpeg,
        "playlist_items": "1",
        "quiet": True,
        "noprogress": True,
        "retries": 3,
        "socket_timeout": 30,
    }
    if browser := os.environ.get("REEL_COOKIES_FROM_BROWSER"):
        name, _, profile = browser.partition(":")
        opts["cookiesfrombrowser"] = (name, profile or None, None, None)
    elif cookie_file := os.environ.get("REEL_COOKIES_FILE"):
        opts["cookiefile"] = os.path.expanduser(cookie_file)

    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=True)
    if info and info.get("entries") is not None:
        entries = [e for e in info["entries"] if e]
        info = entries[0] if entries else None
    video = find_video(out)
    if not info or not video:
        raise RuntimeError("Instagram returned no video for this link (is it an image-only post?)")

    write_json(
        out / "meta.json",
        {
            "url": url,
            "author": info.get("channel") or info.get("uploader_id"),
            "author_name": info.get("uploader"),
            "caption": info.get("description") or "",
            "date": info.get("upload_date"),
            "likes": info.get("like_count"),
            "comments": [
                {"author": c.get("author"), "text": c.get("text")}
                for c in (info.get("comments") or [])[:20]
            ],
        },
    )
    return video


# ------------------------------------------------------------------ frames


def fingerprint(img):
    import numpy as np

    return np.asarray(img.convert("L").resize((180, 320)), dtype=np.int16)


def change(a, b) -> tuple[float, float]:
    """(whole-frame change, share of 10x10 blocks that changed).

    The block share catches a caption popping up over a still background,
    which barely moves the whole-frame average.
    """
    import numpy as np

    d = np.abs(a - b)
    blocks = d.reshape(32, 10, 18, 10).mean(axis=(1, 3))
    return float(d.mean()), float((blocks > 18).mean())


def sharpness(fp) -> float:
    import numpy as np

    return float(np.abs(np.diff(fp, axis=0)).mean() + np.abs(np.diff(fp, axis=1)).mean())


def extract_scenes(video: Path, fps: float) -> tuple[list[dict], float]:
    """Decode every frame, look at `fps` of them per second, and collapse runs
    that look the same into scenes, each represented by its sharpest frame."""
    import av

    scenes: list[dict] = []
    anchor = None
    next_t = 0.0
    t = 0.0
    with av.open(str(video)) as container:
        stream = container.streams.video[0]
        stream.thread_type = "AUTO"
        duration = float(container.duration or 0) / av.time_base
        if duration > MAX_DURATION:
            raise RuntimeError(f"Video is {duration / 60:.0f} min long; the limit is 20 min")
        start = None
        for frame in container.decode(stream):
            if frame.time is None:
                continue
            start = frame.time if start is None else start
            t = frame.time - start
            if t + 1e-3 < next_t:
                continue
            while next_t <= t + 1e-3:
                next_t += 1 / fps
            img = frame.to_image()
            if rotation := getattr(frame, "rotation", 0):
                img = img.rotate(rotation, expand=True)
            fp = fingerprint(img)
            sharp = sharpness(fp)
            whole, blocks = change(fp, anchor) if anchor is not None else (255.0, 1.0)
            if whole > 9 or blocks > 0.008:
                anchor = fp
                scenes.append({"start": t, "end": t, "t": t, "sharp": sharp, "img": img, "fp": fp})
            else:
                scene = scenes[-1]
                scene["end"] = t
                if sharp > scene["sharp"]:
                    scene.update(t=t, sharp=sharp, img=img, fp=fp)
    if not scenes:
        raise RuntimeError("No frames could be decoded from the video")
    return scenes, max(duration, t)


# --------------------------------------------------------------------- ocr


def norm(line: str) -> str:
    return re.sub(r"\W+", "", line.lower())


def seen_before(line: str, recent: list[str]) -> bool:
    key = norm(line)
    return any(
        key == r or difflib.SequenceMatcher(None, key, r).ratio() > 0.88 for r in recent
    )


def read_text(scenes: list[dict]) -> None:
    """Adds `text` (all lines) and `new_text` (lines not on screen just before)."""
    import numpy as np
    from rapidocr_onnxruntime import RapidOCR

    engine = RapidOCR()
    recent: list[list[str]] = []
    for i, scene in enumerate(scenes):
        img = scene["img"]
        if max(img.size) > 1280:
            img = img.copy()
            img.thumbnail((1280, 1280))
        result, _ = engine(np.asarray(img)[:, :, ::-1])  # RGB -> BGR
        lines = [text.strip() for _, text, score in (result or []) if float(score) >= 0.6]
        scene["text"] = [line for line in lines if len(norm(line)) > 1 or not line.isascii()]
        known = [k for group in recent for k in group]
        scene["new_text"] = [line for line in scene["text"] if not seen_before(line, known)]
        recent = (recent + [[norm(line) for line in scene["text"]]])[-4:]
        if i % 5 == 0:
            progress(30 + 40 * i / len(scenes), f"Reading on-screen text ({i + 1}/{len(scenes)})")


# ------------------------------------------------------------- key frames


def pick_key_frames(scenes: list[dict], limit: int) -> list[dict]:
    """Keep scenes that add text or look clearly different from the last kept."""
    kept: list[dict] = []
    for scene in scenes:
        if kept:
            whole, blocks = change(scene["fp"], kept[-1]["fp"])
            if not scene["new_text"] and whole < 25 and blocks < 0.45:
                continue
        kept.append(scene)
    if len(kept) <= limit:
        return kept
    # Over budget: split the reel evenly, keep the most text-adding frame of each slot.
    chosen = []
    for i in range(limit):
        slot = kept[i * len(kept) // limit : (i + 1) * len(kept) // limit]
        chosen.append(max(slot, key=lambda s: sum(map(len, s["new_text"]))))
    return chosen


# -------------------------------------------------------------- transcript


def transcribe(video: Path, model_name: str) -> dict:
    import av

    with av.open(str(video)) as container:
        if not container.streams.audio:
            return {"status": "no_audio", "segments": []}
    try:
        from faster_whisper import WhisperModel

        model = WhisperModel(model_name, device="cpu", compute_type="int8")
        found, info = model.transcribe(str(video), vad_filter=True)
        segments = [
            {"start": round(s.start, 1), "end": round(s.end, 1), "text": s.text.strip()}
            for s in found
        ]
        status = "ok" if segments else "no_speech"
        return {"status": status, "language": info.language, "segments": segments}
    except Exception as exc:  # the rest of the analysis is still useful
        return {"status": "failed", "error": f"{type(exc).__name__}: {exc}"[:400], "segments": []}


# -------------------------------------------------------------------- main


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url")
    ap.add_argument("--file")
    ap.add_argument("--out", required=True)
    ap.add_argument("--fps", type=float, default=2)
    ap.add_argument("--max-frames", type=int, default=30)
    ap.add_argument("--whisper-model", default="base")
    args = ap.parse_args()

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)

    if args.file:
        video = Path(args.file)
        write_json(out / "meta.json", {"url": None, "file": str(video), "caption": ""})
    else:
        video = find_video(out) if (out / "meta.json").exists() else None
        if not video:
            progress(2, "Downloading reel")
            try:
                video = download(args.url, out)
            except Exception as exc:
                print(f"DOWNLOAD_ERROR {exc}", file=sys.stderr)
                return 3

    progress(15, "Splitting into frames")
    scenes, duration = extract_scenes(video, args.fps)
    progress(30, f"Found {len(scenes)} distinct scenes")
    with ThreadPoolExecutor(1) as pool:
        speech = pool.submit(transcribe, video, args.whisper_model)
        read_text(scenes)
        progress(72, "Finishing speech transcription")
        transcript = speech.result()

    progress(90, "Saving key frames")
    frames_dir = out / "frames"
    shutil.rmtree(frames_dir, ignore_errors=True)
    frames_dir.mkdir()
    keys = pick_key_frames(scenes, args.max_frames)
    for i, scene in enumerate(keys, 1):
        name = f"{i:03d}_{scene['t']:06.1f}s.jpg"
        scene["frame"] = i
        scene["file"] = name
        scene["img"].convert("RGB").save(frames_dir / name, quality=88)

    write_json(
        out / "analysis.json",
        {
            "video": str(video),
            "duration": round(duration, 1),
            "scenes": [
                {
                    "start": round(s["start"], 1),
                    "end": round(s["end"], 1),
                    "t": round(s["t"], 1),
                    "text": s["text"],
                    "new_text": s["new_text"],
                    "frame": s.get("frame"),
                    "file": s.get("file"),
                }
                for s in scenes
            ],
            "transcript": transcript,
        },
    )
    progress(100, "Done")
    return 0


if __name__ == "__main__":
    sys.exit(main())
