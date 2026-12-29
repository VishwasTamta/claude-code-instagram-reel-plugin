# reel-reader

A Claude Code plugin that lets Claude read Instagram reels. Paste a reel link and Claude downloads the video, goes through its frames, reads the on-screen text, transcribes the speech, looks up the GitHub repos it mentions, and summarises it all.

## Install

Requires [uv](https://docs.astral.sh/uv/getting-started/installation/). Everything else, including Python packages and ffmpeg, is fetched automatically.

```
claude plugin marketplace add VishwasTamta/claude-code-instagram-reel-plugin
claude plugin install reel-reader@reel-reader
```

Then, in Claude Code:

```
https://www.instagram.com/reel/DhgG1kfh8vJ/ what repos are in this?
```

or `/reel-reader:reel <link>`. The first reel takes longer because it downloads the video, OCR and speech packages and a speech model.

## How it works

| MCP tool | What it does |
| --- | --- |
| `analyze_reel` | Downloads the reel (yt-dlp), decodes every frame, examines 2 per second, groups lookalikes into scenes, runs OCR on each scene and transcribes speech (Whisper, on your machine). Returns the caption, transcript, text timeline and links. |
| `view_frames` | Shows Claude the key frames as images. |
| `github_repo` | Confirms a repo exists and returns its details and README. Searches if the name was misread. |

The `reel` skill tells Claude how to combine them. Video processing happens locally; Claude receives the extracted text and key frames. Results are cached in `~/.cache/reel-reader`, which you can delete at any time.

## Settings

Set these environment variables before starting Claude Code. All are optional.

| Variable | Use |
| --- | --- |
| `REEL_COOKIES_FROM_BROWSER` | `chrome`, `firefox`, `edge`, `safari`... Uses that browser's Instagram login when Instagram asks for one. |
| `REEL_COOKIES_FILE` | A `cookies.txt` file, as an alternative. |
| `REEL_WHISPER_MODEL` | Speech model: `tiny`, `base` (default), `small`, `medium`, `large-v3`. Larger is slower and more accurate, especially outside English. |
| `REEL_CACHE_DIR` | Where videos and results are kept. |
| `GITHUB_TOKEN` | Raises GitHub's lookup limit. |

## Limits

- Image-only posts are not supported, and only the first video of a carousel is read.
- Videos can be up to 20 minutes long.
- Instagram rate-limits frequent downloads. If a download fails, wait, set cookies, or save the video and give Claude its file path.
- Automated downloading may conflict with Instagram's terms. Use it for personal reference and respect creators' rights.

## Test

```
uv run --script tests/test_reel_reader.py
```
