"""单应用形态自动补数（auto_refresh）门控回归测试（v2.8.2，完全离线）。

核心断言只有一条，但很关键：**auto_refresh 被 import 时不得改变进程时区**。

为什么重要：auto_refresh 里有一段「把进程时区固定成 Asia/Shanghai」的逻辑
（沙箱可能是 UTC，而 fetcher.fetch_and_save 用 `datetime.date.today()`，
北京 06:00 时 UTC 还是前一天 → 当天数据被写成前一天并覆盖历史行）。
但 `national_team/app.py` 是**无条件** `import auto_refresh` 的（再判断
enabled()），若时区在 import 期就被改掉，那么直接跑 app.py 的三种原部署
（Windows 本地 / Linux 本地 / Linux VPS）进程时区也会被悄悄改掉——
违反「三种原部署方式不受牵连」的铁律。

所以时区修正必须**只在真正启用（NT_AUTO_REFRESH=1）时才生效**。
本测试把这条钉死。
"""
import importlib
import os
import sys
import time
import unittest
import unittest.mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # national_team/
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import auto_refresh  # noqa: E402


class TestAutoRefreshGating(unittest.TestCase):

    def setUp(self):
        self._saved_tz = os.environ.get("TZ")
        self._saved_flag = os.environ.get("NT_AUTO_REFRESH")

    def tearDown(self):
        if self._saved_tz is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = self._saved_tz
        if self._saved_flag is None:
            os.environ.pop("NT_AUTO_REFRESH", None)
        else:
            os.environ["NT_AUTO_REFRESH"] = self._saved_flag
        auto_refresh._TZ_FIXED = False

    def test_enabled_default_is_false(self):
        """默认关闭 → 三种原部署方式行为完全不变。"""
        os.environ.pop("NT_AUTO_REFRESH", None)
        self.assertFalse(auto_refresh.enabled())

    def test_enabled_truthy_values(self):
        for v in ("1", "true", "TRUE", "yes", "on", " On "):
            os.environ["NT_AUTO_REFRESH"] = v
            self.assertTrue(auto_refresh.enabled(), "应视为启用：%r" % v)

    def test_enabled_falsy_values(self):
        for v in ("0", "", "false", "no", "off", "maybe"):
            os.environ["NT_AUTO_REFRESH"] = v
            self.assertFalse(auto_refresh.enabled(), "应视为禁用：%r" % v)

    def test_import_does_not_change_process_timezone(self):
        """⚠️ 铁律：import auto_refresh 不得动进程时区。

        做法：往 time 模块注入一个假的 tzset（Windows 原生没有 time.tzset），
        reload 一次 auto_refresh，看有没有人调过它 / 有没有写 TZ 变量。
        """
        calls = []
        orig_tzset = getattr(time, "tzset", None)
        time.tzset = lambda: calls.append("tzset")
        os.environ.pop("TZ", None)
        try:
            importlib.reload(auto_refresh)
            self.assertEqual(calls, [], "import 阶段调用了 tzset")
            self.assertIsNone(os.environ.get("TZ"),
                              "import 阶段不应写入 TZ 环境变量")
        finally:
            if orig_tzset is None:
                try:
                    del time.tzset
                except AttributeError:
                    pass
            else:
                time.tzset = orig_tzset

    def test_tz_fix_only_applies_when_explicitly_called(self):
        """显式调用后：TZ 变量被写成 Asia/Shanghai，且 tzset 被调用一次。

        ⚠️ 不断言「时区名变了」——Windows 没有 time.tzset、TZ 变量不生效，
        断言时区名会变成恒真/恒假的哑弹。这里只钉函数契约。
        """
        calls = []
        orig_tzset = getattr(time, "tzset", None)
        time.tzset = lambda: calls.append("tzset")
        os.environ.pop("TZ", None)
        try:
            auto_refresh._ensure_shanghai_tz()
            self.assertEqual(os.environ.get("TZ"), "Asia/Shanghai")
            self.assertEqual(len(calls), 1, "应调用一次 tzset")
        finally:
            if orig_tzset is None:
                try:
                    del time.tzset
                except AttributeError:
                    pass
            else:
                time.tzset = orig_tzset

    def test_tz_fix_is_idempotent(self):
        calls = []
        orig_tzset = getattr(time, "tzset", None)
        time.tzset = lambda: calls.append("tzset")
        try:
            auto_refresh._ensure_shanghai_tz()
            auto_refresh._ensure_shanghai_tz()
            self.assertEqual(len(calls), 1, "重复调用不应重复 tzset")
        finally:
            if orig_tzset is None:
                try:
                    del time.tzset
                except AttributeError:
                    pass
            else:
                time.tzset = orig_tzset

    def test_recent_trading_days_are_sorted_and_unique(self):
        days = auto_refresh._recent_trading_days(5)
        self.assertEqual(days, sorted(days))
        self.assertEqual(len(days), len(set(days)))
        self.assertTrue(all(len(d) == 10 for d in days))

    def test_seed_restore_failure_does_not_raise(self):
        """种子文件缺失时只记日志，绝不抛错阻断启动。

        ⚠️ 用 mock 隔离真实库——绝不能拿仓库里的 data.db 当试验田。
        """
        import staticsite

        class _Boom(Exception):
            pass

        orig = staticsite.restore_missing_from_days_file
        staticsite.restore_missing_from_days_file = lambda *a, **k: (_ for _ in ()).throw(_Boom("模拟种子损坏"))
        try:
            self.assertIsNone(auto_refresh._restore_seed())   # 吞掉异常、返回 None
        finally:
            staticsite.restore_missing_from_days_file = orig

    def test_start_spawns_dedicated_dd_seed_thread(self):
        """start() 必须起一个独立线程先恢复 dd 种子，不等 bootstrap 联网步骤。

        回归：种子恢复曾排在 bootstrap 最后一步，联网补数卡住时服务端 /dd
        一直空库。这里 mock 掉三个线程目标，断言 start 调用顺序与线程数。
        """
        import threading
        from unittest import mock

        created = []

        class _FakeThread:
            def __init__(self, target, *a, **k):
                self.target = target

            def start(self):
                created.append(getattr(self.target, "__name__", "loop"))

        # mock 掉线程让目标体不真正执行；_seed_dd 里 import drawdown.seed，
        # 但线程被替换后不会运行，故不触碰真实库。
        with mock.patch.object(threading, "Thread", _FakeThread), \
             mock.patch.object(auto_refresh, "bootstrap"), \
             mock.patch.object(auto_refresh, "loop"):
            threads = auto_refresh.start()

        self.assertEqual(len(threads), 3, "应有 seed + bootstrap + loop 三个线程")
        self.assertEqual(created[0], "_seed_dd", "必须先起 dd 种子恢复线程")
        self.assertIn("_boot", created)
        self.assertIn("loop", created)


