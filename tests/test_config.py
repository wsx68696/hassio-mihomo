import importlib.util
from contextlib import nullcontext, redirect_stdout
from io import BytesIO, StringIO
import ipaddress
import json
import os
from pathlib import Path
import sys
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from types import SimpleNamespace
from urllib.error import HTTPError

ADDON = Path(__file__).resolve().parents[1] / "mihomo"
sys.path.insert(0, str(ADDON))
from config import PRIVATE_ROUTES, load_profile, make_config, trusted_ingress
from policies import clear_legacy_validation_logs
from run import Controller, RELOAD


class ConfigurationTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.data = Path(self.temporary.name)
        self.options = json.loads((ADDON / "config.json").read_text(encoding="utf-8"))["options"]
        RELOAD.clear()

    def tearDown(self):
        self.temporary.cleanup()

    def test_startup_imports_own_modules_with_isolated_python_paths(self):
        script = "import runpy; runpy.run_path(" + repr(str(ADDON / "run.py")) + ",run_name='verify_imports')"
        subprocess.run([sys.executable, "-I", "-c", script], check=True, capture_output=True)

    def test_local_discovery_docker_dns_and_ipv6_stay_direct(self):
        networks = [ipaddress.ip_network(value) for value in PRIVATE_ROUTES]
        for address in ["192.168.1.1", "172.30.32.3", "172.30.232.1", "10.0.0.20", "224.0.0.251",
                        "239.255.255.250", "127.0.0.53", "100.64.1.2", "fe80::1", "fd12::3", "fec0::3", "ff02::fb"]:
            peer = ipaddress.ip_address(address)
            self.assertTrue(any(peer.version == network.version and peer in network for network in networks), address)
        public = ipaddress.ip_address("198.51.100.3")
        self.assertFalse(any(public.version == network.version and public in network for network in networks))
        config = make_config(load_profile(self.data, self.options), "test", self.data)
        self.assertTrue(config["ipv6"])
        self.assertTrue(config["dns"]["ipv6"])
        self.assertEqual(config["tun"]["dns-mode"], "disabled")
        self.assertFalse(config["tun"]["strict-route"])

    def test_missing_nodes_never_enable_tun(self):
        self.options["subscription_url"] = "https://example.invalid/subscription"
        profile = load_profile(self.data, self.options)
        config = make_config(profile, "test", self.data, start_tun=True)
        self.assertFalse(config["tun"]["enable"])
        self.assertNotIn("proxy-providers", config)
        self.assertEqual(config["proxy-groups"][0]["proxies"], ["DIRECT"])

    def test_cached_nodes_and_settings_survive_restart(self):
        (self.data / "nodes.yaml").write_text('{"proxies": [{"name": "node", "type": "socks5", "server": "127.0.0.1", "port": 1080}]}')
        controller = Controller(self.data, self.options)
        secret = controller.secret
        controller.save_runtime({"mode": "global", "tun": {"enable": False}}, True)
        restarted = Controller(self.data, self.options)
        self.assertEqual(secret, restarted.secret)
        self.assertEqual(restarted.profile["mode"], "global")
        self.assertFalse(restarted.profile["tun_enable"])
        config = make_config(restarted.profile, restarted.secret, self.data)
        self.assertEqual(config["proxy-providers"]["subscription"]["type"], "file")
        self.assertEqual(config["mixed-port"], 17890)
        self.assertEqual(config["bind-address"], "127.0.0.1")

    def test_bad_replacement_preserves_working_nodes(self):
        old = b'{"proxies": [{"name":"working"}]}'
        (self.data / "nodes.yaml").write_bytes(old)
        controller = Controller(self.data, self.options)
        with patch("run.subprocess.run", return_value=SimpleNamespace(returncode=1)):
            with self.assertRaises(ValueError):
                controller.upload_nodes(b'{"proxies":[{"name":"invalid","type":"not-a-real-proxy"}]}')
        self.assertEqual((self.data / "nodes.yaml").read_bytes(), old)
        self.assertFalse(list(self.data.glob("incoming-*")))

    def test_subscription_change_cannot_commit_previous_download(self):
        old = b'{"proxies":[{"name":"old","type":"socks5","server":"127.0.0.1","port":1080}]}'
        (self.data / "nodes.yaml").write_bytes(old)
        controller = Controller(self.data, self.options)
        controller.update({"subscription_url": "https://new.invalid/subscription"})
        with patch("run.subprocess.run", return_value=SimpleNamespace(returncode=0)):
            with self.assertRaises(ValueError):
                controller.upload_nodes(b'{"proxies":[{"name":"stale","type":"socks5","server":"127.0.0.1","port":1080}]}', clear_subscription=False,
                                        expected_url="https://old.invalid/subscription")
        self.assertEqual((self.data / "nodes.yaml").read_bytes(), old)

    def test_subscription_reports_failed_download_and_validation_without_exposing_values(self):
        old = b'{"proxies":[{"name":"working","type":"socks5","server":"127.0.0.1","port":1080}]}'
        (self.data / "nodes.yaml").write_bytes(old)
        controller = Controller(self.data, self.options)
        token = "test-subscription-token"
        url = f"https://example.invalid/subscription?token={token}"
        controller.update({"subscription_url": url})
        with (
            patch.object(controller, "configured_proxy", return_value=nullcontext("http://127.0.0.1:17890")),
            patch("downloads.opener_for") as opener_for,
        ):
            opener_for.return_value.open.side_effect = [
                HTTPError(url, 403, token, None, None),
                BytesIO(json.dumps(token).encode()),
            ]
            with self.assertRaises(ValueError) as caught:
                controller.refresh_subscription(url, "auto")
        message = str(caught.exception)
        self.assertIn("proxy（HTTP 403）", message)
        self.assertIn("direct 校验或应用配置失败", message)
        self.assertIn("Clash/Mihomo YAML 或 JSON 对象", message)
        self.assertNotIn(token, message)
        self.assertEqual((self.data / "nodes.yaml").read_bytes(), old)

    def test_subscription_reports_when_download_proxy_cannot_start(self):
        controller = Controller(self.data, self.options)
        with patch.object(controller, "api", return_value={"proxies": {}}):
            with self.assertRaisesRegex(ValueError, "proxy 启动下载代理失败（没有已配置的代理节点"):
                controller.refresh_subscription("https://example.invalid/subscription", "proxy")

    def test_legacy_debug_setting_is_discarded_without_printing_the_subscription(self):
        profile = self.data / "profile.json"
        profile.write_text('{"subscription_debug": true}', encoding="utf-8")
        controller = Controller(self.data, {**self.options, "subscription_debug": True})
        self.assertNotIn("subscription_debug", json.loads(profile.read_text(encoding="utf-8")))
        url = "https://example.invalid/subscription"
        body = b'\n"fixture-subscription-content"\n\n'
        controller.update({"subscription_url": url, "subscription_debug": True})
        self.assertNotIn("subscription_debug", controller.snapshot())
        output = StringIO()
        with redirect_stdout(output), patch("run.fetch", return_value=(body, "direct")):
            with self.assertRaises(ValueError):
                controller.refresh_subscription(url, "direct")
        self.assertEqual(output.getvalue(), "")

    def test_app_console_is_quiet_during_normal_startup(self):
        blocked_data = self.data / "data-file"
        blocked_data.touch()
        command = [sys.executable, "-B", str(ADDON / "run.py")]
        env = {**os.environ, "MIHOMO_DATA": str(blocked_data)}
        env.pop("MIHOMO_DIAGNOSTICS", None)
        normal = subprocess.run(command, env=env, capture_output=True)
        self.assertEqual((normal.returncode, normal.stdout, normal.stderr), (1, b"", b""))
        diagnostic = subprocess.run(command, env={**env, "MIHOMO_DIAGNOSTICS": "1"}, capture_output=True)
        self.assertEqual(diagnostic.returncode, 1)
        self.assertIn(b"Mihomo app:", diagnostic.stderr)

    def test_legacy_validation_cleanup_removes_only_generated_log_files(self):
        home = self.data / "validation-ab12cd34"
        home.mkdir()
        config = home / "config.json"
        config.write_text("{}", encoding="utf-8")
        logs = [self.data / "validation-errors.log", home / "startup.log", home / "provider-status.json"]
        foreign = self.data / "validation-ef56gh78"
        foreign.mkdir()
        foreign_log = foreign / "startup.log"
        for path in [*logs, foreign_log]:
            path.write_text("fixture log", encoding="utf-8")
        clear_legacy_validation_logs(self.data)
        self.assertFalse(any(path.exists() for path in logs))
        self.assertTrue(config.is_file())
        self.assertTrue(foreign_log.is_file())

    def test_subscription_negotiates_clash_format_and_honors_provider_user_agent(self):
        nodes = {"proxies": [{"name": "working", "type": "socks5", "server": "127.0.0.1", "port": 1080}]}
        (self.data / "nodes.yaml").write_text(json.dumps(nodes), encoding="utf-8")
        controller = Controller(self.data, self.options)
        controller.updates.bundled["mihomo"] = "v1.19.34"
        subscription_url = "https://example.invalid/subscription"
        provider_url = "https://example.invalid/provider"
        custom_url = "https://example.invalid/custom-provider"
        controller.update({"subscription_url": subscription_url, "subscription_download": "proxy"})
        policy = {
            "proxy-providers": {
                "negotiated": {"type": "http", "url": provider_url},
                "custom": {"type": "http", "url": custom_url, "header": {"user-agent": "custom-client"}},
            },
            "rules": ["MATCH,DIRECT"],
        }
        native_agent = "clash.meta/v1.19.34"
        feeds = {
            subscription_url: (native_agent, policy),
            provider_url: (native_agent, nodes),
            custom_url: ("custom-client", nodes),
        }

        def reply(request, timeout):
            agent, payload = feeds[request.full_url]
            if request.get_header("User-agent") == agent:
                return BytesIO(json.dumps(payload).encode())
            return BytesIO(b'"vmess://generic-subscription"')

        proxy = "http://127.0.0.1:17890"
        with (
            patch.object(controller, "configured_proxy", return_value=nullcontext(proxy)),
            patch("downloads.opener_for") as opener_for,
            patch("run.validate_runtime"),
        ):
            opener_for.return_value.open.side_effect = reply
            controller.refresh_subscription(subscription_url, "proxy")
        self.assertEqual([call.args for call in opener_for.call_args_list], [("proxy", proxy)] * len(feeds))
        cached = json.loads((self.data / "nodes.yaml").read_text(encoding="utf-8"))
        self.assertEqual(cached["rules"], policy["rules"])
        self.assertEqual(set(cached["proxy-providers"]), set(policy["proxy-providers"]))

    def test_requested_tun_change_cannot_be_overwritten_by_inflight_poll(self):
        controller = Controller(self.data, self.options)
        controller.update({"tun_enable": False})
        controller.save_runtime({"mode": "rule", "tun": {"enable": True}}, True)
        self.assertFalse(controller.profile["tun_enable"])

    def test_ingress_credentials_are_not_available_from_lan(self):
        self.assertTrue(trusted_ingress("172.30.32.2"))
        self.assertTrue(trusted_ingress("::ffff:172.30.32.2"))
        for address in ["127.0.0.1", "192.168.1.50", "172.30.32.3", "::1", "malformed"]:
            self.assertFalse(trusted_ingress(address))


if __name__ == "__main__":
    unittest.main()
