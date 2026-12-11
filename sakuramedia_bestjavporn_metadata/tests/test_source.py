from __future__ import annotations

from datetime import date
from pathlib import Path

import httpx
import pytest
from src.plugins import PluginImageRef, PluginMovieMetadataDraft

from sakuramedia_bestjavporn_metadata.source import (
    BestJavPornError,
    BestJavPornMetadataSource,
    parse_detail,
    search_query,
    select_candidate,
)

from .helpers import FakeI18n

SEARCH_SONE_HTML = """<!DOCTYPE html>
<html lang="ja"><body>
  <article><a href="https://www.bestjavporn.com/ja/v6/video/sone-200-decensored/" title="SONE-200 [無修正流出] 1発の射精では満足できないくらい"></a></article>
  <article><a href="https://www.bestjavporn.com/ja/video/sone-200c/" title="SONE-200 [中国語字幕] 1発の射精では満足できないくらい"></a></article>
  <article><a href="https://www.bestjavporn.com/ja/v1/video/sone-200-sensual/" title="SONE-200 1発の射精では満足できないくらい"></a></article>
</body></html>
"""

SEARCH_NUMERIC_HTML = """<!DOCTYPE html>
<html lang="ja"><body>
  <article><a href="https://www.bestjavporn.com/ja/v13/video/caribbeancom-010123-001/" title="Caribbeancom 010123-001 洗練された大人のいやし亭"></a></article>
  <article><a href="https://www.bestjavporn.com/ja/v15/video/1pondo-010123-001/" title="1Pondo 010123_001 朝ゴミ出しする近所の遊び好き"></a></article>
</body></html>
"""

DETAIL_SONE_HTML = """<!DOCTYPE html>
<html lang="ja">
<head>
  <meta property="og:image" content="https://pics.pornfhd.com/digital/video/sone00200/sone00200pl.jpg" />
  <meta itemprop="duration" content="P0DT2H50M0S" />
  <meta itemprop="uploadDate" content="2024-05-24T17:06:29+00:00" />
</head>
<body>
  <h1>SONE-200 [英語字幕] 截断标题...</h1>
  <div id="video-about">
    <h4 class="entry-title">SONE-200</h4>
    <div id="video-date">
      <span>商品発売日: 2024/05/24</span>
      <span>収録時間: 170 分</span>
    </div>
    <div class="video-description">
      <div class="desc more">
        <p>SONE-200 [英語字幕] 1発の射精では満足できないくらい 官能的で貪欲なセックスをー。 河北彩花</p>
      </div>
    </div>
    <div id="video-actors">
      AV女優: <a href="https://www.bestjavporn.com/ja/v1/pornstar/saika-kawakita/">河北彩花</a>
    </div>
    <div id="video-actors">
      メーカー: <a href="https://www.bestjavporn.com/ja/v4/studio/s1-no-1-style/">S1 NO.1 Style</a>
    </div>
    <div class="tags-list">
      <a href="https://www.bestjavporn.com/ja/v52/category/censored/">有修正</a>
      <a href="https://www.bestjavporn.com/ja/v3/tag/cowgirl/">騎乗位</a>
      <a href="https://www.bestjavporn.com/ja/v1/tag/slender/">#スレンダー</a>
      <a href="https://www.bestjavporn.com/ja/v1/tag/slender-dup/">スレンダー</a>
    </div>
  </div>
</body>
</html>
"""

DETAIL_1PONDO_HTML = """<!DOCTYPE html>
<html lang="ja">
<head>
  <meta property="og:image" content="https://pics.pornfhd.com/1p/moviepages/010123_001/images/str.jpg" />
  <meta itemprop="duration" content="P0DT0H52M10S" />
</head>
<body>
  <div id="video-about">
    <h4 class="entry-title">1Pondo 010123_001</h4>
    <div id="video-date">
      <span>商品発売日: 2026/01/14</span>
      <span>収録時間: 52 分</span>
    </div>
    <div class="video-description">
      <p>1Pondo 010123_001 朝ゴミ出しする近所の遊び好きノーブラ奥さん 今田美玲</p>
    </div>
    <div id="video-actors">
      AV女優: <a href="https://www.bestjavporn.com/ja/pornstar/mirei-imada/">今田美玲</a>
    </div>
    <div id="video-actors">
      メーカー: <a href="https://www.bestjavporn.com/ja/studio/1pondo/">1PONDO</a>
    </div>
    <div class="tags-list">
      <a href="https://www.bestjavporn.com/ja/category/uncensored/">無修正</a>
      <a href="https://www.bestjavporn.com/ja/tag/slender/">スレンダー</a>
    </div>
  </div>
</body>
</html>
"""


