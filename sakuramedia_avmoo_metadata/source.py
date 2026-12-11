"""AVMOO JSON API metadata lookup."""

from __future__ import annotations

import hashlib
import re
import shutil
import threading
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Callable, Protocol
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

import httpx
from loguru import logger
from src.plugins import (
    PluginActorMoviePage,
    PluginActorMovieQuery,
    PluginImageRef,
    PluginMetadataActor,
    PluginMovieMetadata,
    PluginMovieMetadataDraft,
)

from .rate_limit import RateLimiter

BASE_URL = "https://avmoo.shop"
API_URL = f"{BASE_URL}/jav/data/api"
# API 的 lang 参数不影响返回内容：响应始终带 cn/tw/ja/en 全量变体。
# 这里固定用 cn 发请求，元数据语言只在解析时选择。
AVMOO_LANG = "cn"
AUTO_LANGUAGE = "auto"
METADATA_LANGUAGES = ("zh-CN", "en", "ja")
PAGE_SIZE = 60
MAX_ACTOR_PAGES = 1000

# 每个语言下各字段的取值优先级；空串表示不带语言后缀的原始字段。
_LOCALISED_ORDER = {
    "zh-CN": ("cn", "", "ja", "tw", "en"),
    "en": ("en", "ja", "", "cn", "tw"),
    "ja": ("ja", "", "en", "cn", "tw"),
}
_GENRE_ORDER = {
    "zh-CN": ("cn", "", "ja", "tw", "en"),
    "en": ("en", "ja", "", "cn", "tw"),
    "ja": ("ja", "", "en", "cn", "tw"),
}
_STAR_ORDER = {
    "zh-CN": ("ja", "", "en", "cn", "tw"),
    "en": ("en", "ja", "", "cn", "tw"),
    "ja": ("ja", "", "en", "cn", "tw"),
}
_URL_LANG = {"zh-CN": "cn", "en": "en", "ja": "ja"}

_IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp", ".gif"}
_PLACEHOLDER_URL_MARKER = "now_printing"
_PLACEHOLDER_IMAGE_MD5S = frozenset({"f591f3826a1085af5cdeeca250b2c97a"})
# DMM 镜像图床部分旧片剧照挂在 3 位 CID 路径（如 118abp581 / 118abp001），5 位补零路径会 302 到占位图。
_DMM_PADDED_PLOT_PATH = re.compile(
    r"^(?P<base>/digital/video/)(?P<prefix>[a-z0-9_]*?[a-z]+)00(?P<number>\d{3})"
    r"/(?P=prefix)00(?P=number)(?P<tail>jp-\d+\.(?:jpe?g|png|webp|gif))$",
    re.IGNORECASE,
)
_MAX_UNPADDED_PLOT_DIRS = 256
_API_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Content-Type": "application/json",
    "X-Requested-With": "XMLHttpRequest",
    "Origin": BASE_URL,
    "Referer": f"{BASE_URL}/{AVMOO_LANG}",
}
_IMAGE_HEADERS = {
    "User-Agent": _API_HEADERS["User-Agent"],
    "Referer": f"{BASE_URL}/",
}


class Translator(Protocol):
    def t(self, key: str, default: str | None = None, **params: Any) -> str: ...


class AvmooError(RuntimeError):
    """A reachable AVMOO response could not be turned into usable metadata."""


@dataclass(frozen=True)
class ParsedMovie:
    movie_number: str
    movie_id: str
    title: str
    release_date: date
    duration_minutes: int
    maker_name: str | None
    director_name: str | None
    series_name: str | None
    actors: tuple[tuple[str, tuple[str, ...]], ...]
    tags: tuple[str, ...]
    cover_url: str
    plot_urls: tuple[str, ...]
    source_url: str


def same_number(left: str, right: str) -> bool:
    left_text = (left or "").strip().casefold()
    right_text = (right or "").strip().casefold()
    return bool(left_text) and left_text == right_text


def _ordered_value(
    row: dict,
    stem: str,
    order: dict[str, tuple[str, ...]],
    language: str,
) -> str:
    for suffix in order.get(language, order["zh-CN"]):
        key = f"{stem}_{suffix}" if suffix else stem
        value = str(row.get(key) or "").strip()
        if value:
            return value
    return ""


def _localised(row: dict, stem: str, language: str = "zh-CN") -> str:
    return _ordered_value(row, stem, _LOCALISED_ORDER, language)


def _genre_name(row: dict, language: str = "zh-CN") -> str:
    # genre 的原始字段可能落到中文或日文，单独用一套优先级。
    return _ordered_value(row, "genreName", _GENRE_ORDER, language)


