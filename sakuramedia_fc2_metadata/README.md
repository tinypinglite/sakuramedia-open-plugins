# SakuraMedia FC2 官方元数据插件

按 FC2 商品号从官方商品页提供影片元数据。

## 数据与语言

- 标题、简介和标签为日文；卖家可能混用中文、英文或宣传语。
- 官方商品页没有演员栏，演员字段为空。
- 提供封面和剧情样张。

## 网络要求

- 不需要日本 IP。
- 不使用 Cloudflare、Cookie 或年龄门。
- 中国大陆出口直连可能被重置，需要海外网络或代理。

## 配置

- `timeout_seconds`：单次请求超时，默认 20 秒。
- `min_request_interval_seconds`：APS 进程内的最小请求间隔，默认 2 秒。

## 安装

把仓库根目录打包为 zip（根目录包含 `manifest.json`），从 SakuraMedia
「系统设置 → 插件」安装并启用，然后重启 API 和 APS 服务。

## License

[PolyForm Noncommercial License 1.0.0](./LICENSE)
