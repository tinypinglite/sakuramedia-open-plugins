from __future__ import annotations

from datetime import date
from pathlib import Path

import httpx
import pytest
from sakuramedia_mgstage_metadata.source import (
    MgstageError,
    MgstageMetadataSource,
    candidate_codes,
    parse_detail_page,
)
from src.plugins import PluginImageRef


class _DummyI18n:
    def t(self, key: str, default: str | None = None, **params) -> str:
        template = default if default is not None else key
        return template.format(**params) if params else template


_ABF_HTML = """
<html><body>
  <h1 class="tag">  テストタイトル   涼森れむ  </h1>
  <p class="txt introduction">あらすじテキスト</p>
  <div class="detail_left">
    <table>
      <tr><th>出演：</th><td><a href="/search/cSearch.php?actor[]=a">涼森れむ</a></td></tr>
      <tr><th>メーカー：</th><td><a href="/m">プレステージ</a></td></tr>
      <tr><th>収録時間：</th><td>100min</td></tr>
      <tr><th>品番：</th><td>ABF-415</td></tr>
      <tr><th>配信開始日：</th><td>2027/01/07</td></tr>
      <tr><th>商品発売日：</th><td>2027/01/15</td></tr>
      <tr><th>シリーズ：</th><td><a href="/s">同棲中出し性交録。</a></td></tr>
      <tr><th>ジャンル：</th><td><a href="/g1">単体作品</a><a href="/g2">巨乳</a><a href="/g2">巨乳</a></td></tr>
    </table>
  </div>
  <a id="EnlargeImage" href="https://image.mgstage.com/images/prestige/abf/415/pb_e_abf-415.jpg"></a>
  <a class="sample_image" href="https://image.mgstage.com/images/prestige/abf/415/cap_e_0_abf-415.jpg"></a>
  <a class="sample_image" href="https://image.mgstage.com/images/prestige/abf/415/cap_e_0_abf-415.jpg"></a>
  <a class="sample_image" href="https://image.mgstage.com/images/prestige/abf/415/now_printing.jpg"></a>
</body></html>
"""

_SIRO_HTML = """
<html><body>
  <h1 class="tag">シロウト作品</h1>
  <p class="txt introduction">素人説明</p>
  <table class="detail_data">
    <tr><th>出演：</th><td>りか 23歳 アパレル会社勤務</td></tr>
    <tr><th>メーカー：</th><td><a href="/m">シロウトTV</a></td></tr>
    <tr><th>収録時間：</th><td>64min</td></tr>
    <tr><th>品番：</th><td>SIRO-5400</td></tr>
    <tr><th>配信開始日：</th><td>2025/01/09</td></tr>
    <tr><th>ジャンル：</th><td><a href="/g1">素人</a></td></tr>
  </table>
  <img class="enlarge_image" src="https://image.mgstage.com/images/shirouto/siro/5400/pb_p_siro-5400.jpg" />
</body></html>
"""


def test_candidate_codes() -> None:
    assert candidate_codes("abf-415") == ["ABF-415"]
    assert candidate_codes("abf415") == ["ABF415", "ABF-415"]
    assert candidate_codes("300mium1000") == ["300MIUM1000", "300MIUM-1000"]


def test_parse_prestige_layout_prefers_delivery_date_and_dedupes() -> None:
    parsed = parse_detail_page(
        _ABF_HTML,
        requested="abf-415",
        source_url="https://www.mgstage.com/product/product_detail/ABF-415/",
    )
    assert parsed is not None
    assert parsed.movie_number == "ABF-415"
    assert parsed.title == "テストタイトル 涼森れむ"
    assert parsed.summary == "あらすじテキスト"
    assert parsed.release_date == date(2027, 1, 7)
    assert parsed.duration_minutes == 100
    assert parsed.maker_name == "プレステージ"
    assert parsed.series_name == "同棲中出し性交録。"
    assert parsed.actors == ("涼森れむ",)
    assert parsed.tags == ("単体作品", "巨乳")
    assert parsed.cover_url == (
        "https://image.mgstage.com/images/prestige/abf/415/pb_e_abf-415.jpg"
    )
    assert parsed.sample_urls == (
        "https://image.mgstage.com/images/prestige/abf/415/cap_e_0_abf-415.jpg",
    )


def test_parse_amateur_layout_skips_descriptive_actor_text() -> None:
    parsed = parse_detail_page(
        _SIRO_HTML,
        requested="SIRO-5400",
        source_url="https://www.mgstage.com/product/product_detail/SIRO-5400/",
    )
    assert parsed is not None
    assert parsed.actors == ()
    assert parsed.maker_name == "シロウトTV"
    assert parsed.cover_url == (
        "https://image.mgstage.com/images/shirouto/siro/5400/pb_p_siro-5400.jpg"
    )


def test_parse_rejects_mismatched_code() -> None:
    assert (
        parse_detail_page(
            _ABF_HTML,
            requested="ABF-999",
            source_url="https://www.mgstage.com/product/product_detail/ABF-415/",
        )
        is None
    )


def test_fetch_metadata_handles_redirect_to_home_and_fetches_movie(
    tmp_path: Path,
) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path == "/product/product_detail/MISSING-001/":
            return httpx.Response(302, headers={"location": "/"})
        if request.url.path == "/":
            return httpx.Response(200, text="<html>home</html>")
        if request.url.path == "/product/product_detail/ABF-415/":
            assert "adc=1" in request.headers["cookie"]
            return httpx.Response(200, text=_ABF_HTML)
        if request.url.path.endswith(".jpg"):
            assert request.headers["referer"].endswith("/ABF-415/")
            return httpx.Response(
                200,
                content=b"\xff\xd8\xff\xe0jpeg",
                headers={"content-type": "image/jpeg"},
            )
        return httpx.Response(404)

    client = httpx.Client(
        transport=httpx.MockTransport(handler),
        follow_redirects=True,
    )
    source = MgstageMetadataSource(
        data_dir=tmp_path,
        timeout_seconds=5,
        i18n=_DummyI18n(),
        client=client,
    )
    try:
        assert source.fetch_metadata("MISSING-001") is None
        movie = source.fetch_movie("ABF-415")
    finally:
        client.close()

    assert movie is not None
    assert movie.movie_number == "ABF-415"
    assert Path(movie.cover_image_path).read_bytes().startswith(b"\xff\xd8\xff")
    assert len(movie.plot_image_paths) == 1
    assert any(req.url.path == "/product/product_detail/ABF-415/" for req in seen)


def test_fetch_metadata_raises_on_403_and_rejects_html_image(
    tmp_path: Path,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith(".jpg"):
            return httpx.Response(
                200,
                text="<html>blocked</html>",
                headers={"content-type": "text/html"},
            )
        return httpx.Response(403, text="forbidden")

    client = httpx.Client(transport=httpx.MockTransport(handler))
    source = MgstageMetadataSource(
        data_dir=tmp_path,
        timeout_seconds=5,
        i18n=_DummyI18n(),
        client=client,
    )
    try:
        with pytest.raises(MgstageError, match="403"):
            source.fetch_metadata("ABF-415")
        with pytest.raises(MgstageError):
            source.download_image(
                PluginImageRef(url="https://image.mgstage.com/a.jpg"),
                tmp_path / "a.jpg",
            )
    finally:
        client.close()
