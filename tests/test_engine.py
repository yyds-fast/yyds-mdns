# -*- coding:utf-8 -*-

import asyncio
import os
import sys
import unittest
from unittest.mock import MagicMock, patch

from zeroconf import NonUniqueNameException

from yyds_mdns.core.engine import (
    AsyncMDNSEngine,
    MDNSEngine,
    print_banner,
    print_goodbye,
)
from yyds_mdns.core.exceptions import MDNSServiceConflictError
from yyds_mdns.core.service import MDNSServiceConfig


class TestMDNSEngine(unittest.TestCase):
    def test_sync_engine_real_loopback_lifecycle(self):
        cfg = MDNSServiceConfig(
            name="test-sync-engine",
            port=18080,
            ip="127.0.0.1",
        )
        engine = MDNSEngine(cfg, use_worker_lock=False, verbose=False)
        self.assertFalse(engine.is_registered)
        self.assertFalse(engine._atexit_registered)

        res = engine.start()
        self.assertTrue(res)
        self.assertTrue(engine.is_registered)
        self.assertTrue(engine._atexit_registered)

        # Second start is idempotent
        self.assertTrue(engine.start())

        engine.stop()
        self.assertFalse(engine.is_registered)
        self.assertFalse(engine._atexit_registered)

    def test_async_engine_real_loopback_lifecycle(self):
        async def run_async():
            cfg = MDNSServiceConfig(
                name="test-async-engine",
                port=18082,
                ip="127.0.0.1",
            )
            engine = AsyncMDNSEngine(cfg, use_worker_lock=False, verbose=False)
            self.assertFalse(engine.is_registered)

            res = await engine.start()
            self.assertTrue(res)
            self.assertTrue(engine.is_registered)
            self.assertTrue(engine._atexit_registered)

            await engine.stop()
            self.assertFalse(engine.is_registered)
            self.assertFalse(engine._atexit_registered)

        asyncio.run(run_async())

    def test_sync_engine_conflict_strict_vs_non_strict(self):
        cfg = MDNSServiceConfig(name="conflict-svc", port=18083, ip="127.0.0.1")
        mock_zc = MagicMock()
        mock_zc.register_service.side_effect = NonUniqueNameException()

        with patch("yyds_mdns.core.engine._create_zeroconf", return_value=mock_zc):
            strict_engine = MDNSEngine(
                cfg, use_worker_lock=False, verbose=False, strict=True
            )
            with self.assertRaises(MDNSServiceConflictError):
                strict_engine.start()
            self.assertFalse(strict_engine.is_registered)

            lenient_engine = MDNSEngine(
                cfg, use_worker_lock=False, verbose=False, strict=False
            )
            self.assertFalse(lenient_engine.start())
            self.assertFalse(lenient_engine.is_registered)

    def test_sync_engine_fork_safety_skips_parent_zeroconf_calls(self):
        cfg = MDNSServiceConfig(name="fork-svc", port=18084, ip="127.0.0.1")
        mock_zc = MagicMock()
        with patch("yyds_mdns.core.engine._create_zeroconf", return_value=mock_zc):
            engine = MDNSEngine(cfg, use_worker_lock=False, verbose=False)
            self.assertTrue(engine.start())

            # Simulate forked worker process where PID differs from _owner_pid
            with patch(
                "yyds_mdns.core.engine.os.getpid", return_value=os.getpid() + 50000
            ):
                self.assertFalse(engine.is_registered)
                engine.stop()
                mock_zc.unregister_service.assert_not_called()
                mock_zc.close.assert_not_called()

    def test_allow_name_change_syncs_server_and_standby_failover(self):
        cfg = MDNSServiceConfig(name="dup-api", port=18085, ip="127.0.0.1")
        mock_zc = MagicMock()

        def rename_on_register(info, allow_name_change=False):
            if allow_name_change:
                info.name = "dup-api-2._http._tcp.local."

        mock_zc.register_service.side_effect = rename_on_register
        with patch("yyds_mdns.core.engine._create_zeroconf", return_value=mock_zc):
            engine = MDNSEngine(
                cfg, use_worker_lock=False, verbose=False, allow_name_change=True
            )
            self.assertTrue(engine.start())
            self.assertEqual(cfg.name, "dup-api-2")
            self.assertEqual(cfg.url, "http://dup-api-2.local:18085")
            mock_zc.update_service.assert_called_once()
            engine.stop()

        # Test multi-worker standby failover via watch_interval
        async def run_failover():
            from yyds_mdns.core.lock import WorkerLock

            cfg_fo = MDNSServiceConfig(name="failover-api", port=18086, ip="127.0.0.1")
            primary_lock = WorkerLock(cfg_fo.service_name)
            self.assertTrue(primary_lock.acquire())

            mock_azc = MagicMock()

            async def _noop(*a, **k):
                return None

            mock_azc.async_register_service = MagicMock(side_effect=_noop)
            mock_azc.async_unregister_service = MagicMock(side_effect=_noop)
            mock_azc.async_close = MagicMock(side_effect=_noop)

            with patch(
                "yyds_mdns.core.engine._create_async_zeroconf", return_value=mock_azc
            ):
                standby = AsyncMDNSEngine(
                    cfg_fo,
                    use_worker_lock=True,
                    verbose=False,
                    watch_interval=0.05,
                )
                try:
                    # Initially blocked by primary_lock
                    self.assertFalse(await standby.start())
                    self.assertFalse(standby.is_registered)

                    # Primary worker exits -> standby automatically takes over!
                    primary_lock.release()
                    await asyncio.sleep(0.12)
                    self.assertTrue(standby.is_registered)
                finally:
                    primary_lock.release()
                    await standby.stop()

        asyncio.run(run_failover())

    def test_refresh_order_rollback_and_cancelled_error_cleanup(self):
        events = []
        old_zc = MagicMock()
        old_zc.close.side_effect = lambda: events.append("old_close")
        old_zc.unregister_service.side_effect = lambda i: events.append("old_unreg")

        new_zc = MagicMock()
        new_zc.register_service.side_effect = lambda i, **kw: events.append("new_reg")
        new_zc.close.side_effect = lambda: events.append("new_close")

        with patch("yyds_mdns.core.service.get_lan_ip", return_value="192.168.1.10"):
            cfg = MDNSServiceConfig(name="refresh-svc", port=18087)

        with patch(
            "yyds_mdns.core.engine._create_zeroconf", side_effect=[old_zc, new_zc]
        ):
            engine = MDNSEngine(cfg, use_worker_lock=False, verbose=False)
            self.assertTrue(engine.start())
            with patch(
                "yyds_mdns.core.service.get_lan_ip", return_value="192.168.1.22"
            ):
                self.assertTrue(engine.refresh())

            # old_close MUST happen before new_reg, and old_unreg MUST NOT fire after new_reg!
            self.assertEqual(events, ["old_close", "new_reg"])
            self.assertEqual(cfg.ip, "192.168.1.22")

            # Now test failed refresh rolls back config.ip and closes failed_zc
            failed_zc = MagicMock()
            failed_zc.register_service.side_effect = RuntimeError("bind error")
            with patch(
                "yyds_mdns.core.engine._create_zeroconf", return_value=failed_zc
            ), patch("yyds_mdns.core.service.get_lan_ip", return_value="192.168.1.33"):
                self.assertFalse(engine.refresh())
                failed_zc.close.assert_called_once()
                self.assertEqual(cfg.ip, "192.168.1.22")

        # Verify Python 3.8+ asyncio.CancelledError mid-probe cleans up AsyncZeroconf & WorkerLock
        async def run_cancel_test():
            from yyds_mdns.core.lock import WorkerLock

            cfg_c = MDNSServiceConfig(
                name="cancel-probe-svc", port=18088, ip="127.0.0.1"
            )
            mock_azc = MagicMock()
            closed = []

            async def hang_reg(*a, **kw):
                await asyncio.sleep(5.0)

            async def track_close():
                closed.append(True)

            mock_azc.async_register_service = MagicMock(side_effect=hang_reg)
            mock_azc.async_close = MagicMock(side_effect=track_close)

            with patch(
                "yyds_mdns.core.engine._create_async_zeroconf", return_value=mock_azc
            ):
                aeng = AsyncMDNSEngine(cfg_c, use_worker_lock=True, verbose=False)
                task = asyncio.create_task(aeng.start())
                await asyncio.sleep(0.03)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task

                # Both AsyncZeroconf and WorkerLock must have been released!
                self.assertEqual(closed, [True])
                probe_lock = WorkerLock(cfg_c.service_name)
                self.assertTrue(probe_lock.acquire())
                probe_lock.release()

        asyncio.run(run_cancel_test())

    def test_sync_apis_inside_running_asyncio_loop_and_manual_refresh_recovery(self):
        # 1. Real sync Zeroconf & Resolver inside an active asyncio loop (Jupyter / FastAPI sync-in-async)
        async def run_inside_loop():
            from yyds_mdns.core.resolver import MDNSResolver

            running_loop = asyncio.get_running_loop()
            cfg = MDNSServiceConfig(name="in-loop-sync-svc", port=18089, ip="127.0.0.1")
            with MDNSEngine(cfg, use_worker_lock=False, verbose=False) as eng:
                self.assertTrue(eng.is_registered)
                # Sync Zeroconf must run on its own dedicated thread loop, never hijacking running_loop
                self.assertIsNot(eng._zeroconf.loop, running_loop)
                # Calling sync resolve inside active event loop must NOT raise RuntimeError
                res = MDNSResolver.resolve(
                    "nonexistent-in-loop-probe",
                    timeout=0.15,
                    fallback_host_lookup=False,
                )
                self.assertIsNone(res)

        asyncio.run(run_inside_loop())

        # 2. Manual refresh() recovery after transient network error (watch_interval=0)
        with patch("yyds_mdns.core.service.get_lan_ip", return_value="192.168.1.10"):
            cfg_r = MDNSServiceConfig(name="manual-recover-svc", port=18090)

        zc_ok1 = MagicMock()
        zc_fail = MagicMock()
        zc_fail.register_service.side_effect = OSError("network unreachable")
        zc_ok2 = MagicMock()

        with patch(
            "yyds_mdns.core.engine._create_zeroconf",
            side_effect=[zc_ok1, zc_fail, zc_ok2],
        ):
            eng_r = MDNSEngine(cfg_r, use_worker_lock=True, verbose=False)
            try:
                self.assertTrue(eng_r.start())
                # First manual refresh fails transiently
                with patch(
                    "yyds_mdns.core.service.get_lan_ip", return_value="192.168.1.50"
                ):
                    self.assertFalse(eng_r.refresh())
                    self.assertFalse(eng_r.is_registered)

                    # Second manual refresh recovers registration!
                    self.assertTrue(eng_r.refresh())
                    self.assertTrue(eng_r.is_registered)
                    self.assertEqual(cfg_r.ip, "192.168.1.50")
            finally:
                eng_r.stop()

        # 3. Forked child must NOT skip WorkerLock due to inherited _lock_held=True
        from yyds_mdns.core.lock import WorkerLock

        cfg_fk = MDNSServiceConfig(name="fork-lock-check", port=18091, ip="127.0.0.1")
        parent_guard = WorkerLock(cfg_fk.service_name)
        self.assertTrue(parent_guard.acquire())
        try:
            with patch(
                "yyds_mdns.core.engine._create_zeroconf", return_value=MagicMock()
            ):
                child_eng = MDNSEngine(cfg_fk, use_worker_lock=True, verbose=False)
                # Simulate state inherited from parent PID
                child_eng._is_registered = True
                child_eng._lock_held = True
                child_eng._owner_pid = os.getpid() + 77777
                # Child calling start() must reset inherited _lock_held and respect parent_guard!
                self.assertFalse(child_eng.start())
        finally:
            parent_guard.release()

    def test_print_banner_and_goodbye_limited_encoding(self):
        class LimitedEncodingStream:
            encoding = "cp1252"

            def __init__(self):
                self.output = []

            def write(self, s):
                s.encode("cp1252")
                self.output.append(s)

            def flush(self):
                pass

            def isatty(self):
                return False

        orig_stdout = sys.stdout
        s = LimitedEncodingStream()
        sys.stdout = s
        try:
            print_banner("http://test.local:8000", "127.0.0.1")
            print_goodbye("http://test.local:8000")
        finally:
            sys.stdout = orig_stdout

        output_str = "".join(s.output)
        self.assertIn("http://test.local:8000/", output_str)
        self.assertIn("127.0.0.1", output_str)

    def test_async_refresh_recovery_no_deadlock_and_cancelled_cleanup(self):
        async def run_test():
            from yyds_mdns.core.lock import WorkerLock

            with patch(
                "yyds_mdns.core.service.get_lan_ip", return_value="192.168.1.10"
            ):
                cfg = MDNSServiceConfig(name="async-recover-svc", port=18101)

            def _make_ok_azc():
                azc = MagicMock()

                async def _noop(*a, **k):
                    return None

                azc.async_register_service = MagicMock(side_effect=_noop)
                azc.async_unregister_service = MagicMock(side_effect=_noop)
                azc.async_close = MagicMock(side_effect=_noop)
                return azc

            azc_ok1 = _make_ok_azc()
            azc_fail = _make_ok_azc()

            async def _fail_reg(*a, **k):
                raise OSError("temporary network down")

            azc_fail.async_register_service = MagicMock(side_effect=_fail_reg)
            azc_ok2 = _make_ok_azc()

            with patch(
                "yyds_mdns.core.engine._create_async_zeroconf",
                side_effect=[azc_ok1, azc_fail, azc_ok2],
            ):
                eng = AsyncMDNSEngine(cfg, use_worker_lock=True, verbose=False)
                try:
                    self.assertTrue(await eng.start())
                    with patch(
                        "yyds_mdns.core.service.get_lan_ip",
                        return_value="192.168.1.50",
                    ):
                        # First refresh fails transiently -> unregistered
                        self.assertFalse(
                            await asyncio.wait_for(eng.refresh(), timeout=1.0)
                        )
                        self.assertFalse(eng.is_registered)

                        # Second refresh MUST NOT deadlock on non-reentrant asyncio.Lock!
                        self.assertTrue(
                            await asyncio.wait_for(eng.refresh(), timeout=1.0)
                        )
                        self.assertTrue(eng.is_registered)
                        self.assertEqual(cfg.ip, "192.168.1.50")
                finally:
                    await eng.stop()

            # CancelledError during AsyncMDNSEngine.refresh() must release WorkerLock
            with patch(
                "yyds_mdns.core.service.get_lan_ip", return_value="192.168.1.10"
            ):
                cfg_c = MDNSServiceConfig(name="async-refresh-cancel", port=18102)

            azc_init = _make_ok_azc()
            azc_hang = _make_ok_azc()

            async def _hang_reg(*a, **k):
                await asyncio.sleep(5.0)

            azc_hang.async_register_service = MagicMock(side_effect=_hang_reg)

            with patch(
                "yyds_mdns.core.engine._create_async_zeroconf",
                side_effect=[azc_init, azc_hang],
            ):
                eng_c = AsyncMDNSEngine(cfg_c, use_worker_lock=True, verbose=False)
                self.assertTrue(await eng_c.start())
                with patch(
                    "yyds_mdns.core.service.get_lan_ip", return_value="192.168.1.88"
                ):
                    task = asyncio.create_task(eng_c.refresh())
                    await asyncio.sleep(0.03)
                    task.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await task

                probe = WorkerLock(cfg_c.service_name)
                self.assertTrue(probe.acquire())
                probe.release()

        asyncio.run(run_test())

    def test_real_loopback_allow_name_change_updates_server_registry(self):
        from zeroconf import DNSPointer, const
        from yyds_mdns.core.engine import _create_async_zeroconf, _create_zeroconf

        # 1. Sync engine real loopback conflict rename must re-index new server_key
        cfg = MDNSServiceConfig(name="rename-sync-loop", port=18104, ip="127.0.0.1")
        real_zc = _create_zeroconf("127.0.0.1")
        real_zc.cache.async_add_records(
            [
                DNSPointer(
                    "_http._tcp.local.",
                    const._TYPE_PTR,
                    const._CLASS_IN,
                    120,
                    "rename-sync-loop._http._tcp.local.",
                )
            ]
        )
        eng = MDNSEngine(
            cfg, use_worker_lock=False, verbose=False, allow_name_change=True
        )
        try:
            with patch("yyds_mdns.core.engine._create_zeroconf", return_value=real_zc):
                self.assertTrue(eng.start())
            self.assertEqual(cfg.name, "rename-sync-loop-2")
            self.assertEqual(cfg.server, "rename-sync-loop-2.local.")
            self.assertEqual(
                len(
                    real_zc.registry.async_get_infos_server("rename-sync-loop-2.local.")
                ),
                1,
            )
            self.assertEqual(
                len(real_zc.registry.async_get_infos_server("rename-sync-loop.local.")),
                0,
            )
        finally:
            eng.stop()

        # 2. Async engine real loopback conflict rename must also re-index new server_key
        async def run_async_rename():
            acfg = MDNSServiceConfig(
                name="rename-async-loop", port=18106, ip="127.0.0.1"
            )
            real_azc = _create_async_zeroconf("127.0.0.1")
            real_azc.zeroconf.cache.async_add_records(
                [
                    DNSPointer(
                        "_http._tcp.local.",
                        const._TYPE_PTR,
                        const._CLASS_IN,
                        120,
                        "rename-async-loop._http._tcp.local.",
                    )
                ]
            )
            aeng = AsyncMDNSEngine(
                acfg, use_worker_lock=False, verbose=False, allow_name_change=True
            )
            try:
                with patch(
                    "yyds_mdns.core.engine._create_async_zeroconf",
                    return_value=real_azc,
                ):
                    self.assertTrue(await aeng.start())
                self.assertEqual(acfg.name, "rename-async-loop-2")
                self.assertEqual(acfg.server, "rename-async-loop-2.local.")
                self.assertEqual(
                    len(
                        real_azc.zeroconf.registry.async_get_infos_server(
                            "rename-async-loop-2.local."
                        )
                    ),
                    1,
                )
                self.assertEqual(
                    len(
                        real_azc.zeroconf.registry.async_get_infos_server(
                            "rename-async-loop.local."
                        )
                    ),
                    0,
                )
            finally:
                await aeng.stop()

        asyncio.run(run_async_rename())

    def test_stop_prevents_zombie_watcher_resurrection_and_unlockless_refresh_recovery(
        self,
    ):
        import threading as _threading

        # 1. Sync engine stop() during an in-flight watcher tick must NOT spawn a zombie watcher
        cfg = MDNSServiceConfig(name="zombie-watch-sync", port=18131, ip="127.0.0.1")
        entered_reg = _threading.Event()
        release_reg = _threading.Event()
        reg_calls = 0

        def slow_zc(ip=None):
            nonlocal reg_calls
            zc = MagicMock()

            def _reg(info, **kw):
                nonlocal reg_calls
                reg_calls += 1
                if reg_calls == 1:
                    raise OSError("initial failure")
                entered_reg.set()
                release_reg.wait(timeout=2.0)

            zc.register_service.side_effect = _reg
            return zc

        with patch("yyds_mdns.core.engine._create_zeroconf", side_effect=slow_zc):
            eng = MDNSEngine(
                cfg,
                use_worker_lock=False,
                verbose=False,
                strict=False,
                watch_interval=0.02,
            )
            self.assertFalse(eng.start())
            self.assertTrue(entered_reg.wait(timeout=1.5))

            stopper = _threading.Thread(target=eng.stop)
            stopper.start()
            release_reg.set()
            stopper.join(timeout=2.0)

            self.assertFalse(eng.is_registered)
            self.assertIsNone(eng._watch_thread)
            self.assertTrue(eng._stopping)

        # 2. Manual refresh() recovery works when use_worker_lock=False (sync & async)
        with patch("yyds_mdns.core.service.get_lan_ip", return_value="192.168.1.10"):
            cfg_s = MDNSServiceConfig(name="unlockless-sync", port=18132)
        zc1 = MagicMock()
        zc_err = MagicMock()
        zc_err.register_service.side_effect = OSError("blip")
        zc2 = MagicMock()
        with patch(
            "yyds_mdns.core.engine._create_zeroconf", side_effect=[zc1, zc_err, zc2]
        ):
            eng_s = MDNSEngine(cfg_s, use_worker_lock=False, verbose=False)
            self.assertTrue(eng_s.start())
            with patch(
                "yyds_mdns.core.service.get_lan_ip", return_value="192.168.1.99"
            ):
                self.assertFalse(eng_s.refresh())
                self.assertFalse(eng_s.is_registered)
                self.assertTrue(eng_s.refresh())
                self.assertTrue(eng_s.is_registered)
                self.assertEqual(cfg_s.ip, "192.168.1.99")
            eng_s.stop()

        async def run_async_unlockless():
            with patch(
                "yyds_mdns.core.service.get_lan_ip", return_value="192.168.1.10"
            ):
                cfg_a = MDNSServiceConfig(name="unlockless-async", port=18133)

            def _mk_azc(fail=False):
                azc = MagicMock()

                async def _noop(*a, **k):
                    return None

                async def _boom(*a, **k):
                    raise OSError("blip")

                azc.async_register_service = MagicMock(
                    side_effect=_boom if fail else _noop
                )
                azc.async_unregister_service = MagicMock(side_effect=_noop)
                azc.async_close = MagicMock(side_effect=_noop)
                return azc

            with patch(
                "yyds_mdns.core.engine._create_async_zeroconf",
                side_effect=[_mk_azc(), _mk_azc(fail=True), _mk_azc()],
            ):
                eng_a = AsyncMDNSEngine(cfg_a, use_worker_lock=False, verbose=False)
                self.assertTrue(await eng_a.start())
                with patch(
                    "yyds_mdns.core.service.get_lan_ip", return_value="192.168.1.88"
                ):
                    self.assertFalse(await eng_a.refresh())
                    self.assertFalse(eng_a.is_registered)
                    self.assertTrue(await eng_a.refresh())
                    self.assertTrue(eng_a.is_registered)
                    self.assertEqual(cfg_a.ip, "192.168.1.88")
                await eng_a.stop()

        asyncio.run(run_async_unlockless())


if __name__ == "__main__":
    unittest.main()
