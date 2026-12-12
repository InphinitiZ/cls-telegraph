# cls-telegraph

财联社电报 CLI 工具，在终端获取、筛选和实时监控 [财联社电报](https://www.cls.cn/telegraph) 快讯。

## 功能

- 获取最新电报，支持指定条数（自动分页与去重，无 50 条上限）
- 多维度筛选：多等级（`A,B`）/ 多关键词 / 排除词 / 话题 / 股票 / 人性化时间范围 / 服务端分类
- 服务端分类过滤（加红 / 公司 / 看盘 / 港美股 / 基金 / 提醒），单次与实时模式一致生效
- 终端彩色输出（自动检测管道与 `NO_COLOR`，A 级红粗、股票红涨绿跌）+ JSON / NDJSON 流式输出
- **全屏实时监控模式**（`curses` TUI，后台刷新、断线补拉、动态切换分类及等级、子串高亮搜索、按等级提醒）

## 安装

```bash
git clone https://github.com/InphinitiZ/cls-telegraph.git
cd cls-telegraph

# 方式一（推荐）：使用 uv 安装全局命令 cls-telegraph
uv tool install .

# 方式二：使用 pip / pip3 可编辑安装（兼容 macOS 自带旧版 pip3）
pip3 install -e .

# 方式三：仅安装依赖，直接运行脚本
pip3 install -r requirements.txt
python3 cls_telegraph.py -h
```

> 提示：若使用 macOS 系统自带 `pip3` 安装后提示 `command not found: cls-telegraph`，请将用户脚本目录（如 `~/Library/Python/3.9/bin`）加入 `PATH`，或改用 `uv tool install .` / 直接运行 `python3 cls_telegraph.py`。

依赖：Python 3.8+，`requests`、`wcwidth`（Windows 全屏模式额外依赖 `windows-curses`）

## 用法

> 如未执行 `pip install -e .`，可将下文中的 `cls-telegraph` 直接替换为 `python cls_telegraph.py`。

### 基础获取

```bash
# 获取最新 20 条
cls-telegraph

# 获取 50 条
cls-telegraph -n 50

# JSON / NDJSON 输出（适合管道到 jq）
cls-telegraph -n 10 --json
cls-telegraph -n 10 --jsonl
```

### 筛选

```bash
# 按接口返回的 level 筛选，支持多选组合
cls-telegraph -l A
cls-telegraph -l A,B

# 按服务端分类。网站的加红分类也可能包含 B 级电报
cls-telegraph -c 加红
cls-telegraph -c 港美股

# 多关键词（OR 匹配）与排除词
cls-telegraph -k "原油" -k "黄金" --exclude "广告"

# 按话题 / 关联股票
cls-telegraph -s "港股"
cls-telegraph --stock "ST西发"

# 指定时间范围（支持相对时间、当天时刻、日期时间或 Unix 时间戳）
cls-telegraph --since 2h
cls-telegraph --since 09:30 --before 11:30
cls-telegraph --since "2026-04-02 09:30" --before "2026-04-02 15:00"
cls-telegraph --since 1775140000 --before 1775145000

# 组合使用
cls-telegraph -n 30 -c 港美股 -l A,B -k "IPO" --json
```

### 实时监控模式

```bash
# 全屏监控，默认 15 秒后台刷新
cls-telegraph -f

# 自定义刷新间隔 + A 级电报响铃/macOS 桌面通知
cls-telegraph -f --interval 10 --bell --notify

# 显示加红分类，收到该分类中 A、B 级新电报时通知
cls-telegraph -f -c 加红 --notify --notify-level A,B

# 首次取最近 100 条，禁用彩色文字
cls-telegraph -f -n 100 --color never

# 带筛选的监控（服务端分类与客户端筛选均生效）
cls-telegraph -f -l A,B
cls-telegraph -f -c 加红
cls-telegraph -f -k "原油" --no-stock

# 流式 NDJSON 监控（非全屏，适合接入通知脚本/日志/下游管道）
cls-telegraph -f --json -l A
```

**实时获取规则**

- 首次启动或切换分类、等级时，先取该分类最近的 `-n` 条，再应用关键词、等级等本地筛选。默认取 20 条，单页最多 50 条，超过时自动分页。全屏模式最多保留 2000 条。
- 后续刷新会从最新一页向前补拉到上次成功获取的位置。断网、暂停或补拉失败时保留原进度，恢复后重试。NDJSON 每批按发布时间从旧到新输出。重启程序后从首批重新开始。
- `--before` 包含截止秒。截止时间已过时，全屏模式保留历史浏览和手动刷新，NDJSON 输出完本批后退出。
- `--notify-level` 只控制全屏模式下的响铃和通知，默认 A。需同时启用 `--bell` 或 `--notify`，且电报要满足当前显示筛选。首批和手动加载的历史记录不提醒。
- 全屏模式需要交互式终端。写入日志或接入管道请使用 `-f --jsonl`。

**实时模式操作：**

| 按键 | 功能 |
|------|------|
| `j` / `k` / `↑` / `↓` | 逐行滚动（顶部按 `↑` 手动刷新，底部按 `↓` 加载历史） |
| 鼠标滚轮 | 3 行滚动（底部向下滚加载历史） |
| `Page Up` / `Page Down` | 整页翻页 |
| `Ctrl+u` / `Ctrl+d` | 半页滚动 |
| `gg` / `G` | 回到顶部（在历史窗口中重新加载最新电报） / 跳到底部 |
| `/` | 搜索已显示的内容（支持中文，`Ctrl+u` 清空，`--content-limit 0` 可搜完整正文） |
| `n` / `N` | 下一个 / 上一个匹配 |
| `ESC` | 关闭帮助或清除搜索（不会意外退出） |
| `r` | 立即手动刷新 |
| `p` | 暂停 / 恢复自动刷新 |
| `1` - `7` | 动态切换分类（1全部 / 2加红 / 3公司 / 4看盘 / 5港美股 / 6基金 / 7提醒） |
| `L` | 循环切换等级筛选（全部 → A → A,B → B → C） |
| `s` | 显示 / 隐藏关联股票 |
| `m` | 开关鼠标捕获（关闭后可直接划词复制） |
| `?` / `h` | 显示 / 关闭快捷键帮助面板 |
| `q` | 退出 |

- 后台线程异步拉取，网络波动不卡死界面
- 在顶部阅读时自动展示新电报并标亮 `★ NEW`；在下方翻阅历史时保持当前阅读位置不打断，并在状态栏提示未读新条数
- 连续翻阅超过 2000 条或新电报将挤出正在阅读的内容时，界面进入历史窗口。后台继续跟踪新消息，按 `gg` 回到最新内容。

### 完整参数

```
cls-telegraph -h

获取控制:
  -n, --count N                 获取条数（默认 20，实时模式为首次本地筛选前的条数）
  --since TIME                  起始时间（时间戳 / 2h / 30m / 1d / 09:30 / YYYY-MM-DD HH:MM）
  --before TIME                 截止时间（格式同 --since）
  --max-pages N                 单次模式下最多向历史翻页次数（默认自动）

筛选:
  -l, --level LEVELS            按等级筛选: A/B/C，支持组合如 A,B 或 AB
  -k, --keyword TEXT            按关键词搜索（可多次指定，命中任一即可）
  --exclude TEXT                排除包含该关键词的电报（可多次指定）
  -s, --subject TEXT            按话题分类筛选（如 '公告', '港股'）
  --stock CODE                  按关联股票筛选（代码或名称）
  -c, --category NAME           服务端分类: 加红/公司/看盘/港美股/基金/提醒

输出:
  --json                        输出 JSON 格式（与 -f 联用时输出 NDJSON 流）
  --jsonl                       按行输出 NDJSON 格式
  --no-stock                    不显示关联股票信息（单次与实时模式均生效）
  --content-limit N             正文最大显示字符数（默认 1000，0 表示不截断）
  --color {auto,always,never}   终端颜色策略（默认 auto：管道/NO_COLOR 自动禁用）

实时模式:
  -f, --follow                  实时监听新电报（默认全屏 TUI；配合 --json/--jsonl 输出流式 NDJSON）
  --interval N                  监听刷新间隔秒数（默认 15）
  --bell                        全屏模式收到指定等级的新电报时终端响铃
  --notify                      全屏模式收到指定等级的新电报时发送桌面通知（macOS）
  --notify-level LEVELS         响铃和通知的等级，如 A,B（默认 A）
```

## 输出示例

**终端模式：**

```text
[2026-12-10 15:01:39] [B] 收评：科创50指数冲高回落涨0.44% 全市场超4600股飘红
  财联社12月10日电，市场冲高回落，主要指数午后涨幅明显收窄...
  📈 科创50(sh000688) +0.44%
  🏷️  盘面直播

[2026-12-10 14:47:25] [B] 中韩半导体ETF华泰柏瑞（513310）成交近440亿元 刷新历史天量
  财联社12月10日电，据财联社盯盘数据显示，中韩半导体ETF华泰柏瑞（513310）成交近440亿元...
  🏷️  盘面直播, ETF最新动态
```

等级颜色：A = 红色加粗，B = 黄色，C = 默认；关联股票涨跌按红涨绿跌着色（管道/重定向自动去色）。

**实时监控模式：**

```text
 财联社电报 | 12月10日，星期四，15:16:30  | 筛选: 分类=加红
────────────────────────────────────────────────────────────────
 ★ NEW
[15:01:39] 🔴 收评：科创50指数冲高回落涨0.44% 全市场超4600股飘红
           财联社12月10日电，市场冲高回落，主要指数午后涨幅明显收窄...
           📈 科创50(sh000688) +0.44%
           🏷️  盘面直播
────────────────────────────────────────────────────────────────
 📡 共 20 条 | 12s 后刷新 | ?帮助 /搜索 q退出
```

## 测试

```bash
python3 -m unittest discover -s tests -v
```

## License

[MIT](LICENSE)
