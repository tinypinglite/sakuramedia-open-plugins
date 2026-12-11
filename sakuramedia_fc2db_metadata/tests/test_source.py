from __future__ import annotations

from datetime import date
from pathlib import Path

import httpx
import pytest
from src.plugins import PluginImageRef, PluginMovieMetadataDraft

from sakuramedia_fc2db_metadata.source import (
    Fc2DbError,
    Fc2DbMetadataSource,
    parse_work,
    runtime_minutes,
)

from .helpers import FakeI18n

WORK_HTML = """<!DOCTYPE html>
<html lang="ja">
<head>
  <title>FC2-PPV-5020907 透明感溢れる美女 – FC2DB</title>
  <link rel="canonical" href="https://fc2db.net/work/5020907/" />
  <script type="application/ld+json">
  {
    "@context": "https://schema.org",
    "@type": "VideoObject",
    "name": "FC2PPV-5020907",
    "uploadDate": "2026-12-10",
    "url": "https://fc2db.net/work/5020907/",
    "thumbnailUrl": "https://img.fc2db.net/wp-content/uploads/2026/12/10060031/1796848824.17.webp",
    "duration": "PT1H22M6S",
    "actor": [{"@type": "Person", "name": "あかね", "url": "https://fc2db.net/actress/3144/"}],
    "publisher": {"@type": "Organization", "name": "KING POWER D", "url": "https://fc2db.net/seller/2/"}
  }
  </script>
</head>
<body>
  <header><a href="https://fc2db.net/actress/">女優一覧</a></header>
  <main>
    <h1>[FC2-PPV-5020907] 透明感溢れる美女</h1>
    <img class="wp-post-image" src="https://img.fc2db.net/wp-content/uploads/2026/12/10060031/1796848824.17-1024x1024.webp" />
    <a href="https://fc2db.net/actress/3144/">あかね</a>
    <a href="https://fc2db.net/seller/2/">KING POWER D</a>
    <a href="https://fc2db.net/work-tags/%e3%82%b9%e3%83%ac%e3%83%b3%e3%83%80%e3%83%bc/">スレンダー</a>
    <a href="https://fc2db.net/work-tags/%e4%b8%ad%e5%87%ba%e3%81%97/">中出し</a>
    <a href="https://fc2db.net/work-tags/%e4%b8%ad%e5%87%ba%e3%81%97/">中出し</a>
  </main>
</body>
</html>
"""

FALLBACK_HTML = """<!DOCTYPE html>
<html lang="ja">
<head><link rel="canonical" href="https://fc2db.net/work/4972378/" /></head>
<body>
  <main>
    <h1>[FC2-PPV-4972378] 女子大生 ゆい</h1>
    <img class="wp-post-image" src="https://img.fc2db.net/wp-content/uploads/2026/09/sample.webp" />
    <div>販売日</div><div>2026-09-05</div>
    <div>収録時間</div><div>01:16:33</div>
    <a href="https://fc2db.net/actress/">女優一覧</a>
    <a href="https://fc2db.net/actress/59/">音田絵凛</a>
    <a href="https://fc2db.net/seller/723/">ムラムラくん</a>
    <a href="https://fc2db.net/work-tags/jd/">JD</a>
  </main>
</body>
</html>
"""

AGE_GATE_HTML = """<!DOCTYPE html>
<html lang="ja"><head><title>年齢確認</title></head>
<body><form method="post" action="/__verify_age__"></form></body></html>
"""


def _source(tmp_path: Path, handler) -> Fc2DbMetadataSource:
    return Fc2DbMetadataSource(
        data_dir=tmp_path / "data",
        timeout_seconds=5,
        i18n=FakeI18n(),
        client=httpx.Client(
            transport=httpx.MockTransport(handler), follow_redirects=True
        ),
    )


