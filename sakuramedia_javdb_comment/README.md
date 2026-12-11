# SakuraMedia JavDB 评论插件

> **登录说明：** JavDB 已要求图形验证码。插件内置 `ddddocr common_old`
> ONNX 模型在本地自动识别 5 位字母验证码，无需手动输入。

按番号从 JavDB 提供影片评论，并在影片详情页显示「查看评论」入口。

## 功能

- 按番号查询 JavDB 影片，再读取对应的评论列表。
- 评论支持分页，以及按最新、最热排序。
- 不提供影片资料、互动数、演员订阅同步、榜单、关键词搜索或影片入库。

## 重要提醒

**本插件必须登录 JavDB 账号后才能使用。**

- 插件会使用你填写的账号登录 JavDB。这会影响同一账号在其他设备上的 JavDB App 登录状态，可能需要重新登录。
- 建议使用专门注册的 JavDB 小号，不要使用重要账号。
- 使用第三方插件访问 JavDB 存在账号被限制或封禁的风险，请自行评估后再使用。

## 安装与使用

### 1. 安装插件

可以直接在「系统设置 → 插件 → 插件市场」中搜索并安装本插件。

不使用插件市场时，也可以将插件根目录内容直接打包为 zip，根目录必须包含 `manifest.json`，不要套外层目录，然后在「系统设置 → 插件 → 安装插件」中上传安装。

### 2. 重启后端并配置账号

1. 安装完成后，重启一次后端容器（首次启动会自动同步 `onnxruntime` 依赖，需容器可访问 PyPI）。
2. 关闭并重新打开 SakuraMedia App。
3. 进入「系统设置 → 插件」，找到「SakuraMedia JavDB 评论」并打开设置。
4. 填写 JavDB 用户名和密码，保存配置。

`host` 默认是 `jdforrepam.com`，没有特殊需要不要修改。

### 3. 绑定评论来源

1. 保存账号后，再次重启后端容器。
2. 重新打开 SakuraMedia App。
3. 进入「系统设置 → 元数据源」，在评论来源中选择「SakuraMedia JavDB 评论」。

### 4. 启用查看评论入口

1. 绑定完成后，最后重启一次后端容器。
2. 重新打开 SakuraMedia App，进入任意影片详情页，即可看到「查看评论」按钮。

插件启用、账号配置和评论来源绑定都由后端在启动时加载，因此请按上述顺序操作，不要跳过重启步骤。以后修改 JavDB 用户名或密码后，也需要重启后端容器才能生效。

## 配置项

- `host`：JavDB 主机，默认 `jdforrepam.com`，只填域名。
- `username` / `password`：JavDB 账号，必须填写；未配置时无法正常读取评论。
- `timeout_seconds`：单次请求超时，默认 60 秒。
- `max_retries`：网络错误和 429/5xx 的最大重试次数，默认 1。

## 工作方式

- 插件先按番号解析 JavDB 影片 ID，再读取该影片的评论列表。
- 登录 token 和「番号 → JavDB 影片 ID」缓存保存在插件 `data/javdb/`，可由 API / APS 跨进程共享。
- 评论通常在打开影片详情页时按需读取，插件不会主动批量抓取评论。

## 缓存

- `data/javdb/session.json`：JavDB 登录 token，按账号指纹隔离，文件权限 `0600`。
- `data/javdb/ids.json`：番号到 JavDB ID 的永久缓存；JavDB 返回 404 时自动失效重查。
- token 缓存使用跨进程文件锁，API 和 APS 不会同时重复登录。

## 多语言

本插件声明 Host API 18，支持 `zh-CN` / `en`。语言包位于 `i18n/zh-CN.json` 和 `i18n/en.json`。

## 许可证

[PolyForm Noncommercial License 1.0.0](./LICENSE)

Copyright (C) 2026 tinypinglite
