# SakuraMedia JavLibrary 插件

按番号从 JavLibrary 镜像站提供影片元数据、互动数和评论，作为 SakuraMedia 的独立来源。

## 能力

- `catalog.metadata_source`：影片元数据、封面与预览图
- `catalog.movie_stats`：评分、想看、看过、拥有
- `catalog.movie_reviews`：带评分的「使用者评论」+ 不带评分的「使用者文章」

JavLibrary 页面没有剧情简介和系列字段，因此 `summary` 为空、`series_name` 为空。

## 环境要求

- SakuraMedia 后端 Host API 19
- Python `>=3.10,<3.11`
- `beautifulsoup4>=4.12,<5`

## 安装

将插件根目录打包为 zip（压缩包根目录需包含 `manifest.json`），从 SakuraMedia 的「系统设置 → 插件」安装并启用，然后重启 API 和 APS 服务。

## 配置

- `host`：JavLibrary 镜像站域名，默认 `www.f101w.com`，只填域名
- `timeout_seconds`：请求超时，默认 20 秒
- `min_request_interval_seconds`：页面请求最小间隔，默认 3 秒

## License

[PolyForm Noncommercial License 1.0.0](./LICENSE)


