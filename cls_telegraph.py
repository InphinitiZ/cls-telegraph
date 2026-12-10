#!/usr/bin/env python3
"""财联社电报 CLI - 获取、筛选和实时监控财联社电报快讯"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import queue
import re
import subprocess
import sys
import threading
import time as _time
import unicodedata
import warnings
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Dict, Iterator, List, Optional, Sequence, Set, Tuple

warnings.filterwarnings("ignore", message=r"urllib3 v2 only supports OpenSSL")

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

try:
    import curses
except ImportError:  # Windows 未安装 windows-curses 时仍可使用非交互模式
    curses = None  # type: ignore[assignment]

try:
    from wcwidth import wcswidth as _wcswidth
except ImportError:
    _wcswidth = None


# ── 常量 ──────────────────────────────────────────────────

API_V1_URL = "https://www.cls.cn/v1/roll/get_roll_list"
NODEAPI_URL = "https://www.cls.cn/nodeapi"
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Referer": "https://www.cls.cn/telegraph",
    "Accept": "application/json, text/plain, */*",
}
WEEKDAYS = ["星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日"]

# 网站分类标签（有序，供 live 模式 1-7 快捷键切换）
CATEGORY_ITEMS: List[Tuple[str, str]] = [
    ("全部", ""),
    ("加红", "red"),
    ("公司", "announcement"),
    ("看盘", "watch"),
    ("港美股", "hk_us"),
    ("基金", "fund"),
    ("提醒", "remind"),
]
CATEGORY_MAP: Dict[str, str] = dict(CATEGORY_ITEMS)
CATEGORY_LABELS: Dict[str, str] = {v: k for k, v in CATEGORY_ITEMS}
VALID_LEVELS: Tuple[str, ...] = ("A", "B", "C")
LEVEL_CYCLE: List[Optional[Tuple[str, ...]]] = [
    None,
    ("A",),
    ("A", "B"),
    ("B",),
    ("C",),
]

DEFAULT_TIMEOUT = 10
MAX_LIVE_ITEMS = 2000
HISTORY_PAGE_SIZE = 50
HISTORY_MAX_EMPTY_PAGES = 3
GG_TIMEOUT_SECONDS = 1.0


class CLSError(RuntimeError):
    """财联社 API 或参数相关错误"""


# ── 文本与 CJK 宽度工具 ──────────────────────────────────

_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")


def sanitize_text(text: str, single_line: bool = False) -> str:
    """清理影响终端渲染的控制字符；规范化 \\r\\n 与 \\t"""
    if not text:
        return ""
    s = text.replace("\r\n", "\n").replace("\r", "\n").replace("\t", "    ")
    s = _CONTROL_RE.sub("", s)
    if single_line:
        s = s.replace("\n", " ")
    return s


def _iter_clusters(text: str) -> Iterator[str]:
    """将文本按字素簇近似切分，避免组合字符 / VS16 / ZWJ Emoji 被拆断"""
    if not text:
        return
    n = len(text)
    buf = text[0]
    i = 1
    while i < n:
        ch = text[i]
        cat = unicodedata.category(ch)
        if ch == "\u200d":  # ZWJ
            buf += ch
            i += 1
            if i < n:
                buf += text[i]
                i += 1
        elif (
            cat in ("Mn", "Me")
            or ch in ("\ufe0e", "\ufe0f")
            or 0x1F3FB <= ord(ch) <= 0x1F3FF
        ):
            buf += ch
            i += 1
        else:
            yield buf
            buf = ch
            i += 1
    yield buf


def _cluster_width(cluster: str) -> int:
    """计算单个字素簇的终端显示列宽"""
    if not cluster:
        return 0
    if _wcswidth is not None:
        w = _wcswidth(cluster)
        if w >= 0:
            return w
    # 无 wcwidth 时的降级实现
    if len(cluster) > 1 and "\ufe0f" in cluster:
        return 2
    base = cluster[0]
    cat = unicodedata.category(base)
    if cat in ("Mn", "Me", "Cf", "Cc"):
        return 0
    if unicodedata.east_asian_width(base) in ("W", "F"):
        return 2
    return 1


def display_width(s: str) -> int:
    """计算字符串的终端显示宽度（中文/Emoji 等宽字符占 2 列）"""
    if not s:
        return 0
    if _wcswidth is not None:
        w = _wcswidth(s)
        if w >= 0:
            return w
    return sum(_cluster_width(c) for c in _iter_clusters(s))


def truncate_display_width(text: str, max_width: int, ellipsis: str = "…") -> str:
    """按终端显示列宽安全截断单行文本，保证结果列宽 <= max_width"""
    s = sanitize_text(text, single_line=True)
    if max_width <= 0 or not s:
        return ""
    if display_width(s) <= max_width:
        return s

    ew = display_width(ellipsis) if ellipsis else 0
    if ellipsis and max_width > ew:
        target = max_width - ew
        suffix = ellipsis
    else:
        target = max_width
        suffix = ""

    out: List[str] = []
    cur = 0
    for cluster in _iter_clusters(s):
        cw = _cluster_width(cluster)
        if cur + cw > target:
            break
        out.append(cluster)
        cur += cw
    return "".join(out) + suffix


def tail_display_width(text: str, max_width: int) -> str:
    """取字符串尾部不超过 max_width 列的部分（用于长搜索输入滚屏显示）"""
    s = sanitize_text(text, single_line=True)
    if max_width <= 0 or not s:
        return ""
    if display_width(s) <= max_width:
        return s
    clusters = list(_iter_clusters(s))
    out: List[str] = []
    cur = 0
    for cluster in reversed(clusters):
        cw = _cluster_width(cluster)
        if cur + cw > max_width:
            break
        out.append(cluster)
        cur += cw
    out.reverse()
    return "".join(out)


def cjk_wrap(
    text: str,
    width: int,
    initial_indent: str = "",
    subsequent_indent: str = "",
) -> List[str]:
    """CJK 与 Emoji 感知的文本换行；按显示列宽折行，\\n 作为强制断行"""
    cleaned = sanitize_text(text, single_line=False)
    safe_width = max(width, 2)
    paragraphs = cleaned.split("\n")

    lines: List[str] = []
    init_w = display_width(initial_indent)
    sub_w = display_width(subsequent_indent)

    for p_idx, para in enumerate(paragraphs):
        cur_indent = initial_indent if p_idx == 0 else subsequent_indent
        cur_indent_w = init_w if p_idx == 0 else sub_w
        if cur_indent_w >= safe_width:
            cur_indent = truncate_display_width(cur_indent, max(0, safe_width - 2), ellipsis="")
            cur_indent_w = display_width(cur_indent)

        if not para:
            # 保留正文中的空段落行（但不为纯空输入生成孤立缩进行）
            if p_idx > 0 and p_idx < len(paragraphs) - 1:
                lines.append("")
            elif p_idx == 0 and len(paragraphs) > 1 and initial_indent.strip():
                lines.append(cur_indent.rstrip())
            continue

        line = cur_indent
        line_w = cur_indent_w
        has_content = False

        for cluster in _iter_clusters(para):
            cw = _cluster_width(cluster)
            if has_content and line_w + cw > safe_width:
                lines.append(line)
                next_indent = subsequent_indent
                next_indent_w = sub_w
                if next_indent_w >= safe_width:
                    next_indent = truncate_display_width(
                        next_indent, max(0, safe_width - 2), ellipsis=""
                    )
                    next_indent_w = display_width(next_indent)
                line = next_indent + cluster
                line_w = next_indent_w + cw
                has_content = True
            else:
                line += cluster
                line_w += cw
                has_content = True

        if has_content:
            lines.append(line)

    return lines


# ── 时间与参数解析 ────────────────────────────────────────

_RELATIVE_RE = re.compile(r"^(?:(\d+)d)?(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?$", re.IGNORECASE)


def parse_time_arg(value: str, now: Optional[datetime] = None) -> int:
    """解析时间参数为 Unix 时间戳。

    支持格式：
    - Unix 时间戳: 1775140000
    - 相对时间: 30s / 15m / 2h / 1d / 1h30m
    - 当天时刻: 09:30 / 09:30:00
    - 日期时间: 2026-04-02 / 2026-04-02 09:30 / 2026-04-02 09:30:00 / ISO 8601
    """
    raw = value.strip()
    if not raw:
        raise ValueError("时间参数不能为空")

    # 1. 纯数字 Unix 时间戳
    if re.fullmatch(r"\d+", raw):
        return int(raw)

    ref = now or datetime.now()

    # 2. 相对时间（如 2h, 30m, 1d12h）
    m = _RELATIVE_RE.fullmatch(raw)
    if m and any(m.groups()):
        days = int(m.group(1) or 0)
        hours = int(m.group(2) or 0)
        minutes = int(m.group(3) or 0)
        seconds = int(m.group(4) or 0)
        delta = timedelta(days=days, hours=hours, minutes=minutes, seconds=seconds)
        return int((ref - delta).timestamp())

    # 3. 当天时刻 HH:MM 或 HH:MM:SS
    for fmt in ("%H:%M:%S", "%H:%M"):
        try:
            t = datetime.strptime(raw, fmt)
            dt = ref.replace(hour=t.hour, minute=t.minute, second=t.second, microsecond=0)
            return int(dt.timestamp())
        except ValueError:
            pass

    # 4. 完整日期 / 日期时间
    normalized = raw.replace("T", " ")
    for fmt in (
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
        "%Y-%m-%d",
        "%Y/%m/%d %H:%M:%S",
        "%Y/%m/%d %H:%M",
        "%Y/%m/%d",
    ):
        try:
            dt = datetime.strptime(normalized, fmt)
            return int(dt.timestamp())
        except ValueError:
            pass

    raise ValueError(
        f"无法解析时间 '{value}'，支持 Unix 时间戳、相对时间(如 2h/30m/1d)、"
        "当天时刻(如 09:30)或日期时间(如 2026-04-02 09:30)"
    )


def parse_levels(value: Optional[str]) -> Optional[Tuple[str, ...]]:
    """解析等级参数，支持单选或多选（如 'A'、'A,B'、'ab'）"""
    if not value:
        return None
    cleaned = value.strip().upper()
    if not cleaned:
        return None
    if "," in cleaned:
        parts = [p.strip() for p in cleaned.split(",") if p.strip()]
    else:
        parts = list(cleaned)
    invalid = [p for p in parts if p not in VALID_LEVELS]
    if invalid:
        raise ValueError(f"无效等级: {', '.join(invalid)}（可选: A, B, C，支持组合如 A,B）")
    # 去重并按 A/B/C 顺序排列
    ordered = tuple(lv for lv in VALID_LEVELS if lv in parts)
    return ordered or None


# ── 数据提取与过滤 ────────────────────────────────────────

@dataclass
class FilterOptions:
    """统一的电报筛选条件"""

    levels: Optional[Tuple[str, ...]] = None
    keywords: Tuple[str, ...] = ()
    excludes: Tuple[str, ...] = ()
    subject: Optional[str] = None
    stock: Optional[str] = None
    since: Optional[int] = None
    before: Optional[int] = None
    category: str = ""

    def has_client_filters(self) -> bool:
        return bool(
            self.levels
            or self.keywords
            or self.excludes
            or self.subject
            or self.stock
            or self.since is not None
            or self.before is not None
        )

    def describe(self) -> List[str]:
        parts: List[str] = []
        if self.category:
            label = CATEGORY_LABELS.get(self.category, self.category)
            parts.append(f"分类={label}")
        if self.levels:
            parts.append(f"等级={','.join(self.levels)}")
        if self.keywords:
            parts.append(f"关键词={'|'.join(self.keywords)}")
        if self.excludes:
            parts.append(f"排除={'|'.join(self.excludes)}")
        if self.subject:
            parts.append(f"话题={self.subject}")
        if self.stock:
            parts.append(f"股票={self.stock}")
        if self.since is not None:
            parts.append(f"起始={format_time_short(self.since)}")
        if self.before is not None:
            parts.append(f"截止={format_time_short(self.before)}")
        return parts


def get_ctime(item: Dict[str, Any]) -> int:
    """安全提取整数时间戳"""
    val = item.get("ctime")
    if val is None:
        return 0
    try:
        return int(val)
    except (TypeError, ValueError):
        return 0


def get_item_key(item: Dict[str, Any]) -> Any:
    """生成电报唯一去重键"""
    item_id = item.get("id")
    if item_id is not None:
        return item_id
    return (get_ctime(item), item.get("title") or "", (item.get("content") or "")[:64])


def parse_rise_range(rise: Any) -> Optional[float]:
    """安全解析股票涨跌幅"""
    if rise is None or rise == "":
        return None
    try:
        return float(rise)
    except (TypeError, ValueError):
        return None


def format_rise_range(rise: Any) -> str:
    val = parse_rise_range(rise)
    return f" {val:+.2f}%" if val is not None else ""


def extract_display_body(
    title: str,
    content: str,
    content_limit: int = 1000,
) -> str:
    """提取需要展示的正文内容（自动去除与标题完全重复或开头重复的【标题】前缀）"""
    if not content:
        return ""
    t = title.strip()
    c = content.strip()
    if not t:
        return ""

    # 完全相同，或正文仅是 【标题】
    if c == t or c.strip("【】") == t:
        return ""
    if t.startswith(c[:20]) and len(c) <= len(t) + 4:
        return ""

    # 财联社常见格式：content = "【标题】正文补充内容..."
    bracketed = f"【{t}】"
    if c.startswith(bracketed):
        remainder = c[len(bracketed):].lstrip()
        if not remainder:
            return ""
        c = remainder

    if content_limit > 0 and len(c) > content_limit:
        return c[:content_limit] + "..."
    return c


def extract_subjects(item: Dict[str, Any]) -> List[str]:
    subjects = item.get("subjects") or []
    return [
        str(s.get("subject_name")).strip()
        for s in subjects
        if isinstance(s, dict) and s.get("subject_name")
    ]


def format_stocks_plain(item: Dict[str, Any]) -> str:
    stock_list = item.get("stock_list") or []
    parts: List[str] = []
    for s in stock_list:
        if not isinstance(s, dict):
            continue
        name = s.get("name") or ""
        sid = s.get("StockID") or ""
        rise_str = format_rise_range(s.get("RiseRange"))
        parts.append(f"{name}({sid}){rise_str}")
    return " | ".join(parts)


def filter_items(
    items: Sequence[Dict[str, Any]],
    level: Optional[Any] = None,
    keyword: Optional[Any] = None,
    subject: Optional[str] = None,
    stock: Optional[str] = None,
    since: Optional[int] = None,
    before: Optional[int] = None,
    exclude: Optional[Any] = None,
) -> List[Dict[str, Any]]:
    """客户端过滤。

    level 支持字符串（如 'A' 或 'A,B'）或元组/集合；
    keyword / exclude 支持单字符串或字符串序列（多关键词 OR 匹配）。
    """
    result = list(items)

    # 等级过滤
    if level:
        if isinstance(level, str):
            allowed = set(parse_levels(level) or ())
        else:
            allowed = {str(lv).upper() for lv in level if lv}
        if allowed:
            result = [i for i in result if str(i.get("level") or "").upper() in allowed]

    # 关键词过滤（多关键词命中任一即可）
    if keyword:
        kws = (
            [keyword.lower()]
            if isinstance(keyword, str)
            else [str(k).lower() for k in keyword if k]
        )
        if kws:
            result = [
                i
                for i in result
                if any(
                    kw in (i.get("title") or "").lower()
                    or kw in (i.get("content") or "").lower()
                    for kw in kws
                )
            ]

    # 排除词过滤
    if exclude:
        ex_kws = (
            [exclude.lower()]
            if isinstance(exclude, str)
            else [str(k).lower() for k in exclude if k]
        )
        if ex_kws:
            result = [
                i
                for i in result
                if not any(
                    kw in (i.get("title") or "").lower()
                    or kw in (i.get("content") or "").lower()
                    for kw in ex_kws
                )
            ]

    if subject:
        sub_kw = subject.lower()
        result = [
            i
            for i in result
            if any(
                sub_kw in (s.get("subject_name") or "").lower()
                for s in (i.get("subjects") or [])
                if isinstance(s, dict)
            )
        ]

    if stock:
        stock_lower = stock.lower()
        result = [
            i
            for i in result
            if any(
                stock_lower in (s.get("StockID") or "").lower()
                or stock_lower in (s.get("name") or "").lower()
                for s in (i.get("stock_list") or [])
                if isinstance(s, dict)
            )
        ]

    if since is not None:
        result = [i for i in result if get_ctime(i) >= since]

    if before is not None:
        result = [i for i in result if get_ctime(i) <= before]

    return result


def filter_with_options(
    items: Sequence[Dict[str, Any]],
    options: FilterOptions,
) -> List[Dict[str, Any]]:
    return filter_items(
        items,
        level=options.levels,
        keyword=options.keywords,
        exclude=options.excludes,
        subject=options.subject,
        stock=options.stock,
        since=options.since,
        before=options.before,
    )


# ── API 客户端 ────────────────────────────────────────────

def _make_sign(params: Dict[str, Any]) -> str:
    """生成 API 签名: 参数按 key 排序拼接 → SHA-1 → MD5"""
    sign_str = "&".join(f"{k}={params[k]}" for k in sorted(params.keys()))
    sha1 = hashlib.sha1(sign_str.encode()).hexdigest()
    return hashlib.md5(sha1.encode()).hexdigest()


class CLSClient:
    """财联社电报 HTTP 客户端（复用 Session + 自动重试 + 统一错误处理）"""

    def __init__(self, timeout: int = DEFAULT_TIMEOUT, retries: int = 3) -> None:
        self.timeout = timeout
        self.session = requests.Session()
        self.session.headers.update(HEADERS)

        retry_cfg = Retry(
            total=retries,
            connect=retries,
            read=retries,
            backoff_factor=0.4,
            status_forcelist=(429, 500, 502, 503, 504),
            raise_on_status=False,
        )
        adapter = HTTPAdapter(max_retries=retry_cfg, pool_connections=4, pool_maxsize=8)
        self.session.mount("https://", adapter)
        self.session.mount("http://", adapter)

    def close(self) -> None:
        self.session.close()

    def __enter__(self) -> "CLSClient":
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()

    def _get_json(self, url: str, params: Dict[str, Any]) -> Dict[str, Any]:
        try:
            resp = self.session.get(url, params=params, timeout=self.timeout)
            resp.raise_for_status()
            data = resp.json()
        except requests.RequestException as exc:
            raise CLSError(f"网络请求失败: {exc}") from exc
        except ValueError as exc:
            raise CLSError(f"接口返回非 JSON 数据: {exc}") from exc
        if not isinstance(data, dict):
            raise CLSError(f"接口返回格式异常: {type(data).__name__}")
        return data

    def fetch_v1(
        self,
        last_time: Optional[int] = None,
        count: int = 20,
        category: str = "",
    ) -> List[Dict[str, Any]]:
        """通过 v1 API 获取电报列表（支持服务端分类与无限深度分页）"""
        ts = int(_time.time()) if last_time is None else int(last_time)
        params: Dict[str, str] = {
            "app": "CailianpressWeb",
            "os": "web",
            "sv": "8.4.6",
            "refresh_type": "1",
            "rn": str(count),
            "last_time": str(ts),
            "category": category,
        }
        params["sign"] = _make_sign(params)
        data = self._get_json(API_V1_URL, params)
        if data.get("errno") not in (None, 0, "0"):
            raise CLSError(f"v1 API 返回错误: errno={data.get('errno')}, msg={data.get('msg', '')}")
        payload = data.get("data") or {}
        roll = payload.get("roll_data") if isinstance(payload, dict) else []
        return list(roll or [])

    def fetch_nodeapi(self, count: int = 20) -> List[Dict[str, Any]]:
        """通过 nodeapi 获取最新电报（无分类参数，用作无分类场景的降级备份）"""
        params = {
            "app": "CailianpressWeb",
            "os": "web",
            "sv": "8.4.6",
            "rn": count,
        }
        data = self._get_json(f"{NODEAPI_URL}/updateTelegraphList", params)
        if data.get("error") not in (0, "0"):
            raise CLSError(f"nodeapi 返回错误: error={data.get('error')}")
        payload = data.get("data") or {}
        roll = payload.get("roll_data") if isinstance(payload, dict) else []
        return list(roll or [])

    def fetch_latest(self, count: int = 20, category: str = "") -> List[Dict[str, Any]]:
        """获取最新电报：统一优先走 v1 API（确保分类过滤一致）；无分类时失败可降级 nodeapi"""
        try:
            return self.fetch_v1(last_time=None, count=count, category=category)
        except CLSError:
            if category:
                raise
            return self.fetch_nodeapi(count=count)

    def fetch_batch(
        self,
        count: int = 20,
        filters: Optional[FilterOptions] = None,
        max_pages: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        """自动分页批量获取，支持去重、--before 游标起点、--since 提前终止与防停滞保护"""
        opts = filters or FilterOptions()
        page_size = 20
        if max_pages is not None:
            rounds = max(1, max_pages)
        elif opts.has_client_filters():
            rounds = min(max(count * 3, 40), 100)
        else:
            rounds = max((count + page_size - 1) // page_size + 2, 3)

        items: List[Dict[str, Any]] = []
        seen_raw_keys: Set[Any] = set()
        # before + 1 兼容服务端 < 与 <= 两种边界语义，再由客户端 filter_items 精确过滤
        last_time: Optional[int] = (opts.before + 1) if opts.before is not None else None

        for _ in range(rounds):
            raw = self.fetch_v1(last_time=last_time, count=page_size, category=opts.category)
            if not raw:
                break

            unseen_raw: List[Dict[str, Any]] = []
            for it in raw:
                key = get_item_key(it)
                if key not in seen_raw_keys:
                    seen_raw_keys.add(key)
                    unseen_raw.append(it)

            if unseen_raw:
                matched = filter_with_options(unseen_raw, opts)
                items.extend(matched)
                if len(items) >= count:
                    break

            raw_ctimes = [c for c in (get_ctime(it) for it in raw) if c > 0]
            if not raw_ctimes:
                break
            min_ctime = min(raw_ctimes)

            # 已经翻过 since 边界，后续只会更早
            if opts.since is not None and min_ctime < opts.since:
                break

            # 整页没有任何新元素，说明到达末尾或接口停滞
            if not unseen_raw:
                break

            next_last_time = (
                min_ctime - 1
                if (last_time is not None and min_ctime >= last_time)
                else min_ctime
            )
            if next_last_time <= 0:
                break
            last_time = next_last_time

        return items[:count]


_DEFAULT_CLIENT: Optional[CLSClient] = None


def _get_default_client() -> CLSClient:
    global _DEFAULT_CLIENT
    if _DEFAULT_CLIENT is None:
        _DEFAULT_CLIENT = CLSClient()
    return _DEFAULT_CLIENT


def fetch_v1(
    last_time: Optional[int] = None,
    count: int = 20,
    category: str = "",
    client: Optional[CLSClient] = None,
) -> List[Dict[str, Any]]:
    """兼容旧版函数式接口：通过 v1 API 获取电报列表"""
    return (client or _get_default_client()).fetch_v1(
        last_time=last_time, count=count, category=category
    )


def fetch_telegraph_nodeapi(
    count: int = 20,
    client: Optional[CLSClient] = None,
) -> List[Dict[str, Any]]:
    """兼容旧版函数式接口：通过 nodeapi 获取最新电报"""
    return (client or _get_default_client()).fetch_nodeapi(count=count)


# ── 终端输出（非 live 模式 & 流式模式）────────────────────

def format_time(timestamp: Any) -> str:
    try:
        ts = int(timestamp)
    except (TypeError, ValueError):
        ts = 0
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")


def format_time_short(timestamp: Any) -> str:
    try:
        ts = int(timestamp)
    except (TypeError, ValueError):
        ts = 0
    return datetime.fromtimestamp(ts).strftime("%H:%M:%S")


def should_use_color(color_mode: str = "auto", stream: Any = None) -> bool:
    """决定是否输出 ANSI 颜色（遵循 TTY 检测与 NO_COLOR 规范）"""
    if color_mode == "always":
        return True
    if color_mode == "never":
        return False
    if os.environ.get("NO_COLOR") is not None:
        return False
    target = stream if stream is not None else sys.stdout
    isatty = getattr(target, "isatty", None)
    return bool(isatty and isatty())


def _format_stocks_ansi(item: Dict[str, Any], use_color: bool) -> str:
    stock_list = item.get("stock_list") or []
    parts: List[str] = []
    red = "\033[91m"
    green = "\033[92m"
    reset = "\033[0m"
    for s in stock_list:
        if not isinstance(s, dict):
            continue
        name = s.get("name") or ""
        sid = s.get("StockID") or ""
        rise_val = parse_rise_range(s.get("RiseRange"))
        if rise_val is None:
            rise_str = ""
        else:
            raw_rise = f" {rise_val:+.2f}%"
            if use_color and rise_val > 0:
                rise_str = f"{red}{raw_rise}{reset}"
            elif use_color and rise_val < 0:
                rise_str = f"{green}{raw_rise}{reset}"
            else:
                rise_str = raw_rise
        parts.append(f"{name}({sid}){rise_str}")
    return " | ".join(parts)


def format_terminal(
    items: Sequence[Dict[str, Any]],
    show_stock: bool = True,
    content_limit: int = 1000,
    use_color: Optional[bool] = None,
) -> None:
    if not items:
        print("没有找到匹配的电报。")
        return

    colored = should_use_color("auto") if use_color is None else use_color
    level_colors = {"A": "\033[1;91m", "B": "\033[93m", "C": ""} if colored else {}
    reset = "\033[0m" if colored else ""

    for item in items:
        ctime = get_ctime(item)
        level = str(item.get("level") or "C").upper()
        title = item.get("title") or ""
        content = item.get("content") or ""
        headline = title or content
        if not title and content_limit > 0 and len(headline) > content_limit:
            headline = headline[:content_limit] + "..."
        color = level_colors.get(level, "")
        end_color = reset if color else ""

        print(f"{color}[{format_time(ctime)}] [{level}] {headline}{end_color}")

        body = extract_display_body(title, content, content_limit=content_limit)
        if body:
            for line in sanitize_text(body).split("\n"):
                print(f"  {line}")

        if show_stock and item.get("stock_list"):
            stocks_str = _format_stocks_ansi(item, use_color=colored)
            if stocks_str:
                print(f"  📈 {stocks_str}")

        tags = extract_subjects(item)
        if tags:
            print(f"  🏷️  {', '.join(tags)}")

        print()


def format_json(items: Sequence[Dict[str, Any]]) -> None:
    print(json.dumps(list(items), ensure_ascii=False, indent=2))


def format_jsonl(items: Sequence[Dict[str, Any]]) -> None:
    for item in items:
        print(json.dumps(item, ensure_ascii=False))


def stream_ndjson(
    client: CLSClient,
    filters: FilterOptions,
    interval: int = 15,
    initial_count: int = 20,
    max_polls: Optional[int] = None,
) -> None:
    """非交互实时流式模式（-f --json / -f --jsonl）：按时间升序输出新电报为 NDJSON"""
    seen_keys: Set[Any] = set()
    polls = 0
    while True:
        polls += 1
        try:
            raw = client.fetch_latest(count=initial_count, category=filters.category)
            matched = filter_with_options(raw, filters)
            new_items: List[Dict[str, Any]] = []
            for it in matched:
                key = get_item_key(it)
                if key not in seen_keys:
                    seen_keys.add(key)
                    new_items.append(it)
            # 按发布时间从旧到新输出，符合日志流习惯
            for it in sorted(new_items, key=get_ctime):
                print(json.dumps(it, ensure_ascii=False), flush=True)
        except CLSError as exc:
            print(f"刷新失败: {exc}", file=sys.stderr, flush=True)

        if max_polls is not None and polls >= max_polls:
            break
        _time.sleep(interval)


# ── 桌面通知 ──────────────────────────────────────────────

def send_desktop_notification(title: str, message: str) -> None:
    """在 macOS 上发送非阻塞桌面通知"""
    if sys.platform != "darwin":
        return
    script = (
        "on run argv\n"
        "  display notification (item 2 of argv) with title (item 1 of argv)\n"
        "end run"
    )
    try:
        subprocess.Popen(
            ["osascript", "-e", script, title[:80], message[:180]],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except OSError:
        pass


# ── Curses Live 渲染与交互 ────────────────────────────────

@dataclass(frozen=True)
class RenderLine:
    tag: str
    text: str
    item_key: Any = None


def render_item_lines(
    item: Dict[str, Any],
    width: int,
    content_limit: int = 1000,
    show_stock: bool = True,
) -> List[Tuple[str, str]]:
    """将一条电报渲染为多行 (tag, text) 列表（每行均保证按列宽换行且无控制字符）"""
    lines: List[Tuple[str, str]] = []
    safe_w = max(width - 1, 10)
    ctime = get_ctime(item)
    level = str(item.get("level") or "C").upper()
    title = item.get("title") or ""
    content = item.get("content") or ""
    headline = sanitize_text(title or content).strip()
    if not title and content_limit > 0 and len(headline) > content_limit:
        headline = headline[:content_limit] + "..."

    time_str = format_time_short(ctime)
    if level == "A":
        tag = "level_a"
        prefix = f"[{time_str}] ‼️  "
    elif level == "B":
        tag = "level_b"
        prefix = f"[{time_str}] 🔴 "
    else:
        tag = "normal"
        prefix = f"[{time_str}] "

    # "[HH:MM:SS] " 宽 11 列，与续行对齐
    indent = " " * 11
    if headline:
        for line in cjk_wrap(
            headline,
            safe_w,
            initial_indent=prefix,
            subsequent_indent=indent,
        ):
            lines.append((tag, line))
    else:
        lines.append((tag, prefix.rstrip()))

    # 正文（自动去除与标题重复部分）
    body = extract_display_body(title, content, content_limit=content_limit)
    if body:
        for line in cjk_wrap(
            body,
            safe_w,
            initial_indent=indent,
            subsequent_indent=indent,
        ):
            lines.append(("content", line))

    # 关联股票（按宽度换行，避免长股票列表溢出）
    if show_stock and item.get("stock_list"):
        stocks_str = format_stocks_plain(item)
        if stocks_str:
            for line in cjk_wrap(
                stocks_str,
                safe_w,
                initial_indent=f"{indent}📈 ",
                subsequent_indent=f"{indent}   ",
            ):
                lines.append(("stock", line))

    # 话题标签（按宽度换行）
    tags = extract_subjects(item)
    if tags:
        for line in cjk_wrap(
            ", ".join(tags),
            safe_w,
            initial_indent=f"{indent}🏷️  ",
            subsequent_indent=f"{indent}   ",
        ):
            lines.append(("subject", line))

    return lines


def _item_searchable_text(item: Dict[str, Any], show_stock: bool = True) -> str:
    """构建用于跨折行搜索的完整文本"""
    parts = [
        sanitize_text(item.get("title") or "", single_line=True),
        sanitize_text(item.get("content") or "", single_line=True),
        " ".join(extract_subjects(item)),
    ]
    if show_stock:
        parts.append(format_stocks_plain(item))
    return " ".join(p for p in parts if p).lower()


HELP_LINES: List[str] = [
    " 财联社电报 Live 模式快捷键 ",
    "",
    "  ↑ / ↓ / j / k     逐行滚动（顶部按 ↑ 手动刷新，底部按 ↓ 加载历史）",
    "  PgUp / PgDn       整页翻页",
    "  Ctrl+u / Ctrl+d   半页滚动",
    "  gg / G            回到顶部 / 跳到底部",
    "  /                 关键词搜索（支持中文）",
    "  n / N             下一个 / 上一个搜索匹配",
    "  ESC               关闭帮助或清除搜索",
    "  r                 立即手动刷新",
    "  p                 暂停 / 恢复自动刷新",
    "  1 - 7             切换分类: 1全部 2加红 3公司 4看盘 5港美股 6基金 7提醒",
    "  L                 循环切换等级筛选: 全部 → A → A,B → B → C",
    "  s                 显示 / 隐藏关联股票",
    "  m                 开关鼠标滚轮捕获（关闭后可直接划词复制）",
    "  ? / h             显示 / 关闭此帮助面板",
    "  q                 退出",
]


@dataclass
class LiveMonitor:
    """curses 全屏实时监控器（后台线程拉取 + 队列汇总，主线程零阻塞渲染）"""

    client: CLSClient
    filters: FilterOptions
    interval: int = 15
    content_limit: int = 1000
    show_stock: bool = True
    bell: bool = False
    notify: bool = False
    max_items: int = MAX_LIVE_ITEMS

    # 运行时状态
    all_items: List[Dict[str, Any]] = field(default_factory=list, init=False)
    seen_keys: Set[Any] = field(default_factory=set, init=False)
    new_keys: Set[Any] = field(default_factory=set, init=False)
    display_lines: List[RenderLine] = field(default_factory=list, init=False)
    scroll_pos: int = field(default=0, init=False)
    unread_new_count: int = field(default=0, init=False)
    last_fetch: float = field(default=0.0, init=False)
    first_load: bool = field(default=True, init=False)
    paused: bool = field(default=False, init=False)
    show_help: bool = field(default=False, init=False)
    mouse_enabled: bool = field(default=True, init=False)

    # 后台任务与游标状态
    refreshing: bool = field(default=False, init=False)
    loading_history: bool = field(default=False, init=False)
    history_cursor: Optional[int] = field(default=None, init=False)
    history_exhausted: bool = field(default=False, init=False)
    _last_history_trigger: float = field(default=0.0, init=False)
    _req_seq: int = field(default=0, init=False)
    _results: "queue.Queue[Tuple[Any, ...]]" = field(default_factory=queue.Queue, init=False)

    # 错误提示与搜索状态
    error_msg: str = field(default="", init=False)
    search_keyword: str = field(default="", init=False)
    search_matches: List[int] = field(default_factory=list, init=False)
    search_match_idx: int = field(default=-1, init=False)
    _pending_g_time: float = field(default=0.0, init=False)

    # curses 句柄与属性映射
    _stdscr: Any = field(default=None, init=False)
    _tag_attr: Dict[str, int] = field(default_factory=dict, init=False)
    _dirty: bool = field(default=True, init=False)
    _last_drawn_sec: int = field(default=-1, init=False)

    def run(self) -> None:
        if curses is None:
            raise CLSError("当前 Python 环境缺少 curses 模块（Windows 请安装 windows-curses）")
        os.environ.setdefault("ESCDELAY", "25")
        curses.wrapper(self._main)

    def _init_curses(self, stdscr: Any) -> None:
        self._stdscr = stdscr
        if hasattr(curses, "set_escdelay"):
            try:
                curses.set_escdelay(25)
            except curses.error:
                pass
        try:
            curses.curs_set(0)
        except curses.error:
            pass
        curses.use_default_colors()
        self._apply_mouse_mode()

        curses.init_pair(1, curses.COLOR_CYAN, -1)                   # 普通/时间
        curses.init_pair(2, curses.COLOR_RED, -1)                    # level A
        curses.init_pair(3, curses.COLOR_YELLOW, -1)                 # level B
        curses.init_pair(4, curses.COLOR_GREEN, -1)                  # 股票
        curses.init_pair(5, curses.COLOR_MAGENTA, -1)                # 话题
        curses.init_pair(6, curses.COLOR_GREEN, -1)                  # 状态栏
        curses.init_pair(7, curses.COLOR_WHITE, -1)                  # 日期/header
        curses.init_pair(8, curses.COLOR_BLACK, curses.COLOR_YELLOW) # 搜索高亮
        curses.init_pair(9, curses.COLOR_BLACK, curses.COLOR_CYAN)   # 当前搜索命中

        self._tag_attr = {
            "normal": curses.color_pair(1),
            "level_a": curses.color_pair(2) | curses.A_BOLD,
            "level_b": curses.color_pair(3),
            "content": curses.color_pair(0),
            "stock": curses.color_pair(4),
            "subject": curses.color_pair(5),
            "date": curses.color_pair(7) | curses.A_BOLD,
            "sep": curses.color_pair(0),
            "new": curses.color_pair(7) | curses.A_BOLD | curses.A_REVERSE,
        }

    def _apply_mouse_mode(self) -> None:
        if curses is None:
            return
        if self.mouse_enabled:
            mask = curses.ALL_MOUSE_EVENTS
            # macOS 等 ncurses ABI 1（无 BUTTON5_PRESSED）需要包含 REPORT_MOUSE_POSITION
            # 才能接收滚轮向下事件（ncurses 仍只启用 ?1000h 点击/滚轮上报，不会跟踪移动）
            if not hasattr(curses, "BUTTON5_PRESSED"):
                mask |= getattr(curses, "REPORT_MOUSE_POSITION", 0)
            curses.mousemask(mask)
        else:
            curses.mousemask(0)

    def _get_dimensions(self) -> Tuple[int, int]:
        if self._stdscr is None:
            return (24, 80)
        return self._stdscr.getmaxyx()

    def _body_height(self) -> int:
        h, _ = self._get_dimensions()
        return max(1, h - 4)

    def _max_scroll(self) -> int:
        return max(0, len(self.display_lines) - self._body_height())

    # ── 异步拉取与状态合并 ────────────────────────────────

    def trigger_refresh(self) -> None:
        """在后台线程拉取最新电报"""
        if self.refreshing:
            return
        self.refreshing = True
        self._dirty = True
        seq = self._req_seq
        category = self.filters.category

        def _worker() -> None:
            try:
                raw = self.client.fetch_latest(count=20, category=category)
                self._results.put(("refresh", seq, raw, ""))
            except Exception as exc:
                self._results.put(("refresh", seq, [], f"刷新失败: {exc}"))

        threading.Thread(target=_worker, daemon=True).start()

    def trigger_load_history(self) -> None:
        """在后台线程加载更早的历史电报（游标与过滤结果解耦，避免卡死）"""
        if self.loading_history or self.history_exhausted:
            return
        now = _time.time()
        if now - self._last_history_trigger < 1.0:
            return
        self._last_history_trigger = now
        self.loading_history = True
        self._dirty = True
        seq = self._req_seq
        category = self.filters.category
        start_cursor = self.history_cursor
        if start_cursor is None and self.filters.before is not None:
            start_cursor = self.filters.before + 1
        seen_snapshot = set(self.seen_keys)
        filters_snapshot = FilterOptions(
            levels=self.filters.levels,
            keywords=self.filters.keywords,
            excludes=self.filters.excludes,
            subject=self.filters.subject,
            stock=self.filters.stock,
            since=self.filters.since,
            before=self.filters.before,
            category=category,
        )

        def _worker() -> None:
            cursor = start_cursor
            collected_raw: List[Dict[str, Any]] = []
            exhausted = False
            try:
                # 若带筛选条件，最多连翻几页以免用户需要连续按很多次 ↓
                pages = HISTORY_MAX_EMPTY_PAGES if filters_snapshot.has_client_filters() else 1
                for _ in range(pages):
                    raw = self.client.fetch_v1(
                        last_time=cursor,
                        count=HISTORY_PAGE_SIZE,
                        category=category,
                    )
                    if not raw:
                        exhausted = True
                        break
                    collected_raw.extend(raw)
                    ctimes = [c for c in (get_ctime(it) for it in raw) if c > 0]
                    if not ctimes:
                        exhausted = True
                        break
                    min_c = min(ctimes)
                    next_cursor = min_c - 1 if (cursor is not None and min_c >= cursor) else min_c
                    if next_cursor <= 0:
                        exhausted = True
                        break
                    cursor = next_cursor
                    if filters_snapshot.since is not None and min_c < filters_snapshot.since:
                        exhausted = True
                        break
                    matched = filter_with_options(raw, filters_snapshot)
                    if any(get_item_key(it) not in seen_snapshot for it in matched):
                        break
                self._results.put(("history", seq, collected_raw, cursor, exhausted, ""))
            except Exception as exc:
                self._results.put(("history", seq, [], cursor, False, f"加载历史失败: {exc}"))

        threading.Thread(target=_worker, daemon=True).start()

    def _drain_results(self) -> None:
        """在主线程处理后台拉取结果"""
        while True:
            try:
                event = self._results.get_nowait()
            except queue.Empty:
                break
            kind = event[0]
            seq = event[1]
            if seq != self._req_seq:
                # 分类已切换，丢弃过期请求结果
                continue
            if kind == "refresh":
                _, _, raw, err = event
                self.refreshing = False
                self._apply_refresh_result(raw, err)
            elif kind == "history":
                _, _, raw, next_cursor, exhausted, err = event
                self.loading_history = False
                self._apply_history_result(raw, next_cursor, exhausted, err)
            self._dirty = True

    def _capture_scroll_anchor(self) -> Tuple[Any, int]:
        """记录当前视口顶部对应的电报与行内偏移，用于更新后保持阅读位置"""
        if self.scroll_pos <= 0 or not self.display_lines:
            return (None, 0)
        idx = min(self.scroll_pos, len(self.display_lines) - 1)
        anchor_key = self.display_lines[idx].item_key
        if anchor_key is None:
            # 若落在分隔行，向下找最近的有 item_key 的行
            for j in range(idx, len(self.display_lines)):
                if self.display_lines[j].item_key is not None:
                    anchor_key = self.display_lines[j].item_key
                    idx = j
                    break
        if anchor_key is None:
            return (None, 0)
        offset = 0
        j = idx - 1
        while j >= 0 and self.display_lines[j].item_key == anchor_key:
            offset += 1
            j -= 1
        return (anchor_key, offset)

    def _restore_scroll_anchor(self, anchor_key: Any, offset: int) -> None:
        if anchor_key is None:
            return
        for idx, line in enumerate(self.display_lines):
            if line.item_key == anchor_key:
                self.scroll_pos = min(self._max_scroll(), idx + offset)
                return

    def _apply_refresh_result(self, raw: List[Dict[str, Any]], err: str) -> None:
        self.last_fetch = _time.time()
        if err:
            self.error_msg = err
            return

        self.error_msg = ""
        # 初始化历史游标（基于原始响应，而不是过滤后的列表）
        if self.filters.before is not None and self.history_cursor is None:
            self.history_cursor = self.filters.before + 1
        raw_ctimes = [c for c in (get_ctime(it) for it in raw) if c > 0]
        if raw_ctimes:
            oldest_raw = min(raw_ctimes)
            if self.history_cursor is None or oldest_raw < self.history_cursor:
                self.history_cursor = oldest_raw

        fetched = filter_with_options(raw, self.filters)
        was_at_top = self.scroll_pos == 0
        anchor_key, anchor_offset = self._capture_scroll_anchor()

        arrived: List[Dict[str, Any]] = []
        for it in fetched:
            key = get_item_key(it)
            if key not in self.seen_keys:
                self.seen_keys.add(key)
                arrived.append(it)

        if self.first_load:
            self.first_load = False
            self.new_keys = set()
        elif arrived:
            arrived_keys = {get_item_key(it) for it in arrived}
            if was_at_top:
                self.new_keys = arrived_keys
            else:
                self.new_keys.update(arrived_keys)
                self.unread_new_count += len(arrived)
            self._notify_if_needed(arrived)
        elif was_at_top:
            # 用户在顶部看过上一批新消息后，下一次无新消息的刷新才清除 NEW 标记
            self.new_keys = set()

        # 合并去重并按发布时间降序保持顺序一致
        merged: List[Dict[str, Any]] = []
        merged_keys: Set[Any] = set()
        for it in fetched + self.all_items:
            key = get_item_key(it)
            if key not in merged_keys:
                merged.append(it)
                merged_keys.add(key)
        merged.sort(key=get_ctime, reverse=True)

        # 处于顶部时按上限裁剪，防止长期运行内存无限增长
        if was_at_top and len(merged) > self.max_items:
            trimmed = merged[: self.max_items]
            self.all_items = trimmed
            self.seen_keys = {get_item_key(it) for it in trimmed}
            if trimmed:
                self.history_cursor = get_ctime(trimmed[-1])
                self.history_exhausted = False
        else:
            self.all_items = merged

        self.rebuild_lines(preserve_search=True)

        if was_at_top:
            self.scroll_pos = 0
            self.unread_new_count = 0
        elif arrived:
            self._restore_scroll_anchor(anchor_key, anchor_offset)

    def _apply_history_result(
        self,
        raw: List[Dict[str, Any]],
        next_cursor: Optional[int],
        exhausted: bool,
        err: str,
    ) -> None:
        if err:
            self.error_msg = err
            return
        self.error_msg = ""
        if next_cursor is not None:
            self.history_cursor = next_cursor
        if exhausted:
            self.history_exhausted = True

        fetched = filter_with_options(raw, self.filters)
        added = False
        for it in fetched:
            key = get_item_key(it)
            if key not in self.seen_keys:
                self.seen_keys.add(key)
                self.all_items.append(it)
                added = True

        if added:
            self.all_items.sort(key=get_ctime, reverse=True)
            self.rebuild_lines(preserve_search=True)

    def _notify_if_needed(self, arrived: Sequence[Dict[str, Any]]) -> None:
        level_a = [it for it in arrived if str(it.get("level") or "").upper() == "A"]
        if not level_a:
            return
        if self.bell and curses is not None:
            try:
                curses.beep()
            except curses.error:
                pass
        if self.notify:
            first = level_a[0]
            headline = sanitize_text(
                first.get("title") or first.get("content") or "收到新的重要电报",
                single_line=True,
            )
            title = f"财联社加红电报 (+{len(level_a)})"
            send_desktop_notification(title, headline)

    def _reset_and_reload(self) -> None:
        """动态切换分类/等级后清空列表并立即重新加载"""
        self._req_seq += 1
        self.refreshing = False
        self.loading_history = False
        self.all_items = []
        self.seen_keys = set()
        self.new_keys = set()
        self.display_lines = []
        self.scroll_pos = 0
        self.unread_new_count = 0
        self.first_load = True
        self.history_cursor = None
        self.history_exhausted = False
        self.error_msg = ""
        self.search_matches = []
        self.search_match_idx = -1
        self._dirty = True
        self.trigger_refresh()

    # ── 行构建与搜索 ──────────────────────────────────────

    def rebuild_lines(self, preserve_search: bool = True) -> None:
        _, w = self._get_dimensions()
        prev_match_key: Any = None
        prev_match_occ = 0
        if (
            preserve_search
            and self.search_matches
            and 0 <= self.search_match_idx < len(self.search_matches)
        ):
            cur_line_idx = self.search_matches[self.search_match_idx]
            if 0 <= cur_line_idx < len(self.display_lines):
                prev_match_key = self.display_lines[cur_line_idx].item_key
                prev_match_occ = sum(
                    1
                    for idx in self.search_matches[: self.search_match_idx]
                    if idx < len(self.display_lines)
                    and self.display_lines[idx].item_key == prev_match_key
                )

        lines: List[RenderLine] = []
        current_date: Optional[str] = None
        today_str = datetime.now().strftime("%Y-%m-%d")
        first_item = True

        for it in self.all_items:
            ctime = get_ctime(it)
            key = get_item_key(it)
            dt = datetime.fromtimestamp(ctime)
            item_date = dt.strftime("%Y-%m-%d")

            if item_date != current_date:
                current_date = item_date
                # 非首条跨天，或首条本身不是今天时显示日期分隔
                if not first_item or item_date != today_str:
                    wd = WEEKDAYS[dt.weekday()]
                    date_label = f"{dt.month:02d}月{dt.day:02d}日，{wd}"
                    if not first_item:
                        lines.append(RenderLine("sep", "", None))
                    lines.append(RenderLine("date", f" {date_label}", None))
                    lines.append(RenderLine("sep", "", None))
            elif not first_item:
                lines.append(RenderLine("sep", "", None))

            first_item = False
            if key in self.new_keys:
                lines.append(RenderLine("new", " ★ NEW ", key))

            for tag, text in render_item_lines(
                it,
                w,
                content_limit=self.content_limit,
                show_stock=self.show_stock,
            ):
                lines.append(RenderLine(tag, text, key))

        self.display_lines = lines
        self.scroll_pos = min(self.scroll_pos, self._max_scroll())
        if self.search_keyword:
            self.update_search(
                preserve_key=prev_match_key if preserve_search else None,
                preserve_occ=prev_match_occ,
            )

    def update_search(
        self,
        preserve_key: Any = None,
        preserve_occ: int = 0,
    ) -> None:
        self.search_matches = []
        if not self.search_keyword:
            self.search_match_idx = -1
            return

        kw = self.search_keyword.lower()
        matched_line_indices: Set[int] = set()
        matched_item_keys: Set[Any] = set()
        first_line_by_item: Dict[Any, int] = {}

        for i, rl in enumerate(self.display_lines):
            if rl.item_key is not None and rl.tag not in ("sep", "new"):
                first_line_by_item.setdefault(rl.item_key, i)
            if rl.tag != "sep" and kw in rl.text.lower():
                matched_line_indices.add(i)
                if rl.item_key is not None:
                    matched_item_keys.add(rl.item_key)

        # 补充跨折行匹配：关键词被换行拆开时仍定位到该条电报首行
        for it in self.all_items:
            key = get_item_key(it)
            if key in matched_item_keys:
                continue
            if kw in _item_searchable_text(it, show_stock=self.show_stock):
                first_idx = first_line_by_item.get(key)
                if first_idx is not None:
                    matched_line_indices.add(first_idx)

        self.search_matches = sorted(matched_line_indices)
        if not self.search_matches:
            self.search_match_idx = -1
            return

        if preserve_key is not None:
            item_matches = [
                pos
                for pos, line_idx in enumerate(self.search_matches)
                if self.display_lines[line_idx].item_key == preserve_key
            ]
            if item_matches:
                self.search_match_idx = item_matches[min(preserve_occ, len(item_matches) - 1)]
                return
            if 0 <= self.search_match_idx < len(self.search_matches):
                return
        self.search_match_idx = 0

    def search_goto(self, idx: int) -> None:
        if not self.search_matches:
            return
        self.search_match_idx = idx % len(self.search_matches)
        body_h = self._body_height()
        target = self.search_matches[self.search_match_idx]
        self.scroll_pos = max(0, min(target - body_h // 3, self._max_scroll()))
        if self.scroll_pos == 0:
            self.unread_new_count = 0

    def _do_search_input(self) -> Optional[str]:
        stdscr = self._stdscr
        if stdscr is None or curses is None:
            return None
        try:
            curses.curs_set(1)
        except curses.error:
            pass
        stdscr.timeout(-1)  # 输入期间阻塞等待，避免 200ms 超时干扰中文多字节输入
        buf = self.search_keyword
        try:
            while True:
                h, w = stdscr.getmaxyx()
                prompt_y = h - 1
                max_buf_w = max(1, w - 3)
                visible_buf = tail_display_width(buf, max_buf_w)
                display = f"/{visible_buf}"
                try:
                    stdscr.move(prompt_y, 0)
                    stdscr.clrtoeol()
                    stdscr.addstr(
                        prompt_y,
                        0,
                        truncate_display_width(display, max(1, w - 1), ellipsis=""),
                        curses.A_BOLD,
                    )
                except curses.error:
                    pass
                stdscr.refresh()

                try:
                    ch = stdscr.get_wch()
                except curses.error:
                    continue

                if ch in ("\x1b", 27):
                    return None
                if ch in ("\n", "\r", curses.KEY_ENTER, 10, 13):
                    return buf
                if ch in ("\x7f", "\x08", curses.KEY_BACKSPACE, 127, 8):
                    buf = buf[:-1]
                elif ch == "\x15":  # Ctrl+U 清空
                    buf = ""
                elif ch == curses.KEY_RESIZE:
                    self.rebuild_lines(preserve_search=True)
                    self.draw()
                elif isinstance(ch, str) and ch.isprintable():
                    buf += ch
        finally:
            stdscr.timeout(200)
            try:
                curses.curs_set(0)
            except curses.error:
                pass

    # ── 绘制 ──────────────────────────────────────────────

    def _safe_addstr(self, y: int, x: int, text: str, max_w: int, attr: int = 0) -> None:
        if max_w <= 0 or self._stdscr is None:
            return
        safe = truncate_display_width(text, max_w, ellipsis="")
        if not safe:
            return
        try:
            self._stdscr.addstr(y, x, safe, attr)
        except curses.error:
            pass

    def _draw_body_line(
        self,
        y: int,
        rl: RenderLine,
        max_w: int,
        is_match: bool,
        is_current: bool,
    ) -> None:
        base_attr = self._tag_attr.get(rl.tag, 0)
        safe_text = truncate_display_width(rl.text, max_w, ellipsis="")
        if not safe_text:
            return

        if not is_match or not self.search_keyword:
            try:
                self._stdscr.addstr(y, 0, safe_text, base_attr)
            except curses.error:
                pass
            return

        kw = self.search_keyword.lower()
        lower = safe_text.lower()
        hl_attr = (
            curses.color_pair(9) | curses.A_BOLD
            if is_current
            else curses.color_pair(8)
        )

        # 查找本行所有子串命中并分段高亮
        pos = 0
        col = 0
        found_in_line = False
        while pos < len(safe_text):
            idx = lower.find(kw, pos)
            if idx == -1:
                break
            found_in_line = True
            if idx > pos:
                seg = safe_text[pos:idx]
                try:
                    self._stdscr.addstr(y, col, seg, base_attr)
                except curses.error:
                    pass
                col += display_width(seg)
            match_seg = safe_text[idx : idx + len(kw)]
            try:
                self._stdscr.addstr(y, col, match_seg, hl_attr)
            except curses.error:
                pass
            col += display_width(match_seg)
            pos = idx + len(kw)

        if found_in_line:
            if pos < len(safe_text):
                try:
                    self._stdscr.addstr(y, col, safe_text[pos:], base_attr)
                except curses.error:
                    pass
        else:
            # 跨折行命中：整行温和标亮提示位置
            try:
                self._stdscr.addstr(y, 0, safe_text, hl_attr)
            except curses.error:
                pass

    def _draw_help_overlay(self, h: int, w: int) -> None:
        box_w = min(w - 4, 72)
        box_h = min(h - 4, len(HELP_LINES) + 2)
        if box_w < 20 or box_h < 6:
            return
        start_y = max(1, (h - box_h) // 2)
        start_x = max(1, (w - box_w) // 2)
        inner_w = box_w - 2
        border_attr = curses.color_pair(6) | curses.A_BOLD
        text_attr = curses.color_pair(7)

        self._safe_addstr(start_y, start_x, "┌" + "─" * inner_w + "┐", box_w, border_attr)
        for i in range(box_h - 2):
            line_text = HELP_LINES[i] if i < len(HELP_LINES) else ""
            clipped = truncate_display_width(line_text, inner_w, ellipsis="…")
            pad = " " * max(0, inner_w - display_width(clipped))
            row_attr = curses.color_pair(7) | curses.A_BOLD if i == 0 else text_attr
            self._safe_addstr(start_y + 1 + i, start_x, "│", 1, border_attr)
            self._safe_addstr(start_y + 1 + i, start_x + 1, clipped + pad, inner_w, row_attr)
            self._safe_addstr(start_y + 1 + i, start_x + 1 + inner_w, "│", 1, border_attr)
        self._safe_addstr(
            start_y + box_h - 1, start_x, "└" + "─" * inner_w + "┘", box_w, border_attr
        )

    def draw(self) -> None:
        stdscr = self._stdscr
        if stdscr is None or curses is None:
            return
        stdscr.erase()
        h, w = stdscr.getmaxyx()
        if h < 5 or w < 10:
            self._safe_addstr(0, 0, "终端窗口过小", max(1, w - 1))
            stdscr.refresh()
            return

        max_w = w - 1

        # 顶部栏
        now_dt = datetime.now()
        now_time = now_dt.strftime("%H:%M:%S")
        wd = WEEKDAYS[now_dt.weekday()]
        header = f" 财联社电报 | {now_dt.month:02d}月{now_dt.day:02d}日，{wd}，{now_time}"
        filter_desc = self.filters.describe()
        if filter_desc:
            header += f"  | 筛选: {', '.join(filter_desc)}"
        self._safe_addstr(0, 0, header, max_w, curses.color_pair(7) | curses.A_BOLD)
        self._safe_addstr(1, 0, "─" * max_w, max_w, curses.color_pair(6))

        # 内容区
        status_y = h - 2
        body_start = 2
        body_h = status_y - body_start
        match_set = set(self.search_matches) if self.search_keyword else set()
        current_match = (
            self.search_matches[self.search_match_idx]
            if self.search_matches and 0 <= self.search_match_idx < len(self.search_matches)
            else -1
        )

        if not self.display_lines:
            empty_msg = (
                " ⏳ 正在加载电报..."
                if self.refreshing or self.loading_history
                else " 暂无匹配电报（按 r 刷新，按 ↓ 加载更早历史，按 ? 查看帮助）"
            )
            self._safe_addstr(body_start, 0, empty_msg, max_w, curses.color_pair(7))
        else:
            for i in range(body_h):
                line_idx = self.scroll_pos + i
                if line_idx >= len(self.display_lines):
                    break
                rl = self.display_lines[line_idx]
                self._draw_body_line(
                    body_start + i,
                    rl,
                    max_w,
                    is_match=line_idx in match_set,
                    is_current=line_idx == current_match,
                )

        # 底部分隔线
        self._safe_addstr(status_y, 0, "─" * max_w, max_w, curses.color_pair(6))

        # 状态栏
        total = len(self.all_items)
        parts = [f" 📡 共 {total} 条"]
        if self.refreshing:
            parts.append("⏳ 刷新中...")
        elif self.loading_history:
            parts.append("⏳ 加载历史...")
        elif self.paused:
            parts.append("⏸ 已暂停")
        else:
            countdown = max(0, int(self.interval - (_time.time() - self.last_fetch)))
            parts.append(f"{countdown}s 后刷新")

        if self.unread_new_count > 0:
            parts.append(f"↑ {self.unread_new_count} 条新电报(gg回顶)")
        if self.history_exhausted:
            parts.append("已到底")
        if self.search_keyword:
            mi = self.search_match_idx + 1 if self.search_matches else 0
            parts.append(f'🔍 "{self.search_keyword}" [{mi}/{len(self.search_matches)}]')
        if not self.mouse_enabled:
            parts.append("🖱 鼠标关闭")
        if self.error_msg:
            parts.append(f"⚠ {self.error_msg}")
        parts.append("?帮助 /搜索 q退出")

        status = " | ".join(parts)
        self._safe_addstr(status_y + 1, 0, status, max_w, curses.color_pair(6) | curses.A_BOLD)

        if self.show_help:
            self._draw_help_overlay(h, w)

        stdscr.refresh()
        self._dirty = False
        self._last_drawn_sec = int(_time.time())

    # ── 按键处理（可脱离真实终端单测）────────────────────

    def handle_key(self, key: int) -> bool:
        """处理单个按键事件；返回 False 表示退出"""
        if key == -1:
            return True

        now = _time.time()
        body_h = self._body_height()
        max_scroll = self._max_scroll()
        prev_pending_g = self._pending_g_time
        if key != ord("g"):
            self._pending_g_time = 0.0

        self._dirty = True

        # 帮助面板打开时，仅响应关闭或退出
        if self.show_help:
            if key in (27, ord("?"), ord("h")):
                self.show_help = False
                return True
            if key in (ord("q"), ord("Q")):
                return False
            self.show_help = False
            return True

        if key in (ord("q"), ord("Q")):
            return False

        if key == 27:  # ESC 只清除搜索，不意外退出
            if self.search_keyword:
                self.search_keyword = ""
                self.search_matches = []
                self.search_match_idx = -1
            return True

        if key in (ord("?"), ord("h")):
            self.show_help = True
            return True

        if key == ord("r"):
            self.trigger_refresh()
            return True

        if key == ord("p"):
            self.paused = not self.paused
            return True

        if key == ord("s"):
            self.show_stock = not self.show_stock
            self.rebuild_lines(preserve_search=True)
            return True

        if key == ord("m"):
            self.mouse_enabled = not self.mouse_enabled
            self._apply_mouse_mode()
            return True

        if key == ord("L"):
            cur = self.filters.levels
            try:
                next_idx = (LEVEL_CYCLE.index(cur) + 1) % len(LEVEL_CYCLE)
            except ValueError:
                next_idx = 0
            self.filters.levels = LEVEL_CYCLE[next_idx]
            self._reset_and_reload()
            return True

        if ord("1") <= key <= ord("7"):
            idx = key - ord("1")
            new_cat = CATEGORY_ITEMS[idx][1]
            if new_cat != self.filters.category:
                self.filters.category = new_cat
                self._reset_and_reload()
            return True

        if key in (curses.KEY_UP if curses else 259, ord("k")):
            if self.scroll_pos == 0:
                if now - self.last_fetch >= 3:
                    self.trigger_refresh()
            else:
                self.scroll_pos = max(0, self.scroll_pos - 1)
                if self.scroll_pos == 0:
                    self.unread_new_count = 0
            return True

        if key in (curses.KEY_DOWN if curses else 258, ord("j")):
            at_bottom = self.scroll_pos >= max_scroll
            self.scroll_pos = min(max_scroll, self.scroll_pos + 1)
            if at_bottom:
                self.trigger_load_history()
            return True

        if key == (curses.KEY_PPAGE if curses else 339):
            self.scroll_pos = max(0, self.scroll_pos - body_h)
            if self.scroll_pos == 0:
                self.unread_new_count = 0
            return True

        if key == (curses.KEY_NPAGE if curses else 338):
            at_bottom = self.scroll_pos >= max_scroll
            self.scroll_pos = min(max_scroll, self.scroll_pos + body_h)
            if at_bottom:
                self.trigger_load_history()
            return True

        if key == 21:  # Ctrl+u 半页上翻
            self.scroll_pos = max(0, self.scroll_pos - max(1, body_h // 2))
            if self.scroll_pos == 0:
                self.unread_new_count = 0
            return True

        if key == 4:  # Ctrl+d 半页下翻
            at_bottom = self.scroll_pos >= max_scroll
            self.scroll_pos = min(max_scroll, self.scroll_pos + max(1, body_h // 2))
            if at_bottom:
                self.trigger_load_history()
            return True

        if key == ord("g"):
            if prev_pending_g > 0 and (now - prev_pending_g) <= GG_TIMEOUT_SECONDS:
                self.scroll_pos = 0
                self.unread_new_count = 0
                self._pending_g_time = 0.0
            else:
                self._pending_g_time = now
            return True

        if key == ord("G"):
            at_bottom = self.scroll_pos >= max_scroll
            self.scroll_pos = max_scroll
            if at_bottom:
                self.trigger_load_history()
            return True

        if key == ord("/"):
            kw = self._do_search_input()
            if kw is not None:
                self.search_keyword = kw
                self.update_search()
                if self.search_matches:
                    self.search_goto(0)
            return True

        if key == ord("n"):
            if self.search_matches:
                self.search_goto(self.search_match_idx + 1)
            return True

        if key == ord("N"):
            if self.search_matches:
                self.search_goto(self.search_match_idx - 1)
            return True

        if curses is not None and key == curses.KEY_MOUSE:
            try:
                _, _, _, _, bstate = curses.getmouse()
                wheel_up = getattr(curses, "BUTTON4_PRESSED", 0)
                wheel_down = (
                    getattr(curses, "BUTTON5_PRESSED", 0)
                    or getattr(curses, "REPORT_MOUSE_POSITION", 0)
                )
                if wheel_up and (bstate & wheel_up):
                    self.scroll_pos = max(0, self.scroll_pos - 3)
                    if self.scroll_pos == 0:
                        self.unread_new_count = 0
                elif wheel_down and (bstate & wheel_down):
                    at_bottom = self.scroll_pos >= max_scroll
                    self.scroll_pos = min(max_scroll, self.scroll_pos + 3)
                    if at_bottom:
                        self.trigger_load_history()
            except curses.error:
                pass
            return True

        if curses is not None and key == curses.KEY_RESIZE:
            self.rebuild_lines(preserve_search=True)
            return True

        return True

    def _main(self, stdscr: Any) -> None:
        self._init_curses(stdscr)
        stdscr.timeout(200)
        self.trigger_refresh()

        while True:
            self._drain_results()

            now = _time.time()
            # 定时刷新（未暂停且非首次未完成时触发）
            if (
                not self.paused
                and not self.refreshing
                and self.last_fetch > 0
                and (now - self.last_fetch) >= self.interval
            ):
                self.trigger_refresh()

            # 仅在状态变化或整数秒跳动时重绘，降低空闲 CPU 与闪烁
            if self._dirty or int(now) != self._last_drawn_sec:
                self.draw()

            key = stdscr.getch()
            if key != -1:
                if not self.handle_key(key):
                    break


def live_monitor(
    filter_args: Dict[str, Any],
    interval: int = 15,
    content_limit: int = 1000,
    show_stock: bool = True,
    bell: bool = False,
    notify: bool = False,
    client: Optional[CLSClient] = None,
) -> None:
    """兼容旧版入口：启动 curses 实时监控模式"""
    levels = filter_args.get("levels")
    if levels is None and filter_args.get("level"):
        levels = parse_levels(filter_args["level"])

    kw_raw = filter_args.get("keywords")
    if kw_raw is None and filter_args.get("keyword"):
        kw_raw = (
            (filter_args["keyword"],)
            if isinstance(filter_args["keyword"], str)
            else tuple(filter_args["keyword"])
        )

    ex_raw = filter_args.get("excludes") or filter_args.get("exclude") or ()
    if isinstance(ex_raw, str):
        ex_raw = (ex_raw,)

    filters = FilterOptions(
        levels=levels,
        keywords=tuple(kw_raw or ()),
        excludes=tuple(ex_raw),
        subject=filter_args.get("subject"),
        stock=filter_args.get("stock"),
        since=filter_args.get("since"),
        before=filter_args.get("before"),
        category=filter_args.get("category", ""),
    )
    monitor = LiveMonitor(
        client=client or _get_default_client(),
        filters=filters,
        interval=interval,
        content_limit=content_limit,
        show_stock=show_stock,
        bell=bell,
        notify=notify,
    )
    monitor.run()


# ── CLI ───────────────────────────────────────────────────

def _positive_int(value: str) -> int:
    try:
        num = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"必须为整数: {value}") from exc
    if num < 1:
        raise argparse.ArgumentTypeError(f"必须 >= 1: {value}")
    return num


def _non_negative_int(value: str) -> int:
    try:
        num = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"必须为整数: {value}") from exc
    if num < 0:
        raise argparse.ArgumentTypeError(f"不能为负数: {value}")
    return num


def _time_arg_type(value: str) -> int:
    try:
        return parse_time_arg(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def _level_arg_type(value: str) -> Tuple[str, ...]:
    try:
        levels = parse_levels(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc
    if not levels:
        raise argparse.ArgumentTypeError("等级不能为空")
    return levels


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="cls-telegraph",
        description="财联社电报 CLI - 获取、筛选和实时监控财联社电报快讯",
    )

    fetch_group = parser.add_argument_group("获取控制")
    fetch_group.add_argument(
        "-n", "--count", type=_positive_int, default=20,
        help="获取条数（默认 20）",
    )
    fetch_group.add_argument(
        "--since", type=_time_arg_type, default=None,
        help="起始时间（支持时间戳、相对时间如 2h/30m/1d、09:30 或 2026-04-02 09:30）",
    )
    fetch_group.add_argument(
        "--before", type=_time_arg_type, default=None,
        help="截止时间（格式同 --since）",
    )
    fetch_group.add_argument(
        "--max-pages", type=_positive_int, default=None,
        help="单次模式下最多向历史翻页次数（默认自动）",
    )

    filter_group = parser.add_argument_group("筛选")
    filter_group.add_argument(
        "-l", "--level", type=_level_arg_type, default=None,
        help="按等级筛选: A(加红)/B(重要)/C(普通)，支持组合如 A,B 或 AB",
    )
    filter_group.add_argument(
        "-k", "--keyword", action="append", default=None,
        help="按关键词搜索（可多次指定，命中任一即可）",
    )
    filter_group.add_argument(
        "--exclude", action="append", default=None,
        help="排除包含该关键词的电报（可多次指定）",
    )
    filter_group.add_argument(
        "-s", "--subject", help="按话题分类筛选（如 '公告', '港股'）",
    )
    filter_group.add_argument(
        "--stock", help="按关联股票筛选（代码或名称，如 sz300093）",
    )
    category_choices = list(CATEGORY_MAP.keys()) + list(CATEGORY_MAP.values())
    filter_group.add_argument(
        "-c", "--category", choices=category_choices, metavar="NAME",
        help="按网站分类筛选: 加红/公司/看盘/港美股/基金/提醒",
    )

    output_group = parser.add_argument_group("输出")
    output_group.add_argument("--json", action="store_true", help="输出 JSON 格式（与 -f 联用时输出 NDJSON 流）")
    output_group.add_argument("--jsonl", action="store_true", help="按行输出 NDJSON 格式")
    output_group.add_argument("--no-stock", action="store_true", help="不显示关联股票信息")
    output_group.add_argument(
        "--content-limit", type=_non_negative_int, default=1000,
        help="正文最大显示字符数（默认 1000，0 表示不截断）",
    )
    output_group.add_argument(
        "--color", choices=("auto", "always", "never"), default="auto",
        help="终端颜色策略（默认 auto：管道/NO_COLOR 自动禁用）",
    )

    follow_group = parser.add_argument_group("实时模式")
    follow_group.add_argument(
        "-f", "--follow", action="store_true",
        help="实时监听新电报（默认全屏 TUI；配合 --json/--jsonl 输出流式 NDJSON）",
    )
    follow_group.add_argument(
        "--interval", type=_positive_int, default=15,
        help="监听刷新间隔秒数（默认 15）",
    )
    follow_group.add_argument(
        "--bell", action="store_true",
        help="live 模式收到 A 级（加红）新电报时终端响铃提醒",
    )
    follow_group.add_argument(
        "--notify", action="store_true",
        help="live 模式收到 A 级（加红）新电报时发送桌面通知（macOS）",
    )

    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.since is not None and args.before is not None and args.since > args.before:
        parser.error("--since 不能晚于 --before")

    api_category = CATEGORY_MAP.get(args.category, args.category) if args.category else ""
    filters = FilterOptions(
        levels=args.level,
        keywords=tuple(args.keyword or ()),
        excludes=tuple(args.exclude or ()),
        subject=args.subject,
        stock=args.stock,
        since=args.since,
        before=args.before,
        category=api_category,
    )

    try:
        with CLSClient() as client:
            if args.follow:
                if args.json or args.jsonl:
                    stream_ndjson(
                        client,
                        filters=filters,
                        interval=args.interval,
                        initial_count=args.count,
                    )
                else:
                    monitor = LiveMonitor(
                        client=client,
                        filters=filters,
                        interval=args.interval,
                        content_limit=args.content_limit,
                        show_stock=not args.no_stock,
                        bell=args.bell,
                        notify=args.notify,
                    )
                    monitor.run()
                return 0

            items = client.fetch_batch(
                count=args.count,
                filters=filters,
                max_pages=args.max_pages,
            )
            if args.jsonl:
                format_jsonl(items)
            elif args.json:
                format_json(items)
            else:
                format_terminal(
                    items,
                    show_stock=not args.no_stock,
                    content_limit=args.content_limit,
                    use_color=should_use_color(args.color),
                )
            return 0
    except KeyboardInterrupt:
        return 130
    except BrokenPipeError:
        return 0
    except CLSError as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
