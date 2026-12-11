# SakuraMedia R18.dev 离线元数据插件

基于 R18.dev 官方每周公开的 CC0 数据库快照，经 GitHub Actions 裁剪构建为精简只读 SQLite 数据集，在本地提供毫秒级影片元数据查询。

## 能力与数据范围

- 覆盖 FANZA / DMM 常规有码与上架 FANZA 素人区的作品（含大量 DMM 已下架历史归档）；不覆盖 MGS 独占、纯数字无码（1Pondo / Caribbeancom）与 FC2。
- 提供标题、发行日期、时长、封面、剧照、厂牌、导演、系列、女优（含别名）与标签，支持按界面语言切换日文原名或英文元数据；R18.dev 数据集不包含日文简介，简介字段交由其它元数据源自动补齐。
- 文本元数据全部从本地 `data/r18dev.sqlite3` 只读查询，零在线 API 限流；封面与剧照按需从 `pics.dmm.co.jp` 下载。
- 支持订阅演员（女优）影片列表同步：基于本地数据集按需构建派生演员索引（`data/r18dev-actor-index.sqlite3`），支持日文原名、繁简汉字、括号别名、英文罗马音（含名序互换兜底）与改名多 ID 合并；自动过滤蓝光、特典、廉价重发等衍生 SKU，并兼容 2026 年起上游缺少 `dvd_id` 的新片番号还原；首次同步自动全量，后续按最后发行日期回溯 30 天增量，也支持手动全量同步。
- 内置后台同步任务（默认每日检查一次清单，仅在每周二上游更新后下载 ~80 MiB 压缩包并校验 SHA-256 后原子替换本地数据库，并同步更新本地演员索引），也支持在系统任务页手动立即同步。
- 首次安装尚未同步数据集时，查询与演员同步都会安全跳过，不阻塞其它元数据源。

## 配置

- `metadata_language`：元数据语言，默认 `auto`（中文界面优先日文原名，英文界面优先英文，缺失自动回退）；也可固定为 `zh-CN`、`en` 或 `ja`。
- `dataset_manifest_url`：数据集清单 JSON 地址，默认指向本仓 `r18dev-dataset` Release 的 `dataset-manifest.json`，可替换为自定义镜像地址。
- `mirror_url_prefix`：可选 GitHub 加速前缀。留空时先快速尝试 GitHub 直链，不通自动回退内置公共加速节点（`gh-proxy.com` / `gh-proxy.org` / `hk.gh-proxy.com`）；填写后优先走该前缀。
- `timeout_seconds`：清单检查与封面/剧照下载的单次超时时间，默认 20 秒。
- `download_timeout_seconds`：下载离线 SQLite 压缩包的总超时时间，默认 300 秒。

## 安装

在 SakuraMedia 的「系统设置 → 插件」中安装并启用后重启服务，然后在「系统任务」中手动执行一次「检查并同步 R18.dev 离线元数据集」（或等待每日定时同步自动拉取）。

## License

[PolyForm Noncommercial License 1.0.0](./LICENSE)
