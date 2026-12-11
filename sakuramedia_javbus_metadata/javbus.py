"""JavBus 详情页解析与元数据交付（只按番号查询，不保存登录态）。"""

from __future__ import annotations

import hashlib
import re
import shutil
import threading
from dataclasses import dataclass
from datetime import date
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import quote, quote_plus, unquote, urljoin, urlsplit, urlunsplit
from uuid import uuid4

import httpx
from loguru import logger
from src.plugins import (
    PluginImageRef,
    PluginMetadataActor,
    PluginMovieMetadata,
    PluginMovieMetadataDraft,
)

from .rate_limit import RateLimiter

BASE_URL = "https://www.javbus.com"
AUTO_LANGUAGE = "auto"
METADATA_LANGUAGES = ("zh-CN", "en")
_URL_PREFIX = {"zh-CN": "", "en": "en/"}
_INFO_LABELS = {
    "zh-CN": {
        "movie_number": "識別碼",
        "release_date": "發行日期",
        "duration": "長度",
        "director": "導演",
        "maker": "製作商",
        "series": "系列",
    },
    "en": {
        "movie_number": "ID",
        "release_date": "Release Date",
        "duration": "Length",
        "director": "Director",
        "maker": "Studio",
        "series": "Series",
    },
}
_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    ),
    "Cookie": "dv=1",
}
_ACTOR_HEADERS = {
    **_HEADERS,
    "Cookie": "dv=1; existmag=all",
}
_IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp", ".gif"}
_PLACEHOLDER_URL_MARKER = "now_printing"
_PLACEHOLDER_IMAGE_MD5S = frozenset({"f591f3826a1085af5cdeeca250b2c97a"})
# DMM 部分旧片剧照挂在 3 位 CID 路径（如 118abp581 / 118abp001），5 位补零路径会 302 到占位图。
_DMM_PADDED_PLOT_PATH = re.compile(
    r"^(?P<base>/digital/video/)(?P<prefix>[a-z0-9_]*?[a-z]+)00(?P<number>\d{3})"
    r"/(?P=prefix)00(?P=number)(?P<tail>jp-\d+\.(?:jpe?g|png|webp|gif))$",
    re.IGNORECASE,
)
_MAX_UNPADDED_PLOT_DIRS = 256
_PRESTIGE_HOSTS = frozenset({"www.prestige-av.com", "prestige-av.com"})
_PRESTIGE_PLOT_PREFIX = "/images/corner/goods/"
_MGSTAGE_IMAGE_HOST = "image.mgstage.com"
_MGSTAGE_PLOT_PREFIX = "/images/"
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
# 同号影片重发时 JavBus 用 `START-649_2026-10-13` 区分，番号本体不含日期。
_NUMBER_DATE_SUFFIX = re.compile(r"_\d{4}-\d{2}-\d{2}$")
_DURATION = re.compile(r"(\d+)\s*(?:分鐘|min(?:ute)?s?)", re.IGNORECASE)


def _iso_date(text: str) -> date | None:
    """取文本里的 ``YYYY-MM-DD``；``0000-00-00`` 这类脏值返回 None。"""
    match = _DATE.search(text or "")
    if match is None:
        return None
    try:
        return date.fromisoformat(match.group(0))
    except ValueError:
        return None


class Translator(Protocol):
    """宿主 ``PluginI18n`` 的最小接口；错误消息按当前请求语言渲染。"""

    def t(self, key: str, default: str | None = None, **params: Any) -> str: ...


class JavBusPageError(RuntimeError):
    """页面可达但缺少必填字段、番号对不上或站点要求人机验证。"""


@dataclass(frozen=True)
class ParsedMovie:
    movie_number: str
    title: str
    release_date: date
    duration_minutes: int
    maker_name: str | None
    director_name: str | None
    series_name: str | None
    actors: tuple[str, ...]
    tags: tuple[str, ...]
    cover_href: str
    plot_hrefs: tuple[str, ...]


@dataclass(frozen=True)
class ParsedStar:
    star_id: str
    name: str


@dataclass(frozen=True)
class ParsedActorMovie:
    movie_number: str
    release_date: date | None


@dataclass(frozen=True)
class ParsedActorMoviePage:
    movies: tuple[ParsedActorMovie, ...]
    has_next: bool


def _squash(parts: list[str]) -> str:
    return " ".join("".join(parts).split())


