# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/zh-CN/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/lang/zh-CN/spec/v2.0.0.html).

## [Unreleased]

### Changed

- 更新 2027 年法定节假日数据（春节 2 月 5 日至 13 日放假 9 天，端午、中秋各 1 天）
- 节假日数据生成脚本的解析补齐两种情况：「放假，共N天」的短假、调休日期写作「（星期日）」，此前一日假期会被当成 3 天、调休日期会被丢掉

### Removed

- 移除大模型旧协议名的兼容。升级前请将 `chat`、`responses` 和 `anthropic` 分别改为 `openai_chat_completions`、`openai_responses` 和 `anthropic_messages`

## [0.29.6] - 2026-11-02

### Added

- 为 `chat` 命令接入内置 `--shortcut` 选项，超级管理员可把最近一次对话命令（含 `--model` 等选项）注册成 `/ds` 这样的快捷命令

## [0.29.5] - 2026-08-11

### Changed

- 重构“吃什么”插件，支持独立刷新远程美食数据、跨平台正式命令、带署名的远程图片缓存与场景化回复，并统一远程 JSON 缓存逻辑
- 为 `zssm` 添加 `-r|--render`，按次将解释结果渲染为 Markdown 图片，失败时回退为文字

## [0.29.4] - 2026-08-09

### Added

- 添加“xxxx吃啥/吃什么”自然语言命令，从 90 种美食中随机推荐，并在可用时附带人工挑选的 Wikimedia Commons 图片和署名

## [0.29.3] - 2026-08-06

### Added

- 添加 CoolQBot 功能介绍网站，并通过 GitHub Pages 自动部署

### Fixed

- 修复 Agent 达到模型请求上限时，DeepSeek 兼容服务可能把工具调用协议作为普通正文返回的问题；会话开始时提前告知请求预算，收尾请求显式禁止工具调用，并在异常响应时保留已获得结果
- 修复 Agent 等待提示从首次工具调用返回后才开始计时的问题，改为从首次模型请求发出时开始计时，默认延迟 20 秒

## [0.29.2] - 2026-08-05

### Added

- 为 `/llm quota` 添加 `--all`，批量查询本群已启用模型并合并相同额度请求与展示项
- 为 `zssm` 添加 `-a|--agent`，按次启用包括联网搜索在内的工具增强解释

### Changed

- 将额度查询按 Provider 拆分为独立模块，统一复用公共请求、错误处理与结果格式化逻辑
- 将工具增强能力收敛为 `/chat -a|--agent`，并保留 `/agent` 作为 `/chat -a` 的快捷入口

### Fixed

- 修复 `LLM__BASE_URL` 包含 `/v1` 等 API 版本路径时，Aperture 与 DeepSeek 额度接口地址解析错误的问题
- 修复 QQ 适配器不支持 reaction 时缺少大模型开始处理提示的问题，改为发送普通消息反馈

## [0.29.1] - 2026-08-04

### Changed

- 重排大模型回复尾注，分行显示模型链与耗时、Token 用量，并使用中文标签和千分位提高可读性
- 将模型列表与群组模型设置统一为 `/llm model` 子命令，并支持通过 `enable`、`disable` 及 `--all` 增量或批量管理模型
- 模型能力默认包含 `text` 并在列表中显示，允许将模型显式配置为仅 `vision`、专用于图片理解
- 移除模型与 DeepSeek 额度接口的内置地址，未单独配置时仅回退到 `LLM__BASE_URL`
- 将模型 Provider 配置改为枚举，并使用 `openai_chat_completions`、`openai_responses` 与 `anthropic_messages` 完整协议名；当前版本仍兼容旧名称并输出弃用警告，旧名称将在下个版本移除
- 将纯对话与工具调用分别独立为 `/chat` 和 `/agent`，使 `/llm` 专用于 `model`、`tts` 与 `quota`，并将 TTS 管理统一为 `list` / `set` 子命令；@ 对话复用通用选项并支持 `-a|--agent` 按次启用工具，同时规范模型列表帮助与 `--all` 参数校验
- 将 Agent 上限统一为包含首次与收尾在内的模型请求次数，最后一次请求自动禁用工具；移除旧搜索参数的残留处理与独立网页搜索开关，Agent 统一启用全部工具

### Fixed

