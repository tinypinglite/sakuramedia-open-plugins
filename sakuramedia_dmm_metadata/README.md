# SakuraMedia DMM / FANZA 元数据插件

按番号从 DMM / FANZA 的 GraphQL 目录提供影片元数据。

## 数据与语言

- 标题、简介、片商、系列、演员、导演和标签均为日文。
- 标量来自 DMM 官方目录；不翻译标题或标签。
- 提供封面和样张。

## 配置

- `timeout_seconds`：单次请求超时，默认 20 秒。
- `min_request_interval_seconds`：APS 进程内的最小请求间隔，默认 0.5 秒。

## 安装

把仓库根目录打包为 zip（根目录包含 `manifest.json`），从 SakuraMedia
「系统设置 → 插件」安装并启用，然后重启 API 和 APS 服务。

## License

[PolyForm Noncommercial License 1.0.0](./LICENSE)
