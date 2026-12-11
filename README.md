# SakuraMedia 开源插件

SakuraMedia 官方开源插件的源码仓库：源码公开，欢迎审阅和提交 PR。插件包（纯 Python `.py` 源码 zip）发布在本仓 Releases，并通过 [SakuraMedia 插件市场](https://tinypinglite.github.io/sakuramedia-plugin-market/) 分发。

## 插件

| 插件 | plugin_id | 说明 |
| --- | --- | --- |
| 本地存储与 qBittorrent | `sakuramedia_local_provider` | 接入本地媒体目录，提供手动导入、qBittorrent 下载、后端代理播放、缩略图和片段。[说明](sakuramedia_local_provider/README.md) |
| 115 网盘 | `sakuramedia_115_provider` | 接入 115 网盘媒体库，提供文件浏览、影片导入、115 离线下载、播放、缩略图和片段。[说明](sakuramedia_115_provider/README.md) |
| 光鸭云盘 | `sakuramedia_guangyapan_provider` | 接入光鸭云盘媒体库，提供文件浏览、影片导入、云添加下载、播放、缩略图和片段。[说明](sakuramedia_guangyapan_provider/README.md) |
| SakuraMedia 更多影片 | `sakuramedia_new_more_movies` | 匿名抓取 JavDB 有码最新列表追新，并按 DMM 历史收藏榜分批补库，持续扩展影片列表。[说明](sakuramedia_new_more_movies/README.md) |
| SakuraMedia JavDB 评论 | `sakuramedia_javdb_comment` | 按番号从 JavDB 提供影片评论，支持分页与最新/最热排序；**此插件登录已失效，暂不可使用**，源码公开供参考或自行适配。[说明](sakuramedia_javdb_comment/README.md) |
| 按时长/番号特征/标签判定合集影片 | `sakuramedia_judge_collecttion_movie` | 按影片时长、番号前后缀特征与关联标签自动标记合集影片，不覆盖 App 内的手动判定。[说明](sakuramedia_judge_collecttion_movie/README.md) |
| SakuraMedia 影片文案抓取与翻译 | `sakuramedia_movie_scrape_translate` | 从 DMM 抓取影片日文标题和简介，可选调用 OpenAI 兼容模型翻译成中文后写回影片。[说明](sakuramedia_movie_scrape_translate/README.md) |
| SakuraMedia SubtitleCat 中文字幕 | `sakuramedia_subtitlecat` | 通过 SubtitleCat 为已有影片抓取中文字幕，支持手动单部抓取与每日定时处理已订阅影片。[说明](sakuramedia_subtitlecat/README.md) |
| JavBus | `sakuramedia_javbus_metadata` | 按番号从 JavBus 提供影片元数据，并支持订阅演员影片列表全量/增量同步。[说明](sakuramedia_javbus_metadata/README.md) |
| DMM / FANZA | `sakuramedia_dmm_metadata` | 按番号从 DMM / FANZA 的 GraphQL 目录提供影片元数据（含日文简介、封面与样张）。[说明](sakuramedia_dmm_metadata/README.md) |
| AVMOO | `sakuramedia_avmoo_metadata` | 按番号从 AVMOO 提供多语言影片元数据，并支持订阅演员影片列表同步。[说明](sakuramedia_avmoo_metadata/README.md) |
| JavLibrary | `sakuramedia_javlibrary_metadata` | 按番号从 JavLibrary 镜像站提供影片元数据、互动数与评论。[说明](sakuramedia_javlibrary_metadata/README.md) |
| FC2 | `sakuramedia_fc2_metadata` | 按商品号从 FC2 官方商品页提供影片元数据（含日文简介、封面与剧情样张）。[说明](sakuramedia_fc2_metadata/README.md) |
| FC2CMADB | `sakuramedia_fc2cmadb_metadata` | 按商品号从 FC2CMADB 镜像提供影片元数据（含演员信息与封面）。[说明](sakuramedia_fc2cmadb_metadata/README.md) |
| FC2DB | `sakuramedia_fc2db_metadata` | 按商品号从 FC2DB 提供 FC2 影片元数据（含女优、卖家与标签）。[说明](sakuramedia_fc2db_metadata/README.md) |
| JAV321 | `sakuramedia_jav321_metadata` | 按番号从 JAV321 提供影片元数据（支持 DMM、MGS 素人与部分无码作品，含剧照与老片简介）。[说明](sakuramedia_jav321_metadata/README.md) |
| R18.dev | `sakuramedia_r18dev_metadata` | 基于 R18.dev 每周离线精简数据集提供本地毫秒级影片元数据查询（含 DMM/FANZA 历史归档与日英双语，支持定时同步）。[说明](sakuramedia_r18dev_metadata/README.md) |

## 安装

在 SakuraMedia 的「系统设置 → 插件」里从插件市场安装，或下载本仓 Releases 里的 zip 手动安装，安装后重启 API 和 APS 服务。

## 目录结构

- 每个插件一个目录，目录名即 `manifest.json` 里的 `plugin_id`
- `i18n/`、`prompts/`、`LICENSE`、`README.md` 等附属文件随插件目录一起打包
- `.github/` 是发版流水线，不参与打包

## 发版

维护者流程（新插件第一次发版按这个顺序，顺序错了市场同步会报错）：

1. 修改插件 `manifest.json` 里的 `version`（新插件先落到 main）
2. 打 tag `<plugin_id>-v<version>` 并发布 Release
3. 流水线直接打包为纯 Python `zip` + `.sha256`，在后端镜像中做加载校验后传到该 Release
4. 需要让市场收录时，再往 `sakuramedia-plugin-market` 提交 `plugins/<plugin_id>.json`（`source: external`、`repo` 指向本仓）；之后每次发版都会自动同步，客户端即可看到新版本

## 参与贡献

- 代码风格、目录结构和 `manifest.json` 字段要保持与现有插件一致；发版校验会检查 `plugin_id`、`version`、`host_api_version`、`requires_python` 和 `release_api_url`
- 插件测试在各插件目录的 `tests/` 下，用 pytest 运行，需要 Python 3.10、插件依赖，以及把 `SAKURAMEDIA_HOST_ROOT` 指向 [SakuraMediaBE](https://github.com/tinypinglite/sakuramediabe) 根目录
- 提交前请只改与本次改动相关的文件，不要顺手重排或格式化无关代码

## 许可证

[PolyForm Noncommercial License 1.0.0](LICENSE)

Copyright (C) 2026 tinypinglite