- 修复时尚品鉴因 B 站空间接口风控而无法查询的问题，改为从攻略腾讯文档提取本期主题、提示、往期与装备方案
- 将非 JSON 模型响应转换为包含 HTTP 状态、内容类型、响应大小与解析位置的可诊断 Provider 错误
- 在大模型与解释模式日志中区分可预期警告与未预期异常，并补充会话和处理阶段上下文

## [0.29.0] - 2026-08-04

### Added

- 添加大模型对话插件 (llm)，支持 Chat Completions、Responses 与 Anthropic Messages 三种 API 格式、命令及群聊 @ 对话、全局和模型级配置、图片输入、响应统计、会话亲和及模型额度查询
- 集成 `zssm` 解释模式，支持文本、关注点、图片、网页和 PDF，并可通过 `--model` 临时指定模型
- 支持超级管理员按群开放模型（默认不开放），并为每个群独立设置默认对话、`zssm` 解释及视觉模型
- 添加天气、节假日、Web 与最终幻想 XIV 内置工具；`web_search` 通过 `-s` 按需启用，支持物价、时尚品鉴、FFLogs 角色排名及安全读取网页、文本、JSON 和 PDF
- 支持在 QQ 平台优先使用原生 Markdown 回复，并在发送失败时回退到图片或文本

### Fixed

- 修复 SQLite 单连接池导致并发会话互相回滚、群级 LLM 配置写入误报成功的问题
- 修复大模型工具调用达到轮数上限后直接失败的问题，改为基于已有结果生成收尾回复
- 修复模型列表未按需显示全局配置与视觉能力、`zssm` 未自动选择本群视觉模型的问题
- 禁止私聊消息触发大模型命令、快捷对话和 `zssm`，避免使用群级会话配置处理私聊

### Removed

- 移除已由 llm 集成替代的 deepseek、llm_quota 与外部 zssm 插件

## [0.28.0] - 2026-07-24

### Added

- 插件适配 QQ 适配器

## [0.27.7] - 2026-05-15

### Added

- 添加大模型额度查询插件 (llm_quota)

## [0.27.6] - 2026-03-30

### Added

- 飞书支持 WebSocket
- parser 支持 htmlrender

## [0.27.5] - 2026-02-19

### Fixed

- 修复 Bison 的内存泄漏问题

## [0.27.4] - 2025-11-25

### Added

- 给复读插件添加缓存

### Fixed

- 修复 SuperUserShortcutExtension 未使用依赖注入的问题
- 修复飞书没有权限或者没有设置别名时的报错

### Changed

- 移除 .env 中多余的配置项

## [0.27.3] - 2025-10-25

### Fixed

- 修复解析插件的内存泄漏

## [0.27.2] - 2025-10-06

### Changed

- resolver2 更名为 parser 并支持 NGA

## [0.27.1] - 2025-09-29

### Added

- 添加链接分享自动解析插件

## [0.27.0] - 2025-09-21

### Added

- 适配和风天气的 API Host
- 添加飞书适配器

### Fixed

- 使用依赖注入的 User 来判断权限

### Changed

- htmlrender 使用外部浏览器

## [0.26.2] - 2025-08-27

### Fixed

- 修复无法推送微博的问题

## [0.26.1] - 2025-08-19

### Added

- 添加抽象插件

### Fixed

- 修复新用户创建失败的问题

## [0.26.0] - 2025-08-14

### Added

- Alisten 插件支持传递用户邮箱
- 替换用户插件里的 session_id 为绑定后的 id

### Changed

- 直接使用 nonebot-plugin-alisten 插件

## [0.25.0] - 2025-08-11

### Added

- 复读插件支持多适配器
- 添加 Alisten 点歌插件

### Fixed

- 修复 alconna 消息缓存问题

### Removed

- 移除 BAWiki 插件

## [0.24.2] - 2025-08-03

### Added

- 添加 Telegram 和 Discord 命令扩展

### Fixed

- 修复天气插件主动获取参数时未响应的问题

## [0.24.1] - 2025-07-29

### Fixed

- 将复读插件的配置项添加到 .env 中

## [0.24.0] - 2025-07-29

### Added

- 添加壁画插件
- 添加群组绑定插件
- 复读插件支持排除指定用户

## [0.23.1] - 2025-06-06

### Fixed

- 修复 zssm 插件每次启动都需要安装浏览器的问题

## [0.23.0] - 2025-05-26

### Added

- 添加 zssm 插件
- 升级 user 插件至 0.5.1
- 升级 memes 插件至 0.8.1

### Changed

