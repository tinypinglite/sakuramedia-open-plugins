# SakuraMedia FC2DB 元数据插件

按 FC2 商品号从 `fc2db.net` 提供 FC2-PPV 影片元数据。

## 数据与语言

- 仅处理 `FC2` 类番号，提供日文标题、发售日、时长、卖家、女优、标签与封面。
- 女优识别覆盖率较高；对未实名素人，站点可能标注描述性称呼。
- 封面为站点托管的正方形裁切 WebP，建议在多源配置中排在 `FC2` 官方源之后，用来补全女优、卖家和标签。
- 站点不提供剧情简介和剧情图，`summary` 与 `plot_images` 始终为空。

## 网络要求

- 不需要日本 IP，封面图托管在 `img.fc2db.net`，可直接下载。
- 站点前置 Cloudflare 年龄确认门；如果站点后续收紧规则触发年龄确认或 Turnstile 验证，插件会直接报错提示而不会尝试绕过。

## 配置

- `timeout_seconds`：单次请求超时，默认 20 秒。
- `min_request_interval_seconds`：APS 进程内的最小请求间隔，默认 2 秒。

## 安装

把插件目录打包为 zip（根目录包含 `manifest.json`），从 SakuraMedia
「系统设置 → 插件」安装并启用，然后重启 API 和 APS 服务。

## License

[PolyForm Noncommercial License 1.0.0](./LICENSE)