def _compact(value: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", (value or "").upper())


def _clean_title(
    heading: str,
    movie_number: str,
    actors: tuple[str, ...],
    language: str = "zh-CN",
) -> str:
    title = heading.strip()
    if title.upper().startswith(movie_number.upper()):
        title = title[len(movie_number) :].strip()
    if language != "en":
        for name in reversed(actors):
            if title.endswith(name):
                title = title[: -len(name)].rstrip()
    return title or heading.strip()


def _suffix(url: str) -> str:
    suffix = Path(urlsplit(url).path).suffix.lower()
    return suffix if suffix in _IMAGE_SUFFIXES else ".jpg"


def _rewrite_prestige_plot_url(url: str) -> str | None:
    """将 JavBus 上已失效的 Prestige 旧图床路径改写为 MGS 镜像地址。"""
    parts = urlsplit(url)
    if (parts.hostname or "").lower() not in _PRESTIGE_HOSTS:
        return None
    if (
        not parts.path.startswith(_PRESTIGE_PLOT_PREFIX)
        or len(parts.path) <= len(_PRESTIGE_PLOT_PREFIX)
    ):
        return None
    rewritten_path = _MGSTAGE_PLOT_PREFIX + parts.path[len(_PRESTIGE_PLOT_PREFIX) :]
    return urlunsplit(
        ("https", _MGSTAGE_IMAGE_HOST, rewritten_path, parts.query, parts.fragment)
    )


def _rewrite_dmm_padded_plot_url(url: str) -> tuple[str, str] | None:
    """将 DMM 5 位补零剧照 URL 改写为去两位前导零的 3 位路径，并返回同片目录键。"""
    parts = urlsplit(url)
    normalized_path = re.sub(r"/{2,}", "/", parts.path)
    matched = _DMM_PADDED_PLOT_PATH.match(normalized_path)
    if matched is None:
        return None
    base = matched.group("base")
    prefix = matched.group("prefix")
    number = matched.group("number")
    tail = matched.group("tail")
    dir_key = f"{(parts.hostname or '').lower()}{base}{prefix}00{number}".lower()
    short_cid = f"{prefix}{number}"
    rewritten_path = f"{base}{short_cid}/{short_cid}{tail}"
    rewritten_url = urlunsplit(
        (parts.scheme, parts.netloc, rewritten_path, parts.query, parts.fragment)
    )
    return dir_key, rewritten_url


def _is_placeholder_image(response: httpx.Response) -> bool:
    if _PLACEHOLDER_URL_MARKER in response.url.path.lower():
        return True
    return (
        bool(response.content)
        and hashlib.md5(response.content).hexdigest() in _PLACEHOLDER_IMAGE_MD5S
    )


class _PageParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.heading_parts: list[str] = []
        self.info: dict[str, str] = {}
        self.actors: list[str] = []
        self.tags: list[str] = []
        self.cover_href: str | None = None
        self.plot_hrefs: list[str] = []
        self._in_heading = False
        self._in_header_span = False
        self._header_parts: list[str] = []
        self._value_parts: list[str] = []
        self._info_key: str | None = None
        self._in_star = False
        self._star_parts: list[str] = []
        self._in_genre = False
        self._genre_parts: list[str] = []
        self._genre_has_link = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        classes = (attributes.get("class") or "").split()
        if (
            self._in_genre
            and tag == "a"
            and "/genre/" in (attributes.get("href") or "")
        ):
            self._genre_has_link = True
        if tag == "h3":
            self._in_heading = True
        elif tag == "span" and "header" in classes:
            self._in_header_span = True
            self._header_parts = []
        elif tag == "span" and "genre" in classes:
            self._in_genre = True
            self._genre_parts = []
            self._genre_has_link = False
        elif tag == "a" and "bigImage" in classes and self.cover_href is None:
            self.cover_href = attributes.get("href")
        elif tag == "a" and "sample-box" in classes:
            href = attributes.get("href")
            if href:
                self.plot_hrefs.append(href)
        elif tag == "div" and "star-name" in classes:
            self._in_star = True
            self._star_parts = []

    def handle_endtag(self, tag: str) -> None:
        if tag == "h3":
            self._in_heading = False
        elif tag == "span":
            if self._in_header_span:
                self._in_header_span = False
                self._info_key = _squash(self._header_parts).rstrip(":") or None
                self._value_parts = []
            elif self._in_genre:
                self._in_genre = False
                name = _squash(self._genre_parts)
                if name and self._genre_has_link:
                    self.tags.append(name)
        elif tag == "p":
            value = _squash(self._value_parts)
            if self._info_key and value:
                self.info[self._info_key] = value
            self._info_key = None
            self._value_parts = []
        elif tag == "div" and self._in_star:
            self._in_star = False
            name = _squash(self._star_parts)
            if name:
                self.actors.append(name)

    def handle_data(self, data: str) -> None:
        if self._in_heading:
            self.heading_parts.append(data)
        if self._in_star:
            self._star_parts.append(data)
        if self._in_genre:
            self._genre_parts.append(data)
        if self._in_header_span:
            self._header_parts.append(data)
        elif self._info_key is not None:
            self._value_parts.append(data)


class _ActorSearchParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.actors: list[ParsedStar] = []
        self._in_avatar = False
        self._href: str | None = None
        self._title: str | None = None
        self._text_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        classes = (attributes.get("class") or "").split()
        if tag == "a" and "avatar-box" in classes:
            self._in_avatar = True
            self._href = attributes.get("href")
            self._title = None
            self._text_parts = []
        elif self._in_avatar and tag == "img":
            self._title = attributes.get("title")

    def handle_endtag(self, tag: str) -> None:
        if tag == "a" and self._in_avatar:
            self._in_avatar = False
            self._append_actor()

    def handle_data(self, data: str) -> None:
        if self._in_avatar and data.strip():
            self._text_parts.append(data)

    def _append_actor(self) -> None:
        if not self._href:
            return
        parts = [part for part in urlsplit(self._href).path.split("/") if part]
        if len(parts) < 2 or parts[-2] != "star":
            return
        star_id = unquote(parts[-1]).strip()
        name = (self._title or _squash(self._text_parts)).strip()
        for suffix in ("有碼", "無碼"):
            if name.endswith(suffix):
                name = name[: -len(suffix)].strip()
        if star_id and name:
            self.actors.append(ParsedStar(star_id=star_id, name=name))


class _ActorMoviePageParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.movies: list[ParsedActorMovie] = []
        self.has_next = False
        self._in_movie = False
        self._href: str | None = None
        self._dates: list[str] = []
        self._in_date = False
        self._date_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        classes = (attributes.get("class") or "").split()
        if tag == "a" and attributes.get("id") == "next":
            self.has_next = True
        elif tag == "a" and "movie-box" in classes:
            self._in_movie = True
            self._href = attributes.get("href")
            self._dates = []
        elif self._in_movie and tag == "date":
            self._in_date = True
            self._date_parts = []

    def handle_endtag(self, tag: str) -> None:
        if tag == "date" and self._in_date:
            self._in_date = False
            value = _squash(self._date_parts)
            if value:
                self._dates.append(value)
        elif tag == "a" and self._in_movie:
            self._in_movie = False
            self._append_movie()

    def handle_data(self, data: str) -> None:
        if self._in_date:
            self._date_parts.append(data)

    def _append_movie(self) -> None:
        if not self._href:
            return
        parts = [part for part in urlsplit(self._href).path.split("/") if part]
        if not parts:
            return
        number = _NUMBER_DATE_SUFFIX.sub("", unquote(parts[-1]).strip())
        if not number:
            return
        release_date = None
        for value in self._dates:
            release_date = _iso_date(value)
            if release_date is not None:
                break
        self.movies.append(
            ParsedActorMovie(
                movie_number=number,
                release_date=release_date,
            )
        )


def parse_actor_search_page(html: str) -> tuple[ParsedStar, ...]:
    parser = _ActorSearchParser()
    parser.feed(html)
    parser.close()
    seen: set[str] = set()
    actors: list[ParsedStar] = []
    for actor in parser.actors:
        key = actor.star_id.casefold()
        if key in seen:
            continue
        seen.add(key)
        actors.append(actor)
    return tuple(actors)


def parse_actor_movie_page(html: str) -> ParsedActorMoviePage:
    parser = _ActorMoviePageParser()
    parser.feed(html)
    parser.close()
    return ParsedActorMoviePage(
        movies=tuple(parser.movies),
        has_next=parser.has_next,
    )


def parse_movie_page(
    html: str,
    i18n: Translator,
    language: str = "zh-CN",
) -> ParsedMovie | None:
    """解析影片详情页；页面不是影片页返回 None，缺少必填字段抛错。"""
    parser = _PageParser()
    parser.feed(html)
    parser.close()

    labels = _INFO_LABELS.get(language, _INFO_LABELS["zh-CN"])
    heading = _squash(parser.heading_parts)
    movie_number = parser.info.get(labels["movie_number"], "")
    if not movie_number and not heading:
        return None
    if not movie_number:
        raise JavBusPageError(
            i18n.t("errors.missing_movie_number", default="JavBus 页面缺少識別碼")
        )
    if not parser.cover_href:
        raise JavBusPageError(
            i18n.t(
                "errors.missing_cover",
                default="JavBus 页面缺少封面 movie_number={movie_number}",
                movie_number=movie_number,
            )
        )

    release_date = _iso_date(parser.info.get(labels["release_date"], ""))
    duration_match = _DURATION.search(parser.info.get(labels["duration"], ""))
    duration_minutes = int(duration_match.group(1)) if duration_match else 0
    if release_date is None or duration_minutes <= 0:
        raise JavBusPageError(
            i18n.t(
                "errors.missing_release_date_or_duration",
                default=(
                    "JavBus 页面缺少发行日期或时长 movie_number={movie_number}"
                ),
                movie_number=movie_number,
            )
        )

    actors = tuple(dict.fromkeys(parser.actors))
    return ParsedMovie(
        movie_number=movie_number,
        title=_clean_title(heading, movie_number, actors, language),
        release_date=release_date,
        duration_minutes=duration_minutes,
        maker_name=parser.info.get(labels["maker"]),
        director_name=parser.info.get(labels["director"]),
        series_name=parser.info.get(labels["series"]),
        actors=actors,
        tags=tuple(dict.fromkeys(parser.tags)),
        cover_href=parser.cover_href,
        plot_hrefs=tuple(parser.plot_hrefs),
    )


def _requires_verification(response: httpx.Response) -> bool:
    location = response.headers.get("location", "")
    return (
        "/doc/driver-verify" in response.url.path
        or "/doc/driver-verify" in urlsplit(location).path
        or "Age Verification JavBus" in response.text
    )


class JavBusMetadataSource:
    """按番号查询 JavBus，并把封面与剧照交付到 metadata-tmp 请求目录。"""

    def __init__(
        self,
        *,
        data_dir: Path,
        timeout_seconds: float,
        i18n: Translator,
        language: str = AUTO_LANGUAGE,
        rate_limiter: RateLimiter | None = None,
    ) -> None:
        self.data_dir = data_dir
        self.i18n = i18n
        self.language = language
        self.rate_limiter = rate_limiter
        self.client = httpx.Client(timeout=timeout_seconds, follow_redirects=True)
        self._unpadded_plot_dirs_lock = threading.Lock()
        self._unpadded_plot_dirs: dict[str, None] = {}

    def _prefer_unpadded_plot(self, dir_key: str) -> bool:
        with self._unpadded_plot_dirs_lock:
            return dir_key in self._unpadded_plot_dirs

    def _remember_unpadded_plot(self, dir_key: str) -> None:
        with self._unpadded_plot_dirs_lock:
            if dir_key in self._unpadded_plot_dirs:
                return
            if len(self._unpadded_plot_dirs) >= _MAX_UNPADDED_PLOT_DIRS:
                self._unpadded_plot_dirs.pop(next(iter(self._unpadded_plot_dirs)))
            self._unpadded_plot_dirs[dir_key] = None

    def _resolved_language(self) -> str:
        if self.language in METADATA_LANGUAGES:
            return self.language
        locale = getattr(self.i18n, "locale", None)
        return locale if locale in METADATA_LANGUAGES else "zh-CN"

    def find_actors(
        self,
        *,
        name: str,
        alias_names: list[str],
    ) -> tuple[str, ...]:
        """返回所有同名 star 页面；同一演员在 JavBus 上可能被拆成多个页面。"""
        wanted = {
            value.strip().casefold()
            for value in [name, *alias_names]
            if value and value.strip()
        }
        if not wanted:
            return ()
        query_names = list(
            dict.fromkeys(
                value.strip() for value in [name, *alias_names] if value.strip()
            )
        )
        for query_name in query_names:
            # ASCII 名字走英文搜索页才会返回罗马字姓名；其余名字默认走中文页。
            prefixes = (
                ("en/", "") if query_name.isascii() else ("", "en/")
            )
            for prefix in prefixes:
                logger.info(
                    "JavBus actor search request name={} prefix={} aliases={}",
                    query_name,
                    prefix,
                    alias_names,
                )
                response = self._get_page(
                    f"{BASE_URL}/{prefix}searchstar/"
                    f"{quote_plus(query_name)}"
                )
                if response is None:
                    logger.warning(
                        "JavBus actor search page unavailable name={} prefix={}",
                        query_name,
                        prefix,
                    )
                    continue
                matches = [
                    actor
                    for actor in parse_actor_search_page(response.text)
                    if actor.name.casefold() in wanted
                ]
                star_ids = tuple(
                    dict.fromkeys(actor.star_id for actor in matches)
                )
                logger.info(
                    "JavBus actor search response name={} prefix={} "
                    "candidates={} matched_star_ids={}",
                    query_name,
                    prefix,
                    len(matches),
                    list(star_ids),
                )
                if star_ids:
                    return star_ids
        return ()

    def get_actor_movies(
        self,
        *,
        star_id: str,
        page: int,
    ) -> ParsedActorMoviePage | None:
        if page < 1:
            raise ValueError("page 必须大于等于 1")
        path = f"/star/{quote(star_id, safe='')}"
        if page > 1:
            path = f"{path}/{page}"
        response = self._get_page(
            f"{BASE_URL}{path}",
            actor_page=True,
        )
        if response is None:
            return None
        return parse_actor_movie_page(response.text)

    def _get_page(
        self,
        url: str,
        *,
        actor_page: bool = False,
    ) -> httpx.Response | None:
        if self.rate_limiter is not None:
            self.rate_limiter.wait()
        response = self.client.get(
            url,
            headers=_ACTOR_HEADERS if actor_page else _HEADERS,
            follow_redirects=False,
        )
        if _requires_verification(response):
            raise JavBusPageError(
                self.i18n.t(
                    "errors.human_verification",
                    default="JavBus 要求人机验证，本次查询未执行",
                )
            )
        if response.status_code == 404:
            return None
        response.raise_for_status()
        return response

    def fetch_metadata(
        self, movie_number: str
    ) -> PluginMovieMetadataDraft | None:
        requested = (movie_number or "").strip()
        if not requested:
            return None
        language = self._resolved_language()
        detail_url = (
            f"{BASE_URL}/{_URL_PREFIX.get(language, '')}{requested.upper()}"
        )
        response = self._get_page(detail_url)
        if response is None:
            return None

        parsed = parse_movie_page(response.text, self.i18n, language)
        if parsed is None or _compact(parsed.movie_number) != _compact(requested):
            return None

        details_url = str(response.url)
        return PluginMovieMetadataDraft(
            movie_number=parsed.movie_number,
            title=parsed.title,
            release_date=parsed.release_date,
            duration_minutes=parsed.duration_minutes,
            cover_image=PluginImageRef(
                url=urljoin(BASE_URL, parsed.cover_href),
                referer=details_url,
            ),
            summary="",
            maker_name=parsed.maker_name,
            director_name=parsed.director_name,
            series_name=parsed.series_name,
            actors=[PluginMetadataActor(name=name) for name in parsed.actors],
            tags=list(parsed.tags),
            plot_images=[
                PluginImageRef(
                    url=urljoin(BASE_URL, href),
                    referer=details_url,
                    hint=f"plot:{parsed.movie_number}",
                )
                for href in parsed.plot_hrefs
            ],
            source_url=details_url,
        )

    def download_image(
        self, image_ref: PluginImageRef, target_path: Path
    ) -> Path:
        target = Path(target_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        referer = image_ref.referer or BASE_URL
        if image_ref.hint and image_ref.hint.startswith("plot:"):
            movie_number = image_ref.hint.removeprefix("plot:")
            return self._download_plot_image(
                movie_number, image_ref.url, target, referer
            )
        return self._download_image(image_ref.url, target, referer)

    def fetch_movie(self, movie_number: str) -> PluginMovieMetadata | None:
        draft = self.fetch_metadata(movie_number)
        if draft is None:
            return None
        if (
            not draft.title
            or draft.release_date is None
            or draft.duration_minutes is None
            or draft.cover_image is None
        ):
            raise JavBusPageError(
                self.i18n.t(
                    "errors.missing_release_date_or_duration",
                    default=(
                        "JavBus 页面缺少发行日期或时长 movie_number={movie_number}"
                    ),
                    movie_number=draft.movie_number,
                )
            )

        request_dir = self.data_dir / "metadata-tmp" / uuid4().hex
        try:
            request_dir.mkdir(parents=True)
            cover_path = self.download_image(
                draft.cover_image,
                request_dir / f"cover{_suffix(draft.cover_image.url)}",
            )
            plot_paths: list[Path] = []
            for index, plot_ref in enumerate(draft.plot_images, start=1):
                target = request_dir / f"plot-{index:02d}{_suffix(plot_ref.url)}"
                try:
                    plot_paths.append(self.download_image(plot_ref, target))
                except (httpx.HTTPError, OSError, JavBusPageError):
                    continue
            return PluginMovieMetadata(
                movie_number=draft.movie_number,
                title=draft.title,
                release_date=draft.release_date,
                duration_minutes=draft.duration_minutes,
                cover_image_path=str(cover_path),
                summary=draft.summary,
                maker_name=draft.maker_name,
                director_name=draft.director_name,
                series_name=draft.series_name,
                actors=list(draft.actors),
                tags=list(draft.tags),
                plot_image_paths=[str(path) for path in plot_paths],
                source_url=draft.source_url,
            )
        except Exception:
            shutil.rmtree(request_dir, ignore_errors=True)
            raise

    def _download_plot_image(
        self,
        movie_number: str,
        url: str,
        target: Path,
        referer: str,
    ) -> Path:
        rewritten = _rewrite_dmm_padded_plot_url(url)
        if rewritten is not None:
            dir_key, unpadded_url = rewritten
            return self._download_dmm_plot_image(
                movie_number=movie_number,
                original_url=url,
                unpadded_url=unpadded_url,
                dir_key=dir_key,
                target=target,
                referer=referer,
            )
        try:
            response = self._fetch_image(url, referer)
            if _is_placeholder_image(response):
                raise JavBusPageError("placeholder image")
            target.write_bytes(response.content)
            return target
        except httpx.HTTPError as exc:
            fallback_url = _rewrite_prestige_plot_url(url)
            if fallback_url is not None:
                try:
                    return self._download_image(fallback_url, target, referer)
                except (httpx.HTTPError, OSError) as fallback_exc:
                    target.unlink(missing_ok=True)
                    logger.warning(
                        "JavBus 剧照下载失败 movie_number={} url={} detail={}",
                        movie_number,
                        fallback_url,
                        fallback_exc,
                    )
                    raise fallback_exc from exc
            target.unlink(missing_ok=True)
            logger.warning(
                "JavBus 剧照下载失败 movie_number={} url={} detail={}",
                movie_number,
                url,
                exc,
            )
            raise
        except JavBusPageError as exc:
            target.unlink(missing_ok=True)
            logger.warning(
                "JavBus 剧照下载失败 movie_number={} url={} detail={}",
                movie_number,
                url,
                exc,
            )
            raise
        except OSError as exc:
            target.unlink(missing_ok=True)
            logger.warning(
                "JavBus 剧照写入失败 movie_number={} url={} detail={}",
                movie_number,
                url,
                exc,
            )
            raise

    def _download_dmm_plot_image(
        self,
        *,
        movie_number: str,
        original_url: str,
        unpadded_url: str,
        dir_key: str,
        target: Path,
        referer: str,
    ) -> Path:
        candidates = (
            ((unpadded_url, True), (original_url, False))
            if self._prefer_unpadded_plot(dir_key)
            else ((original_url, False), (unpadded_url, True))
        )
        failed_url = original_url
        try:
            for index, (candidate_url, is_unpadded) in enumerate(candidates):
                failed_url = candidate_url
                has_next = index + 1 < len(candidates)
                try:
                    response = self._fetch_image(candidate_url, referer)
                except httpx.HTTPStatusError as exc:
                    if has_next and exc.response.status_code == 404:
                        continue
                    raise
                if _is_placeholder_image(response):
                    if has_next:
                        continue
                    raise JavBusPageError("placeholder image")
                target.write_bytes(response.content)
                if is_unpadded:
                    self._remember_unpadded_plot(dir_key)
                return target
            raise JavBusPageError("placeholder image")
        except (httpx.HTTPError, JavBusPageError) as exc:
            target.unlink(missing_ok=True)
            logger.warning(
                "JavBus 剧照下载失败 movie_number={} url={} detail={}",
                movie_number,
                failed_url,
                exc,
            )
            raise
        except OSError as exc:
            target.unlink(missing_ok=True)
            logger.warning(
                "JavBus 剧照写入失败 movie_number={} url={} detail={}",
                movie_number,
                failed_url,
                exc,
            )
            raise

    def _fetch_image(self, url: str, referer: str) -> httpx.Response:
        response = self.client.get(
            urljoin(BASE_URL, url),
            headers={**_HEADERS, "Referer": referer},
            follow_redirects=True,
        )
        response.raise_for_status()
        return response

    def _download_image(self, url: str, target: Path, referer: str) -> Path:
        response = self._fetch_image(url, referer)
        target.write_bytes(response.content)
        return target
