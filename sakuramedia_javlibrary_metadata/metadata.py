"""JavLibrary metadata delivery."""

from __future__ import annotations

import shutil
from pathlib import Path
from urllib.parse import urlparse
from uuid import uuid4

from loguru import logger
from src.plugins import (
    PluginImageRef,
    PluginMetadataActor,
    PluginMovieMetadata,
    PluginMovieMetadataDraft,
)

from .client import JavLibraryError
from .gateway import JavLibraryGateway
from .movie_page import parse_movie_page
from .translations import runtime_text

_IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp", ".gif"}
_MAX_SUFFIX_LENGTH = 8


class JavLibraryMetadataSource:
    def __init__(self, *, gateway: JavLibraryGateway, data_dir: Path):
        self.gateway = gateway
        self.data_dir = Path(data_dir)

    def fetch_metadata(
        self, movie_number: str
    ) -> PluginMovieMetadataDraft | None:
        requested = (movie_number or "").strip()
        if not requested:
            return None
        result = self.gateway.get_page(requested)
        if result is None:
            return None
        ref, html = result
        parsed = parse_movie_page(html, ref=ref)
        if parsed is None:
            logger.warning(
                "JavLibrary movie page invalid movie_number={}", requested
            )
            raise JavLibraryError(
                runtime_text(
                    getattr(self.gateway.client, "i18n", None),
                    "errors.invalid_page",
                    movie_number=requested,
                )
            )
        duration_minutes = (
            parsed.duration_minutes
            if parsed.duration_minutes is not None
            and parsed.duration_minutes > 0
            else None
        )
        cover_image = (
            PluginImageRef(
                url=parsed.cover_url,
                referer=parsed.ref.source_url,
            )
            if parsed.cover_url
            else None
        )
        plot_images = [
            PluginImageRef(
                url=url,
                referer=parsed.ref.source_url,
            )
            for url in parsed.plot_urls
        ]
        return PluginMovieMetadataDraft(
            movie_number=parsed.ref.movie_number,
            title=parsed.title or None,
            release_date=parsed.release_date,
            duration_minutes=duration_minutes,
            cover_image=cover_image,
            summary="",
            maker_name=parsed.maker_name,
            director_name=parsed.director_name,
            series_name=None,
            actors=[
                PluginMetadataActor(name=name) for name in parsed.actors
            ],
            tags=list(parsed.tags),
            plot_images=plot_images,
            source_id=parsed.ref.page_id,
            source_url=parsed.ref.source_url,
        )

    def download_image(
        self, image_ref: PluginImageRef, target_path: Path
    ) -> Path:
        target = Path(target_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        return self._download_image(
            image_ref.url,
            target,
            image_ref.referer,
        )

    def fetch_movie(self, movie_number: str) -> PluginMovieMetadata | None:
        requested = (movie_number or "").strip()
        draft = self.fetch_metadata(requested)
        if draft is None:
            return None
        if (
            not draft.title
            or draft.release_date is None
            or draft.duration_minutes is None
            or draft.cover_image is None
        ):
            logger.info(
                "JavLibrary metadata incomplete movie_number={}", requested
            )
            return None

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
                except Exception:
                    target.unlink(missing_ok=True)
                    logger.warning(
                        "JavLibrary plot download failed url={}", plot_ref.url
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
                source_id=draft.source_id,
                source_url=draft.source_url,
            )
        except Exception:
            shutil.rmtree(request_dir, ignore_errors=True)
            raise

    def _download_image(
        self, url: str, target: Path, referer: str | None
    ) -> Path:
        target.write_bytes(
            self.gateway.client.fetch_image_bytes(url, referer=referer)
        )
        return target


def _suffix(url: str) -> str:
    suffix = Path(urlparse(url).path).suffix.lower()
    if 1 < len(suffix) <= _MAX_SUFFIX_LENGTH and suffix in _IMAGE_SUFFIXES:
        return suffix
    return ".jpg"
