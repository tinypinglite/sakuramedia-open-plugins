from __future__ import annotations

from datetime import date
from pathlib import Path

import httpx
import pytest
from src.plugins import PluginImageRef, PluginMovieMetadataDraft
from src.plugins.i18n import PluginI18n

from sakuramedia_javbus_metadata.javbus import (
    JavBusMetadataSource,
    JavBusPageError,
    parse_actor_movie_page,
    parse_actor_search_page,
    parse_movie_page,
)
from sakuramedia_javbus_metadata.plugin import PLUGIN_ID

FIXTURE = (Path(__file__).parent / "data" / "ssis001.html").read_text(encoding="utf-8")
FIXTURE_EN = (Path(__file__).parent / "data" / "ssis001_en.html").read_text(
    encoding="utf-8"
)
EXPECTED_TITLE = (
    "一ヶ月間の禁欲の果てに彼女のルームメイト2人と浮気SEXだけに没頭した"
    "彼女不在の3日間。"
)
EXPECTED_TITLE_EN = (
    "一ヶ月間の禁欲の果てに彼女のルームメイト2人と浮気SEXだけに没頭した"
    "彼女不在の3日間。 葵つかさ 乙白さやか"
)
COVER_PATH = "/pics/cover/83ie_b.jpg"
I18N = PluginI18n(PLUGIN_ID, Path(__file__).resolve().parents[1])

ACTOR_SEARCH_HTML = """
<div id="waterfall">
  <div class="item">
    <a class="avatar-box text-center" href="https://www.javbus.com/star/2xi">
      <div class="photo-frame">
        <img src="/pics/actress/2xi_a.jpg" title="葵つかさ">
      </div>
      <div class="photo-info">
        <span class="mleft">葵つかさ<button>有碼</button></span>
      </div>
    </a>
  </div>
</div>
"""

ACTOR_SEARCH_HTML_EN = """
<div id="waterfall">
  <div class="item">
    <a class="avatar-box text-center" href="https://www.javbus.com/en/star/2xi">
      <div class="photo-frame">
        <img src="/pics/actress/2xi_a.jpg" title="Aoi Tsukasa">
      </div>
      <div class="photo-info">
        <span class="mleft">Aoi Tsukasa</span>
      </div>
    </a>
  </div>
</div>
"""

ACTOR_MOVIES_P1 = """
<div id="waterfall">
  <div class="item">
    <a class="movie-box" href="https://www.javbus.com/ABC-001">
      <div class="photo-info">
        <span>title<br><div class="item-tag"></div>
        <date>ABC-001</date> / <date>2024-02-01</date></span>
      </div>
    </a>
  </div>
  <div class="item">
    <a class="movie-box" href="https://www.javbus.com/ABC-002">
      <div class="photo-info">
        <span>title<br><div class="item-tag"></div>
        <date>ABC-002</date> / <date>2024-01-15</date></span>
      </div>
    </a>
  </div>
</div>
<ul class="pagination"><li><a id="next" href="/star/2xi/2">下一頁</a></li></ul>
"""

ACTOR_MOVIES_P2 = """
<div id="waterfall">
  <div class="item">
    <a class="movie-box" href="https://www.javbus.com/ABC-003">
      <div class="photo-info">
        <span>title<br><div class="item-tag"></div>
        <date>ABC-003</date> / <date>2023-12-01</date></span>
      </div>
    </a>
  </div>
</div>
"""


def _build_source(
    tmp_path: Path,
    handler,
    *,
    language: str = "auto",
) -> JavBusMetadataSource:
    source = JavBusMetadataSource(
        data_dir=tmp_path / "data",
        timeout_seconds=5,
        i18n=I18N,
        language=language,
    )
    source.client.close()
    source.client = httpx.Client(
        transport=httpx.MockTransport(handler), follow_redirects=True
    )
    return source


def _ok_handler(request: httpx.Request) -> httpx.Response:
    if request.url.path == COVER_PATH:
        return httpx.Response(200, content=b"cover-bytes")
    if request.url.path == "/SSIS-001":
        return httpx.Response(200, text=FIXTURE)
    if request.url.host == "pics.dmm.co.jp":
        return httpx.Response(200, content=b"plot-bytes")
    return httpx.Response(404)


