from __future__ import annotations

from datetime import date
from pathlib import Path

import httpx
import pytest
from src.plugins import PluginImageRef, PluginMovieMetadataDraft

from sakuramedia_jav321_metadata.source import (
    Jav321Error,
    Jav321MetadataSource,
    codes_match,
    normalize_image_url,
    parse_video_page,
)

from .helpers import FakeI18n

DMM_HTML = """<!DOCTYPE html>
<html lang="ja"><body>
<div class="row">
  <div class="col-md-7 col-md-offset-1 col-xs-12">
    <div class="panel panel-info">
      <div class="panel-heading">
        <h3>一ヶ月間の禁欲の果てに <small>ssis-001 葵つかさ 乙白さやか</small></h3>
      </div>
      <div class="panel-body">
        <div class="row">
          <div class="col-md-3">
            <img src="http://pics.dmm.co.jp/digital/video/ssis00001/ssis00001ps.jpg" />
          </div>
          <div class="col-md-9">
            <b>出演者</b>: <a href="/star/1/1">葵つかさ</a> &nbsp; <a href="/star/2/1">乙白さやか</a><br/>
            <b>メーカー</b>: <a href="/company/s1/1">エスワン ナンバーワンスタイル</a><br/>
            <b>シリーズ</b>: <a href="/series/1/1">禁欲シリーズ</a><br/>
            <b>品番</b>: ssis-001<br/>
            <b>配信開始日</b>: 2021-02-19<br/>
            <b>収録時間</b>: 147 minutes<br/>
          </div>
        </div>
        <div class="row">
          <div class="col-md-12">
            <video id="vjs_sample_player" poster="http://pics.dmm.co.jp//digital/video/ssis00001/ssis00001pl.jpg"></video>
          </div>
        </div>
        <div class="row">
          <div class="col-md-12">S1スリム美女優の豪華共演エモドラマ作！</div>
        </div>
      </div>
    </div>
  </div>
  <div class="col-md-3">
    <div><img src="http://pics.dmm.co.jp//digital/video/ssis00001/ssis00001pl.jpg" /></div>
    <div><img src="http://pics.dmm.co.jp/digital/video/ssis00001/ssis00001jp-1.jpg" /></div>
    <div><img src="http://pics.dmm.co.jp/digital/video/ssis00001/ssis00001jp-2.jpg" /></div>
  </div>
</div>
</body></html>
"""

MGS_HTML = """<!DOCTYPE html>
<html lang="ja"><body>
<div class="row">
  <div class="col-md-7">
    <div class="panel panel-info">
      <div class="panel-heading">
        <h3>【濡れ髪オイルSEX】G乳彼女 <small>mium-1412 ひな</small></h3>
      </div>
      <div class="panel-body">
        <div class="row">
          <div class="col-md-3">
            <img src="https://www.jav321.com/images/prestigepremium/300mium/1412/pf_o1_300mium-1412.jpg" />
          </div>
          <div class="col-md-9">
            <b>出演者</b>: ひな 25歳 作業員 \xa0 ひな 25歳 作業員 \xa0 れい 24歳<br/>
            <b>メーカー</b>: <a href="/company/pp/1">プレステージプレミアム</a><br/>
            <b>ジャンル</b>: <a href="/genre/1/1">ハメ撮り</a> <a href="/genre/2/1">中出し</a><br/>
            <b>品番</b>: mium-1412<br/>
            <b>配信開始日</b>: 2026-12-11<br/>
            <b>収録時間</b>: 91 minutes<br/>
          </div>
        </div>
        <div class="row"><div class="col-md-12"><video id="vjs_sample_player" poster="https://www.jav321.com/images/prestigepremium/300mium/1412/pb_e_300mium-1412.jpg"></video></div></div>
        <div class="row"><div class="col-md-12"></div></div>
      </div>
    </div>
  </div>
  <div class="col-md-3">
    <img src="https://www.jav321.com/images/prestigepremium/300mium/1412/pb_e_300mium-1412.jpg" />
    <img src="https://www.jav321.com//images/prestigepremium/300mium/1412/cap_e_0_300mium-1412.jpg" />
  </div>
</div>
</body></html>
"""

DMM_NO_DURATION_HTML = """<!DOCTYPE html>
<html lang="ja"><body>
<div class="row">
  <div class="col-md-7">
    <div class="panel panel-info">
      <div class="panel-heading"><h3>卒業旅行 <small>mida-896</small></h3></div>
      <div class="panel-body">
        <div class="row">
          <div class="col-md-3"><img src="http://pics.dmm.co.jp/digital/video/mida00896/mida00896ps.jpg" /></div>
          <div class="col-md-9">
            <b>出演者</b>: <a href="/star/1/1">美園和花</a><br/>
            <b>メーカー</b>: <a href="/company/m/1">ムーディーズ</a><br/>
            <b>品番</b>: mida-896<br/>
            <b>配信開始日</b>: 2026-12-11<br/>
          </div>
        </div>
        <div class="row"><div class="col-md-12"><video id="vjs_sample_player" poster="http://pics.dmm.co.jp//digital/video/mida00896/mida00896pl.jpg"></video></div></div>
        <div class="row"><div class="col-md-12"></div></div>
      </div>
    </div>
  </div>
  <div class="col-md-3">
    <img src="http://pics.dmm.co.jp//digital/video/mida00896/mida00896pl.jpg" />
    <img src="http://pics.dmm.co.jp/digital/video/mida00896/mida00896jp-1.jpg" />
  </div>
</div>
</body></html>
"""

