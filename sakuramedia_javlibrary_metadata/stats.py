"""JavLibrary interaction stats delivery."""

from __future__ import annotations

import math

from src.plugins import (
    PluginMovieStatsField,
    PluginMovieStatsSnapshot,
    PluginMovieStatsSource,
)

from .constants import HEAT_VERSION
from .gateway import JavLibraryGateway
from .movie_page import parse_movie_page
from .translations import text_map

WANT_REFERENCE = 5000
WATCHED_REFERENCE = 3000
OWNED_REFERENCE = 3000
HEAT_SCALE = 1000

_FIELD_SPECS = (
    ("score", "float", "stats.fields.score", 10.0),
    ("want_watch_count", "int", "stats.fields.want_watch_count", None),
    ("watched_count", "int", "stats.fields.watched_count", None),
    ("owned_count", "int", "stats.fields.owned_count", None),
)


def build_stats_source(gateway: JavLibraryGateway) -> PluginMovieStatsSource:
    return PluginMovieStatsSource(
        fields=_stats_fields(),
        heat_version=HEAT_VERSION,
        fetch_stats=JavLibraryStatsSource(gateway=gateway).fetch_stats,
    )


def _stats_fields() -> list[PluginMovieStatsField]:
    return [
        PluginMovieStatsField(
            key=key,
            value_type=value_type,
            label_i18n=text_map(label_key),
            max=max_value,
        )
        for key, value_type, label_key, max_value in _FIELD_SPECS
    ]


def calculate_heat(
    *,
    want_watch_count: int = 0,
    watched_count: int = 0,
    owned_count: int = 0,
) -> int:
    normalized = (
        0.45
        * math.log1p(max(0, want_watch_count))
        / math.log1p(WANT_REFERENCE)
        + 0.35
        * math.log1p(max(0, watched_count))
        / math.log1p(WATCHED_REFERENCE)
        + 0.20
        * math.log1p(max(0, owned_count))
        / math.log1p(OWNED_REFERENCE)
    )
    return max(0, int(round(normalized * HEAT_SCALE)))


class JavLibraryStatsSource:
    def __init__(self, *, gateway: JavLibraryGateway):
        self.gateway = gateway

    def fetch_stats(
        self, movie_number: str
    ) -> PluginMovieStatsSnapshot | None:
        result = self.gateway.get_page(movie_number)
        if result is None:
            return None
        ref, html = result
        parsed = parse_movie_page(html, ref=ref)
        if parsed is None:
            return None

        values: dict[str, int | float] = {}
        if parsed.score is not None and parsed.score > 0:
            values["score"] = float(parsed.score)
        if parsed.want_watch_count is not None:
            values["want_watch_count"] = parsed.want_watch_count
        if parsed.watched_count is not None:
            values["watched_count"] = parsed.watched_count
        if parsed.owned_count is not None:
            values["owned_count"] = parsed.owned_count
        if not values:
            return None

        return PluginMovieStatsSnapshot(
            values=values,
            heat=calculate_heat(
                want_watch_count=parsed.want_watch_count or 0,
                watched_count=parsed.watched_count or 0,
                owned_count=parsed.owned_count or 0,
            ),
        )
