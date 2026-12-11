from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import httpx
import pytest
from src.plugins import (
    PluginActorMovieQuery,
    PluginActorRef,
    PluginImageRef,
    PluginMovieMetadataDraft,
)
from src.plugins.i18n import PluginI18n

from sakuramedia_avmoo_metadata.source import (
    AvmooError,
    AvmooMetadataSource,
    parse_movie,
    same_number,
)

from .helpers import FakeI18n

MOVIE = {
    "movieId": "nwxgvge",
    "movieDmmId": "ssis00001",
    "movieFanHao": "SSIS-001",
    "title_ja": "テストタイトル",
    "title": "テストタイトル",
    "title_cn": "中文标题",
    "title_en": "English Title",
    "releaseDate": "2021-02-18",
    "length": 147,
    "posterLarge": "https://jp.netcdn.space/digital/video/ssis00001/ssis00001pl.jpg",
    "sampleLarge": [
        "https://jp.netcdn.space/digital/video/ssis00001/ssis00001jp-1.jpg",
        "https://jp.netcdn.space/digital/video/ssis00001/ssis00001jp-2.jpg",
    ],
    "studio": {
        "studioName_ja": "エスワン",
        "studioName_cn": "中文片商",
        "studioName_en": "English Studio",
    },
    "director": {
        "directorName_ja": "監督",
        "directorName_cn": "中文导演",
        "directorName_en": "English Director",
    },
    "series": {
        "seriesName_ja": "シリーズ",
        "seriesName_cn": "中文系列",
        "seriesName_en": "English Series",
    },
    "star": [
        {
            "starId": "pkeyelk",
            "starName_ja": "葵つかさ",
            "starName_en": "Tsukasa Aoi",
        },
        {
            "starId": "kjeyvvn",
            "starName_ja": "乙白さやか",
        },
    ],
    "genre": [
        {
            "genreName_ja": "ドラマ",
            "genreName": "ドラマ",
            "genreName_cn": "剧情",
            "genreName_en": "Drama",
        },
        {
            "genreName_ja": "3P・4P",
            "genreName": "3P・4P",
            "genreName_cn": "多P",
            "genreName_en": "Threesome",
        },
    ],
}


def _source(
    tmp_path: Path,
    handler,
    *,
    language: str = "auto",
    i18n: FakeI18n | None = None,
) -> AvmooMetadataSource:
    return AvmooMetadataSource(
        data_dir=tmp_path / "data",
        timeout_seconds=5,
        i18n=i18n or FakeI18n(),
        language=language,
        client=httpx.Client(
            transport=httpx.MockTransport(handler), follow_redirects=True
        ),
        today=lambda: date(2026, 11, 15),
    )


def test_number_matching_is_exact() -> None:
    assert same_number("SSIS-001", "ssis-001")
    assert not same_number("SSIS-001", "SSIS1")
    assert not same_number("SSIS-001", "SSIS-001-C")


def test_parse_movie_maps_fields() -> None:
    parsed = parse_movie(MOVIE, "SSIS-001", FakeI18n())
    assert parsed.movie_number == "SSIS-001"
    assert parsed.title == "中文标题"
    assert parsed.release_date == date(2021, 2, 18)
    assert parsed.duration_minutes == 147
    assert parsed.maker_name == "中文片商"
    assert parsed.director_name == "中文导演"
    assert parsed.series_name == "中文系列"
    assert parsed.actors == (
        ("葵つかさ", ("Tsukasa Aoi",)),
        ("乙白さやか", ()),
    )
    assert parsed.tags == ("剧情", "多P")
    assert len(parsed.plot_urls) == 2
    assert parsed.source_url == "https://avmoo.shop/cn/movies/nwxgvge"


def test_parse_movie_falls_back_to_japanese_when_chinese_missing() -> None:
    item = {
        **MOVIE,
        "title_cn": "",
        "genre": [{"genreName_ja": "ドラマ", "genreName": ""}],
    }
    parsed = parse_movie(item, "SSIS-001", FakeI18n())

    assert parsed.title == "テストタイトル"
    assert parsed.tags == ("ドラマ",)


def test_parse_movie_uses_english_variants() -> None:
    parsed = parse_movie(MOVIE, "SSIS-001", FakeI18n(locale="en"), language="en")

    assert parsed.title == "English Title"
    assert parsed.maker_name == "English Studio"
    assert parsed.director_name == "English Director"
    assert parsed.series_name == "English Series"
    assert parsed.actors == (
        ("Tsukasa Aoi", ("葵つかさ",)),
        ("乙白さやか", ()),
    )
    assert parsed.tags == ("Drama", "Threesome")
    assert parsed.source_url == "https://avmoo.shop/en/movies/nwxgvge"


