# SakuraMedia FC2CMADB 元数据插件

按 FC2 商品号从 FC2CMADB 镜像提供影片元数据。

## 数据与语言

- 标题和标签为日文；内容由 FC2 卖家提供，可能混用中文或英文。
- 没有独立简介，插件的 `summary` 始终为空。
- 女优栏为 best-effort：镜像的延迟属性可用时附加，失败时保留其余元数据。
- 提供封面；镜像页没有剧情图字段，`plot_image_paths` 为空。

## 网络要求

- 不需要日本 IP。
- 不需要 `cf_clearance` 或浏览器；站点当前使用 Cloudflare CDN，但没有挑战页。
- 中国大陆出口可直接访问。

## 配置

- `timeout_seconds`：单次请求超时，默认 20 秒。
- `min_request_interval_seconds`：APS 进程内的最小请求间隔，默认 2 秒。

## 安装

把仓库根目录打包为 zip（根目录包含 `manifest.json`），从 SakuraMedia
「系统设置 → 插件」安装并启用，然后重启 API 和 APS 服务。

## License

[PolyForm Noncommercial License 1.0.0](./LICENSE)
