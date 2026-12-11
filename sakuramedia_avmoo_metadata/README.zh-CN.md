# SakuraMedia AVMOO 元数据插件

简体中文 | [English](./README.md)

按番号从 AVMOO 提供影片元数据，并支持订阅演员影片列表同步。

## 工作方式

- 元数据只按番号查询，先调用 AVMOO 搜索接口，确认番号完全一致后再读取详情。
- 提供番号、标题、发行日期、时长（均必填）、片商、导演、系列、演员、标签、封面和剧照。
- 标题、标签、片商、导演、系列和演员名从 AVMOO 返回的多语言字段中选择；语言由 `metadata_language` 决定，缺对应语言时回退到原始字段或日文。
- AVMOO 没有影片简介，简介为空。
- 演员名按所选语言排序，其余语言的姓名会放进别名，交给宿主匹配和资料补全。
- 封面和剧照下载到插件 `data/metadata-tmp/` 交付，宿主导入后删除。
- 订阅演员同步先按演员姓名/别名解析 AVMOO star ID，再按演员影片列表分页返回番号。
- 增量同步只交付最近 `actor_movies_lookback_days` 天发行的影片；全量同步翻完所有页。
- 宿主按元数据源启用顺序依次尝试，本插件与其他元数据来源可以同时启用。

## 环境要求

宿主需支持 `catalog.metadata_source` 插件扩展点与插件多语言基座（Host API 19 及以上）。

## 安装

在 SakuraMedia 的「系统设置 → 插件 → 插件市场」搜索 AVMOO 安装并启用；也可以将插件根目录打包为 zip（根目录包含 `manifest.json`），从「安装插件」上传。安装后重启 API 和 APS 服务。

## 配置

```json
{
  "metadata_language": "auto",
  "timeout_seconds": 20,
  "min_request_interval_seconds": 1.0,
  "actor_movies_lookback_days": 30
}
```

- `metadata_language`：`auto`（默认）跟随宿主当前请求/任务语言（`zh-CN` / `en`）；也可固定为 `zh-CN`、`en` 或 `ja`。只影响新导入或手动刷新时交付的元数据，不会回改已有影片；修改后需重启 API 和 APS 服务。
- `timeout_seconds`：单次请求超时（秒），默认 20。
- `min_request_interval_seconds`：APS 内 AVMOO 接口请求最小间隔（秒），默认 1 秒；API 进程不启用该限速。
- `actor_movies_lookback_days`：演员影片增量同步回溯天数，默认 30。

## 来源说明

- AVMOO 主站当前不是 Cloudflare 防护，响应为 nginx + Varnish；空 User-Agent 会返回 403，插件固定发送浏览器 UA。
- 图片 CDN `jp.netcdn.space` 使用 Cloudflare，但普通 GET 可直接下载，不需要额外 Cookie。
- AVMOO 接口返回的演员资料还包含生日、身高、三围、罩杯、出生地、血型和爱好；影片元数据插件只使用影片相关字段，女优资料补全插件会使用演员资料字段。

## 多语言 / i18n

本插件声明 Host API 19，支持 `zh-CN` / `en`：

- 语言包放在 `i18n/zh-CN.json`、`i18n/en.json`。
- 插件名、设置项标题和运行时错误文案都通过语言包提供。
- `metadata_language=auto` 时读取宿主 `context.i18n.locale`；后台任务没有请求上下文，宿主会按第一个账号的 `User.language` 注入。
- 元数据语言不是翻译，而是在 AVMOO 一次返回的 `*_cn` / `*_tw` / `*_ja` / `*_en` 字段里选择。英文标题覆盖有限，缺英文时仍回退到日文。
- `tags` / `series` / `actors` 在宿主是全局实体；切换语言会让同一概念以另一种语言再建一行。只在明确需要英文实体字段时切换。

## License

本项目采用 [PolyForm Noncommercial License 1.0.0](./LICENSE)，仅允许非商业用途。

Copyright (C) 2026 tinypinglite
