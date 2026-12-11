"""Shared page resolution for metadata, stats and reviews."""

from __future__ import annotations

from .client import JavLibraryClient
from .mapping_store import MappingStore
from .movie_page import MoviePageRef, parse_movie_page_ref


class JavLibraryGateway:
    """Resolve numbers to pages through a persistent page-id cache."""

    def __init__(self, *, client: JavLibraryClient, store: MappingStore):
        self.client = client
        self.store = store

    def resolve_page(self, movie_number: str) -> MoviePageRef | None:
        """Resolve a page id without fetching the movie page when cached."""
        entry = self.store.get(movie_number)
        if entry is not None:
            return MoviePageRef(
                page_id=entry.page_id,
                movie_number=entry.movie_number,
                title=entry.movie_number,
                source_url=entry.source_url
                or f"{self.client.base_url}/{entry.page_id}.html",
            )
        result = self.client.search_movie(movie_number)
        if result is None:
            return None
        ref, _html = result
        self.store.upsert(
            movie_number,
            page_id=ref.page_id,
            source_url=ref.source_url,
        )
        return ref

    def get_page(
        self, movie_number: str
    ) -> tuple[MoviePageRef, str] | None:
        entry = self.store.get(movie_number)
        if entry is not None:
            html = self.client.fetch_page_by_id(entry.page_id)
            if html is not None:
                ref = parse_movie_page_ref(
                    html,
                    expected_number=movie_number,
                    page_url=entry.source_url
                    or f"{self.client.base_url}/{entry.page_id}.html",
                    base_url=self.client.base_url,
                )
                if ref is not None:
                    return ref, html
            self.store.delete(movie_number)

        result = self.client.search_movie(movie_number)
        if result is None:
            return None
        ref, html = result
        self.store.upsert(
            movie_number,
            page_id=ref.page_id,
            source_url=ref.source_url,
        )
        return ref, html