TOKYOHOT_HTML = """<!DOCTYPE html>
<html lang="ja"><body>
<div class="row">
  <div class="col-md-7">
    <div class="panel panel-info">
      <div class="panel-heading"><h3>美脚美少女 <small>n1234 南條玖美</small></h3></div>
      <div class="panel-body">
        <div class="row">
          <div class="col-md-3"><img src="http://image.jav321.com/media/n1234/list_image/n1234_1280_720/820x462_default.jpg" /></div>
          <div class="col-md-9">
            <b>出演者</b>: 南條玖美<br/>
            <b>メーカー</b>: <a href="/company/th/1">Tokyo Hot</a><br/>
            <b>品番</b>: n1234<br/>
            <b>配信開始日</b>: 2017-04-25<br/>
            <b>収録時間</b>: 63 minutes<br/>
          </div>
        </div>
        <div class="row"><div class="col-md-12"><video id="vjs_sample_player"></video></div></div>
        <div class="row"><div class="col-md-12">美脚のスレンダー美少女。</div></div>
      </div>
    </div>
  </div>
  <div class="col-md-3">
    <img src="http://image.jav321.com/media/n1234/scap/jpg0002.jpg" />
    <img src="http://image.jav321.com/media/n1234/scap/jpg0003.jpg" />
  </div>
</div>
</body></html>
"""


def _source(tmp_path: Path, handler) -> Jav321MetadataSource:
    return Jav321MetadataSource(
        data_dir=tmp_path / "data",
        timeout_seconds=5,
        i18n=FakeI18n(),
        client=httpx.Client(
            transport=httpx.MockTransport(handler), follow_redirects=True
        ),
    )


def test_codes_match_handles_variants_and_rejects_fuzzy_mismatch() -> None:
    assert codes_match("SSIS-001", "ssis-001", "ssis00001")
    assert codes_match("300MIUM-1000", "mium-1000", "300mium-1000")
    assert codes_match("MIUM-1000", "mium-1000", "300mium-1000")
    assert codes_match("3DSVR-1500", "dsvr-1500", "13dsvr01500")
    assert codes_match("EX0001", "ex-0001", "20123")
    assert codes_match("MKBD-S143", "mkbd-s143", "mkbd-s143")
    assert not codes_match("24ID-062", "id-062", "5515id00062")
    assert not codes_match("300MIUM-1000", "mium-1000", "200mium-1000")


def test_normalize_image_url_collapses_slashes_and_upgrades_https() -> None:
    assert (
        normalize_image_url("http://pics.dmm.co.jp//digital/video/ssis00001/ssis00001pl.jpg")
        == "https://pics.dmm.co.jp/digital/video/ssis00001/ssis00001pl.jpg"
    )
    assert (
        normalize_image_url("https://www.jav321.com//images/prestige/abf/100/cap_e_0_abf-100.jpg")
        == "https://www.jav321.com/images/prestige/abf/100/cap_e_0_abf-100.jpg"
    )


def test_parse_video_page_dmm_mgs_and_tokyohot() -> None:
    dmm = parse_video_page(
        DMM_HTML, "SSIS-001", "https://jp.jav321.com/video/ssis00001", FakeI18n()
    )
    assert dmm is not None
    assert dmm.title == "一ヶ月間の禁欲の果てに"
    assert dmm.summary == "S1スリム美女優の豪華共演エモドラマ作！"
    assert dmm.release_date == date(2021, 2, 19)
    assert dmm.duration_minutes == 147
    assert dmm.maker_name == "エスワン ナンバーワンスタイル"
    assert dmm.series_name == "禁欲シリーズ"
    assert dmm.actors == ("葵つかさ", "乙白さやか")
    assert dmm.cover_url == "https://pics.dmm.co.jp/digital/video/ssis00001/ssis00001pl.jpg"
    assert dmm.plot_urls == (
        "https://pics.dmm.co.jp/digital/video/ssis00001/ssis00001jp-1.jpg",
        "https://pics.dmm.co.jp/digital/video/ssis00001/ssis00001jp-2.jpg",
    )

    mgs = parse_video_page(
        MGS_HTML, "300MIUM-1412", "https://jp.jav321.com/video/300mium-1412", FakeI18n()
    )
    assert mgs is not None
    assert mgs.actors == ("ひな 25歳 作業員", "れい 24歳")
    assert mgs.tags == ("ハメ撮り", "中出し")
    assert mgs.summary == ""
    assert mgs.cover_url == "https://www.jav321.com/images/prestigepremium/300mium/1412/pb_e_300mium-1412.jpg"
    assert mgs.plot_urls == (
        "https://www.jav321.com/images/prestigepremium/300mium/1412/cap_e_0_300mium-1412.jpg",
    )

    th = parse_video_page(
        TOKYOHOT_HTML, "n1234", "https://jp.jav321.com/video/n1234", FakeI18n()
    )
    assert th is not None
    assert th.cover_url == "https://image.jav321.com/media/n1234/list_image/n1234_1280_720/820x462_default.jpg"
    assert th.plot_urls == (
        "https://image.jav321.com/media/n1234/scap/jpg0002.jpg",
        "https://image.jav321.com/media/n1234/scap/jpg0003.jpg",
    )


