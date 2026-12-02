# SakuraMedia 更多影片

持续扩展 SakuraMedia 可浏览的影片目录：提供 **JavDB 有码追新** 和 **DMM 历史收藏榜分批补库** 两个独立定时任务，免登录即可运行，达标番号交由宿主已启用的元数据源自动入库。

## 能力

- **JavDB 有码追新**：匿名访问 JavDB Web 镜像站 `/censored?vft=0&vst=1&page=N`（按发布日期降序，仅覆盖有码，不拉取详情页），按列表页评分人数筛选新片并自动导入。
- **DMM 历史热门补库**：通过 DMM GraphQL 按历史收藏人数（`BOOKMARK_COUNT`）降序拉取 2D 有码 AV 清单（不调详情页，使用宿主番号解析器从 CID 提取番号，无法解析的自动跳过），持久化在本地 SQLite `data/dmm_history.sqlite3` 中，按每次入库上限细水长流导入；已入库影片自动跳过，失败影片进入冷却期避免反复消耗额度。
- **复用宿主元数据源**：达标番号通过宿主 `import_movie_by_number` 按「系统设置 → 元数据源」配置顺序入库；需至少启用一个 Host API 18 元数据插件。
- **多语言支持**：支持 `zh-CN` / `en`。

## 安装

1. 在 SakuraMedia「系统设置 → 插件 → 插件市场」搜索并安装，或下载 Release zip 手动上传安装。
2. 安装后重启 SakuraMedia 后端容器（或重启后端服务）。
3. 进入「系统设置 → 插件 → SakuraMedia 更多影片」按需调整域名、筛选阈值与每次入库上限，保存后重启后端容器生效。

## 配置

| 字段 | 默认值 | 说明 |
|---|---|---|
| `host` | `javdb581.com` | JavDB Web 镜像站域名，只填域名，不要包含协议或路径 |
| `min_rating_count` | `5` | JavDB 追新：最低评分人数，低于该值不入库；`0` 表示不过滤 |
| `max_pages` | `10` | JavDB 追新：每次抓取页数，范围 `1–30` |
| `page_delay_seconds` | `1.0` | JavDB 追新：翻页等待间隔（秒），范围 `0–60` |
| `dmm_history_enabled` | `true` | 是否启用 DMM 历史热门影片补库任务 |
| `dmm_max_items` | `10000` | DMM 历史清单最多拉取的影片总数（范围 `1–10000`） |
| `dmm_daily_import_limit` | `500` | DMM 历史补库单次任务最多尝试导入数量（范围 `1–5000`），已入库跳过不占额度 |
| `dmm_min_bookmark_count` | `0` | DMM 历史补库：最低收藏人数门槛；`0` 表示不过滤 |
| `dmm_refresh_interval_days` | `7` | 本地 SQLite 历史清单刷新间隔天数（`0` 表示每次运行都刷新） |
| `dmm_failed_retry_days` | `7` | 单部历史影片导入失败后的冷却重试天数（范围 `1–365`） |
| `dmm_page_delay_seconds` | `0.5` | 刷新 DMM 清单时的翻页等待间隔（秒），范围 `0–60` |
| `timeout_seconds` | `20.0` | 单次网络请求超时（秒），范围 `1–120` |
| `max_retries` | `2` | 网络错误与 429/5xx 最大重试次数，范围 `0–5` |

## 任务

- `sakuramedia_new_more_movies_sync`（`sync-new-more-movies`）：JavDB 有码最新列表追新，默认每天 `06:00` 执行。
- `sakuramedia_new_more_movies_dmm_history`（`sync-new-more-movies-dmm-history`）：DMM 历史热门影片分批补库，默认每天 `04:00` 执行。

## 许可证

[PolyForm Noncommercial License 1.0.0](./LICENSE)

Copyright (C) 2026 tinypinglite