def test_parse_work_extracts_json_ld_and_tags() -> None:
    parsed = parse_work(WORK_HTML, "FC2-5020907", FakeI18n())
    assert parsed is not None
    assert parsed.movie_number == "FC2-PPV-5020907"
    assert parsed.video_id == "5020907"
    assert parsed.title == "透明感溢れる美女"
    assert parsed.release_date == date(2026, 12, 10)
    assert parsed.duration_minutes == 82
    assert parsed.maker_name == "KING POWER D"
    assert parsed.actors == ("あかね",)
    assert parsed.tags == ("スレンダー", "中出し")
    # Prefers unresized JSON-LD thumbnailUrl over -1024x1024 wp-post-image
    assert parsed.cover_url == (
        "https://img.fc2db.net/wp-content/uploads/2026/12/10060031/1796848824.17.webp"
    )


def test_parse_work_falls_back_to_html_without_json_ld() -> None:
    parsed = parse_work(FALLBACK_HTML, "FC2-PPV-4972378", FakeI18n())
    assert parsed is not None
    assert parsed.title == "女子大生 ゆい"
    assert parsed.release_date == date(2026, 9, 5)
    assert parsed.duration_minutes == 77
    assert parsed.maker_name == "ムラムラくん"
    assert parsed.actors == ("音田絵凛",)
    assert parsed.tags == ("JD",)
    assert parsed.cover_url == "https://img.fc2db.net/wp-content/uploads/2026/09/sample.webp"


def test_parse_work_returns_none_for_mismatched_video_id() -> None:
    assert parse_work(WORK_HTML, "FC2-PPV-9999999", FakeI18n()) is None
    assert runtime_minutes("PT52M43S") == 53
    assert runtime_minutes("00:30") == 1


def test_fetch_metadata_omits_html_accept_and_skips_image_download(
    tmp_path: Path,
) -> None:
    seen_requests: list[tuple[str, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_requests.append((request.url.host, request.headers.get("accept")))
        if request.url.path == "/work/5020907/":
            return httpx.Response(200, text=WORK_HTML)
        return httpx.Response(404)

    draft = _source(tmp_path, handler).fetch_metadata("FC2-PPV-5020907")
    assert isinstance(draft, PluginMovieMetadataDraft)
    assert draft.movie_number == "FC2-PPV-5020907"
    assert draft.title == "透明感溢れる美女"
    assert draft.release_date == date(2026, 12, 10)
    assert draft.duration_minutes == 82
    assert draft.maker_name == "KING POWER D"
    assert [actor.name for actor in draft.actors] == ["あかね"]
    assert draft.tags == ["スレンダー", "中出し"]
    assert draft.cover_image == PluginImageRef(
        url="https://img.fc2db.net/wp-content/uploads/2026/12/10060031/1796848824.17.webp",
        referer="https://fc2db.net/work/5020907/",
    )
    assert len(seen_requests) == 1
    assert seen_requests[0][0] == "fc2db.net"
    assert "text/html" not in (seen_requests[0][1] or "")
    assert not (tmp_path / "data" / "metadata-tmp").exists()


def test_fetch_metadata_raises_on_age_gate(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            text=AGE_GATE_HTML,
            headers={"x-agegate-pass": "0"},
        )

    with pytest.raises(Fc2DbError, match="verification"):
        _source(tmp_path, handler).fetch_metadata("FC2-PPV-5020907")


def test_fetch_movie_and_download_image(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/work/5020907/":
            return httpx.Response(200, text=WORK_HTML)
        if request.url.host == "img.fc2db.net":
            return httpx.Response(200, content=b"webp-bytes")
        return httpx.Response(404)

    source = _source(tmp_path, handler)
    metadata = source.fetch_movie("FC2-PPV-5020907")
    assert metadata is not None
    assert metadata.actors[0].name == "あかね"
    assert metadata.maker_name == "KING POWER D"
    assert Path(metadata.cover_image_path).read_bytes() == b"webp-bytes"
    assert Path(metadata.cover_image_path).suffix == ".webp"

    assert (
        _source(tmp_path, lambda request: httpx.Response(404)).fetch_metadata(
            "FC2-PPV-5020907"
        )
        is None
    )
    assert source.fetch_metadata("SSIS-001") is None
