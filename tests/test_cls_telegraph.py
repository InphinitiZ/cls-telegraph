"""cls_telegraph 单元测试（兼容 python -m unittest 与 pytest）"""

from __future__ import annotations

import io
import json
import os
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime
from typing import Any, Dict, List, Optional
from unittest import mock

import requests

import cls_telegraph as cls


def _make_item(
    item_id: int = 1,
    ctime: int = 1775140000,
    level: str = "C",
    title: str = "测试标题",
    content: str = "",
    stocks: Optional[List[Dict[str, Any]]] = None,
    subjects: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    return {
        "id": item_id,
        "ctime": ctime,
        "level": level,
        "title": title,
        "content": content or title,
        "stock_list": stocks or [],
        "subjects": subjects or [],
    }


class FakeStdscr:
    """轻量 curses.window 替身，用于测试 draw() 与 _do_search_input()"""

    def __init__(self, h: int = 24, w: int = 80, wch_queue: Optional[List[Any]] = None) -> None:
        self.h = h
        self.w = w
        self.wch_queue = list(wch_queue or [])
        self.timeout_val: Optional[int] = None
        self.written: List[tuple] = []
        self.refreshed = 0
        self.erased = 0

    def getmaxyx(self) -> tuple:
        return (self.h, self.w)

    def erase(self) -> None:
        self.erased += 1
        self.written.clear()

    def move(self, y: int, x: int) -> None:
        pass

    def clrtoeol(self) -> None:
        pass

    def addstr(self, y: int, x: int, text: str, attr: int = 0) -> None:
        # 严格校验每次写入都不超出屏幕宽度且不含原始控制字符
        assert "\n" not in text and "\r" not in text and "\t" not in text, f"非法控制字符: {text!r}"
        end_col = x + cls.display_width(text)
        assert end_col <= self.w, f"第 {y} 行列宽溢出: x={x}, text={text!r}, end={end_col} > w={self.w}"
        self.written.append((y, x, text, attr))

    def refresh(self) -> None:
        self.refreshed += 1

    def timeout(self, ms: int) -> None:
        self.timeout_val = ms

    def get_wch(self) -> Any:
        if not self.wch_queue:
            return "\n"
        return self.wch_queue.pop(0)


class TestTextUtils(unittest.TestCase):
    def test_narrow_terminal_keeps_each_cjk_character(self) -> None:
        for width in range(10, 20):
            lines = cls.render_item_lines(_make_item(title="测试中文"), width)
            self.assertTrue(all(cls.display_width(t) < width for _, t in lines))
            self.assertEqual("".join(ch for _, t in lines for ch in t if ch in "测试中文"), "测试中文")

    def test_short_correction_after_common_prefix_remains_visible(self) -> None:
        prefix = "这是一段有二十个以上汉字的标题和正文重复前缀"
        self.assertEqual(cls.extract_display_body(prefix + "原稿", prefix + "修订"), prefix + "修订")

    def test_sanitize_text(self) -> None:
        self.assertEqual(cls.sanitize_text("a\r\nb\rc\td\x00e"), "a\nb\nc    de")
        self.assertEqual(cls.sanitize_text("a\nb", single_line=True), "a b")

    def test_display_width_cjk_and_emoji(self) -> None:
        self.assertEqual(cls.display_width("abc"), 3)
        self.assertEqual(cls.display_width("财联社"), 6)
        self.assertEqual(cls.display_width("‼️"), 2)
        self.assertEqual(cls.display_width("🏷️"), 2)
        self.assertEqual(cls.display_width("🔴"), 2)
        # 降级路径（无 wcwidth 时）也正确计算 CJK 与 VS16 Emoji 宽度
        with mock.patch.object(cls, "_wcswidth", None):
            self.assertEqual(cls.display_width("财联社abc"), 9)
            self.assertEqual(cls.display_width("‼️"), 2)
            self.assertEqual(cls.display_width("🏷️"), 2)

    def test_truncate_display_width_respects_columns(self) -> None:
        s = "财联社电报测试标题"  # 18 列
        out = cls.truncate_display_width(s, 10)
        self.assertLessEqual(cls.display_width(out), 10)
        self.assertTrue(out.endswith("…"))

        # 不拆断 Emoji + VS16
        emoji_str = "🏷️标签测试"
        out2 = cls.truncate_display_width(emoji_str, 5, ellipsis="")
        self.assertLessEqual(cls.display_width(out2), 5)
        self.assertNotIn("\ufe0f", out2[-1:] if not out2.endswith("🏷️") else "")

    def test_tail_display_width(self) -> None:
        out = cls.tail_display_width("这是一段很长的中文搜索关键词", 8)
        self.assertLessEqual(cls.display_width(out), 8)
        self.assertTrue(out.endswith("关键词"))

    def test_cjk_wrap_newlines_and_crlf_and_narrow(self) -> None:
        # \r\n 与 \n 均正确断行且不残留控制字符
        lines = cls.cjk_wrap("第一段\r\n第二段\n\n第三段", 20, initial_indent="P ", subsequent_indent="  ")
        self.assertEqual(lines, ["P 第一段", "  第二段", "", "  第三段"])
        for line in lines:
            self.assertNotIn("\n", line)
            self.assertNotIn("\r", line)

        # CJK 精确按宽度折行
        wrapped = cls.cjk_wrap("中文字测试", 5)
        self.assertEqual(wrapped, ["中文", "字测", "试"])

        # 极窄宽度不会死循环或产出孤立空缩进行
        narrow = cls.cjk_wrap("测试文本", 4, initial_indent="[12:00:00] ", subsequent_indent="           ")
        self.assertTrue(len(narrow) >= 1)
        self.assertTrue(all(len(line) > 0 for line in narrow))


class TestTimeAndFilter(unittest.TestCase):
    def test_parse_time_arg(self) -> None:
        now = datetime(2026, 4, 2, 15, 30, 0)
        self.assertEqual(cls.parse_time_arg("1775140000", now=now), 1775140000)
        self.assertEqual(
            cls.parse_time_arg("2h", now=now),
            int(datetime(2026, 4, 2, 13, 30, 0).timestamp()),
        )
        self.assertEqual(
            cls.parse_time_arg("1h30m", now=now),
            int(datetime(2026, 4, 2, 14, 0, 0).timestamp()),
        )
        self.assertEqual(
            cls.parse_time_arg("1d", now=now),
            int(datetime(2026, 4, 1, 15, 30, 0).timestamp()),
        )
        self.assertEqual(
            cls.parse_time_arg("09:30", now=now),
            int(datetime(2026, 4, 2, 9, 30, 0).timestamp()),
        )
        self.assertEqual(
            cls.parse_time_arg("2026-04-02 09:30:15", now=now),
            int(datetime(2026, 4, 2, 9, 30, 15).timestamp()),
        )
        self.assertEqual(
            cls.parse_time_arg("2026-04-02", now=now),
            int(datetime(2026, 4, 2, 0, 0, 0).timestamp()),
        )
        with self.assertRaises(ValueError):
            cls.parse_time_arg("not-a-time", now=now)

    def test_parse_levels(self) -> None:
        self.assertEqual(cls.parse_levels("a"), ("A",))
        self.assertEqual(cls.parse_levels("b,a"), ("A", "B"))
        self.assertEqual(cls.parse_levels("AB"), ("A", "B"))
        with self.assertRaises(ValueError):
            cls.parse_levels("A,D")

    def test_filter_items_multi_level_keyword_exclude(self) -> None:
        items = [
            _make_item(1, 1000, "A", "原油期货大涨", stocks=[{"name": "中国海油", "StockID": "sh600938", "RiseRange": 3.5}]),
            _make_item(2, 1100, "B", "黄金价格走高", subjects=[{"subject_name": "大宗商品"}]),
            _make_item(3, 1200, "C", "原油广告推广"),
        ]
        # 多等级
        self.assertEqual([i["id"] for i in cls.filter_items(items, level="A,B")], [1, 2])
        # 多关键词 OR + 排除词
        res = cls.filter_items(items, keyword=["原油", "黄金"], exclude=["广告"])
        self.assertEqual([i["id"] for i in res], [1, 2])
        # 股票与话题
        self.assertEqual([i["id"] for i in cls.filter_items(items, stock="sh600938")], [1])
        self.assertEqual([i["id"] for i in cls.filter_items(items, subject="大宗")], [2])
        # 时间范围
        self.assertEqual([i["id"] for i in cls.filter_items(items, since=1050, before=1150)], [2])

    def test_extract_display_body_and_safe_helpers(self) -> None:
        # 正文仅是 【标题】 时去重不重复显示
        self.assertEqual(cls.extract_display_body("小米发布新车", "【小米发布新车】"), "")
        # 正文以 【标题】 开头后接补充内容时剥离重复标题前缀
        self.assertEqual(
            cls.extract_display_body("小米发布新车", "【小米发布新车】售价 21.59 万元起。"),
            "售价 21.59 万元起。",
        )
        # content_limit=0 表示不截断
        long_body = "x" * 1500
        self.assertEqual(len(cls.extract_display_body("标题", long_body, content_limit=0)), 1500)
        self.assertEqual(len(cls.extract_display_body("标题", long_body, content_limit=100)), 103)

        # 安全解析异常类型
        self.assertEqual(cls.format_rise_range("2.5"), " +2.50%")
        self.assertEqual(cls.format_rise_range(-1.234), " -1.23%")
        self.assertEqual(cls.format_rise_range("N/A"), "")
        self.assertEqual(cls.format_rise_range(None), "")
        self.assertEqual(cls.get_ctime({"ctime": None}), 0)
        self.assertEqual(cls.get_ctime({"ctime": "1700000000"}), 1700000000)


class TestCLSClient(unittest.TestCase):
    def test_both_endpoints_reject_malformed_pages(self) -> None:
        with cls.CLSClient(retries=0) as client:
            for rows in ("wrong", {}, [None], [{"ctime": 10**12}], [{"ctime": 1, "id": []}],
                         [{"ctime": 1, "stock_list": 1}], [{"ctime": 1, "title": []}]):
                response = {"errno": 0, "error": 0, "data": {"roll_data": rows}}
                with self.subTest(rows=rows), mock.patch.object(client, "_get_json", return_value=response):
                    with self.assertRaises(cls.CLSError):
                        client.fetch_v1()
                    with self.assertRaises(cls.CLSError):
                        client.fetch_nodeapi()

    def test_requests_are_capped_and_batch_uses_two_pages_for_100(self) -> None:
        with cls.CLSClient(retries=0) as client:
            def response(url, params):
                self.assertEqual(int(params["rn"]), 50)
                end = int(params.get("last_time", 101))
                rows = [_make_item(i, i) for i in range(end - 1, end - 51, -1)]
                return {"errno": 0, "error": 0, "data": {"roll_data": rows}}

            with mock.patch.object(client, "_get_json", side_effect=response) as get:
                rows = client.fetch_batch(100, cls.FilterOptions(before=100))
                self.assertEqual([r["id"] for r in rows], list(range(100, 0, -1)))
                self.assertEqual(get.call_count, 2)
                client.fetch_v1(count=100)
                client.fetch_nodeapi(count=51)

    def test_make_sign_includes_empty_params(self) -> None:
        p1 = {"app": "CailianpressWeb", "category": "", "os": "web"}
        p2 = {"app": "CailianpressWeb", "os": "web"}
        self.assertEqual(len(cls._make_sign(p1)), 32)
        self.assertNotEqual(cls._make_sign(p1), cls._make_sign(p2))

    def test_fetch_v1_handles_null_data_and_errors(self) -> None:
        client = cls.CLSClient(retries=0)
        try:
            with mock.patch.object(client, "_get_json", return_value={"errno": 0, "data": None}):
                self.assertEqual(client.fetch_v1(), [])
            with mock.patch.object(client, "_get_json", return_value={"errno": 500, "msg": "fail"}):
                with self.assertRaises(cls.CLSError):
                    client.fetch_v1()
            with mock.patch.object(client.session, "get", side_effect=requests.Timeout("timed out")):
                with self.assertRaises(cls.CLSError):
                    client.fetch_v1()
            bad_resp = mock.Mock()
            bad_resp.raise_for_status.return_value = None
            bad_resp.json.return_value = ["unexpected_list"]
            with mock.patch.object(client.session, "get", return_value=bad_resp):
                with self.assertRaises(cls.CLSError):
                    client.fetch_v1()
        finally:
            client.close()

    def test_fetch_nodeapi_raises_on_error(self) -> None:
        client = cls.CLSClient(retries=0)
        try:
            with mock.patch.object(client, "_get_json", return_value={"error": 1, "data": None}):
                with self.assertRaises(cls.CLSError):
                    client.fetch_nodeapi()
        finally:
            client.close()

    def test_fetch_latest_fallback_only_without_category(self) -> None:
        client = cls.CLSClient(retries=0)
        try:
            fallback_items = [_make_item(99)]
            with mock.patch.object(client, "fetch_v1", side_effect=cls.CLSError("boom")), \
                 mock.patch.object(client, "fetch_nodeapi", return_value=fallback_items) as m_node:
                # 无分类允许降级 nodeapi
                self.assertEqual(client.fetch_latest(category=""), fallback_items)
                m_node.assert_called_once()

                # 有分类时绝不静默降级为无分类 nodeapi
                with self.assertRaises(cls.CLSError):
                    client.fetch_latest(category="red")
        finally:
            client.close()

    def test_fetch_batch_dedup_before_since_and_stall(self) -> None:
        client = cls.CLSClient(retries=0)
        try:
            pages = [
                [_make_item(10, 2000, "A"), _make_item(9, 1950, "C")],
                # 第 2 页边界重复了 id=9，且有一条 ctime=1850 < since(1900)
                [_make_item(9, 1950, "C"), _make_item(8, 1920, "A"), _make_item(7, 1850, "A")],
                [_make_item(6, 1800, "A")],  # 不应被请求，因为已经越过 since
            ]
            calls: List[Optional[int]] = []

            def fake_v1(last_time: Optional[int] = None, count: int = 20, category: str = "") -> List[Dict[str, Any]]:
                calls.append(last_time)
                return pages.pop(0) if pages else []

            with mock.patch.object(client, "fetch_v1", side_effect=fake_v1):
                opts = cls.FilterOptions(levels=("A",), since=1900, before=2000)
                res = client.fetch_batch(count=10, filters=opts)

            # 首次分页应从 before+1 开始，且在第 2 页越过 since 后立刻停止
            self.assertEqual(calls[0], 2001)
            self.assertEqual(len(calls), 2)
            self.assertEqual([it["id"] for it in res], [10, 8])

            # 停滞保护：接口反复返回相同条目时不死循环
            same_page = [_make_item(1, 1000, "C")]
            with mock.patch.object(client, "fetch_v1", return_value=same_page) as m_v1:
                res2 = client.fetch_batch(count=5, filters=cls.FilterOptions(levels=("A",)))
            self.assertEqual(res2, [])
            self.assertEqual(m_v1.call_count, 2)  # 第 2 次整页均为已见条目，立刻退出
        finally:
            client.close()


class TestFollow(unittest.TestCase):
    def setUp(self) -> None:
        self.client = mock.Mock(spec=cls.CLSClient)
        self.head = 100
        self.client.fetch_latest.side_effect = self.latest
        self.client.fetch_v1.side_effect = self.page

    def latest(self, count, category):
        return self.page(self.head + 1, count, category)

    def page(self, last_time, count, category):
        self.assertLessEqual(count, 50)
        return [_make_item(i, i, "A" if i % 5 == 0 else "C")
                for i in range(last_time - 1, max(0, last_time - count - 1), -1)]

    def stream(self, filters, count, polls=1):
        out = io.StringIO()
        with mock.patch.object(cls._time, "sleep"), redirect_stdout(out):
            cls.stream_ndjson(self.client, filters, initial_count=count, max_polls=polls)
        return [json.loads(line)["id"] for line in out.getvalue().splitlines()]

    def test_large_startup_before_stops_at_deadline(self) -> None:
        ids = self.stream(cls.FilterOptions(before=170, category="red"), 100, polls=2)
        self.assertEqual(ids, list(range(71, 171)))
        self.client.fetch_latest.assert_not_called()
        calls = self.client.fetch_v1.call_args_list
        self.assertEqual(calls[0].kwargs["last_time"], 171)
        self.assertTrue(all(c.kwargs["category"] == "red" for c in calls))
        self.assertEqual(sum(c.kwargs["last_time"] == 171 for c in calls), 1)

    def test_gap_after_filtered_first_page_and_failed_backfill(self) -> None:
        # 首轮无匹配。第二轮补拉失败，第三轮须从第一次的原始 ID 102 继续。
        self.client.fetch_latest.side_effect = [
            self.page(103, 2, ""), self.page(213, 2, ""), self.page(216, 2, "")
        ]
        failures = [True]

        def backfill(**kw):
            if failures:
                failures.pop()
                raise cls.CLSError("连接中断")
            return self.page(**kw)

        self.client.fetch_v1.side_effect = backfill
        errors = io.StringIO()
        with redirect_stderr(errors):
            ids = self.stream(cls.FilterOptions(levels=("A",)), 2, polls=3)
        self.assertEqual(ids, list(range(105, 216, 5)))
        self.assertIn("连接中断", errors.getvalue())

    def test_same_second_split_across_pages_and_polls(self) -> None:
        self.client.fetch_latest.side_effect = [
            [_make_item(1, 100)], [_make_item(4, 101)], [_make_item(5, 101)]
        ]
        self.client.fetch_v1.side_effect = [
            [_make_item(4, 101), _make_item(3, 101), _make_item(2, 100), _make_item(1, 100)],
            [_make_item(5, 101), _make_item(4, 101), _make_item(3, 101), _make_item(2, 100)],
        ]
        ids = self.stream(cls.FilterOptions(), 1, polls=3)
        self.assertEqual(ids[:2], [1, 2])
        self.assertEqual(sorted(ids), [1, 2, 3, 4, 5])
        self.assertEqual(self.client.fetch_v1.call_args_list[0].kwargs["last_time"], 102)

    def test_stalled_backfill_is_reported(self) -> None:
        self.client.fetch_v1.side_effect = None
        self.client.fetch_v1.return_value = self.latest(2, "")
        with self.assertRaisesRegex(cls.CLSError, "未前进"):
            cls.fetch_follow(self.client, cls.FilterOptions(), 2, cls.FollowCursor(1, frozenset({1})))
        self.assertEqual(self.client.fetch_v1.call_count, 1)

    def test_stream_does_not_replay_after_id_eviction(self) -> None:
        self.client.fetch_latest.side_effect = [self.page(11, 10, ""), self.page(12, 10, "")]
        with mock.patch.object(cls, "MAX_LIVE_ITEMS", 3):
            self.assertEqual(self.stream(cls.FilterOptions(), 10, 2), list(range(1, 12)))

    def test_tui_uses_same_pagination_and_resets_on_category_change(self) -> None:
        mon = cls.LiveMonitor(self.client, cls.FilterOptions(), initial_count=3)
        # 用同步 worker 验证真实的请求/事件/状态合并路径。
        with mock.patch.object(cls.threading, "Thread", side_effect=lambda target, daemon: mock.Mock(start=target)):
            mon.trigger_refresh()
            mon._drain_results()
            self.assertEqual(len(mon.all_items), 3)
            self.head += 72
            mon.trigger_refresh()
            mon._drain_results()
            self.assertEqual([it["id"] for it in mon.all_items], list(range(172, 97, -1)))
            self.assertEqual(mon.history_cursor, 98)
            mon.handle_key(ord("2"))
            mon._drain_results()
            self.assertEqual(len(mon.all_items), 3)
            self.client.fetch_latest.assert_called_with(count=3, category="red")


class TestFormattersAndStreaming(unittest.TestCase):
    def test_plain_output_removes_raw_controls_in_all_fields(self) -> None:
        item = _make_item(title="标题\x07", content="正文\x00",
                          stocks=[{"name": "股票\r", "StockID": "ID\x07"}],
                          subjects=[{"subject_name": "话题\x1b"}])
        out = io.StringIO()
        with redirect_stdout(out):
            cls.format_terminal([item], use_color=False)
        self.assertNotRegex(out.getvalue(), r"[\x00\x07\r\x1b]")

    def test_should_use_color_respects_no_color_and_tty(self) -> None:
        fake_tty = mock.Mock()
        fake_tty.isatty.return_value = True
        fake_pipe = mock.Mock()
        fake_pipe.isatty.return_value = False

        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("NO_COLOR", None)
            self.assertTrue(cls.should_use_color("auto", stream=fake_tty))
            self.assertFalse(cls.should_use_color("auto", stream=fake_pipe))
            self.assertTrue(cls.should_use_color("always", stream=fake_pipe))
            self.assertFalse(cls.should_use_color("never", stream=fake_tty))

        with mock.patch.dict(os.environ, {"NO_COLOR": "1"}):
            self.assertFalse(cls.should_use_color("auto", stream=fake_tty))

    def test_format_terminal_bold_a_and_no_color(self) -> None:
        item = _make_item(
            1, 1775140000, "A", "重磅消息", "【重磅消息】详细内容",
            stocks=[{"name": "测试股", "StockID": "sh600000", "RiseRange": 5.2}],
            subjects=[{"subject_name": "要闻"}],
        )
        buf_color = io.StringIO()
        with redirect_stdout(buf_color):
            cls.format_terminal([item], show_stock=True, use_color=True)
        out_color = buf_color.getvalue()
        self.assertIn("\033[1;91m", out_color)  # A 级红色加粗
        self.assertIn("详细内容", out_color)
        self.assertNotIn("【重磅消息】", out_color)  # 去除了重复前缀
        self.assertIn("+5.20%", out_color)

        buf_plain = io.StringIO()
        with redirect_stdout(buf_plain):
            cls.format_terminal([item], show_stock=False, use_color=False)
        out_plain = buf_plain.getvalue()
        self.assertNotIn("\033[", out_plain)
        self.assertNotIn("测试股", out_plain)

    def test_stream_ndjson_dedup_and_order(self) -> None:
        client = cls.CLSClient(retries=0)
        try:
            polls = [
                [_make_item(2, 200, "A", "新"), _make_item(1, 100, "A", "旧")],
                [_make_item(3, 300, "A", "更新"), _make_item(2, 200, "A", "新")],
            ]
            buf = io.StringIO()
            with mock.patch.object(client, "fetch_latest", side_effect=polls), \
                 mock.patch.object(cls._time, "sleep"), \
                 redirect_stdout(buf):
                cls.stream_ndjson(client, cls.FilterOptions(category="red"), interval=1, max_polls=2)

            lines = [json.loads(line) for line in buf.getvalue().strip().splitlines()]
            self.assertEqual([x["id"] for x in lines], [1, 2, 3])
        finally:
            client.close()


class TestLiveMonitor(unittest.TestCase):
    def _make_monitor(self, filters: Optional[cls.FilterOptions] = None, show_stock: bool = True) -> cls.LiveMonitor:
        client = cls.CLSClient(retries=0)
        self.addCleanup(client.close)
        mon = cls.LiveMonitor(
            client=client,
            filters=filters or cls.FilterOptions(),
            interval=15,
            show_stock=show_stock,
        )
        mon._stdscr = FakeStdscr(h=16, w=60)
        mon._tag_attr = {k: 0 for k in ("normal", "level_a", "level_b", "content", "stock", "subject", "date", "sep", "new")}
        return mon

    def test_cache_skips_unchanged_and_restores_anchor_after_edit(self) -> None:
        mon = self._make_monitor()
        rows = [_make_item(i, 2000 + i) for i in range(20, 0, -1)]
        mon._apply_refresh_result(rows, "")
        mon.scroll_pos = next(i for i, line in enumerate(mon.display_lines) if line.item_key == 16)
        lines = mon.display_lines
        with mock.patch.object(cls, "render_item_lines", wraps=cls.render_item_lines) as render:
            mon._apply_refresh_result([dict(rows[0], reading_num=2)], "")
            self.assertIs(mon.display_lines, lines)
            render.assert_not_called()
            mon._apply_refresh_result([dict(rows[0], content="更正正文" * 80)], "")
            self.assertEqual(render.call_count, 1)
            self.assertEqual(mon.display_lines[mon.scroll_pos].item_key, 16)
            mon._stdscr.w = 40
            mon.rebuild_lines()
            self.assertEqual(render.call_count, 21)
            self.assertEqual(mon.display_lines[mon.scroll_pos].item_key, 16)

    def test_unmatched_correction_and_truncated_search(self) -> None:
        mon = self._make_monitor(cls.FilterOptions(levels=("A",)))
        mon.content_limit = 4
        item = _make_item(1, 100, "A", "标题", "【标题】这是正文隐藏词")
        mon._apply_refresh_result([item], "")
        mon.search_keyword = "隐藏词"
        mon.update_search()
        self.assertEqual(mon.search_matches, [])
        mon._apply_refresh_result([dict(item, level="C")], "")
        self.assertEqual(mon.all_items, [])
        self.assertFalse(mon._line_cache)
        self.assertFalse(mon.seen_keys)

    def test_bounded_history_retains_view_and_gg_loads_latest(self) -> None:
        mon = self._make_monitor()
        mon.max_items = 20
        mon._apply_refresh_result([_make_item(i, i) for i in range(40, 20, -1)], "")
        mon.scroll_pos = mon._max_scroll()
        anchor = mon._capture_scroll_anchor()
        mon._apply_refresh_result([_make_item(i, i) for i in range(45, 40, -1)], "")
        self.assertEqual(mon._capture_scroll_anchor(), anchor)
        self.assertTrue(mon._in_history)
        self.assertEqual(mon.unread_new_count, 5)
        mon._apply_history_result([_make_item(i, i) for i in range(20, 15, -1)], 16, False, "")
        self.assertEqual(mon._capture_scroll_anchor(), anchor)
        self.assertEqual(mon.history_cursor, 16)
        mon._apply_refresh_result([_make_item(45, 45), _make_item(46, 46)], "")
        self.assertEqual(mon.unread_new_count, 6)
        self.assertEqual([it["id"] for it in mon.all_items], list(range(35, 15, -1)))
        self.assertEqual(set(mon._line_cache), mon.seen_keys)
        self.assertEqual(len(mon.seen_keys), mon.max_items)
        self.assertTrue(mon.new_keys <= mon.seen_keys)
        with mock.patch.object(mon, "trigger_refresh") as refresh:
            mon.handle_key(ord("g"))
            mon.handle_key(ord("g"))
            refresh.assert_called_once()
            self.assertFalse(mon._in_history)
            self.assertFalse(mon._line_cache)

    def test_b_level_notification_is_opt_in(self) -> None:
        mon = self._make_monitor()
        mon.notify = True
        mon._apply_refresh_result([_make_item(1, 100)], "")
        with mock.patch.object(cls, "send_desktop_notification") as notify:
            mon._apply_refresh_result([_make_item(2, 101, "B")], "")
            notify.assert_not_called()
            mon.notify_levels = ("A", "B")
            mon._apply_refresh_result([_make_item(3, 102, "B", "提醒内容")], "")
            notify.assert_called_once_with("财联社电报 (+1)", "提醒内容")

    @unittest.skipIf(cls.curses is None, "缺少 curses")
    def test_monochrome_draw_never_uses_color_pairs(self) -> None:
        mon = self._make_monitor()
        mon.use_color = False
        mon._apply_refresh_result([_make_item()], "")
        mon.search_keyword = "标题"
        mon.update_search()
        mon.show_help = True
        with mock.patch.object(cls.curses, "color_pair", side_effect=AssertionError):
            mon.draw()

    def test_category_passed_on_refresh_and_header(self) -> None:
        mon = self._make_monitor(cls.FilterOptions(category="red"))
        seen_cats: List[str] = []

        def fake_latest(count: int = 20, category: str = "") -> List[Dict[str, Any]]:
            seen_cats.append(category)
            return [_make_item(1, 1775140000, "A", "加红消息")]

        with mock.patch.object(mon.client, "fetch_latest", side_effect=fake_latest):
            mon.trigger_refresh()
            # 等待后台线程放入队列
            deadline = time.time() + 2.0
            while mon.refreshing and time.time() < deadline:
                mon._drain_results()
                time.sleep(0.01)

        self.assertEqual(seen_cats, ["red"])
        self.assertIn("分类=加红", mon.filters.describe())
        self.assertEqual(len(mon.all_items), 1)

    def test_history_cursor_advances_when_all_filtered_out(self) -> None:
        mon = self._make_monitor(cls.FilterOptions(keywords=("黄金",)))
        mon._apply_refresh_result([_make_item(10, 5000, "C", "无关新闻")], "")
        # 即使 all_items 为空，history_cursor 仍被设为原始响应的 oldest ctime
        self.assertEqual(mon.all_items, [])
        self.assertEqual(mon.history_cursor, 5000)

        history_calls: List[Optional[int]] = []
        pages = [
            [_make_item(9, 4900, "C", "无关1")],
            [_make_item(8, 4800, "C", "黄金大涨")],
        ]

        def fake_v1(last_time: Optional[int] = None, count: int = 50, category: str = "") -> List[Dict[str, Any]]:
            history_calls.append(last_time)
            return pages.pop(0) if pages else []

        with mock.patch.object(mon.client, "fetch_v1", side_effect=fake_v1):
            mon.trigger_load_history()
            deadline = time.time() + 2.0
            while mon.loading_history and time.time() < deadline:
                mon._drain_results()
                time.sleep(0.01)

        # 自动连翻两页找到匹配项，游标向前推进到 4800
        self.assertEqual(history_calls, [5000, 4900])
        self.assertEqual(mon.history_cursor, 4800)
        self.assertEqual([it["id"] for it in mon.all_items], [8])

    def test_scroll_preserved_on_new_items_below_top(self) -> None:
        mon = self._make_monitor()
        initial = [_make_item(i, 1000 + i * 10, "C", f"电报标题 {i} " + "长内容" * 10) for i in range(1, 10)]
        mon._apply_refresh_result(initial, "")
        # 找到一个非分隔行的位置模拟用户正在下方阅读
        target_pos = next(i for i in range(8, len(mon.display_lines)) if mon.display_lines[i].item_key is not None)
        mon.scroll_pos = target_pos
        anchor_key = mon.display_lines[mon.scroll_pos].item_key
        anchor_text = mon.display_lines[mon.scroll_pos].text

        # 来了 2 条新电报，用户正在下方阅读，不应被强行拉回顶部
        newer = [_make_item(20, 2000, "A", "新电报20"), _make_item(19, 1900, "B", "新电报19")]
        mon._apply_refresh_result(newer + initial[:5], "")

        self.assertGreater(mon.scroll_pos, target_pos)
        self.assertEqual(mon.display_lines[mon.scroll_pos].item_key, anchor_key)
        self.assertEqual(mon.display_lines[mon.scroll_pos].text, anchor_text)
        self.assertEqual(mon.unread_new_count, 2)

        # 按 gg 回到顶部（中间穿插 -1 空闲超时不应破坏 gg）
        self.assertTrue(mon.handle_key(ord("g")))
        self.assertTrue(mon.handle_key(-1))
        self.assertTrue(mon.handle_key(-1))
        self.assertTrue(mon.handle_key(ord("g")))
        self.assertEqual(mon.scroll_pos, 0)
        self.assertEqual(mon.unread_new_count, 0)

    def test_search_input_chinese_and_draw_highlights(self) -> None:
        mon = self._make_monitor()
        mon._stdscr = FakeStdscr(
            h=16,
            w=48,
            wch_queue=["原", "油", "X", "\x7f", "\n"],
        )
        items = [
            _make_item(2, 2000, "A", "国际原油价格大涨"),
            _make_item(1, 1000, "C", "这是一段较长的描述让原油价格跨行折断测试"),
        ]
        mon._apply_refresh_result(items, "")

        if cls.curses is not None:
            with mock.patch.object(cls.curses, "curs_set"), \
                 mock.patch.object(cls.curses, "color_pair", return_value=0):
                kw = mon._do_search_input()
                self.assertEqual(kw, "原油")
                self.assertEqual(mon._stdscr.timeout_val, 200)
                mon.search_keyword = kw or ""
                mon.update_search()
                mon.draw()

                # 极小终端也不崩溃
                mon._stdscr = FakeStdscr(h=3, w=8)
                mon.draw()

    def test_stale_sequence_discarded_and_memory_cap(self) -> None:
        mon = self._make_monitor()
        mon.max_items = 5
        # 构造过期序列号事件应被忽略
        mon._req_seq = 2
        mon._results.put(("refresh", 1, [_make_item(99, 9999, "A", "过期分类数据")], ""))
        mon._drain_results()
        self.assertEqual(mon.all_items, [])

        # 超过 max_items 且在顶部时裁剪并同步更新 history_cursor
        many = [_make_item(i, 1000 + i * 10, "C", f"消息{i}") for i in range(1, 9)]
        mon._apply_refresh_result(many, "")
        self.assertEqual(len(mon.all_items), 5)
        self.assertEqual(mon.history_cursor, cls.get_ctime(mon.all_items[-1]))
        self.assertFalse(mon.history_exhausted)

    def test_level_a_notification_and_bell(self) -> None:
        mon = self._make_monitor()
        mon.bell = True
        mon.notify = True
        # 首次加载不触发提醒
        with mock.patch.object(cls, "send_desktop_notification") as m_notify:
            mon._apply_refresh_result([_make_item(1, 1000, "A", "历史加红")], "")
            m_notify.assert_not_called()

        # 后续新到 A 级触发提醒，新到 C 级不触发
        with mock.patch.object(cls, "send_desktop_notification") as m_notify, \
             mock.patch.object(cls.curses, "beep") as m_beep:
            mon._apply_refresh_result(
                [_make_item(2, 2000, "C", "普通消息"), _make_item(1, 1000, "A", "历史加红")],
                "",
            )
            m_notify.assert_not_called()
            m_beep.assert_not_called()

            mon._apply_refresh_result(
                [_make_item(3, 3000, "A", "突发重磅"), _make_item(2, 2000, "C", "普通消息")],
                "",
            )
            m_notify.assert_called_once()
            m_beep.assert_called_once()

    def test_render_titleless_long_content_respects_limit(self) -> None:
        item = {"id": 1, "ctime": 1775140000, "level": "C", "title": "", "content": "测" * 200}
        lines = cls.render_item_lines(item, width=80, content_limit=50)
        joined = "".join(text for _, text in lines)
        self.assertIn("...", joined)
        self.assertLess(joined.count("测"), 60)

    def test_mouse_events_without_button5_attribute(self) -> None:
        """macOS 等 ncurses ABI 1 缺少 BUTTON5_PRESSED 时，点击不崩溃且滚轮上下正常"""
        if cls.curses is None:
            return
        mon = self._make_monitor()
        items = [_make_item(i, 1000 + i * 10, "C", f"消息 {i} " + "测试" * 15) for i in range(1, 15)]
        mon._apply_refresh_result(items, "")

        # 模拟普通左键点击（BUTTON1_PRESSED）不会因缺少 BUTTON5_PRESSED 崩溃
        with mock.patch.object(cls.curses, "getmouse", return_value=(0, 5, 5, 0, cls.curses.BUTTON1_PRESSED)):
            self.assertTrue(mon.handle_key(cls.curses.KEY_MOUSE))
            self.assertEqual(mon.scroll_pos, 0)

        # 模拟滚轮向下（ABI 2 用 BUTTON5_PRESSED，ABI 1 用 REPORT_MOUSE_POSITION）
        down_flag = getattr(cls.curses, "BUTTON5_PRESSED", 0) or cls.curses.REPORT_MOUSE_POSITION
        with mock.patch.object(cls.curses, "getmouse", return_value=(0, 5, 5, 0, down_flag)):
            self.assertTrue(mon.handle_key(cls.curses.KEY_MOUSE))
            self.assertEqual(mon.scroll_pos, 3)

        # 模拟滚轮向上（BUTTON4_PRESSED）
        with mock.patch.object(cls.curses, "getmouse", return_value=(0, 5, 5, 0, cls.curses.BUTTON4_PRESSED)):
            self.assertTrue(mon.handle_key(cls.curses.KEY_MOUSE))
            self.assertEqual(mon.scroll_pos, 0)

    def test_search_cross_line_and_preserves_index_on_rebuild(self) -> None:
        mon = self._make_monitor()
        mon._stdscr = FakeStdscr(h=16, w=30)
        # 故意构造会被折行拆开的关键词 "原油期货"
        items = [
            _make_item(3, 3000, "C", "市场观察测试文本原油期货大涨"),
            _make_item(2, 2000, "C", "另一条关于原油期货的快讯"),
            _make_item(1, 1000, "C", "第三条原油期货消息"),
        ]
        mon._apply_refresh_result(items, "")
        mon.search_keyword = "原油期货"
        mon.update_search()
        self.assertGreaterEqual(len(mon.search_matches), 3)

        # 跳到第 2 个匹配项，再触发一次新消息刷新，匹配位置应仍停留在原电报上
        mon.search_goto(1)
        chosen_key = mon.display_lines[mon.search_matches[mon.search_match_idx]].item_key
        mon._apply_refresh_result([_make_item(4, 4000, "C", "普通无关快讯")] + items, "")
        after_key = mon.display_lines[mon.search_matches[mon.search_match_idx]].item_key
        self.assertEqual(after_key, chosen_key)

    def test_esc_does_not_quit_and_runtime_toggles(self) -> None:
        mon = self._make_monitor(show_stock=False)
        item = _make_item(
            1, 1775140000, "B", "含长股票列表的电报",
            stocks=[{"name": f"长名称股票{i}", "StockID": f"sz00000{i}", "RiseRange": 1.5} for i in range(6)],
            subjects=[{"subject_name": "话题一"}, {"subject_name": "话题二"}],
        )
        mon._apply_refresh_result([item], "")

        # --no-stock 生效
        self.assertFalse(any(rl.tag == "stock" for rl in mon.display_lines))
        # 按 s 切换显示股票，并保证长股票行自动换行不超出屏幕宽度
        self.assertTrue(mon.handle_key(ord("s")))
        self.assertTrue(any(rl.tag == "stock" for rl in mon.display_lines))

        # draw() 经过 FakeStdscr 严格列宽与控制字符断言
        if cls.curses is not None:
            with mock.patch.object(cls.curses, "color_pair", return_value=0):
                mon.draw()
                mon.show_help = True
                mon.draw()

        # ESC 关闭帮助面板、清除搜索，但绝不退出
        self.assertTrue(mon.handle_key(27))
        self.assertFalse(mon.show_help)
        mon.search_keyword = "股票"
        self.assertTrue(mon.handle_key(27))
        self.assertEqual(mon.search_keyword, "")
        self.assertTrue(mon.handle_key(27))  # 再次按 ESC 依然不退出

        # 暂停、分类切换、等级切换、q 退出
        self.assertTrue(mon.handle_key(ord("p")))
        self.assertTrue(mon.paused)
        with mock.patch.object(mon, "trigger_refresh") as m_ref:
            self.assertTrue(mon.handle_key(ord("2")))
            self.assertEqual(mon.filters.category, "red")
            self.assertTrue(mon.handle_key(ord("L")))
            self.assertEqual(mon.filters.levels, ("A",))
            self.assertEqual(m_ref.call_count, 2)
        self.assertFalse(mon.handle_key(ord("q")))


class TestCLI(unittest.TestCase):
    def test_follow_cli_options(self) -> None:
        with mock.patch.object(cls, "LiveMonitor") as monitor:
            self.assertEqual(cls.main(["-f", "-n", "3", "--color", "never",
                                       "--notify", "--notify-level", "B,A"]), 0)
            options = monitor.call_args.kwargs
            self.assertEqual(options["initial_count"], 3)
            self.assertFalse(options["use_color"])
            self.assertEqual(options["notify_levels"], ("A", "B"))
            self.assertIsNone(options["filters"].levels)

    @unittest.skipIf(cls.curses is None, "缺少 curses")
    def test_non_interactive_tui_reports_jsonl_alternative(self) -> None:
        err = io.StringIO()
        with mock.patch.object(cls.sys.stdin, "isatty", return_value=False), redirect_stderr(err):
            self.assertEqual(cls.main(["-f"]), 1)
        self.assertIn("-f --jsonl", err.getvalue())

    def test_invalid_time_and_notification_arguments(self) -> None:
        for args in (["--before", "1700000000000"], ["--since", "9999999999d"],
                     ["--notify-level", "D"]):
            with self.subTest(args=args), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as err:
                cls.main(args)
            self.assertEqual(err.exception.code, 2)

    def test_validation_errors(self) -> None:
        buf = io.StringIO()
        with redirect_stderr(buf):
            with self.assertRaises(SystemExit) as cm1:
                cls.main(["-n", "0"])
            self.assertEqual(cm1.exception.code, 2)

            with self.assertRaises(SystemExit) as cm2:
                cls.main(["-f", "--interval", "0"])
            self.assertEqual(cm2.exception.code, 2)

            with self.assertRaises(SystemExit) as cm3:
                cls.main(["--since", "2000", "--before", "1000"])
            self.assertEqual(cm3.exception.code, 2)

    def test_main_friendly_network_error(self) -> None:
        err_buf = io.StringIO()
        with mock.patch.object(
            cls.CLSClient, "fetch_batch", side_effect=cls.CLSError("连接超时")
        ), redirect_stderr(err_buf):
            code = cls.main(["-n", "5"])
        self.assertEqual(code, 1)
        self.assertIn("连接超时", err_buf.getvalue())

    def test_main_jsonl_output(self) -> None:
        out_buf = io.StringIO()
        sample = [_make_item(1, 1775140000, "A", "标题1"), _make_item(2, 1775139900, "B", "标题2")]
        with mock.patch.object(cls.CLSClient, "fetch_batch", return_value=sample), redirect_stdout(out_buf):
            code = cls.main(["-n", "2", "--jsonl"])
        self.assertEqual(code, 0)
        parsed = [json.loads(line) for line in out_buf.getvalue().strip().splitlines()]
        self.assertEqual([x["id"] for x in parsed], [1, 2])


if __name__ == "__main__":
    unittest.main()
