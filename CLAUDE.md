# 财联社电报 CLI

命令行工具，获取、筛选和实时监控 https://www.cls.cn/telegraph 的电报快讯。

## 项目结构

```
cls-telegraph/
  cls_telegraph.py            # 核心单文件 CLI（CLSClient / FilterOptions / FollowCursor / LiveMonitor / CLI）
  pyproject.toml              # 打包配置，注册 console script: cls-telegraph
  setup.py                    # 兼容旧版 pip (< 21.3) / setuptools (< 61) 的可编辑安装垫片
  requirements.txt            # 依赖: requests, wcwidth, windows-curses(win32)
  LICENSE                     # MIT License
  README.md                   # 用户文档
  CLAUDE.md                   # 开发记录与架构说明
  tests/
    test_cls_telegraph.py     # 单元测试（unittest / pytest 兼容）
```

## 运行与测试

```bash
pip install -e .
cls-telegraph -h
# 或直接运行
python3 cls_telegraph.py -h

# 运行单元测试
python3 -m unittest discover -s tests -v
```

## API 体系

### v1 API（主力，统一承载单次、实时刷新、历史加载与服务端分类）

- **URL**: `https://www.cls.cn/v1/roll/get_roll_list`
- **用途**: 单次获取、live 模式刷新、live 模式加载历史、流式 NDJSON 模式
- **需要签名**: 是
- **分页**: `last_time` 参数传入更早时间戳（`--before` 时从 `before + 1` 启动以兼容 `<` 与 `<=` 语义）
- **服务端分类**: `category` 参数（`""`/red/announcement/watch/hk_us/fund/remind）
- **签名算法**: 所有参数（含 app/os/sv/category 等，空值不可省略）按 key 字母排序 → 拼接为 `key=value&key=value` → SHA-1 hex → MD5 hex

### nodeapi（降级备用）

- **URL**: `https://www.cls.cn/nodeapi/updateTelegraphList`
- **用途**: 当 `category == ""` 且 `v1 API` 失败时作为降级备用（有分类时不降级，避免静默丢失分类过滤）
- **需要签名**: 否（需要浏览器 User-Agent）
- **限制**: 总数据池约 50 条，不支持深度分页和服务端分类

## 开发历程

### 第一至六阶段（基础功能与 v1 API 突破）

- 逆向分析财联社 Next.js 页面与 `pages/telegraph.js` bundle，提取出 `/v1/roll/get_roll_list` 及其 SHA-1→MD5 签名算法，突破 nodeapi 50 条限制并支持服务端分类过滤
- 实现命令行筛选、彩色终端输出、JSON 输出及初版 curses 全屏监控

### 第七阶段：live 模式正文显示残缺修复

- 修复 `cjk_wrap` 不识别 `\n` 导致 curses `addnstr` 折行覆盖中间正文的问题
- 新增 `--content-limit N` 参数

### 第八阶段：全面重构与体验升级

1. **Bug 修复**
   - 修复 live 模式 `-c/--category` 刷新走 nodeapi 导致分类失效的问题，统一 `fetch_latest` 优先走 `v1 API`（无分类时保留 nodeapi 降级）
   - 修复非 live 分页缺失 `id` 去重、`--before` 未作游标起点、`--since` 不提前终止、过滤场景 `max_rounds` 不足及接口停滞风险
   - 修复 live 历史加载游标从过滤后 `all_items` 推算导致高过滤条件下卡死在同一批数据的问题，改为独立的原始响应 `history_cursor` + 连翻机制
   - 修复 `gg` 被 `timeout(200)` 返回 `-1` 覆盖 `last_key` 导致几乎无法触发的问题
   - 修复 `_do_search_input` 在 `timeout(200)` 下 `getch()+ungetch()+get_wch()` 导致的中文输入缺陷，改为输入期间阻塞 `get_wch()`
   - 修复 curses 中 `addnstr` 按字符数而非列宽截断导致中文/长股票行溢出覆盖问题；接入 `wcwidth` + 字素簇切分，清理 `\r`/`\t` 控制字符，全链路使用 `truncate_display_width`
   - 修复 live 模式下 `--no-stock` 被忽略、刷新重置搜索索引、跨折行关键词漏检、`ESC` 误退出等问题
2. **架构与网络稳健性**
   - 新增 `CLSClient`（复用 `requests.Session` + `HTTPAdapter`/`Retry` 自动重试 + `CLSError` 统一错误处理）
   - 将 350 行闭包式 `live_monitor()` 重构为 `LiveMonitor` 类，网络请求移至后台线程通过 `queue.Queue` + 序列号回传主线程，彻底消除 UI 卡顿与切分类竞态
   - 统一 `extract_display_body`（去除 `【标题】` 重复前缀）、`get_ctime`、`parse_rise_range` 等防御性工具，并对 live 模式列表增加 `MAX_LIVE_ITEMS` 内存上限
3. **体验与工程化升级**
   - Live 模式：非顶部阅读时保持锚点不打断并显示未读数、按需重绘降 CPU、支持 `1-7` 切分类 / `L` 切等级 / `r` 刷新 / `p` 暂停 / `s` 股票开关 / `m` 鼠标开关 / `?` 帮助面板 / `--bell` / `--notify`
   - CLI：支持相对时间与日期时间解析（`2h`/`09:30`/`2026-04-02`）、多等级（`-l A,B`）、多关键词与 `--exclude`、TTY/`NO_COLOR` 自动色彩控制、`-f --json` NDJSON 流式输出
   - 工程化：新增 `pyproject.toml`、`LICENSE`、`tests/test_cls_telegraph.py` 单元测试套件

### 第九阶段（v0.3.0）：实时补拉与长时间运行

- v1 单页限制为 50 条。全屏与 NDJSON 通过 `fetch_follow` 共享首次分页和后续补拉。以原始数据最新一秒和该秒 ID 集合记录 `FollowCursor`，补拉时重叠一秒，整轮成功才更新进度。
- 全屏历史窗口和 NDJSON 去重记录分别限制为 2000 条。全屏按电报缓存日期与排版，列表变化时恢复阅读位置。
- 全屏支持 `-n`、`--color`、`--notify-level`。截止时间已过时停止自动刷新，NDJSON 输出完成后退出。

## 电报数据字段

每条电报（`roll_data` 数组元素）的关键字段：

| 字段 | 说明 |
|------|------|
| id | 唯一 ID |
| title | 标题（可能为空） |
| content | 正文（常以 `【标题】` 开头） |
| ctime | 发布 Unix 时间戳 |
| level | 重要等级 A/B/C，服务端 red 分类也可包含 B 级 |
| stock_list | 关联股票数组，含 name, StockID, RiseRange |
| subjects | 所属话题数组，含 subject_id, subject_name |
| reading_num | 阅读量 |
| comment_num | 评论数 |
| audio_url | 语音播报链接数组 |
| bold | 是否加粗(0/1) |
| type | 内容类型标识符 |

## 注意事项

- 所有 HTTP 请求需带浏览器 User-Agent，否则返回 418
- v1 API 签名中空字符串参数（如 `category=`）也参与签名计算，不可省略
- `curses` 绘制必须通过 `truncate_display_width` 控制终端列宽，不可依赖 `addnstr` 的字符计数参数
- macOS 等 ncurses ABI 1 环境没有 `curses.BUTTON5_PRESSED`，鼠标滚轮向下通过 `REPORT_MOUSE_POSITION` 兜底处理，避免点击崩溃
- 所有修改请通过 `python3 -m unittest discover -s tests -v` 回归验证