def test_parse_movie_page_maps_fields() -> None:
    parsed = parse_movie_page(FIXTURE, I18N)
    assert parsed is not None
    assert parsed.movie_number == "SSIS-001"
    assert parsed.title == EXPECTED_TITLE
    assert parsed.release_date == date(2021, 2, 18)
    assert parsed.duration_minutes == 150
    assert parsed.maker_name == "エスワン ナンバーワンスタイル"
    assert parsed.director_name == "苺原"
    assert parsed.series_name is None
    assert parsed.actors == ("葵つかさ", "乙白さやか")
    assert parsed.tags == (
        "多P",
        "美少女",
        "乳房",
        "薄馬賽克",
        "高畫質",
        "出軌",
        "戲劇",
        "DMM獨家",
    )
    assert parsed.cover_href == COVER_PATH
    assert len(parsed.plot_hrefs) == 10


def test_parse_movie_page_maps_english_fields() -> None:
    parsed = parse_movie_page(FIXTURE_EN, I18N, "en")
    assert parsed is not None
    assert parsed.movie_number == "SSIS-001"
    # 英文模式只去掉番号前缀，标题和附加的日文演员名原样保留。
    assert parsed.title == EXPECTED_TITLE_EN
    assert parsed.release_date == date(2021, 2, 18)
    assert parsed.duration_minutes == 150
    assert parsed.maker_name == "S1 NO.1 STYLE"
    assert parsed.director_name == "苺原"
    assert parsed.series_name == "Sample Series"
    assert parsed.actors == ("Aoi Tsukasa", "Otosiro sayaka")
    assert parsed.tags == (
        "Threesome / Foursome",
        "Beautiful Girl",
        "Beautiful Tits",
    )
    assert parsed.cover_href == COVER_PATH


def test_parse_movie_page_keeps_english_title_verbatim() -> None:
    english_title = (
        "Water Saki Laura serves it; super latest; "
        "the Massage Parlor which is addicted"
    )
    html = FIXTURE_EN.replace(EXPECTED_TITLE_EN, english_title)

    parsed = parse_movie_page(html, I18N, "en")

    assert parsed is not None
    assert parsed.title == english_title


def test_parse_movie_page_requires_date_and_duration() -> None:
    with pytest.raises(JavBusPageError):
        parse_movie_page(FIXTURE.replace("150分鐘", "未知"), I18N)


def test_parse_actor_search_page() -> None:
    actors = parse_actor_search_page(ACTOR_SEARCH_HTML)

    assert [(actor.star_id, actor.name) for actor in actors] == [
        ("2xi", "葵つかさ")
    ]
    assert parse_actor_search_page("<h4>沒有您要的結果！</h4>") == ()


def test_parse_actor_movie_page() -> None:
    page = parse_actor_movie_page(ACTOR_MOVIES_P1)

    assert [movie.movie_number for movie in page.movies] == ["ABC-001", "ABC-002"]
    assert [movie.release_date for movie in page.movies] == [
        date(2024, 2, 1),
        date(2024, 1, 15),
    ]
    assert page.has_next is True
    assert parse_actor_movie_page(ACTOR_MOVIES_P2).has_next is False