def test_parse_movie_uses_japanese_variants() -> None:
    parsed = parse_movie(MOVIE, "SSIS-001", FakeI18n(), language="ja")

    assert parsed.title == "テストタイトル"
    assert parsed.maker_name == "エスワン"
    assert parsed.director_name == "監督"
    assert parsed.series_name == "シリーズ"
    assert parsed.actors == (
        ("葵つかさ", ("Tsukasa Aoi",)),
        ("乙白さやか", ()),
    )
    assert parsed.tags == ("ドラマ", "3P・4P")
    assert parsed.source_url == "https://avmoo.shop/ja/movies/nwxgvge"


def test_parse_movie_english_falls_back_to_japanese_when_missing() -> None:
    item = {
        **MOVIE,
        "title_en": "",
        "studio": {"studioName_ja": "エスワン"},
        "genre": [{"genreName_ja": "ドラマ", "genreName_en": ""}],
    }
    parsed = parse_movie(item, "SSIS-001", FakeI18n(locale="en"), language="en")

    assert parsed.title == "テストタイトル"
    assert parsed.maker_name == "エスワン"
    assert parsed.tags == ("ドラマ",)


def test_fetch_movie_delivers_images(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/jav/data/api/search"):
            body = json.loads(request.content)
            assert body[0]["search"] == "SSIS-001"
            assert body[0]["lang"] == "cn"
            return httpx.Response(200, json={"code": 200, "data": [MOVIE]})
        if request.url.path.endswith("/jav/data/api/getMovie"):
            assert json.loads(request.content)[1] == "cn"
            return httpx.Response(200, json={"code": 200, "data": MOVIE})
        if request.url.host == "jp.netcdn.space":
            return httpx.Response(200, content=b"image-bytes")
        return httpx.Response(404)

    metadata = _source(tmp_path, handler).fetch_movie("SSIS-001")
    assert metadata is not None
    assert metadata.movie_number == "SSIS-001"
    assert metadata.actors[0].name == "葵つかさ"
    assert metadata.actors[0].alias_names == ["Tsukasa Aoi"]
    assert metadata.actors[0].gender == 1
    assert metadata.tags == ["剧情", "多P"]
    assert Path(metadata.cover_image_path).read_bytes() == b"image-bytes"
    assert len(metadata.plot_image_paths) == 2


def _movie_handler(item=None):
    payload = MOVIE if item is None else item

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/jav/data/api/search"):
            return httpx.Response(200, json={"code": 200, "data": [payload]})
        if request.url.path.endswith("/jav/data/api/getMovie"):
            return httpx.Response(200, json={"code": 200, "data": payload})
        if request.url.host == "jp.netcdn.space":
            return httpx.Response(200, content=b"image-bytes")
        return httpx.Response(404)

    return handler


def test_fetch_movie_uses_configured_language(tmp_path: Path) -> None:
    metadata = _source(
        tmp_path, _movie_handler(), language="en"
    ).fetch_movie("SSIS-001")

    assert metadata is not None
    assert metadata.title == "English Title"
    assert metadata.maker_name == "English Studio"
    assert metadata.tags == ["Drama", "Threesome"]
    assert metadata.actors[0].name == "Tsukasa Aoi"
    assert metadata.source_url == "https://avmoo.shop/en/movies/nwxgvge"


def test_fetch_movie_auto_follows_host_locale(tmp_path: Path) -> None:
    metadata = _source(
        tmp_path,
        _movie_handler(),
        i18n=FakeI18n(locale="en"),
    ).fetch_movie("SSIS-001")

    assert metadata is not None
    assert metadata.title == "English Title"


def test_fetch_movie_auto_defaults_to_chinese_for_unknown_locale(
    tmp_path: Path,
) -> None:
    metadata = _source(
        tmp_path,
        _movie_handler(),
        i18n=FakeI18n(locale="fr"),
    ).fetch_movie("SSIS-001")

    assert metadata is not None
    assert metadata.title == "中文标题"


def test_fetch_movie_auto_reads_host_language_context(
    tmp_path: Path, set_language
) -> None:
    set_language("en-US")
    metadata = _source(
        tmp_path,
        _movie_handler(),
        i18n=PluginI18n("sakuramedia_avmoo_metadata", Path(__file__).parents[1]),
    ).fetch_movie("SSIS-001")

    assert metadata is not None
    assert metadata.title == "English Title"


def test_fetch_movie_returns_none_for_unknown_number(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"code": 200, "data": []})

    assert _source(tmp_path, handler).fetch_movie("NOPE-999") is None


