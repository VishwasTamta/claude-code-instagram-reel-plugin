# /// script
# requires-python = ">=3.10"
# dependencies = ["mcp>=2.4,<3", "httpx>=0.27", "pillow>=11", "pytest", "imageio-ffmpeg"]
# ///
"""Run with: uv run --script tests/test_reel_reader.py

Drives the real MCP server over stdio on a generated video. Network is needed
only for package installs and the speech model (audio is a tone, so no speech is expected).
"""

import asyncio
import json
import subprocess
import sys
from pathlib import Path

import imageio_ffmpeg
import pytest
from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "server"))
import server  # noqa: E402

SLIDES = [
    ("#101828", ["3 cool GitHub repos", "you should know"]),
    ("#ffffff", ["1. Browser agents", "github.com/browser-use/browser-use"]),
    ("#ffffff", ["1. Browser agents", "github.com/browser-use/browser-use", "pip install browser-use"]),
    ("#7a1f5c", ["2. Download any video", "yt-dlp/yt-dlp"]),
]


@pytest.mark.parametrize(
    "url",
    [
        "https://www.instagram.com/reel/DhgG1kfh8vJ/?hvrq=abc",
        "instagram.com/reels/DhgG1kfh8vJ",
        "https://www.instagram.com/p/DhgG1kfh8vJ/",
        "https://www.instagram.com/someone/reel/DhgG1kfh8vJ/",
    ],
)
def test_link_forms(url):
    assert server.parse_source(url) == (
        "DhgG1kfh8vJ", "https://www.instagram.com/reel/DhgG1kfh8vJ/", False,
    )


@pytest.mark.parametrize(
    "bad",
    ["https://evil.com/reel/DhgG1kfh8vJ", "https://instagram.com.evil.com/reel/DhgG1kfh8vJ",
     "https://www.instagram.com/someone/", "/etc/passwd", ""],
)
def test_other_sources_rejected(bad):
    with pytest.raises(server.ToolError):
        server.parse_source(bad)


def test_reel_id_cannot_escape_cache():
    with pytest.raises(server.ToolError):
        server.reel_dir("../../etc")


def test_find_links():
    repos, maybe, sites = server.find_links(
        ["see github.com/astral-sh/uv.", "yt-dlp/yt-dlp", "visit remotion.dev", "24/7 and 1/3"]
    )
    assert repos == ["astral-sh/uv"]
    assert maybe == ["yt-dlp/yt-dlp"]
    assert sites == ["remotion.dev"]


def test_find_links_in_typed_out_commands():
    repos, maybe, _ = server.find_links(
        ["$ git clone jrouwe/JoltPh", "github.com/jrouwe/JoltPhysics", "$gitclone effekseer/Effekse",
         "$gitcloneeffekseer/Effekseer"]
    )
    assert repos == ["jrouwe/JoltPhysics"]
    assert maybe == ["effekseer/Effekseer"]


def fake_github(monkeypatch, handler):
    real = server.httpx.AsyncClient
    transport = server.httpx.MockTransport(handler)
    monkeypatch.setattr(server.httpx, "AsyncClient", lambda **kw: real(transport=transport, **kw))


REPO = {
    "full_name": "o/repo", "description": "A thing", "html_url": "https://github.com/o/repo",
    "stargazers_count": 1234, "language": "C++", "license": None, "pushed_at": "2026-01-02T00:00:00Z",
    "archived": False,
}


def test_github_details_and_misread_search(monkeypatch):
    def handler(req):
        path = req.url.path
        if path == "/repos/o/repo":
            return server.httpx.Response(200, json=REPO)
        if path == "/repos/o/repo/readme":
            return server.httpx.Response(200, json={"content": "IyBIZWxsbw=="})
        if path == "/search/repositories":
            return server.httpx.Response(200, json={"items": [REPO]})
        return server.httpx.Response(404)

    fake_github(monkeypatch, handler)
    found = asyncio.run(server.github_repo("https://github.com/o/repo"))
    assert "1,234" in found and "# Hello" in found
    guess = asyncio.run(server.github_repo("o/rep0"))
    assert "does not exist" in guess and "o/repo (1,234 stars" in guess


def test_github_rate_limit_falls_back_without_leaking_token(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "secret")

    def handler(req):
        if req.url.host == "api.github.com":
            return server.httpx.Response(403)
        assert "secret" not in str(req.headers)
        return server.httpx.Response(200, text="# Raw readme")

    fake_github(monkeypatch, handler)
    out = asyncio.run(server.github_repo("o/repo"))
    assert "# Raw readme" in out and "Stars and activity are unknown" in out


@pytest.fixture(scope="module")
def sample_video(tmp_path_factory):
    folder = tmp_path_factory.mktemp("video")
    font = ImageFont.load_default(size=36)
    for i, (colour, lines) in enumerate(SLIDES):
        img = Image.new("RGB", (720, 1280), colour)
        ink = "black" if colour == "#ffffff" else "white"
        for n, line in enumerate(lines):
            ImageDraw.Draw(img).text((40, 400 + n * 90), line, fill=ink, font=font)
        img.save(folder / f"{i}.png")
    path = folder / "sample.mp4"
    subprocess.run(
        [imageio_ffmpeg.get_ffmpeg_exe(), "-v", "error", "-framerate", "1/2", "-i", str(folder / "%d.png"),
         "-f", "lavfi", "-i", "sine=frequency=440:duration=8", "-r", "30", "-pix_fmt", "yuv420p",
         "-shortest", str(path)],
        check=True,
    )
    return path


def test_end_to_end_over_stdio(sample_video, tmp_path):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    async def go():
        params = StdioServerParameters(
            command="uv", args=["run", "--quiet", "--script", str(ROOT / "server" / "server.py")],
            env={**__import__("os").environ, "REEL_CACHE_DIR": str(tmp_path)},
        )
        async with stdio_client(params) as (r, w), ClientSession(r, w) as session:
            await session.initialize()
            names = {t.name for t in (await session.list_tools()).tools}
            assert names == {"analyze_reel", "view_frames", "github_repo"}

            res = await session.call_tool("analyze_reel", {"source": str(sample_video)})
            report = res.content[0].text
            print(report)
            assert not res.is_error
            assert "GitHub repos: browser-use/browser-use" in report
            assert "yt-dlp/yt-dlp" in report
            assert "pip install browser-use" in report
            assert "TRANSCRIPTION FAILED" not in report

            reel_id = report.splitlines()[0].split()[-1]
            res = await session.call_tool("view_frames", {"reel_id": reel_id})
            assert not res.is_error
            assert sum(c.type == "image" for c in res.content) == len(SLIDES)

            res = await session.call_tool("analyze_reel", {"source": "https://example.com/x"})
            assert res.is_error

        data = json.loads((tmp_path / reel_id / "analysis.json").read_text())
        assert len([s for s in data["scenes"] if s["frame"]]) == len(SLIDES)

    asyncio.run(go())


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v", "-s", "-p", "no:cacheprovider"]))