- 使用 inspect 插件替代 user 的内置命令

## [0.22.1] - 2025-04-27

### Fixed

- 修复 prometheus 插件无法记录非 alconna 响应器发送消息的问题

## [0.22.0] - 2025-02-27

### Added

- 新增 prometheus 插件

### Removed

- 移除 openai 插件

## [0.21.1] - 2025-02-12

### Fixed

- 修复 deepseek 插件无法临时使用其他模型的问题

## [0.21.0] - 2025-01-31

### Added

- 升级词云插件 0.9.0
- 添加 deepseek 插件

### Fixed

- 修复未提供 openai_api_key 时报错的问题

## [0.20.3] - 2024-12-30

### Fixed

- 修复 memes 和 bison 的依赖问题

## [0.20.2] - 2024-12-30

### Added

- QQ 适配器支持 Webhook
- 镜像自带 healthcheck

## [0.20.1] - 2024-12-02

### Added

- 添加 OpenAI 插件

## [0.20.0] - 2024-09-21

### Added

- 支持通过脚本自动生成节假日信息

### Changed

- 使用 GitHub Pages 上的 json 文件

### Fixed

- 修正子插件的迁移脚本父修订版本号
- 修复普通用户可以开启问候的问题

## [0.19.2] - 2024-08-20

### Fixed

- 再次修复运行迁移脚本时加载插件报错
- 修复无法正常启用和禁用启动问好的问题
- 修复 Discord 适配器无法代理的问题

## [0.19.1] - 2024-08-17

### Added

- 优化 NoneBot 的性能

## [0.19.0] - 2024-08-16

### Added

- 使用 alc 改造插件
- memes 增加表情调用次数统计

### Fixed

- 修复插件订阅 B 站和最终幻想 XIV 出错的问题
- 修复运行迁移脚本时加载插件报错
- 修复未配置 QQ 机器人时的报错
- 修复表情包插件字体缺失的问题

## [0.18.1] - 2024-08-07

### Added

- 支持 QQ 机器人平台的校验文件
- 通过脚本更新 fflogs 的数据

## [0.18.0] - 2024-07-22

### Added

- 升级至 Pydantic V2
- 添加 Discord 和 Telegram 适配器
- 新增机器人健康检查 API

### Changed

- 优化每日委托的体验
- 替换内置的超级用户权限
- 直接使用 Python 官方镜像

## [0.17.5] - 2024-02-27

### Added

- 添加每日委托配对查询功能

## [0.17.4] - 2023-11-30

### Added

- 添加 DoDo 和 Villa 适配器

### Fixed

- 修复无法捕获 NoneBot 错误日志的问题
- 修复打卡历史选项不直观的问题

## [0.17.3] - 2023-11-24

### Added

- 支持 QQ 适配器下频道的 admin 权限

### Fixed

- 修复超级管理员权限判断问题
- 通过环境变量设置 token
- 处理参数有多余的空格的情况

## [0.17.2] - 2023-11-22

### Fixed

- 状态插件默认不发送 Disk 数据

## [0.17.1] - 2023-11-21

### Fixed

- 修复获取用户时的报错

## [0.17.0] - 2023-11-20

### Added

- 添加 QQ 适配器
- 添加 Satori 适配器
- 通过用户名判断是否是超级用户

### Changed

- 使用 orm 插件

### Removed

- 移除 gscode 与 pcr 插件

## [0.16.1] - 2023-11-15

### Added

- 添加多适配器支持
- 添加用户插件

### Fixed

- 修复和风天气无法找到城市时报错的问题

## [0.16.0] - 2023-07-28

### Added

- 添加数据库插件
- 添加词云插件
- FFLogs 添加设置缓存的命令
- 适配插件元信息
- 使用 nonebot-plugin-treehelp 生成插件帮助
- 添加赛博医院，支持入院，出院和查房
- 添加打卡功能，支持健身，饮食，体重，体质打卡

### Changed

- 适配 NoneBot2 2.0.0
- 利用新版 NoneBot2 特性简化帮助
- 将 FFlogs 缓存数据存放至缓存目录
- 直接使用 nonebot-bison 0.8.0 版本
- 利用 eorzeaenv 计算艾欧泽亚天气

### Removed

- 删除 `公主连结Re:Dive` 插件中定时推送功能
- 移除机器人插件

## [0.15.3] - 2021-12-19

### Added

- 添加 `最终幻想XIV` 查价功能