def test_fetch_movie_does_not_accept_number_variants(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"code": 200, "data": [MOVIE]})

    source = _source(tmp_path, handler)
    assert source.fetch_movie("SSIS1") is None
    assert source.fetch_movie("SSIS-001-C") is None


def test_fetch_movie_raises_when_duration_missing(tmp_path: Path) -> None:
    item = {**MOVIE, "length": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/jav/data/api/search"):
            return httpx.Response(200, json={"code": 200, "data": [MOVIE]})
        if request.url.path.endswith("/jav/data/api/getMovie"):
            return httpx.Response(200, json={"code": 200, "data": item})
        return httpx.Response(404)

    with pytest.raises(AvmooError):
        _source(tmp_path, handler).fetch_movie("SSIS-001")


def test_fetch_metadata_returns_draft_without_downloading_images(
    tmp_path: Path,
) -> None:
    image_requests: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/jav/data/api/search"):
            return httpx.Response(200, json={"code": 200, "data": [MOVIE]})
        if request.url.path.endswith("/jav/data/api/getMovie"):
            return httpx.Response(200, json={"code": 200, "data": MOVIE})
        if request.url.host == "jp.netcdn.space":
            image_requests.append(str(request.url))
            return httpx.Response(200, content=b"image-bytes")
        return httpx.Response(404)

    draft = _source(tmp_path, handler).fetch_metadata("SSIS-001")

    assert isinstance(draft, PluginMovieMetadataDraft)
    assert draft.movie_number == "SSIS-001"
    assert draft.title == "中文标题"
    assert draft.release_date == date(2021, 2, 18)
    assert draft.duration_minutes == 147
    assert draft.summary == ""
    assert draft.maker_name == "中文片商"
    assert draft.director_name == "中文导演"
    assert draft.series_name == "中文系列"
    assert [actor.name for actor in draft.actors] == ["葵つかさ", "乙白さやか"]
    assert draft.actors[0].alias_names == ["Tsukasa Aoi"]
    assert draft.actors[0].gender == 1
    assert draft.tags == ["剧情", "多P"]
    assert draft.cover_image == PluginImageRef(
        url="https://jp.netcdn.space/digital/video/ssis00001/ssis00001pl.jpg",
        referer="https://avmoo.shop/",
    )
    assert draft.plot_images == [
        PluginImageRef(
            url="https://jp.netcdn.space/digital/video/ssis00001/ssis00001jp-1.jpg",
            referer="https://avmoo.shop/",
        ),
        PluginImageRef(
            url="https://jp.netcdn.space/digital/video/ssis00001/ssis00001jp-2.jpg",
            referer="https://avmoo.shop/",
        ),
    ]
    assert draft.source_url == "https://avmoo.shop/cn/movies/nwxgvge"
    assert draft.source_id == "nwxgvge"
    assert image_requests == []
    assert not (tmp_path / "data").exists()


def test_fetch_metadata_returns_none_for_unknown_number(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"code": 200, "data": []})

    assert _source(tmp_path, handler).fetch_metadata("NOPE-999") is None


def test_fetch_metadata_raises_on_request_failure(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503)

    with pytest.raises(AvmooError):
        _source(tmp_path, handler).fetch_metadata("SSIS-001")