def test_source_resolves_actor_and_reads_actor_movies(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/searchstar/"):
            return httpx.Response(200, text=ACTOR_SEARCH_HTML)
        if request.url.path == "/star/2xi":
            assert "existmag=all" in request.headers["cookie"]
            return httpx.Response(200, text=ACTOR_MOVIES_P1)
        return httpx.Response(404)

    source = _build_source(tmp_path, handler)
    assert source.find_actors(
        name="葵つかさ", alias_names=["葵司"]
    ) == ("2xi",)
    page = source.get_actor_movies(star_id="2xi", page=1)
    assert page is not None
    assert page.movies[0].movie_number == "ABC-001"
    assert page.has_next is True


def test_source_keeps_every_star_page_with_same_name(tmp_path: Path) -> None:
    search_html = """
<div id="waterfall">
  <div class="item">
    <a class="avatar-box text-center" href="https://www.javbus.com/star/2xi">
      <img src="/pics/actress/2xi_a.jpg" title="葵つかさ">
      <span class="mleft">葵つかさ<button>有碼</button></span>
    </a>
  </div>
  <div class="item">
    <a class="avatar-box text-center" href="https://www.javbus.com/star/9kd">
      <img src="/pics/actress/9kd_a.jpg" title="葵つかさ">
      <span class="mleft">葵つかさ<button>有碼</button></span>
    </a>
  </div>
  <div class="item">
    <a class="avatar-box text-center" href="https://www.javbus.com/star/7zz">
      <img src="/pics/actress/7zz_a.jpg" title="同名不同后缀">
      <span class="mleft">同名不同后缀さん<button>無碼</button></span>
    </a>
  </div>
</div>
"""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/searchstar/"):
            return httpx.Response(200, text=search_html)
        return httpx.Response(404)

    source = _build_source(tmp_path, handler)

    assert source.find_actors(
        name="葵つかさ", alias_names=[]
    ) == ("2xi", "9kd")


def test_find_actors_uses_english_search_for_ascii_name(
    tmp_path: Path,
) -> None:
    paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        if request.url.path.startswith("/en/searchstar/"):
            return httpx.Response(200, text=ACTOR_SEARCH_HTML_EN)
        return httpx.Response(404)

    source = _build_source(tmp_path, handler)

    assert source.find_actors(
        name="Aoi Tsukasa", alias_names=[]
    ) == ("2xi",)
    assert paths == ["/en/searchstar/Aoi+Tsukasa"]


def test_parse_actor_movie_page_keeps_movies_with_invalid_date() -> None:
    html = """
<div id="waterfall">
  <div class="item">
    <a class="movie-box" href="https://www.javbus.com/ABC-001">
      <date>ABC-001</date> / <date>0000-00-00</date>
    </a>
  </div>
</div>
"""
    page = parse_actor_movie_page(html)

    assert [movie.movie_number for movie in page.movies] == ["ABC-001"]
    assert page.movies[0].release_date is None


def test_parse_actor_movie_page_strips_release_date_suffix() -> None:
    html = """
<div id="waterfall">
  <div class="item">
    <a class="movie-box" href="https://www.javbus.com/START-649_2026-10-13">
      <date>START-649</date> / <date>2026-10-13</date>
    </a>
  </div>
</div>
"""
    page = parse_actor_movie_page(html)

    assert [movie.movie_number for movie in page.movies] == ["START-649"]
    assert page.movies[0].release_date == date(2026, 10, 13)


def test_parse_movie_page_rejects_invalid_release_date() -> None:
    with pytest.raises(JavBusPageError):
        parse_movie_page(FIXTURE.replace("2021-02-18", "0000-00-00"), I18N)


def test_fetch_movie_delivers_metadata_and_images(tmp_path: Path) -> None:
    source = _build_source(tmp_path, _ok_handler)
    metadata = source.fetch_movie("ssis-001")
    assert metadata is not None
    assert metadata.movie_number == "SSIS-001"
    assert metadata.title == EXPECTED_TITLE
    assert metadata.duration_minutes == 150
    assert metadata.maker_name == "エスワン ナンバーワンスタイル"
    assert [actor.name for actor in metadata.actors] == ["葵つかさ", "乙白さやか"]
    assert metadata.source_url == "https://www.javbus.com/SSIS-001"

    cover = Path(metadata.cover_image_path)
    assert cover.is_file()
    assert cover.read_bytes() == b"cover-bytes"
    assert len(metadata.plot_image_paths) == 10
    plot_paths = [Path(path) for path in metadata.plot_image_paths]
    assert all(path.is_file() for path in plot_paths)
    assert {path.parent for path in plot_paths} == {cover.parent}
    assert cover.parent.parent.name == "metadata-tmp"


def test_fetch_movie_uses_english_page(tmp_path: Path) -> None:
    paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        if request.url.path == COVER_PATH:
            return httpx.Response(200, content=b"cover-bytes")
        if request.url.path == "/en/SSIS-001":
            return httpx.Response(200, text=FIXTURE_EN)
        return httpx.Response(404)

    source = _build_source(tmp_path, handler, language="en")
    metadata = source.fetch_movie("ssis-001")

    assert metadata is not None
    assert "/en/SSIS-001" in paths
    assert metadata.title == EXPECTED_TITLE_EN
    assert metadata.maker_name == "S1 NO.1 STYLE"
    assert metadata.series_name == "Sample Series"
    assert [actor.name for actor in metadata.actors] == [
        "Aoi Tsukasa",
        "Otosiro sayaka",
    ]
    assert metadata.tags == [
        "Threesome / Foursome",
        "Beautiful Girl",
        "Beautiful Tits",
    ]
    assert metadata.source_url == "https://www.javbus.com/en/SSIS-001"


def test_fetch_movie_auto_follows_host_language(
    tmp_path: Path, set_language
) -> None:
    set_language("en")
    paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        if request.url.path == COVER_PATH:
            return httpx.Response(200, content=b"cover-bytes")
        if request.url.path == "/en/SSIS-001":
            return httpx.Response(200, text=FIXTURE_EN)
        return httpx.Response(404)

    source = _build_source(tmp_path, handler)
    metadata = source.fetch_movie("SSIS-001")

    assert metadata is not None
    assert "/en/SSIS-001" in paths
    assert metadata.source_url == "https://www.javbus.com/en/SSIS-001"


def test_fetch_movie_returns_none_for_missing_movie(tmp_path: Path) -> None:
    source = _build_source(tmp_path, lambda request: httpx.Response(404))
    assert source.fetch_movie("ABCD-999") is None
    assert not (tmp_path / "data" / "metadata-tmp").exists()


def test_fetch_movie_returns_none_when_page_number_differs(tmp_path: Path) -> None:
    source = _build_source(tmp_path, lambda request: httpx.Response(200, text=FIXTURE))
    assert source.fetch_movie("ABCD-999") is None
    assert not (tmp_path / "data" / "metadata-tmp").exists()


def test_fetch_movie_raises_on_driver_verify(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"location": "/doc/driver-verify"})

    source = _build_source(tmp_path, handler)
    with pytest.raises(JavBusPageError):
        source.fetch_movie("SSIS-001")