def _entity_name(
    row: object, stem: str, language: str = "zh-CN"
) -> str | None:
    if not isinstance(row, dict):
        return None
    return _localised(row, stem, language) or None


def _star_names(row: dict, language: str = "zh-CN") -> tuple[str, ...]:
    names: list[str] = []
    for suffix in _STAR_ORDER.get(language, _STAR_ORDER["zh-CN"]):
        key = f"starName_{suffix}" if suffix else "starName"
        value = str(row.get(key) or "").strip()
        if value and value not in names:
            names.append(value)
    return tuple(names)


def _release_date(value: object) -> date | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = date.fromisoformat(text[:10])
    except ValueError:
        return None
    if parsed < date(1900, 1, 1):
        return None
    return parsed


def _duration(value: object) -> int:
    try:
        minutes = int(float(value))
    except (TypeError, ValueError):
        return 0
    return minutes if minutes > 0 else 0


def _suffix(url: str) -> str:
    suffix = Path(urlsplit(url).path).suffix.lower()
    return suffix if suffix in _IMAGE_SUFFIXES else ".jpg"


def _rewrite_dmm_padded_plot_url(url: str) -> tuple[str, str] | None:
    """将 DMM 镜像图床 5 位补零剧照 URL 改写为去两位前导零的 3 位路径，并返回同片目录键。"""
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


def parse_movie(
    item: object,
    requested: str,
    i18n: Translator,
    language: str = "zh-CN",
) -> ParsedMovie:
    if not isinstance(item, dict):
        raise AvmooError(
            i18n.t("errors.invalid_response", default="AVMOO returned invalid data")
        )
    movie_id = str(item.get("movieId") or "").strip()
    movie_number = (
        str(item.get("movieFanHao") or "").strip()
        or str(item.get("movieDmmId") or "").strip()
        or requested
    )
    title = _localised(item, "title", language)
    release = _release_date(item.get("releaseDate"))
    duration = _duration(item.get("length"))
    if not movie_id or not title or release is None or duration <= 0:
        raise AvmooError(
            i18n.t(
                "errors.missing_required_fields",
                default="AVMOO data is missing required fields",
            )
        )
    cover = str(item.get("posterLarge") or item.get("posterSmall") or "").strip()
    if not cover:
        raise AvmooError(
            i18n.t(
                "errors.missing_cover",
                default="AVMOO data is missing the cover",
                movie_number=movie_number,
            )
        )
    actors = tuple(
        (names[0], names[1:])
        for row in item.get("star") or []
        if isinstance(row, dict) and (names := _star_names(row, language))
    )
    tags = tuple(
        dict.fromkeys(
            name
            for row in item.get("genre") or []
            if isinstance(row, dict)
            and (name := _genre_name(row, language))
        )
    )
    plots = tuple(
        dict.fromkeys(
            str(url or "").strip()
            for url in item.get("sampleLarge") or []
            if str(url or "").strip()
        )
    )
    return ParsedMovie(
        movie_number=movie_number,
        movie_id=movie_id,
        title=title,
        release_date=release,
        duration_minutes=duration,
        maker_name=_entity_name(item.get("studio"), "studioName", language),
        director_name=_entity_name(item.get("director"), "directorName", language),
        series_name=_entity_name(item.get("series"), "seriesName", language),
        actors=actors,
        tags=tags,
        cover_url=cover,
        plot_urls=plots,
        source_url=(
            f"{BASE_URL}/{_URL_LANG.get(language, AVMOO_LANG)}/movies/{movie_id}"
        ),
    )


