"""Live check of the RapidAPI youtube86 fallback engine.

Excluded by default (``-m 'not integration'`` in pyproject.toml) and skipped
without ``RAPIDAPI_KEY``. It spends quota: about 5–15 requests per download.

    RAPIDAPI_KEY=... uv run pytest -m integration --no-cov
"""

import os
import shutil
from pathlib import Path

import pytest

from cloudy_api.config import Settings
from cloudy_api.schemas import Format
from cloudy_api.services.rapidapi_downloader import RapidApiDownloader

VIDEO_ID = "dQw4w9WgXcQ"

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not os.environ.get("RAPIDAPI_KEY"), reason="RAPIDAPI_KEY is not set"),
]


@pytest.fixture
def engine(tmp_path: Path) -> RapidApiDownloader:
    settings = Settings(
        api_key="k",
        signing_secret="s",
        work_dir=tmp_path / "work",
        rapidapi_key=os.environ["RAPIDAPI_KEY"],
        _env_file=None,
    )
    return RapidApiDownloader(settings)


def test_links_720p_and_mp3(engine: RapidApiDownloader, tmp_path: Path) -> None:
    info = engine.probe(VIDEO_ID)
    assert info.downloadable is True
    assert 720 in info.available_heights

    progress: list[float] = []
    result = engine.download(VIDEO_ID, Format.MP4_720, tmp_path, progress.append)
    assert result.actual_height == 720
    assert result.path.stat().st_size > 1_000_000
    assert result.path.read_bytes()[4:8] == b"ftyp"  # an MP4 container
    assert progress == sorted(progress) and progress[-1] == 1.0

    if shutil.which("ffmpeg") is None:
        pytest.skip("ffmpeg is not installed: MP3 not checked")
    result = engine.download(VIDEO_ID, Format.MP3, tmp_path, progress.append)
    assert result.path.suffix == ".mp3"
    assert result.path.stat().st_size > 100_000