def _source(tmp_path: Path, handler) -> BestJavPornMetadataSource:
    return BestJavPornMetadataSource(
        data_dir=tmp_path / "data",
        timeout_seconds=5,
        i18n=FakeI18n(),
        client=httpx.Client(
            transport=httpx.MockTransport(handler), follow_redirects=True
        ),
    )


def test_search_query_and_candidate_selection() -> None:
    assert search_query("FC2-5014453") == "FC2-PPV-5014453"
    assert search_query("010123_001") == "010123-001"
    assert search_query("SSIS-001") == "SSIS-001"

    # Prefers canonical entry over subtitled and decensored duplicates
    assert (
        select_candidate(SEARCH_SONE_HTML, "SONE-200")
        == "https://www.bestjavporn.com/ja/v1/video/sone-200-sensual/"
    )
    # Distinguishes underscore (1Pondo) vs hyphen (Caribbeancom)
    assert (
        select_candidate(SEARCH_NUMERIC_HTML, "010123_001")
        == "https://www.bestjavporn.com/ja/v15/video/1pondo-010123-001/"
    )
    assert (
        select_candidate(SEARCH_NUMERIC_HTML, "010123-001")
        == "https://www.bestjavporn.com/ja/v13/video/caribbeancom-010123-001/"
    )


def test_parse_detail_extracts_full_title_upload_date_and_tags() -> None:
    parsed = parse_detail(
        DETAIL_SONE_HTML,
        "SONE-200",
        "https://www.bestjavporn.com/ja/v1/video/sone-200-sensual/",
        FakeI18n(),
    )
    assert parsed is not None
    assert parsed.movie_number == "SONE-200"
    assert parsed.title == "1発の射精では満足できないくらい 官能的で貪欲なセックスをー。 河北彩花"
    assert parsed.release_date == date(2024, 5, 24)
    assert parsed.duration_minutes == 170
    assert parsed.maker_name == "S1 NO.1 Style"
    assert parsed.actors == ("河北彩花",)
    # Category links are excluded; hashtag prefixes are stripped and deduped
    assert parsed.tags == ("騎乗位", "スレンダー")
    assert parsed.cover_url == "https://pics.pornfhd.com/digital/video/sone00200/sone00200pl.jpg"

    pondo = parse_detail(
        DETAIL_1PONDO_HTML,
        "010123_001",
        "https://www.bestjavporn.com/ja/v15/video/1pondo-010123-001/",
        FakeI18n(),
    )
    assert pondo is not None
    assert pondo.movie_number == "010123_001"
    assert pondo.title == "朝ゴミ出しする近所の遊び好きノーブラ奥さん 今田美玲"
    assert pondo.maker_name == "1PONDO"
    assert pondo.actors == ("今田美玲",)


def test_fetch_metadata_ignores_404_recommendations_and_detects_cf(
    tmp_path: Path,
) -> None:
    # 404 search page still embeds recommended articles; must return None immediately
    assert (
        _source(
            tmp_path,
            lambda request: httpx.Response(404, text=SEARCH_SONE_HTML),
        ).fetch_metadata("SONE-200")
        is None
    )

    with pytest.raises(BestJavPornError, match="verification"):
        _source(
            tmp_path,
            lambda request: httpx.Response(
                403,
                text="<title>Just a moment...</title>",
                headers={"cf-mitigated": "challenge"},
            ),
        ).fetch_metadata("SONE-200")


def test_fetch_metadata_and_fetch_movie_end_to_end(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/ja/search/SONE-200/":
            return httpx.Response(200, text=SEARCH_SONE_HTML)
        if request.url.path == "/ja/v1/video/sone-200-sensual/":
            return httpx.Response(200, text=DETAIL_SONE_HTML)
        if request.url.host == "pics.pornfhd.com":
            return httpx.Response(200, content=b"pornfhd-jpg")
        return httpx.Response(404)

    source = _source(tmp_path, handler)
    draft = source.fetch_metadata("SONE-200")
    assert isinstance(draft, PluginMovieMetadataDraft)
    assert draft.cover_image == PluginImageRef(
        url="https://pics.pornfhd.com/digital/video/sone00200/sone00200pl.jpg",
        referer="https://www.bestjavporn.com/ja/v1/video/sone-200-sensual/",
    )
    assert not (tmp_path / "data" / "metadata-tmp").exists()

    movie = source.fetch_movie("SONE-200")
    assert movie is not None
    assert movie.release_date == date(2024, 5, 24)
    assert Path(movie.cover_image_path).read_bytes() == b"pornfhd-jpg"