class AvmooMetadataSource:
    def __init__(
        self,
        *,
        data_dir: Path,
        timeout_seconds: float,
        i18n: Translator,
        language: str = AUTO_LANGUAGE,
        actor_movies_lookback_days: int = 30,
        rate_limiter: RateLimiter | None = None,
        client: httpx.Client | None = None,
        today: Callable[[], date] = date.today,
    ) -> None:
        self.data_dir = data_dir
        self.i18n = i18n
        self.language = language
        self.actor_movies_lookback_days = actor_movies_lookback_days
        self.rate_limiter = rate_limiter
        self._today = today
        self.client = client or httpx.Client(
            timeout=timeout_seconds, follow_redirects=True
        )
        self._actor_stars: dict[tuple[int, tuple[str, ...]], str] = {}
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

    def _api(self, method: str, args: list) -> object:
        if self.rate_limiter is not None:
            self.rate_limiter.wait()
        try:
            response = self.client.post(
                f"{API_URL}/{method}", headers=_API_HEADERS, json=args
            )
        except httpx.HTTPError as error:
            raise AvmooError(
                self.i18n.t(
                    "errors.request_failed", default="AVMOO request failed"
                )
            ) from error
        if response.status_code in {403, 429}:
            raise AvmooError(
                self.i18n.t(
                    "errors.request_failed",
                    default="AVMOO request failed",
                    status=response.status_code,
                )
            )
        if response.status_code != 200:
            raise AvmooError(
                self.i18n.t(
                    "errors.request_failed",
                    default="AVMOO request failed",
                    status=response.status_code,
                )
            )
        try:
            payload = response.json()
        except ValueError as error:
            raise AvmooError(
                self.i18n.t(
                    "errors.invalid_response",
                    default="AVMOO returned invalid data",
                )
            ) from error
        if not isinstance(payload, dict) or payload.get("code") != 200:
            message = payload.get("message") if isinstance(payload, dict) else None
            raise AvmooError(
                str(message)
                or self.i18n.t(
                    "errors.invalid_response",
                    default="AVMOO returned invalid data",
                )
            )
        return payload.get("data")

    def _search_movie_id(self, requested: str) -> str | None:
        rows = self._api(
            "search",
            [{"search": requested, "lang": AVMOO_LANG}, PAGE_SIZE, 1],
        )
        if rows is None:
            return None
        if not isinstance(rows, list):
            raise AvmooError(
                self.i18n.t(
                    "errors.invalid_response",
                    default="AVMOO returned invalid data",
                )
            )
        for row in rows:
            if not isinstance(row, dict):
                continue
            movie_id = str(row.get("movieId") or "").strip()
            if not movie_id:
                continue
            if same_number(str(row.get("movieFanHao") or ""), requested):
                return movie_id
        return None

    def _movie(self, movie_id: str) -> dict | None:
        item = self._api("getMovie", [movie_id, AVMOO_LANG])
        return item if isinstance(item, dict) and item.get("movieId") else None

    def fetch_metadata(
        self, movie_number: str
    ) -> PluginMovieMetadataDraft | None:
        requested = (movie_number or "").strip()
        if not requested:
            return None
        language = self._resolved_language()
        movie_id = self._search_movie_id(requested)
        if movie_id is None:
            logger.info("AVMOO metadata not found movie_number={}", requested)
            return None
        item = self._movie(movie_id)
        if item is None:
            logger.warning(
                "AVMOO metadata detail unavailable movie_number={} movie_id={}",
                requested,
                movie_id,
            )
            raise AvmooError(
                self.i18n.t(
                    "errors.invalid_response",
                    default="AVMOO returned invalid data",
                )
            )
        parsed = parse_movie(item, requested, self.i18n, language)
        referer = f"{BASE_URL}/"
        return PluginMovieMetadataDraft(
            movie_number=parsed.movie_number,
            title=parsed.title,
            release_date=parsed.release_date,
            duration_minutes=parsed.duration_minutes,
            cover_image=PluginImageRef(url=parsed.cover_url, referer=referer),
            summary="",
            maker_name=parsed.maker_name,
            director_name=parsed.director_name,
            series_name=parsed.series_name,
            actors=[
                PluginMetadataActor(
                    name=name,
                    alias_names=list(aliases),
                    gender=1,
                )
                for name, aliases in parsed.actors
            ],
            tags=list(parsed.tags),
            plot_images=[
                PluginImageRef(url=url, referer=referer)
                for url in parsed.plot_urls
            ],
            source_url=parsed.source_url,
            source_id=parsed.movie_id,
        )

    def download_image(
        self, image_ref: PluginImageRef, target_path: Path
    ) -> Path:
        target = Path(target_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        return self._download_image(
            image_ref.url,
            target,
            referer=image_ref.referer,
        )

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
            raise AvmooError(
                self.i18n.t(
                    "errors.missing_required_fields",
                    default="AVMOO data is missing required fields",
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
                except (httpx.HTTPError, OSError, AvmooError):
                    target.unlink(missing_ok=True)
                    logger.warning(
                        "AVMOO metadata plot download failed url={}",
                        plot_ref.url,
                    )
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
                source_id=draft.source_id,
            )
        except Exception:
            shutil.rmtree(request_dir, ignore_errors=True)
            raise

    def _download_image(
        self, url: str, target: Path, *, referer: str | None = None
    ) -> Path:
        headers = (
            {**_IMAGE_HEADERS, "Referer": referer}
            if referer
            else _IMAGE_HEADERS
        )
        rewritten = _rewrite_dmm_padded_plot_url(url)
        if rewritten is None:
            dir_key: str | None = None
            candidates: tuple[tuple[str, bool], ...] = ((url, False),)
        else:
            dir_key, unpadded_url = rewritten
            candidates = (
                ((unpadded_url, True), (url, False))
                if self._prefer_unpadded_plot(dir_key)
                else ((url, False), (unpadded_url, True))
            )
        for index, (candidate_url, is_unpadded) in enumerate(candidates):
            has_next = index + 1 < len(candidates)
            try:
                response = self.client.get(candidate_url, headers=headers)
                response.raise_for_status()
            except httpx.HTTPStatusError as exc:
                if has_next and exc.response.status_code == 404:
                    continue
                raise
            if _is_placeholder_image(response):
                if has_next:
                    continue
                raise AvmooError("placeholder image")
            if not response.content:
                raise AvmooError("empty image")
            target.write_bytes(response.content)
            if is_unpadded and dir_key is not None:
                self._remember_unpadded_plot(dir_key)
            return target
        raise AvmooError("placeholder image")

    def _resolve_star(self, query: PluginActorMovieQuery) -> dict | None:
        names = tuple(
            dict.fromkeys(
                name.strip()
                for name in (query.actor.name, *query.actor.alias_names)
                if name and name.strip()
            )
        )
        expected = {_normalise_name(name) for name in names}
        cache_key = (query.actor.actor_id, tuple(sorted(expected)))
        cached = self._actor_stars.get(cache_key)
        if cached:
            return {"starId": cached}
        candidates: dict[str, dict] = {}
        for keyword in names[:3]:
            rows = self._api(
                "getStars",
                [{"lang": AVMOO_LANG, "keyword": keyword}, 30, 1],
            )
            if not isinstance(rows, list):
                continue
            for row in rows:
                if not isinstance(row, dict):
                    continue
                star_id = str(row.get("starId") or "").strip()
                if not star_id:
                    continue
                page_names = {_normalise_name(name) for name in _star_names(row)}
                if page_names & expected:
                    candidates[star_id] = row
        if not candidates:
            return None
        star = max(
            candidates.values(),
            key=lambda row: (
                _star_field_count(row),
                int(row.get("movieCount") or 0),
            ),
        )
        star_id = str(star["starId"])
        self._actor_stars[cache_key] = star_id
        return star

    def fetch_actor_movies(
        self, query: PluginActorMovieQuery
    ) -> PluginActorMoviePage | None:
        try:
            star = self._resolve_star(query)
            if star is None:
                return None
            star_id = str(star["starId"])
            page = self._cursor_page(query.cursor, star_id)
            if page is None:
                page = 1
            rows = self._api(
                "getFilterMovies",
                ["star", star_id, AVMOO_LANG, PAGE_SIZE, page],
            )
        except AvmooError as error:
            logger.warning(
                "AVMOO actor movies failed actor_id={} actor_name={} detail={}",
                query.actor.actor_id,
                query.actor.name,
                error,
            )
            return None
        if not isinstance(rows, list):
            return None
        incremental = query.mode != "full"
        cutoff = self._today() - timedelta(days=self.actor_movies_lookback_days)
        reached_cutoff = False
        numbers: list[str] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            release = _release_date(row.get("releaseDate"))
            if incremental and release is not None and release < cutoff:
                reached_cutoff = True
                continue
            number = (
                str(row.get("movieFanHao") or "").strip()
                or str(row.get("movieDmmId") or "").strip()
            )
            if number:
                numbers.append(number)
        has_next = len(rows) == PAGE_SIZE and not reached_cutoff
        next_cursor = (
            f"avmoo:{star_id}:{page + 1}"
            if has_next and page < MAX_ACTOR_PAGES
            else None
        )
        return PluginActorMoviePage(
            movie_numbers=list(dict.fromkeys(numbers)),
            next_cursor=next_cursor,
        )

    @staticmethod
    def _cursor_page(cursor: str | None, star_id: str) -> int | None:
        if not cursor:
            return None
        parts = cursor.split(":")
        if len(parts) != 3 or parts[0] != "avmoo" or parts[1] != star_id:
            return None
        try:
            page = int(parts[2])
        except ValueError:
            return None
        return page if page > 0 else None


def _normalise_name(value: str) -> str:
    return "".join((value or "").casefold().split())


def _star_field_count(row: dict) -> int:
    size = row.get("size") if isinstance(row.get("size"), dict) else {}
    values = (
        row.get("birthday"),
        row.get("bloodType"),
        row.get("hometown") or row.get("hometown_ja"),
        *(size.get(key) for key in ("T", "B", "C", "W", "H")),
    )
    return sum(bool(str(value or "").strip()) for value in values)
