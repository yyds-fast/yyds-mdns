# -*- coding:utf-8 -*-

import asyncio
import inspect
import socket
import time
import unittest
from unittest.mock import MagicMock, patch

from zeroconf import DNSCache, ServiceInfo, Zeroconf

from yyds_mdns.core.exceptions import MDNSResolutionTimeoutError
from yyds_mdns.core.resolver import (
    AddressResolverIPv4,
    MDNSResolver,
    _DiscoveryListener,
    _build_full_service_name,
    _format_service_info,
)


def _make_service_info(
    name: str = "demo",
    stype: str = "_http._tcp.local.",
    ip: str = "192.168.1.20",
    port: int = 8080,
    props: dict = None,
) -> ServiceInfo:
    return ServiceInfo(
        type_=stype,
        name=f"{name}.{stype}",
        addresses=[socket.inet_aton(ip)] if ip else [],
        port=port,
        properties=props or {"ver": "1"},
        server=f"{name}.local.",
    )


class TestResolver(unittest.TestCase):
    def test_build_full_service_name(self):
        stype = "_http._tcp.local."
        self.assertEqual(
            _build_full_service_name("my-api", stype),
            ("my-api._http._tcp.local.", "my-api"),
        )
        self.assertEqual(
            _build_full_service_name("my-api.local", stype),
            ("my-api._http._tcp.local.", "my-api"),
        )
        # Already-qualified name from discover() should NOT double the service type
        self.assertEqual(
            _build_full_service_name("my-api._http._tcp.local.", stype),
            ("my-api._http._tcp.local.", "my-api"),
        )

    def test_format_service_info_empty_addresses_no_fake_localhost(self):
        info = _make_service_info(name="no-ip", ip="", port=8000)
        formatted = _format_service_info(info)
        self.assertIsNone(formatted["ip"])
        self.assertEqual(formatted["addresses"], [])
        self.assertEqual(formatted["url"], "http://no-ip.local:8000")

    def test_listener_dedup_and_goodbye_removal(self):
        listener = _DiscoveryListener()
        zc = MagicMock()
        listener.add_service(zc, "_http._tcp.local.", "a._http._tcp.local.")
        listener.add_service(zc, "_http._tcp.local.", "a._http._tcp.local.")
        listener.add_service(zc, "_http._tcp.local.", "b._http._tcp.local.")
        listener.remove_service(zc, "_http._tcp.local.", "a._http._tcp.local.")
        self.assertEqual(
            listener.snapshot(),
            [("_http._tcp.local.", "b._http._tcp.local.")],
        )

    def test_sync_resolve_and_timeout_exception(self):
        mock_zc = MagicMock()
        mock_zc.get_service_info.return_value = _make_service_info(
            name="my-api", ip="192.168.1.50", port=9000
        )
        with patch("yyds_mdns.core.resolver._create_zeroconf", return_value=mock_zc):
            res = MDNSResolver.resolve("my-api._http._tcp.local.", timeout=0.2)
            self.assertIsNotNone(res)
            self.assertEqual(res["ip"], "192.168.1.50")
            self.assertEqual(res["port"], 9000)
            self.assertEqual(res["url"], "http://my-api.local:9000")
            mock_zc.get_service_info.assert_called_once_with(
                "_http._tcp.local.", "my-api._http._tcp.local.", timeout=200
            )

        mock_zc_none = MagicMock()
        mock_zc_none.get_service_info.return_value = None
        with patch(
            "yyds_mdns.core.resolver._create_zeroconf", return_value=mock_zc_none
        ):
            self.assertIsNone(MDNSResolver.resolve("missing", timeout=0.1))
            with self.assertRaises(MDNSResolutionTimeoutError):
                MDNSResolver.resolve("missing", timeout=0.1, raise_on_timeout=True)

    def test_async_resolve_and_parallel_async_discover(self):
        async def run_test():
            mock_azc = MagicMock()
            mock_azc.zeroconf = MagicMock()

            async def fake_close():
                return None

            mock_azc.async_close = fake_close

            def fake_browser(zc, stype, listener):
                listener.add_service(zc, stype, "s1._http._tcp.local.")
                listener.add_service(zc, stype, "s2._http._tcp.local.")
                listener.add_service(zc, stype, "s3._http._tcp.local.")
                b = MagicMock()

                async def fake_cancel():
                    return None

                b.async_cancel = fake_cancel
                return b

            class FakeAsyncServiceInfo:
                def __init__(self, type_, name):
                    self.type = type_
                    self.name = name
                    self.server = f"{name.split('.')[0]}.local."
                    self.port = 8080
                    self.properties = {b"k": b"v"}

                def load_from_cache(self, zc):
                    return False

                def parsed_addresses(self, version=None):
                    return ["192.168.1.10"]

                async def async_request(self, zc, timeout=1000):
                    await asyncio.sleep(0.08)
                    return True

            with patch(
                "yyds_mdns.core.resolver._create_async_zeroconf",
                return_value=mock_azc,
            ), patch(
                "yyds_mdns.core.resolver.AsyncServiceBrowser",
                side_effect=fake_browser,
            ), patch(
                "yyds_mdns.core.resolver.AsyncServiceInfo",
                FakeAsyncServiceInfo,
            ):
                t0 = time.monotonic()
                services = await MDNSResolver.async_discover(timeout=0.05)
                elapsed = time.monotonic() - t0
                self.assertEqual(len(services), 3)
                # Parallel resolution: ~0.05 + 0.08 = ~0.13s, well below serial 0.05 + 3*0.08 = 0.29s
                self.assertLess(elapsed, 0.24)

                single = await MDNSResolver.async_resolve("s1", timeout=0.1)
                self.assertIsNotNone(single)
                self.assertEqual(single["ip"], "192.168.1.10")

        asyncio.run(run_test())

    def test_resolver_context_manager_reuses_zeroconf_instance(self):
        mock_zc = MagicMock()
        mock_zc.get_service_info.return_value = _make_service_info(
            name="cached-api", ip="192.168.1.77", port=8000
        )
        with patch(
            "yyds_mdns.core.resolver._create_zeroconf", return_value=mock_zc
        ) as mock_factory:
            with MDNSResolver() as resolver:
                r1 = resolver.resolve("cached-api", timeout=0.2)
                r2 = resolver.resolve("cached-api", timeout=0.2)
                self.assertEqual(r1["ip"], "192.168.1.77")
                self.assertEqual(r2["ip"], "192.168.1.77")
                # Must instantiate Zeroconf only ONCE across multiple calls!
                mock_factory.assert_called_once()
                mock_zc.close.assert_not_called()
            mock_zc.close.assert_called_once()

        # Calling instance WITHOUT `with` must still close temporary Zeroconf (no leak!)
        standalone_zc = MagicMock()
        standalone_zc.get_service_info.return_value = None
        with patch(
            "yyds_mdns.core.resolver._create_zeroconf", return_value=standalone_zc
        ):
            r = MDNSResolver()
            self.assertIsNone(r.resolve("missing", timeout=0.1))
            standalone_zc.close.assert_called_once()

        # Invalid timeout values (negative, NaN, Inf, bool) must raise ValueError
        for bad_timeout in (-1.0, float("inf"), float("nan"), True):
            with self.assertRaises(ValueError):
                MDNSResolver.resolve("x", timeout=bad_timeout)  # type: ignore[arg-type]

    def test_resolve_accepts_full_url_and_host_port(self):
        mock_zc = MagicMock()
        mock_zc.get_service_info.return_value = _make_service_info(
            name="secure-api",
            stype="_https._tcp.local.",
            ip="192.168.1.99",
            port=8443,
        )
        with patch("yyds_mdns.core.resolver._create_zeroconf", return_value=mock_zc):
            res = MDNSResolver.resolve(
                "https://secure-api.local:8443/v1/health", timeout=0.2
            )
            self.assertIsNotNone(res)
            self.assertEqual(res["url"], "https://secure-api.local:8443")
            mock_zc.get_service_info.assert_called_once_with(
                "_https._tcp.local.", "secure-api._https._tcp.local.", timeout=200
            )

        # Simulate Python 3.8 zeroconf <= 0.132.x where AddressResolverIPv4 is None
        with patch("yyds_mdns.core.resolver.AddressResolverIPv4", None), patch(
            "yyds_mdns.core.resolver._create_zeroconf", return_value=mock_zc
        ):
            res_py38 = MDNSResolver.resolve(
                "secure-api", service_type="https", timeout=0.2
            )
            self.assertIsNotNone(res_py38)
            self.assertEqual(res_py38["port"], 8443)

    def test_dual_method_preserves_signature_and_doc(self):
        resolver = MDNSResolver()
        for method_name in ("resolve", "discover", "async_resolve", "async_discover"):
            cls_method = getattr(MDNSResolver, method_name)
            inst_method = getattr(resolver, method_name)
            self.assertTrue(cls_method.__doc__)
            self.assertTrue(inst_method.__doc__)
            cls_params = list(inspect.signature(cls_method).parameters.keys())
            inst_params = list(inspect.signature(inst_method).parameters.keys())
            self.assertIn("timeout", cls_params)
            self.assertEqual(cls_params, inst_params)

    def test_resolve_early_stop_speed_and_chinese_host_fallback(self):
        from yyds_mdns.core.engine import MDNSEngine
        from yyds_mdns.core.service import MDNSServiceConfig, encode_mdns_hostname

        # 1. Resolving service with spaces must return immediately once DNS-SD resolves
        # instead of waiting full timeout on nonexistent host fallback
        cfg_space = MDNSServiceConfig(name="My Cool App", port=18110, ip="127.0.0.1")
        with MDNSEngine(cfg_space, use_worker_lock=False, verbose=False):
            t0 = time.monotonic()
            res = MDNSResolver.resolve("My Cool App", timeout=2.0)
            elapsed = time.monotonic() - t0
            self.assertIsNotNone(res)
            self.assertEqual(res["port"], 18110)
            self.assertLess(elapsed, 0.9)

        # 2. Chinese hostname encodes to IDNA Punycode for pure A-record host fallback
        encoded = encode_mdns_hostname("客厅音箱")
        self.assertEqual(encoded, f"{'客厅音箱'.encode('idna').decode('ascii')}.local.")

        # Mocked AddressResolverIPv4 check (works on Python 3.8..3.13)
        captured_servers = []

        class FakeAddrResolver:
            def __init__(self, server):
                captured_servers.append(server)
                self.server = server

            def load_from_cache(self, zc):
                return False

            def request(self, zc, timeout=1000):
                return True

            def parsed_addresses(self, version=None):
                return ["192.168.1.66"]

        mock_zc = MagicMock(spec=Zeroconf)
        mock_zc.loop = None
        mock_zc.cache = DNSCache()
        mock_zc.get_service_info.return_value = None
        with patch(
            "yyds_mdns.core.resolver._create_zeroconf", return_value=mock_zc
        ), patch("yyds_mdns.core.resolver.AddressResolverIPv4", FakeAddrResolver):
            res_cn = MDNSResolver.resolve(
                "客厅音箱.local",
                service_type="_nonexistent._tcp.local.",
                timeout=0.3,
            )
            self.assertIsNotNone(res_cn)
            self.assertEqual(res_cn["ip"], "192.168.1.66")
            self.assertEqual(captured_servers, [encoded])

        # Real loopback Chinese pure host fallback (when zeroconf has AddressResolverIPv4)
        if AddressResolverIPv4 is not None:
            cfg_cn = MDNSServiceConfig(name="客厅音箱", port=18111, ip="127.0.0.1")
            with MDNSEngine(cfg_cn, use_worker_lock=False, verbose=False):
                res_real_cn = MDNSResolver.resolve(
                    "客厅音箱.local",
                    service_type="_nonexistent._tcp.local.",
                    timeout=1.5,
                )
                self.assertIsNotNone(res_real_cn)
                self.assertEqual(res_real_cn["ip"], "127.0.0.1")

    def test_reentrant_context_manager_and_browser_error_no_leak(self):
        # Nested sync context manager must keep Zeroconf alive until outer exit
        mock_zc = MagicMock()
        with patch(
            "yyds_mdns.core.resolver._create_zeroconf", return_value=mock_zc
        ) as mock_factory:
            with MDNSResolver() as r:
                with r:
                    mock_zc.close.assert_not_called()
                mock_zc.close.assert_not_called()
            mock_factory.assert_called_once()
            mock_zc.close.assert_called_once()

        # Nested async context manager must keep AsyncZeroconf alive until outer exit
        async def run_nested_async():
            mock_azc = MagicMock()
            close_calls = []

            async def _close():
                close_calls.append(1)

            mock_azc.async_close = _close
            with patch(
                "yyds_mdns.core.resolver._create_async_zeroconf",
                return_value=mock_azc,
            ):
                async with MDNSResolver() as r:
                    async with r:
                        self.assertEqual(close_calls, [])
                    self.assertEqual(close_calls, [])
                self.assertEqual(close_calls, [1])

        asyncio.run(run_nested_async())

        # ServiceBrowser constructor exception must still close temporary Zeroconf
        leak_zc = MagicMock()
        with patch(
            "yyds_mdns.core.resolver._create_zeroconf", return_value=leak_zc
        ), patch(
            "yyds_mdns.core.resolver.ServiceBrowser",
            side_effect=RuntimeError("browser boom"),
        ):
            with self.assertRaises(RuntimeError):
                MDNSResolver.discover(timeout=0.1)
            leak_zc.close.assert_called_once()

    def test_malformed_record_isolation_overlong_name_and_punycode_url_resolve(self):
        from yyds_mdns.core.exceptions import YYDSMDNSError

        # 1. Overlong name fails fast with YYDSMDNSError BEFORE allocating Zeroconf
        with patch("yyds_mdns.core.resolver._create_zeroconf") as mock_factory:
            with self.assertRaises(YYDSMDNSError):
                MDNSResolver.resolve("a" * 70, timeout=0.1)
            mock_factory.assert_not_called()

        # 2. One malformed LAN service record must NOT crash discover() or async_discover()
        good_info = _make_service_info(name="good-svc", ip="192.168.1.44", port=8080)
        mock_zc = MagicMock()

        def fake_browser(zc, stype, listener):
            listener.add_service(zc, stype, "a" * 70 + "._http._tcp.local.")
            listener.add_service(zc, stype, "good-svc._http._tcp.local.")
            return MagicMock()

        def fake_get_info(t, n, timeout=1000):
            if n == "good-svc._http._tcp.local.":
                return good_info
            raise RuntimeError("bad record")

        mock_zc.get_service_info.side_effect = fake_get_info
        with patch(
            "yyds_mdns.core.resolver._create_zeroconf", return_value=mock_zc
        ), patch("yyds_mdns.core.resolver.ServiceBrowser", side_effect=fake_browser):
            found = MDNSResolver.discover(timeout=0.01)
            self.assertEqual(len(found), 1)
            self.assertEqual(found[0]["ip"], "192.168.1.44")

        # 3. Resolving Chinese service via its Punycode URL (e.g. from config.url) works!
        if AddressResolverIPv4 is not None:
            from yyds_mdns.core.engine import MDNSEngine
            from yyds_mdns.core.service import MDNSServiceConfig

            cfg_cn = MDNSServiceConfig(name="客厅音箱", port=18130, ip="127.0.0.1")
            with MDNSEngine(cfg_cn, use_worker_lock=False, verbose=False):
                res = MDNSResolver.resolve(cfg_cn.url, timeout=1.5)
                self.assertIsNotNone(res)
                self.assertEqual(res["ip"], "127.0.0.1")


if __name__ == "__main__":
    unittest.main()