def test_fetch_movie_cleans_up_delivery_when_cover_fails(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == COVER_PATH:
            return httpx.Response(500)
        return httpx.Response(200, text=FIXTURE)

    source = _build_source(tmp_path, handler)
    with pytest.raises(httpx.HTTPStatusError):
        source.fetch_movie("SSIS-001")
    delivery_root = tmp_path / "data" / "metadata-tmp"
    assert not delivery_root.exists() or not list(delivery_root.iterdir())


def _prestige_html(*plot_urls: str) -> str:
    samples = "".join(
        f'<a class="sample-box" href="{url}">'
        '<div class="photo-frame"><img src="/pics/sample/8bmq_1.jpg"></div></a>'
        for url in plot_urls
    )
    return f"""
<h3>ABW-073 测试影片</h3>
<a class="bigImage" href="/pics/cover/8bmq_b.jpg"><img src="/pics/cover/8bmq_b.jpg"></a>
<p><span class="header">識別碼:</span> ABW-073</p>
<p><span class="header">發行日期:</span> 2021-04-02</p>
<p><span class="header">長度:</span> 145分鐘</p>
<div id="sample-waterfall">{samples}</div>
"""


def test_fetch_movie_rewrites_prestige_plot_url_on_failure(tmp_path: Path) -> None:
    html = _prestige_html(
        "https://www.prestige-av.com/images/corner/goods/prestige/abw/073/cap_e_0_abw-073.jpg",
        "http://prestige-av.com/images/corner/goods/prestige/abw/073/cap_e_1_abw-073.jpg",
        "https://www.prestige-av.com/images/other/ignored.jpg",
    )
    requested_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        requested_urls.append(url)
        if request.url.path == "/ABW-073":
            return httpx.Response(200, text=html)
        if request.url.path == "/pics/cover/8bmq_b.jpg":
            return httpx.Response(200, content=b"cover-bytes")
        if request.url.host == "image.mgstage.com":
            return httpx.Response(200, content=b"mgs-plot-bytes")
        return httpx.Response(404)

    source = _build_source(tmp_path, handler)
    metadata = source.fetch_movie("abw-073")

    assert metadata is not None
    assert len(metadata.plot_image_paths) == 2
    assert [Path(p).read_bytes() for p in metadata.plot_image_paths] == [
        b"mgs-plot-bytes",
        b"mgs-plot-bytes",
    ]
    assert requested_urls == [
        "https://www.javbus.com/ABW-073",
        "https://www.javbus.com/pics/cover/8bmq_b.jpg",
        "https://www.prestige-av.com/images/corner/goods/prestige/abw/073/cap_e_0_abw-073.jpg",
        "https://image.mgstage.com/images/prestige/abw/073/cap_e_0_abw-073.jpg",
        "http://prestige-av.com/images/corner/goods/prestige/abw/073/cap_e_1_abw-073.jpg",
        "https://image.mgstage.com/images/prestige/abw/073/cap_e_1_abw-073.jpg",
        "https://www.prestige-av.com/images/other/ignored.jpg",
    ]


def test_fetch_movie_keeps_original_prestige_plot_when_reachable(
    tmp_path: Path,
) -> None:
    html = _prestige_html(
        "https://www.prestige-av.com/images/corner/goods/prestige/abw/073/cap_e_0_abw-073.jpg",
    )
    hosts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        hosts.append(request.url.host)
        if request.url.path == "/ABW-073":
            return httpx.Response(200, text=html)
        if request.url.path == "/pics/cover/8bmq_b.jpg":
            return httpx.Response(200, content=b"cover-bytes")
        if request.url.host == "www.prestige-av.com":
            return httpx.Response(200, content=b"origin-plot-bytes")
        return httpx.Response(404)

    source = _build_source(tmp_path, handler)
    metadata = source.fetch_movie("ABW-073")

    assert metadata is not None
    assert len(metadata.plot_image_paths) == 1
    assert Path(metadata.plot_image_paths[0]).read_bytes() == b"origin-plot-bytes"
    assert "image.mgstage.com" not in hosts


def test_fetch_movie_skips_plot_when_prestige_fallback_also_fails(
    tmp_path: Path,
) -> None:
    html = _prestige_html(
        "https://www.prestige-av.com/images/corner/goods/prestige/hrv/040/cap_e_0_hrv-040.jpg",
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/ABW-073":
            return httpx.Response(200, text=html)
        if request.url.path == "/pics/cover/8bmq_b.jpg":
            return httpx.Response(200, content=b"cover-bytes")
        if request.url.host == "image.mgstage.com":
            return httpx.Response(403)
        return httpx.Response(404)

    source = _build_source(tmp_path, handler)
    metadata = source.fetch_movie("ABW-073")

    assert metadata is not None
    assert metadata.plot_image_paths == []
    cover_dir = Path(metadata.cover_image_path).parent
    assert [p.name for p in cover_dir.iterdir()] == ["cover.jpg"]


def test_fetch_metadata_returns_draft_without_downloading_images(
    tmp_path: Path,
) -> None:
    requested_paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested_paths.append(request.url.path)
        if request.url.path == "/SSIS-001":
            return httpx.Response(200, text=FIXTURE)
        return httpx.Response(404)

    source = _build_source(tmp_path, handler)
    draft = source.fetch_metadata("ssis-001")

    assert isinstance(draft, PluginMovieMetadataDraft)
    assert draft.movie_number == "SSIS-001"
    assert draft.title == EXPECTED_TITLE
    assert draft.release_date == date(2021, 2, 18)
    assert draft.duration_minutes == 150
    assert draft.summary == ""
    assert draft.maker_name == "エスワン ナンバーワンスタイル"
    assert draft.director_name == "苺原"
    assert draft.series_name is None
    assert [actor.name for actor in draft.actors] == ["葵つかさ", "乙白さやか"]
    assert draft.cover_image == PluginImageRef(
        url=f"https://www.javbus.com{COVER_PATH}",
        referer="https://www.javbus.com/SSIS-001",
    )
    assert len(draft.plot_images) == 10
    assert all(
        ref.referer == "https://www.javbus.com/SSIS-001"
        and ref.hint == "plot:SSIS-001"
        for ref in draft.plot_images
    )
    assert draft.source_url == "https://www.javbus.com/SSIS-001"
    assert requested_paths == ["/SSIS-001"]
    assert not (tmp_path / "data").exists()


def test_fetch_metadata_returns_none_and_raises_on_verification(
    tmp_path: Path,
) -> None:
    not_found_source = _build_source(tmp_path, lambda _req: httpx.Response(404))
    assert not_found_source.fetch_metadata("ABCD-999") is None

    verify_source = _build_source(
        tmp_path,
        lambda _req: httpx.Response(
            302, headers={"location": "/doc/driver-verify"}
        ),
    )
    with pytest.raises(JavBusPageError):
        verify_source.fetch_metadata("SSIS-001")


def test_download_image_writes_cover_and_forwards_referer(
    tmp_path: Path,
) -> None:
    captured_referers: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured_referers.append(request.headers.get("referer"))
        if request.url.path == COVER_PATH:
            return httpx.Response(200, content=b"cover-bytes")
        return httpx.Response(404)

    source = _build_source(tmp_path, handler)
    target = tmp_path / "nested" / "cover.jpg"
    ref = PluginImageRef(
        url=f"https://www.javbus.com{COVER_PATH}",
        referer="https://www.javbus.com/SSIS-001",
    )

    written = source.download_image(ref, target)

    assert written == target
    assert target.read_bytes() == b"cover-bytes"
    assert captured_referers == ["https://www.javbus.com/SSIS-001"]


def test_download_image_falls_back_prestige_plot_url_via_hint(
    tmp_path: Path,
) -> None:
    requested_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested_urls.append(str(request.url))
        if request.url.host == "image.mgstage.com":
            return httpx.Response(200, content=b"mgs-plot-bytes")
        return httpx.Response(404)

    source = _build_source(tmp_path, handler)
    target = tmp_path / "nested" / "plot-01.jpg"
    ref = PluginImageRef(
        url="https://www.prestige-av.com/images/corner/goods/prestige/abw/073/cap_e_0_abw-073.jpg",
        referer="https://www.javbus.com/ABW-073",
        hint="plot:ABW-073",
    )

    written = source.download_image(ref, target)

    assert written == target
    assert target.read_bytes() == b"mgs-plot-bytes"
    assert requested_urls == [
        "https://www.prestige-av.com/images/corner/goods/prestige/abw/073/cap_e_0_abw-073.jpg",
        "https://image.mgstage.com/images/prestige/abw/073/cap_e_0_abw-073.jpg",
    ]


def test_download_image_raises_when_prestige_plot_fallback_also_fails(
    tmp_path: Path,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "image.mgstage.com":
            return httpx.Response(403)
        return httpx.Response(404)

    source = _build_source(tmp_path, handler)
    target = tmp_path / "nested" / "plot-01.jpg"
    ref = PluginImageRef(
        url="https://www.prestige-av.com/images/corner/goods/prestige/hrv/040/cap_e_0_hrv-040.jpg",
        referer="https://www.javbus.com/ABW-073",
        hint="plot:ABW-073",
    )

    with pytest.raises(httpx.HTTPStatusError):
        source.download_image(ref, target)
    assert not target.exists()


def test_download_image_falls_back_dmm_padded_plot_and_reuses_unpadded_dir(
    tmp_path: Path,
) -> None:
    requested_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        requested_urls.append(url)
        if request.url.path in {
            "/digital/video/118abp00581/118abp00581jp-1.jpg",
            "/digital/video/118abp00581/118abp00581jp-2.jpg",
            "/digital/video/118bgn00039/118bgn00039jp-1.jpg",
        }:
            return httpx.Response(
                302,
                headers={
                    "Location": "https://pics.dmm.com/mono/movie/n/now_printing/now_printing.jpg"
                },
            )
        if request.url.host == "pics.dmm.com":
            return httpx.Response(200, content=b"placeholder")
        if request.url.path in {
            "/digital/video/118abp581/118abp581jp-1.jpg",
            "/digital/video/118abp581/118abp581jp-2.jpg",
            "/digital/video/118bgn039/118bgn039jp-1.jpg",
        }:
            return httpx.Response(200, content=b"real-dmm-plot")
        return httpx.Response(404)

    source = _build_source(tmp_path, handler)
    plot1 = source.download_image(
        PluginImageRef(
            url="https://pics.dmm.co.jp/digital/video/118abp00581/118abp00581jp-1.jpg",
            referer="https://www.javbus.com/ABP-581",
            hint="plot:ABP-581",
        ),
        tmp_path / "plot-01.jpg",
    )
    plot2 = source.download_image(
        PluginImageRef(
            url="https://pics.dmm.co.jp/digital/video/118abp00581/118abp00581jp-2.jpg",
            referer="https://www.javbus.com/ABP-581",
            hint="plot:ABP-581",
        ),
        tmp_path / "plot-02.jpg",
    )
    bgn_plot = source.download_image(
        PluginImageRef(
            url="https://pics.dmm.co.jp/digital/video/118bgn00039/118bgn00039jp-1.jpg",
            referer="https://www.javbus.com/BGN-039",
            hint="plot:BGN-039",
        ),
        tmp_path / "bgn-01.jpg",
    )

    assert plot1.read_bytes() == b"real-dmm-plot"
    assert plot2.read_bytes() == b"real-dmm-plot"
    assert bgn_plot.read_bytes() == b"real-dmm-plot"
    assert requested_urls == [
        "https://pics.dmm.co.jp/digital/video/118abp00581/118abp00581jp-1.jpg",
        "https://pics.dmm.com/mono/movie/n/now_printing/now_printing.jpg",
        "https://pics.dmm.co.jp/digital/video/118abp581/118abp581jp-1.jpg",
        "https://pics.dmm.co.jp/digital/video/118abp581/118abp581jp-2.jpg",
        "https://pics.dmm.co.jp/digital/video/118bgn00039/118bgn00039jp-1.jpg",
        "https://pics.dmm.com/mono/movie/n/now_printing/now_printing.jpg",
        "https://pics.dmm.co.jp/digital/video/118bgn039/118bgn039jp-1.jpg",
    ]


def test_download_image_raises_when_dmm_plot_and_fallback_are_placeholders(
    tmp_path: Path,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "pics.dmm.co.jp":
            return httpx.Response(
                302,
                headers={
                    "Location": "https://pics.dmm.com/mono/movie/n/now_printing/now_printing.jpg"
                },
            )
        return httpx.Response(200, content=b"placeholder")

    source = _build_source(tmp_path, handler)
    target = tmp_path / "nested" / "plot-01.jpg"
    ref = PluginImageRef(
        url="https://pics.dmm.co.jp/digital/video/118abp00581/118abp00581jp-1.jpg",
        referer="https://www.javbus.com/ABP-581",
        hint="plot:ABP-581",
    )

    with pytest.raises(JavBusPageError, match="placeholder"):
        source.download_image(ref, target)
    assert not target.exists()


def test_download_image_keeps_original_dmm_plot_when_reachable(
    tmp_path: Path,
) -> None:
    requested_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested_urls.append(str(request.url))
        return httpx.Response(200, content=b"origin-dmm-plot")

    source = _build_source(tmp_path, handler)
    target = tmp_path / "plot-01.jpg"
    written = source.download_image(
        PluginImageRef(
            url="https://pics.dmm.co.jp/digital/video/ssis00001/ssis00001jp-1.jpg",
            referer="https://www.javbus.com/SSIS-001",
            hint="plot:SSIS-001",
        ),
        target,
    )

    assert written.read_bytes() == b"origin-dmm-plot"
    assert requested_urls == [
        "https://pics.dmm.co.jp/digital/video/ssis00001/ssis00001jp-1.jpg"
    ]
