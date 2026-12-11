# SakuraMedia JAV321 元数据插件

按番号从 `jp.jav321.com` 提供影片元数据。

## 数据与语言

- 处理常规番号（含 DMM/FANZA、MGS/Prestige 素人及 VR）与部分老无码系列（Tokyo-Hot、MKBD、SMBD、CWPBD、LAFBD 等）；不覆盖 FC2 与纯数字无码（1Pondo/Caribbeancom）。
- 支持 MGS 素人去数字前缀查询（例如 `MIUM-1000`、`LUXU-1500` 可直接命中对应作品），并做严格番号校验避免模糊串号。
- 提供日文标题、发售日、厂牌、封面与多张剧情图；MGS 素人及 2024 年以前老 DMM 作品同时提供时长、标签或日文简介，2025 年以来的部分 DMM 新片在源站缺少时长与简介，适合与其它元数据源组合补全。
- 源站不提供导演字段，`director_name` 为空。

## 网络要求

- 不需要 `cf_clearance` 或浏览器验证，源站直连返回 HTML。
- 封面与剧情图分别来自 `pics.dmm.co.jp`、`www.jav321.com` 与 `image.jav321.com`，下载时按来源直连。

## 配置

- `timeout_seconds`：单次请求超时，默认 20 秒。
- `min_request_interval_seconds`：APS 进程内的最小请求间隔，默认 2 秒。

## 安装

把插件目录打包为 zip（根目录包含 `manifest.json`），从 SakuraMedia
「系统设置 → 插件」安装并启用，然后重启 API 和 APS 服务。

## License

[PolyForm Noncommercial License 1.0.0](./LICENSE)
