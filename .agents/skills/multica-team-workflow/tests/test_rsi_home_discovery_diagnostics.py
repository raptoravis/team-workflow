import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, call, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import doki_local_server as server


class HomeDiscoveryDiagnostics(unittest.TestCase):
    sha = "a" * 40
    root = Path("managed-instance")
    instance = {
        "supervisor_pid": 100,
        "supervisor_birth": 1234,
        "frontend_port": 31000,
        "backend_port": 31001,
    }

    def state(self, instance):
        return {"instances": {self.sha: instance}}

    def test_compares_proxy_backend_and_catalog_on_the_same_managed_instance(self):
        results = [
            {"failure": "timeout", "elapsed_ms": 30000},
            {"status": 200, "headers_ms": 12560},
            {"status": 200, "headers_ms": 500},
        ]
        later = {**self.instance, "leases": {"other": {}}}
        with (
            patch.object(server, "_load_state", side_effect=[self.state(self.instance), self.state(later)]),
            patch.object(server, "_instance_alive", return_value=True) as alive,
            patch.object(server, "_discovery_request", side_effect=results) as request,
        ):
            report = server.diagnose_home_discovery(self.root, self.sha)
        self.assertEqual(report, {"sha": self.sha, "binding": "same_instance", "samples": {
            "proxy_dice": results[0], "backend_dice": results[1], "backend_catalog": results[2],
        }, "measurement": {"request_order": ["proxy_dice", "backend_dice", "backend_catalog"],
                           "cache_state": "uncontrolled", "body_validated": False}})
        self.assertEqual(alive.call_args_list, [call(self.instance, self.sha), call(later, self.sha)])
        self.assertEqual(request.call_args_list, [
            call(31000, "/api/world/public-dice"),
            call(31001, "/api/world/public-dice"),
            call(31001, "/api/game/packs"),
        ])

    def test_successful_headers_do_not_claim_body_validation_or_a_cold_cache(self):
        with (
            patch.object(server, "_load_state", return_value=self.state(self.instance)),
            patch.object(server, "_instance_alive", return_value=True),
            patch.object(server, "_discovery_request", return_value={"status": 200, "headers_ms": 2}),
        ):
            report = server.diagnose_home_discovery(self.root, self.sha)
        self.assertTrue(all(row["status"] == 200 for row in report["samples"].values()))
        self.assertFalse(report["measurement"]["body_validated"])
        self.assertEqual(report["measurement"]["cache_state"], "uncontrolled")

    def test_discards_samples_when_the_instance_or_deployment_changes(self):
        for later, alive in (({**self.instance, "supervisor_birth": 5678}, [True]),
                             (self.instance, [True, False])):
            with (
                patch.object(server, "_load_state", side_effect=[self.state(self.instance), self.state(later)]),
                patch.object(server, "_instance_alive", side_effect=alive),
                patch.object(server, "_discovery_request", return_value={"status": 200}),
            ):
                self.assertEqual(server.diagnose_home_discovery(self.root, self.sha),
                                 {"sha": self.sha, "binding": "changed_or_unavailable"})

    def test_does_not_probe_an_unavailable_instance_or_invalid_sha(self):
        with (
            patch.object(server, "_load_state", return_value={"instances": {}}) as load,
            patch.object(server, "_discovery_request") as request,
        ):
            with self.assertRaises(ValueError):
                server.diagnose_home_discovery(self.root, "invalid")
            load.assert_not_called()
            self.assertEqual(server.diagnose_home_discovery(self.root, self.sha),
                             {"sha": self.sha, "binding": "unavailable"})
            request.assert_not_called()

    def test_request_uses_fixed_language_without_exposing_body_or_transport_error(self):
        client = Mock()
        response = client.getresponse.return_value
        response.status = 503
        with (
            patch.object(server, "HTTPConnection", return_value=client) as connect,
            patch.object(server.time, "monotonic", side_effect=[10, 11.25, 20, 50]),
        ):
            self.assertEqual(server._discovery_request(31000, "/api/world/public-dice"),
                             {"status": 503, "headers_ms": 1250})
            response.read.assert_not_called()
            client.getresponse.side_effect = TimeoutError("opaque transport detail")
            self.assertEqual(server._discovery_request(31000, "/api/world/public-dice"),
                             {"failure": "timeout", "elapsed_ms": 30000})
        self.assertEqual(connect.call_args_list, [call("127.0.0.1", 31000, timeout=30)] * 2)
        self.assertEqual(client.request.call_args_list, [
            call("GET", "/api/world/public-dice", headers={"X-Doki-Content-Language": "zh-TW"}),
        ] * 2)
        self.assertEqual(client.close.call_count, 2)

    def test_catalog_includes_only_known_numeric_stage_timings(self):
        client = Mock()
        response = client.getresponse.return_value
        response.status = 200
        headers = {
            "Content-Language": "zh-TW",
            "Server-Timing": 'catalog_total;dur=21.50, catalog_query;dur=4.20, '
            'catalog_objects;dur=13, unknown;dur=100, catalog_load;desc="opaque";dur=9, '
            'catalog_http;dur=nan, content_wait;dur=-1',
        }
        response.getheader.side_effect = headers.get
        with (
            patch.object(server, "HTTPConnection", return_value=client),
            patch.object(server.time, "monotonic", side_effect=[1, 1.025]),
        ):
            self.assertEqual(server._discovery_request(31001, "/api/game/packs"), {
                "status": 200, "headers_ms": 25, "language": "zh-TW",
                "catalog_ms": {"catalog_total": 21.5, "catalog_query": 4.2, "catalog_objects": 13.0},
            })
        response.read.assert_not_called()


if __name__ == "__main__":
    unittest.main()