def test_fetch_metadata_and_fetch_movie_handle_partial_dmm_and_images(
    tmp_path: Path,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/search":
            body = request.content.decode("utf-8")
            if "sn=SSIS-001" in body:
                return httpx.Response(302, headers={"Location": "/video/ssis00001"})
            if "sn=MIDA-896" in body:
                return httpx.Response(302, headers={"Location": "/video/mida00896"})
            return httpx.Response(200, text="<html><body>no match</body></html>")
        if request.url.path == "/video/ssis00001":
            return httpx.Response(200, text=DMM_HTML)
        if request.url.path == "/video/mida00896":
            return httpx.Response(200, text=DMM_NO_DURATION_HTML)
        if request.url.host == "pics.dmm.co.jp":
            return httpx.Response(200, content=b"jpg-bytes")
        return httpx.Response(404)

    source = _source(tmp_path, handler)

    # 2025+ DMM release missing duration succeeds in two-phase draft, fails in single-source fetch_movie
    partial = source.fetch_metadata("MIDA-896")
    assert isinstance(partial, PluginMovieMetadataDraft)
    assert partial.duration_minutes is None
    assert partial.cover_image == PluginImageRef(
        url="https://pics.dmm.co.jp/digital/video/mida00896/mida00896pl.jpg",
        referer="https://jp.jav321.com/video/mida00896",
    )
    with pytest.raises(Jav321Error, match="missing"):
        source.fetch_movie("MIDA-896")

    # Complete release delivers cover and plot images
    movie = source.fetch_movie("SSIS-001")
    assert movie is not None
    assert movie.summary == "S1スリム美女優の豪華共演エモドラマ作！"
    assert Path(movie.cover_image_path).read_bytes() == b"jpg-bytes"
    assert len(movie.plot_image_paths) == 2

    assert source.fetch_metadata("UNKNOWN-999") is None


def test_download_image_falls_back_dmm_padded_plot_and_reuses_unpadded_dir(
    tmp_path: Path,
) -> None:
    requested_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested_urls.append(str(request.url))
        if request.url.path in {
            "/digital/video/118abp00581/118abp00581jp-1.jpg",
            "/digital/video/118abp00581/118abp00581jp-2.jpg",
            "/digital/video/118abp00581/118abp00581pl.jpg",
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
        }:
            return httpx.Response(200, content=b"real-dmm-plot")
        return httpx.Response(404)

    source = _source(tmp_path, handler)
    plot1 = source.download_image(
        PluginImageRef(
            url="https://pics.dmm.co.jp/digital/video/118abp00581/118abp00581jp-1.jpg",
            referer="https://jp.jav321.com/video/118abp00581",
        ),
        tmp_path / "plot-01.jpg",
    )
    plot2 = source.download_image(
        PluginImageRef(
            url="https://pics.dmm.co.jp/digital/video/118abp00581/118abp00581jp-2.jpg",
            referer="https://jp.jav321.com/video/118abp00581",
        ),
        tmp_path / "plot-02.jpg",
    )
    assert plot1.read_bytes() == b"real-dmm-plot"
    assert plot2.read_bytes() == b"real-dmm-plot"

    # 封面不走剧照去零改写，命中占位图直接失败且不落盘。
    cover_target = tmp_path / "cover.jpg"
    with pytest.raises(Jav321Error, match="placeholder"):
        source.download_image(
            PluginImageRef(
                url="https://pics.dmm.co.jp/digital/video/118abp00581/118abp00581pl.jpg",
                referer="https://jp.jav321.com/video/118abp00581",
            ),
            cover_target,
        )
    assert not cover_target.exists()
    assert requested_urls == [
        "https://pics.dmm.co.jp/digital/video/118abp00581/118abp00581jp-1.jpg",
        "https://pics.dmm.com/mono/movie/n/now_printing/now_printing.jpg",
        "https://pics.dmm.co.jp/digital/video/118abp581/118abp581jp-1.jpg",
        "https://pics.dmm.co.jp/digital/video/118abp581/118abp581jp-2.jpg",
        "https://pics.dmm.co.jp/digital/video/118abp00581/118abp00581pl.jpg",
        "https://pics.dmm.com/mono/movie/n/now_printing/now_printing.jpg",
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

    source = _source(tmp_path, handler)
    target = tmp_path / "plot-01.jpg"
    with pytest.raises(Jav321Error, match="placeholder"):
        source.download_image(
            PluginImageRef(
                url="https://pics.dmm.co.jp/digital/video/118abp00581/118abp00581jp-1.jpg",
                referer="https://jp.jav321.com/video/118abp00581",
            ),
            target,
        )
    assert not target.exists()
