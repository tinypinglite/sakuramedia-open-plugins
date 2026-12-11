# SakuraMedia AVMOO Metadata Plugin

[简体中文](./README.zh-CN.md) | English

Provides movie metadata from AVMOO by movie number, and supports subscribed-actor movie list sync.

## How it works

- Metadata is looked up by movie number only: the plugin calls the AVMOO search API first, confirms an exact movie-number match, and then fetches the details.
- Provides movie number, title, release date, and duration (all required), plus maker, director, series, actors, tags, cover, and sample images.
- Title, tags, maker, director, series, and actor names are selected from the multilingual fields returned by AVMOO. The language is controlled by `metadata_language`; when the requested language is missing, the plugin falls back to the original field or Japanese.
- AVMOO has no movie summary, so `summary` is empty.
- Actor names are ordered by the selected language; names in other languages are placed in `alias_names` for host matching and profile enrichment.
- Cover and sample images are downloaded into the plugin's `data/metadata-tmp/` and delivered to the host, which removes them after import.
- Subscribed-actor sync first resolves the AVMOO star ID from the actor name/aliases, then pages through that actor's movie list and returns movie numbers.
- Incremental sync only emits movies released within the last `actor_movies_lookback_days` days; full sync walks every page.
- The host tries metadata sources in the order they are enabled; this plugin can be enabled alongside other metadata sources.

## Requirements

The host must support the `catalog.metadata_source` plugin extension point and the plugin i18n foundation (Host API 19 or later).

## Installation

In SakuraMedia, go to "System Settings → Plugins → Plugin Market", search for AVMOO, install, and enable it. Alternatively, zip the plugin root directory (with `manifest.json` at the root) and upload it via "Install Plugin". Restart the API and APS services after installation.

## Configuration

```json
{
  "metadata_language": "auto",
  "timeout_seconds": 20,
  "min_request_interval_seconds": 1.0,
  "actor_movies_lookback_days": 30
}
```

- `metadata_language`: `auto` (default) follows the host's current request/task language (`zh-CN` / `en`); it can also be pinned to `zh-CN`, `en`, or `ja`. It only affects metadata delivered on new imports or manual refreshes and never rewrites existing movies. Restart the API and APS services after changing it.
- `timeout_seconds`: timeout for a single request, in seconds. Default: 20.
- `min_request_interval_seconds`: minimum interval between AVMOO API requests inside APS, in seconds. Default: 1 second; the API process does not apply this rate limit.
- `actor_movies_lookback_days`: lookback window for incremental subscribed-actor movie sync, in days. Default: 30.

## Source notes

- The main AVMOO site is currently not behind Cloudflare; it responds with nginx + Varnish. An empty User-Agent returns 403, so the plugin always sends a browser UA.
- The image CDN `jp.netcdn.space` is behind Cloudflare, but plain GET requests can download images without extra cookies.
- AVMOO's actor data also includes birthday, height, measurements, cup size, hometown, blood type, and hobbies. The movie metadata plugin only uses movie-related fields; the actress profile enrichment plugin uses the actor profile fields.

## Multilingual / i18n

This plugin declares Host API 19 and supports `zh-CN` / `en`:

- Language catalogs live in `i18n/zh-CN.json` and `i18n/en.json`.
- The plugin name, settings labels, and runtime error messages all come from the catalogs.
- With `metadata_language=auto`, the plugin reads the host's `context.i18n.locale`. Background tasks have no request context, so the host injects the first account's `User.language`.
- Metadata language is not translation; it selects among the `*_cn` / `*_tw` / `*_ja` / `*_en` fields returned in a single AVMOO response. English title coverage is limited; when English is missing, the plugin falls back to Japanese.
- `tags` / `series` / `actors` are global entities in the host. Switching language creates a second row for the same concept in another language. Only switch when you explicitly want English entity fields.

## License

This project is licensed under the [PolyForm Noncommercial License 1.0.0](./LICENSE); non-commercial use only.

Copyright (C) 2026 tinypinglite
