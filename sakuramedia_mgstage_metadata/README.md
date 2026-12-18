# SakuraMedia MGStage 元数据插件

按番号从 MGStage 详情页提供影片元数据，覆盖 DMM 未收录的 PRESTIGE 系列及素人独占作品。

## 数据与语言

- 标题、简介、片商、系列、演员和标签均为日文；不翻译标题或标签。
- 提供封面和剧照；发行日期优先使用「配信開始日」，缺失时回退「商品発売日」。
- 素人作品无演员链接时留空，避免把年龄与职业描述误当演员名。

## 配置

- `timeout_seconds`：单次请求超时，默认 20 秒。
- `min_request_interval_seconds`：APS 进程内的最小请求间隔，默认 1.0 秒。

## 安装

把插件目录打包为 zip（根目录包含 `manifest.json`），从 SakuraMedia
「系统设置 → 插件」安装并启用，然后重启 API 和 APS 服务。

## License

[PolyForm Noncommercial License 1.0.0](./LICENSE)