def test_fetch_metadata_raises_on_network_error(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    with pytest.raises(AvmooError):
        _source(tmp_path, handler).fetch_metadata("SSIS-001")


def test_download_image_writes_target_and_forwards_referer(
    tmp_path: Path,
) -> None:
    captured_referers: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured_referers.append(request.headers.get("referer"))
        return httpx.Response(200, content=b"cover-bytes")

    source = _source(tmp_path, handler)
    target = tmp_path / "nested" / "dir" / "cover.jpg"
    ref = PluginImageRef(
        url="https://jp.netcdn.space/digital/video/ssis00001/ssis00001pl.jpg",
        referer="https://avmoo.shop/cn/movies/nwxgvge",
    )

    written = source.download_image(ref, target)

    assert written == target
    assert target.read_bytes() == b"cover-bytes"
    assert captured_referers == ["https://avmoo.shop/cn/movies/nwxgvge"]


def _actor_query(actor_id=1, cursor=None, mode="incremental"):
    return PluginActorMovieQuery(
        actor=PluginActorRef(
            actor_id=actor_id,
            name="葵つかさ",
            alias_names=["Tsukasa Aoi"],
            gender=1,
        ),
        cursor=cursor,
        mode=mode,
    )


def test_fetch_actor_movies_resolves_star_and_pages(tmp_path: Path) -> None:
    rows = [
        {"movieFanHao": "SSIS-001", "releaseDate": "2026-11-14"},
        {"movieFanHao": "SSIS-002", "releaseDate": "2026-11-13"},
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/jav/data/api/getStars"):
            body = json.loads(request.content)
            assert body[0]["lang"] == "cn"
            return httpx.Response(
                200,
                json={
                    "code": 200,
                    "data": [
                        {
                            "starId": "pkeyelk",
                            "starName_ja": "葵つかさ",
                            "starName_en": "Tsukasa Aoi",
                            "movieCount": 100,
                        }
                    ],
                },
            )
        if request.url.path.endswith("/jav/data/api/getFilterMovies"):
            assert json.loads(request.content)[2] == "cn"
            return httpx.Response(200, json={"code": 200, "data": rows})
        return httpx.Response(404)

    page = _source(tmp_path, handler).fetch_actor_movies(_actor_query())
    assert page is not None
    assert page.movie_numbers == ["SSIS-001", "SSIS-002"]
    assert page.next_cursor is None


def test_fetch_actor_movies_emits_next_cursor_for_full_page(tmp_path: Path) -> None:
    rows = [
        {"movieFanHao": f"SSIS-{index:03d}", "releaseDate": "2026-11-14"}
        for index in range(1, 61)
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/jav/data/api/getStars"):
            return httpx.Response(
                200,
                json={
                    "code": 200,
                    "data": [
                        {"starId": "pkeyelk", "starName_ja": "葵つかさ"}
                    ],
                },
            )
        return httpx.Response(200, json={"code": 200, "data": rows})

    page = _source(tmp_path, handler).fetch_actor_movies(_actor_query())
    assert page is not None
    assert page.next_cursor == "avmoo:pkeyelk:2"


def test_incremental_skips_old_movies_and_stops(tmp_path: Path) -> None:
    rows = [
        {"movieFanHao": "SSIS-001", "releaseDate": "2026-11-14"},
        {"movieFanHao": "SSIS-OLD", "releaseDate": "2020-01-01"},
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/jav/data/api/getStars"):
            return httpx.Response(
                200,
                json={
                    "code": 200,
                    "data": [
                        {"starId": "pkeyelk", "starName_ja": "葵つかさ"}
                    ],
                },
            )
        return httpx.Response(200, json={"code": 200, "data": rows})

    page = _source(tmp_path, handler).fetch_actor_movies(_actor_query())
    assert page is not None
    assert page.movie_numbers == ["SSIS-001"]
    assert page.next_cursor is None


def test_full_mode_keeps_old_movies(tmp_path: Path) -> None:
    rows = [
        {"movieFanHao": "SSIS-001", "releaseDate": "2026-11-14"},
        {"movieFanHao": "SSIS-OLD", "releaseDate": "2020-01-01"},
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/jav/data/api/getStars"):
            return httpx.Response(
                200,
                json={
                    "code": 200,
                    "data": [
                        {"starId": "pkeyelk", "starName_ja": "葵つかさ"}
                    ],
                },
            )
        return httpx.Response(200, json={"code": 200, "data": rows})

    page = _source(tmp_path, handler).fetch_actor_movies(
        _actor_query(mode="full")
    )
    assert page is not None
    assert page.movie_numbers == ["SSIS-001", "SSIS-OLD"]


def test_fetch_actor_movies_returns_none_for_unknown_actor(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"code": 200, "data": []})

    assert _source(tmp_path, handler).fetch_actor_movies(_actor_query()) is None


def test_fetch_movie_skips_now_printing_redirect_plots(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/jav/data/api/search"):
            return httpx.Response(200, json={"code": 200, "data": [MOVIE]})
        if request.url.path.endswith("/jav/data/api/getMovie"):
            return httpx.Response(200, json={"code": 200, "data": MOVIE})
        if request.url.path.endswith("ssis00001pl.jpg"):
            return httpx.Response(200, content=b"real-cover")
        if request.url.host == "jp.netcdn.space":
            return httpx.Response(
                302,
                headers={
                    "Location": "https://pics.dmm.com/mono/movie/n/now_printing/now_printing.jpg"
                },
            )
        if request.url.host == "pics.dmm.com":
            return httpx.Response(200, content=b"placeholder")
        return httpx.Response(404)

    metadata = _source(tmp_path, handler).fetch_movie("SSIS-001")
    assert metadata is not None
    assert Path(metadata.cover_image_path).read_bytes() == b"real-cover"
    assert metadata.plot_image_paths == []
    # 只保留封面文件，不残留占位剧照文件。
    assert list(Path(metadata.cover_image_path).parent.iterdir()) == [
        Path(metadata.cover_image_path)
    ]


def test_fetch_movie_raises_when_cover_redirects_to_now_printing(
    tmp_path: Path,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/jav/data/api/search"):
            return httpx.Response(200, json={"code": 200, "data": [MOVIE]})
        if request.url.path.endswith("/jav/data/api/getMovie"):
            return httpx.Response(200, json={"code": 200, "data": MOVIE})
        if request.url.path.endswith("ssis00001pl.jpg"):
            return httpx.Response(
                302,
                headers={
                    "Location": "https://pics.dmm.com/mono/movie/n/now_printing/now_printing.jpg"
                },
            )
        if request.url.host == "pics.dmm.com":
            return httpx.Response(200, content=b"placeholder")
        return httpx.Response(404)

    with pytest.raises(AvmooError):
        _source(tmp_path, handler).fetch_movie("SSIS-001")
    tmp_root = tmp_path / "data" / "metadata-tmp"
    assert not tmp_root.exists() or list(tmp_root.iterdir()) == []


def test_download_image_falls_back_dmm_padded_plot_and_reuses_unpadded_dir(
    tmp_path: Path,
) -> None:
    requested_urls: list[str] = []
    captured_referers: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested_urls.append(str(request.url))
        if request.url.host == "jp.netcdn.space":
            captured_referers.append(request.headers.get("referer"))
        if request.url.path in {
            "/digital/video/118abp00581/118abp00581jp-1.jpg",
            "/digital/video/118abp00581/118abp00581jp-2.jpg",
            "/digital/video/118abw00041/118abw00041jp-1.jpg",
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
            "/digital/video/118abw041/118abw041jp-1.jpg",
        }:
            return httpx.Response(200, content=b"real-netcdn-plot")
        return httpx.Response(404)

    source = _source(tmp_path, handler)
    plot1 = source.download_image(
        PluginImageRef(
            url="https://jp.netcdn.space/digital/video/118abp00581/118abp00581jp-1.jpg",
            referer="https://avmoo.shop/",
        ),
        tmp_path / "plot-01.jpg",
    )
    plot2 = source.download_image(
        PluginImageRef(
            url="https://jp.netcdn.space/digital/video/118abp00581/118abp00581jp-2.jpg",
            referer="https://avmoo.shop/",
        ),
        tmp_path / "plot-02.jpg",
    )
    abw_plot = source.download_image(
        PluginImageRef(
            url="https://jp.netcdn.space/digital/video/118abw00041/118abw00041jp-1.jpg",
            referer="https://avmoo.shop/",
        ),
        tmp_path / "abw-01.jpg",
    )

    assert plot1.read_bytes() == b"real-netcdn-plot"
    assert plot2.read_bytes() == b"real-netcdn-plot"
    assert abw_plot.read_bytes() == b"real-netcdn-plot"
    assert captured_referers == ["https://avmoo.shop/"] * 5
    assert requested_urls == [
        "https://jp.netcdn.space/digital/video/118abp00581/118abp00581jp-1.jpg",
        "https://pics.dmm.com/mono/movie/n/now_printing/now_printing.jpg",
        "https://jp.netcdn.space/digital/video/118abp581/118abp581jp-1.jpg",
        "https://jp.netcdn.space/digital/video/118abp581/118abp581jp-2.jpg",
        "https://jp.netcdn.space/digital/video/118abw00041/118abw00041jp-1.jpg",
        "https://pics.dmm.com/mono/movie/n/now_printing/now_printing.jpg",
        "https://jp.netcdn.space/digital/video/118abw041/118abw041jp-1.jpg",
    ]