class TestStaleGuard(unittest.TestCase):
    """沙箱休眠后数据落后时，必须自动追平，不能被「天数够多」守卫挡住。

    回归：2026-12-27 WorkBuddy 线上库停在 12-01（缺 20+ 交易日），
    但 bootstrap 里「二级明细已有 122 天 / 份额已有 368 天」直接跳过回补，
    周日又抓不到当日行情 → 页面长期停在旧日期。
    """

    def setUp(self):
        self._patch = unittest.mock.patch.object(
            auto_refresh, "_recent_trading_days", return_value=["2026-12-25"])
        self._patch.start()

    def tearDown(self):
        self._patch.stop()

    def test_stale_by_latest_date(self):
        self.assertTrue(auto_refresh._stale([]))
        self.assertTrue(auto_refresh._stale(["2026-12-01"]))
        self.assertTrue(auto_refresh._stale(["2026-12-21"]))   # 落后 4 天
        self.assertFalse(auto_refresh._stale(["2026-12-23"]))  # 落后 2 天，容差内
        self.assertFalse(auto_refresh._stale(["2026-12-25"]))

    def test_secondary_backfill_runs_when_days_enough_but_stale(self):
        from unittest import mock
        dates = ["2026-06-%02d" % d for d in range(1, 29)] + ["2026-12-01"]
        with mock.patch.object(auto_refresh.db, "get_dates", return_value=dates), \
             mock.patch.object(auto_refresh.fetcher, "backfill_range",
                               return_value={"days": 2, "rows": 34, "no_flow": []}) as bf:
            n = auto_refresh._backfill_secondary()
        self.assertEqual(n, 34)
        bf.assert_called_once()

    def test_secondary_backfill_skipped_when_fresh(self):
        from unittest import mock
        with mock.patch.object(auto_refresh.db, "get_dates",
                               return_value=["2026-12-25"] * 120), \
             mock.patch.object(auto_refresh.fetcher, "backfill_range") as bf:
            self.assertEqual(auto_refresh._backfill_secondary(), 0)
        bf.assert_not_called()

    def test_shares_sync_runs_when_days_enough_but_stale(self):
        from unittest import mock
        sdates = ["2026-06-%02d" % d for d in range(1, 29)] + ["2026-12-01"]
        with mock.patch.object(auto_refresh.db, "get_share_dates", return_value=sdates), \
             mock.patch.object(auto_refresh.fetcher, "sync_shares",
                               return_value=(20, 14, 280)) as sf:
            n = auto_refresh._sync_shares()
        self.assertEqual(n, 20)
        sf.assert_called_once()

    def test_shares_sync_skipped_when_fresh(self):
        from unittest import mock
        with mock.patch.object(auto_refresh.db, "get_share_dates",
                               return_value=["2026-12-25"] * 368), \
             mock.patch.object(auto_refresh.fetcher, "sync_shares") as sf:
            self.assertEqual(auto_refresh._sync_shares(), 368)
        sf.assert_not_called()