## [0.15.2] - 2021-11-21

### Added

- 添加 `最终幻想XIV` 时尚品鉴功能

### Changed

- 升级 nonebot-hk-reporter(nonebot-bison) 至 0.4.0
- 删除订阅插件回复中不需要的换行符

### Removed

- 移除原神插件

## [0.15.1] - 2021-09-17

### Added

- 添加原神 UID 查询

### Changed

- 升级 nonebot-hk-reporter 至 0.3.2
- 将每日早安与启动问候分离开来，可以分别在不同的群启用

## [0.15.0] - 2021-08-29

### Added

- 给数据插件管理添加管理网络文件的方法
- 添加订阅插件([nonebot_hk_reporter](https://github.com/felinae98/nonebot-hk-reporter))

### Changed

- 调整复读规则，不再复读带网址的内容
- 调整插件数据管理的配置访问方式
- 每日早安插件使用自己实现的节假日问候语

### Removed

- 移除 `最终幻想XIV` 与公主链接插件中的新闻订阅功能（可通过订阅插件替代）

### Fixed

- 修复音乐插件内容格式问题
- 修复机器人插件，切换至腾讯自然语言处理

## [0.14.1] - 2021-04-28

### Added

- fflogs 的 boss 数据可以从本地或者仓库获取

### Changed

- 更新至 NoneBot2 2.0.0a13
- `最终幻想XIV` 使用新闻发布日期作为推送判定标准

## [0.14.0] - 2020-11-30

### Added

- 帮助插件
- 支持私聊禁言特定的群
- 给各种功能加上单独的开关
- 可查询他人绑定的角色数据

### Changed

- 升级至 `NoneBot2`
- 更新至最新的和风天气 API

### Removed

- B 站番剧查询
- `yobot` 集成
- `NLP` 相关模块

### Fixed

- 修复数据记录数据没有正常清除的问题
- 修复 fflogs 排行 adps 和 pdps 获取报错

## [0.13.1] - 2020-04-30

### Added

- `最终幻想XIV` 新闻自动推送

### Changed

- 更新和重启 `yobot` 需要管理员权限

## [0.13.0] - 2020-04-24

### Added

- 整合 `yobot`

### Changed

- 修改 `PluginData` 的方法命名

## [0.12.2] - 2020-02-15

### Fixed

- 修复早安插件
- 使用自建的网易云音乐 API

## [0.12.1] - 2020-02-13

### Changed

- 用 `httpx` 替换 `requests`

### Fixed

- 更新 `nonebot` 至 `1.4.1` 以修复 `render_expression` 的错误
- 修复藏宝选门插件未正确处理不符合参数的问题

## [0.12.0] - 2020-02-13

### Added

- 增加了监控 `最终幻想XIV` 服务器状态的功能

### Changed

- 增加艾欧泽亚天气预报的数量

## [0.11.4] - 2020-01-23

### Added

- 添加通过 @他人来获取他人输出数据的功能

## [0.11.3] - 2019-12-27

### Fixed

- 修复 `FFLogs` 插件 在普通或零式只有一个有数据时导致查询无法正确返回数据的错误

## [0.11.2] - 2019-12-14

### Fixed

- 修复群主使用禁言插件时没法正常回复的问题

## [0.11.1] - 2019-12-11

### Added

- `fflogs` 插件现在支持获取指定角色的排名数据

### Changed

- `fflogs` 插件修改和查看 `Token` 需要超级用户权限

## [0.11.0] - 2019-11-29

### Changed

- 将机器人从 CoolQ Docker 镜像中独立出来
- 更新了文档，添加了部署方法和一些插件的使用说明
- 使用 Python 3.8

## [0.10.1] - 2019-11-28

### Fixed

- 修复 `fflogs` 插件中如果副本不存在数据时的报错

## [0.10.0] - 2019-11-27

### Added

- 添加了查询 fflogs 输出百分比的功能

### Fixed

- 修复了复读时卡住导致接下来的复读失败的问题

## [0.9.1] - 2019-09-26

### Changed

- 禁言插件会自动识别权限，并根据拥有的权限做出反应

### Fixed

- 修复了历史插件无法使用的问题

## [0.9.0] - 2019-07-29

### Added

- 支持多个群的复读，排行榜和历史记录
- 可以自动升级旧版本 `recorder` 插件保存的数据
- 青云客智能聊天机器人
- 音乐插件（当前仅支持网易云音乐）
- 天气插件支持查询 `最终幻想XIV` 中的天气

### Changed

- 启动时会根据当前时间发送不同消息
- 统一配置文件位置

### Fixed

- 修复了管理员配置出错的问题

## [0.8.1] - 2019-06-18

### Fixed

- 不复读图片的问题

## [0.8.0] - 2019-06-18

### Added

- 支持自然语言处理
- 支持权限管理

### Changed

- 使用 `NoneBot` 机器人框架

## [0.7.1] - 2019-05-15

### Fixed

- 使用本地时间替换之前的 `UTC` 时间

## [0.7.0] - 2019-05-14

### Added

- 保存每天的复读和发送消息数量
- `history` 插件支持按天查询数据

### Changed

- 升级 `CoolQBot-env` 到 `v0.2.3`
- 删除了天气插件中的百度 API

### Fixed

- 每次保存 `Recorder` 数据时，先清理 `msg_send_time` 列表

## [0.6.2] - 2019-04-14

### Changed

- 移除了检测状态并重启 `酷Q` 的功能
- 升级 `CoolQBot-env` 到 `v0.2.1`
- 改进了 `rank` 插件的正则表达式，现在可以使用 `/rank n100`
- 改进了所有插件的正则表达式，现在命令与参数之间必须要有空格
- `ban` 插件的参数调整为禁言分钟数

## [0.6.1] - 2019-03-28

### Changed

- 使用 `ini` 作为配置文件后缀

### Fixed

- 修复了 `history` 插件查询历史时的错误

## [0.6.0] - 2019-03-27

### Added

- 添加了更新笔记。
- 为 `morning` 插件添加了配置。

### Changed

- 为每个计划任务添加了 `ID`。
- 升级 `CoolQBot-env` 到 `v0.2.0`
- 复读次数排行榜也加入了消息数量过滤

## [0.5.2] - 2019-03-22

### Added

- 添加了读取和设置插件配置数据。
- 添加了 `morning` 插件。

### Changed

- 给 `repeat` 插件添加了配置。

### Fixed

- 修复了 @机器人时，意外复读的问题。

## [0.5.1] - 2019-03-21

### Added

- 添加启动问好。
- 在状态插件中添加在线时间。

## [0.5.0] - 2019-03-19

### Added

- 新增了一个 `PluginData` 类，用来管理插件配置和数据。
- 新增了自主禁言插件。
- 将检查酷 Q 插件状态的函数添加了回来。

### Changed

- 利用 `PluginData` 类重构了代码。

### Fixed

- 修复了 `weather` 和 `bilibili` 插件最后会多一行的问题。

## [0.4.4] - 2019-01-22

### Removed

- 删除了检查酷 Q 状态的函数。

## [0.4.3] - 2018-11-25

### Added

- 增加了 `Vim`，方便修改，测试。

### Changed

- 使用了更好的删除复读记录的方法。

### Fixed

- 修复了服务器时区问题。

## [0.4.2] - 2018-10-14

### Fixed

- 修复了缺少 `dateutil` 依赖导致 `history` 插件无法运行的问题。

## [0.4.1] - 2018-10-14

### Added

- 增加了查询任意月份的排行榜功能。

### Fixed

- 修复了 Linux 下的路径问题。
- 修复了聊天数量统计有误的问题。

## [0.4.0] - 2018-10-13

### Added

- 增加了每月底自动清除复读记录的功能。
- 增加了查看上月复读排行榜的功能 (`/history`)。

## [0.3.0] - 2018-09-30

### Added

- 增加了指路功能（FF14 宝物库）(`/gate`)。

## [0.2.0] - 2018-08-24

### Added

- 增加了复读排行榜插件 (`/rank`)。

### Changed

- 使用 `aiocqhttp` 自带的 `logger`。
- 利用 `config.py` 文件来管理不同平台配置。

## [0.1.2] - 2018-08-15

### Added

- 增加了 NGA 风格的 ROLL 点插件 (`/roll`)。

## [0.1.1] - 2018-08-15

### Added

- 增加了复读群签到。

### Changed

- 部分功能插件支持私聊。

## [0.1.0] - 2018-08-14

### Added

- 正常工作的版本。

[Unreleased]: https://github.com/he0119/CoolQBot/compare/v0.29.6...HEAD
[0.29.6]: https://github.com/he0119/CoolQBot/compare/v0.29.5...v0.29.6
[0.29.5]: https://github.com/he0119/CoolQBot/compare/v0.29.4...v0.29.5
[0.29.4]: https://github.com/he0119/CoolQBot/compare/v0.29.3...v0.29.4
[0.29.3]: https://github.com/he0119/CoolQBot/compare/v0.29.2...v0.29.3
[0.29.2]: https://github.com/he0119/CoolQBot/compare/v0.29.1...v0.29.2
[0.29.1]: https://github.com/he0119/CoolQBot/compare/v0.29.0...v0.29.1
[0.29.0]: https://github.com/he0119/CoolQBot/compare/v0.28.0...v0.29.0
[0.28.0]: https://github.com/he0119/CoolQBot/compare/v0.27.7...v0.28.0
[0.27.7]: https://github.com/he0119/CoolQBot/compare/v0.27.6...v0.27.7
[0.27.6]: https://github.com/he0119/CoolQBot/compare/v0.27.5...v0.27.6
[0.27.5]: https://github.com/he0119/CoolQBot/compare/v0.27.4...v0.27.5
[0.27.4]: https://github.com/he0119/CoolQBot/compare/v0.27.3...v0.27.4
[0.27.3]: https://github.com/he0119/CoolQBot/compare/v0.27.2...v0.27.3
[0.27.2]: https://github.com/he0119/CoolQBot/compare/v0.27.1...v0.27.2
[0.27.1]: https://github.com/he0119/CoolQBot/compare/v0.27.0...v0.27.1
[0.27.0]: https://github.com/he0119/CoolQBot/compare/v0.26.2...v0.27.0
[0.26.2]: https://github.com/he0119/CoolQBot/compare/v0.26.1...v0.26.2
[0.26.1]: https://github.com/he0119/CoolQBot/compare/v0.26.0...v0.26.1
[0.26.0]: https://github.com/he0119/CoolQBot/compare/v0.25.0...v0.26.0
[0.25.0]: https://github.com/he0119/CoolQBot/compare/v0.24.2...v0.25.0
[0.24.2]: https://github.com/he0119/CoolQBot/compare/v0.24.1...v0.24.2
[0.24.1]: https://github.com/he0119/CoolQBot/compare/v0.24.0...v0.24.1
[0.24.0]: https://github.com/he0119/CoolQBot/compare/v0.23.1...v0.24.0
[0.23.1]: https://github.com/he0119/CoolQBot/compare/v0.23.0...v0.23.1
[0.23.0]: https://github.com/he0119/CoolQBot/compare/v0.22.1...v0.23.0
[0.22.1]: https://github.com/he0119/CoolQBot/compare/v0.22.0...v0.22.1
[0.22.0]: https://github.com/he0119/CoolQBot/compare/v0.21.1...v0.22.0
[0.21.1]: https://github.com/he0119/CoolQBot/compare/v0.21.0...v0.21.1
[0.21.0]: https://github.com/he0119/CoolQBot/compare/v0.20.3...v0.21.0
[0.20.3]: https://github.com/he0119/CoolQBot/compare/v0.20.2...v0.20.3
[0.20.2]: https://github.com/he0119/CoolQBot/compare/v0.20.1...v0.20.2
[0.20.1]: https://github.com/he0119/CoolQBot/compare/v0.20.0...v0.20.1
[0.20.0]: https://github.com/he0119/CoolQBot/compare/v0.19.2...v0.20.0
[0.19.2]: https://github.com/he0119/CoolQBot/compare/v0.19.1...v0.19.2
[0.19.1]: https://github.com/he0119/CoolQBot/compare/v0.19.0...v0.19.1
[0.19.0]: https://github.com/he0119/CoolQBot/compare/v0.18.1...v0.19.0
[0.18.1]: https://github.com/he0119/CoolQBot/compare/v0.18.0...v0.18.1
[0.18.0]: https://github.com/he0119/CoolQBot/compare/v0.17.5...v0.18.0
[0.17.5]: https://github.com/he0119/CoolQBot/compare/v0.17.4...v0.17.5
[0.17.4]: https://github.com/he0119/CoolQBot/compare/v0.17.3...v0.17.4
[0.17.3]: https://github.com/he0119/CoolQBot/compare/v0.17.2...v0.17.3
[0.17.2]: https://github.com/he0119/CoolQBot/compare/v0.17.1...v0.17.2
[0.17.1]: https://github.com/he0119/CoolQBot/compare/v0.17.0...v0.17.1
[0.17.0]: https://github.com/he0119/CoolQBot/compare/v0.16.1...v0.17.0
[0.16.1]: https://github.com/he0119/CoolQBot/compare/v0.16.0...v0.16.1
[0.16.0]: https://github.com/he0119/CoolQBot/compare/v0.15.3...v0.16.0
[0.15.3]: https://github.com/he0119/CoolQBot/compare/v0.15.2...v0.15.3
[0.15.2]: https://github.com/he0119/CoolQBot/compare/v0.15.1...v0.15.2
[0.15.1]: https://github.com/he0119/CoolQBot/compare/v0.15.0...v0.15.1
[0.15.0]: https://github.com/he0119/CoolQBot/compare/v0.14.1...v0.15.0
[0.14.1]: https://github.com/he0119/CoolQBot/compare/v0.14.0...v0.14.1
[0.14.0]: https://github.com/he0119/CoolQBot/compare/v0.13.1...v0.14.0
[0.13.1]: https://github.com/he0119/CoolQBot/compare/v0.13.0...v0.13.1
[0.13.0]: https://github.com/he0119/CoolQBot/compare/v0.12.2...v0.13.0
[0.12.2]: https://github.com/he0119/CoolQBot/compare/v0.12.1...v0.12.2
[0.12.1]: https://github.com/he0119/CoolQBot/compare/v0.12.0...v0.12.1
[0.12.0]: https://github.com/he0119/CoolQBot/compare/v0.11.4...v0.12.0
[0.11.4]: https://github.com/he0119/CoolQBot/compare/v0.11.3...v0.11.4
[0.11.3]: https://github.com/he0119/CoolQBot/compare/v0.11.2...v0.11.3
[0.11.2]: https://github.com/he0119/CoolQBot/compare/v0.11.1...v0.11.2
[0.11.1]: https://github.com/he0119/CoolQBot/compare/v0.11.0...v0.11.1
[0.11.0]: https://github.com/he0119/CoolQBot/compare/v0.10.1...v0.11.0
[0.10.1]: https://github.com/he0119/CoolQBot/compare/v0.10.0...v0.10.1
[0.10.0]: https://github.com/he0119/CoolQBot/compare/v0.9.1...v0.10.0
[0.9.1]: https://github.com/he0119/CoolQBot/compare/v0.9.0...v0.9.1
[0.9.0]: https://github.com/he0119/CoolQBot/compare/v0.8.1...v0.9.0
[0.8.1]: https://github.com/he0119/CoolQBot/compare/v0.8.0...v0.8.1
[0.8.0]: https://github.com/he0119/CoolQBot/compare/v0.7.1...v0.8.0
[0.7.1]: https://github.com/he0119/CoolQBot/compare/v0.7.0...v0.7.1
[0.7.0]: https://github.com/he0119/CoolQBot/compare/v0.6.2...v0.7.0
[0.6.2]: https://github.com/he0119/CoolQBot/compare/v0.6.1...v0.6.2
[0.6.1]: https://github.com/he0119/CoolQBot/compare/v0.6.0...v0.6.1
[0.6.0]: https://github.com/he0119/CoolQBot/compare/v0.5.2...v0.6.0
[0.5.2]: https://github.com/he0119/CoolQBot/compare/v0.5.1...v0.5.2
[0.5.1]: https://github.com/he0119/CoolQBot/compare/v0.5.0...v0.5.1
[0.5.0]: https://github.com/he0119/CoolQBot/compare/v0.4.4...v0.5.0
[0.4.4]: https://github.com/he0119/CoolQBot/compare/v0.4.3...v0.4.4
[0.4.3]: https://github.com/he0119/CoolQBot/compare/v0.4.2...v0.4.3
[0.4.2]: https://github.com/he0119/CoolQBot/compare/v0.4.1...v0.4.2
[0.4.1]: https://github.com/he0119/CoolQBot/compare/v0.4.0...v0.4.1
[0.4.0]: https://github.com/he0119/CoolQBot/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/he0119/CoolQBot/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/he0119/CoolQBot/compare/v0.1.2...v0.2.0
[0.1.2]: https://github.com/he0119/CoolQBot/compare/v0.1.1...v0.1.2
[0.1.1]: https://github.com/he0119/CoolQBot/compare/v0.1.0...v0.1.1
[0.1.0]: https://github.com/he0119/CoolQBot/releases/tag/v0.1.0
