# SakuraMedia BestJavPorn 元数据插件

按番号从 `www.bestjavporn.com` 的 `/ja/` 日文页提供影片元数据。

## 数据与语言

- 覆盖常规有码、MGS 素人、FC2-PPV、1Pondo、Caribbeancom、HEYZO、Tokyo-Hot 等多类番号，适合作为低优先级全品类兜底源。
- 固定抓取 `/ja/` 日文页面，优先匹配原版条目（其次字幕版，最后无码流出），自动清理标题中的番号及 `[英語字幕]`、`[無修正流出]` 等前缀。
- 站点展示的「商品発売日」实际为站内上传发布日期，可能晚于影片官方发售日；建议在多源顺序中置于主元数据源之后。
- 提供封面、时长、厂牌、女优和标签；站点不提供剧情简介和剧情图，`summary` 与 `plot_images` 始终为空。

## 网络要求

- 站点使用 Cloudflare CDN，要求常规浏览器请求头；若触发 Cloudflare 质询页会报错提示。
- 封面托管在 `pics.pornfhd.com`，可直接下载。

## 配置

- `timeout_seconds`：单次请求超时，默认 20 秒。
- `min_request_interval_seconds`：APS 进程内的最小请求间隔，默认 2 秒。

## 安装

把插件目录打包为 zip（根目录包含 `manifest.json`），从 SakuraMedia
「系统设置 → 插件」安装并启用，然后重启 API 和 APS 服务。

## License

[PolyForm Noncommercial License 1.0.0](./LICENSE)