class TestRemoteSnapshotRestore(unittest.TestCase):
    """方案 C：唤醒时从在线公开快照按日期补缺，不覆盖库内已有真实值。"""

    def setUp(self):
        self._saved_url = os.environ.get("NT_REMOTE_SNAPSHOT_URL")
        os.environ.pop("NT_REMOTE_SNAPSHOT_URL", None)

    def tearDown(self):
        if self._saved_url is None:
            os.environ.pop("NT_REMOTE_SNAPSHOT_URL", None)
        else:
            os.environ["NT_REMOTE_SNAPSHOT_URL"] = self._saved_url

    def test_restore_when_remote_newer(self):
        from unittest import mock
        import types
        fake = types.SimpleNamespace(
            restore_missing_from_days_file=mock.Mock(
                return_value={"days": 12, "shares": 12, "news": 5, "ticks": 3}))
        snap = {"latest_date": "2026-12-26"}
        with mock.patch.object(auto_refresh.fetcher, "_get_snapshot",
                               return_value=snap) as gs, \
             mock.patch.object(auto_refresh.db, "get_dates",
                               return_value=["2026-12-01"] * 100), \
             mock.patch.dict(sys.modules, {"staticsite": fake}):
            res = auto_refresh._restore_remote_snapshot()
        self.assertEqual(res["days"], 12)
        gs.assert_called_once_with(auto_refresh.fetcher.NT_NEWS_FALLBACK_URL)
        _, kw = fake.restore_missing_from_days_file.call_args
        self.assertIn("days_file", kw)
        self.assertFalse(os.path.exists(kw["days_file"]))  # 临时文件已清理
        self.assertIn("2026-12-26", auto_refresh.STATE["last_remote"])

    def test_skip_when_remote_not_newer(self):
        from unittest import mock
        import types
        fake = types.SimpleNamespace(
            restore_missing_from_days_file=mock.Mock())
        snap = {"latest_date": "2026-12-25"}
        with mock.patch.object(auto_refresh.fetcher, "_get_snapshot",
                               return_value=snap), \
             mock.patch.object(auto_refresh.db, "get_dates",
                               return_value=["2026-12-25"] * 100), \
             mock.patch.dict(sys.modules, {"staticsite": fake}):
            self.assertIsNone(auto_refresh._restore_remote_snapshot())
        fake.restore_missing_from_days_file.assert_not_called()
        self.assertIn("2026-12-25", auto_refresh.STATE["last_remote"])

    def test_network_error_is_silent(self):
        from unittest import mock
        with mock.patch.object(auto_refresh.fetcher, "_get_snapshot",
                               side_effect=RuntimeError("offline")):
            self.assertIsNone(auto_refresh._restore_remote_snapshot())


if __name__ == "__main__":
    unittest.main()
