import email.message
import io
import json
import os
import tempfile
import unittest
import urllib.error
from unittest.mock import Mock, patch

from prusa_orca.backends.connect_local import LocalConnectBackend, LocalTokenStore, server_url
from prusa_orca.model import RawPrinterState


class TestLocalConnect(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.tokens = LocalTokenStore(os.path.join(self.folder.name, "tokens.json"))
        self.tokens.save_pairing("http://localhost:8080", "test-token")
        self.backend = LocalConnectBackend(self.tokens, "printer-1")

    def test_credentials_are_bound_to_server(self):
        loaded = LocalTokenStore(self.tokens.path)
        self.assertEqual(loaded.bearer_for("http://localhost:8080"), "test-token")
        with self.assertRaises(RuntimeError):
            loaded.bearer_for("http://localhost:8081")
        self.assertEqual(os.stat(loaded.path).st_mode & 0o077, 0)

    def test_invalid_server_urls(self):
        for value in ("https://user:pass@localhost", "http://localhost/path", "file:///tmp/x", "http://localhost:bad"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                server_url(value)
        self.assertEqual(server_url("http://localhost:8080/"), "http://localhost:8080")

    def test_telemetry_converts_local_state(self):
        data = {
            "id": "printer-1",
            "connected": True,
            "model": "MK4S",
            "serial": "example",
            "state": {
                "/state": "PRINTING",
                "/job/id": 3,
                "/job/progress": 17,
                "/job/time_remaining": 60,
                "/temperature/bed": 60,
                "/axis/z": 4.5,
            },
            "job": {"display_name": "example"},
            "tools": {
                "tools": {
                    "0": {
                        "active": True,
                        "nozzle_temp": 210,
                        "features": {"nozzle_diameter": 0.6},
                        "material_package_instance": {"package": {"material": {"abbreviation": "PLA"}}},
                    }
                }
            },
        }
        with patch.object(self.backend, "request", return_value=data):
            telemetry = self.backend.fetch_telemetry()
        self.assertEqual(telemetry.raw_state, RawPrinterState.PRINTING)
        self.assertEqual(telemetry.printer_type, "1.4.1")
        self.assertEqual((telemetry.job.job_id, telemetry.job.time_remaining_seconds), (3, 60))
        self.assertEqual((telemetry.tools[0].material, telemetry.tools[0].nozzle_diameter), ("PLA", 0.6))
        self.assertEqual(telemetry.nozzle_temperature, 210)
        self.assertEqual(telemetry.axis_z, 4.5)

    def test_mmu_slots_use_their_heads_nozzle_and_skip_disabled_tools(self):
        data = {
            "connected": True,
            "tools": {
                "tools": {
                    "0": {"nozzle_temp": 215, "features": {"nozzle_diameter": 0.6}},
                    "0.0": None,
                    "0.1": {"active": True, "material_package_instance": {"package": {"material": {"abbreviation": "PETG"}}}},
                }
            },
        }
        with patch.object(self.backend, "request", return_value=data):
            telemetry = self.backend.fetch_telemetry()
        self.assertTrue(telemetry.mmu_enabled)
        self.assertEqual(len(telemetry.tools), 1)
        self.assertEqual((telemetry.tools[0].kind, telemetry.tools[0].material), ("slot", "PETG"))
        self.assertEqual((telemetry.tools[0].temperature, telemetry.tools[0].nozzle_diameter), (215, 0.6))
        with patch.object(self.backend, "request", return_value={"ok": True}) as request:
            self.backend.command("SET_TOOL_HARDENED", tool_number=2, hardened=True)
        self.assertEqual(request.call_args.args[1]["args"]["tool"], "0")

    def test_local_model_names_use_separator_insensitive_matching(self):
        data = {"model": "CoreOne_INDX", "tools": {"tools": {}}}
        with patch.object(self.backend, "request", return_value=data):
            self.assertEqual(self.backend.fetch_telemetry().printer_type, "7.10.0")

    def test_multiple_feeders_are_not_mapped_to_the_wrong_head(self):
        data = {"tools": {"tools": {"0.0": {}, "1.0": {}}}}
        with patch.object(self.backend, "request", return_value=data), self.assertRaisesRegex(RuntimeError, "multiple heads"):
            self.backend.fetch_telemetry()

    def test_commands_convert_arguments_and_refusals(self):
        with patch.object(self.backend, "request", return_value={"ok": True}) as request:
            self.backend.command("SET_TOOL_HARDENED", tool_number=1, hardened=True)
        request.assert_called_once_with(
            "/api/v1/devices/printer-1/commands",
            {"verb": "core.command.set_tool_hardened", "args": {"tool": "0", "hardened": "true"}},
        )
        for result in ({"ok": False}, {"ok": True, "pending": True}, {"ok": True, "ignored": ["tool"]}):
            with (
                self.subTest(result=result),
                patch.object(self.backend, "request", return_value=result),
                self.assertRaises(RuntimeError),
            ):
                self.backend.command("HOME")

    def test_capabilities_and_camera_selection(self):
        data = {
            "capabilities": [
                {"key": "core.command.move"},
                {"key": "core.command.set_bed_temperature"},
                {
                    "key": "core.command.set_chamber_target_temp",
                    "arguments": [{"name": "chamber.target_temp", "type": "integer"}],
                },
            ]
        }
        with patch.object(self.backend, "request", return_value=data):
            commands = self.backend.supported_commands()
        self.assertIn("PRINTING", commands["SET_HEATBED_TEMPERATURE"])
        self.assertNotIn("PRINTING", commands["MOVE"])
        self.assertEqual(self.backend.command_args["SET_CHAMBER_TEMPERATURE"][0]["name"], "chamber.target_temp")
        with patch.object(self.backend, "request", return_value={"items": [{"name": "cam/one", "snapshot": True}]}):
            url = self.backend.snapshot_url()
        self.assertEqual(url, "http://localhost:8080/api/v1/cameras/cam%2Fone/snapshot")
        with self.assertRaises(ValueError):
            self.backend.fetch_snapshot("http://other.example/camera")

    def test_device_listing_pages_and_filters_non_printers(self):
        pages = [
            {"total": 3, "items": [{"id": "p1", "kind": "printer", "name": "A"}, {"id": "x", "kind": "other"}]},
            {"total": 3, "items": [{"id": "p2", "kind": "printer"}]},
        ]
        with patch.object(self.backend, "request", side_effect=pages):
            printers = self.backend.list_printers()
        self.assertEqual([printer["uuid"] for printer in printers], ["p1", "p2"])

    def test_material_search_maps_local_catalogue_for_matching_and_display(self):
        response = {
            "rows": [
                {
                    "uuid": "material-1",
                    "name": "PLA Silk Blue",
                    "brand_name": "Example",
                    "type": "PLA",
                    "class": "FFF",
                    "color_rgba": "#123456ff",
                    "is_custom": False,
                },
                {"uuid": "", "name": "Invalid"},
            ]
        }
        with patch.object(self.backend, "request", return_value=response) as request:
            nodes = self.backend.search_materials("Example PLA", "PLA", first=20)
        self.assertIn("q=Example+PLA", request.call_args.args[0])
        self.assertIn("type=PLA", request.call_args.args[0])
        self.assertEqual(len(nodes), 1)
        self.assertEqual(nodes[0]["uuid"], "material-1")
        self.assertEqual(nodes[0]["material"]["brand"]["name"], "Example")
        self.assertEqual(nodes[0]["material"]["abbreviation"], "PLA")
        self.assertEqual(nodes[0]["material"]["primaryColor"]["colorRgba"], "#123456ff")

    def test_assign_material_uses_exact_tool_and_requires_confirmation(self):
        assignment = {"device_id": "printer-1", "tool_id": "0.2", "material_uuid": "material-1"}
        with patch.object(self.backend, "request", return_value=assignment) as request:
            self.backend.assign_material("0.2", {"uuid": "material-1"})
        request.assert_called_once_with(
            "/api/v1/modules/com.github.aux.prusa3d.materials/printers/printer-1/tools/0.2",
            {"material_uuid": "material-1"},
            method="PUT",
        )
        with (
            patch.object(self.backend, "request", return_value={"material_uuid": "different"}),
            self.assertRaisesRegex(RuntimeError, "confirm"),
        ):
            self.backend.assign_material("0.2", {"uuid": "material-1"})
        with self.assertRaisesRegex(ValueError, "tool"):
            self.backend.assign_material("../other", {"uuid": "material-1"})

    def test_assignment_sends_a_put_request(self):
        response = Mock()
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        response.read.return_value = b'{"ok": true}'
        with patch.object(self.backend._opener, "open", return_value=response) as opener:
            self.backend.request("/example", {"material_uuid": "material-1"}, method="PUT")
        sent = opener.call_args.args[0]
        self.assertEqual(sent.get_method(), "PUT")
        self.assertEqual(sent.data, b'{"material_uuid": "material-1"}')

    def test_material_assignments_enrich_loaded_tools_only(self):
        device = {
            "tools": {
                "tools": {
                    "0": {"material_package_instance": {"package": {"material": {"abbreviation": "PLA"}}}},
                    "1": {},
                }
            }
        }
        assignments = {
            "tools": [
                {"id": "0", "assignment": {"material_name": "Silk Blue", "brand_name": "Example", "color_rgba": "#123456ff"}},
                {"id": "1", "assignment": {"material_name": "Should not mark as loaded"}},
            ]
        }
        with patch.object(self.backend, "request", side_effect=[device, assignments]):
            telemetry = self.backend.fetch_telemetry()
        self.assertEqual(
            (telemetry.tools[0].name, telemetry.tools[0].vendor, telemetry.tools[0].color), ("Silk Blue", "Example", "#123456")
        )
        self.assertFalse(telemetry.tools[1].is_loaded)
        self.assertEqual(telemetry.tools[1].name, "")

    def test_missing_materials_extension_does_not_break_printer_status(self):
        device = {"tools": {"tools": {"0": {"material_package_instance": {"package": {"material": {"abbreviation": "PLA"}}}}}}}
        missing = urllib.error.HTTPError(
            "http://localhost",
            404,
            "not found",
            email.message.Message(),
            io.BytesIO(json.dumps({"code": "core.validation/ROUTE_NOT_FOUND"}).encode()),
        )
        with patch.object(self.backend, "request", side_effect=[device, missing, device]) as request:
            self.assertTrue(self.backend.fetch_telemetry().tools[0].is_loaded)
            self.assertTrue(self.backend.fetch_telemetry().tools[0].is_loaded)
        self.assertEqual(request.call_count, 3)
        missing = urllib.error.HTTPError("http://localhost", 404, "not found", email.message.Message(), io.BytesIO(b""))
        with (
            patch.object(self.backend, "request", side_effect=missing),
            self.assertRaisesRegex(RuntimeError, "Materials extension is not available"),
        ):
            self.backend.search_materials("PLA")

    def test_material_refusal_includes_server_reason(self):
        failure = {
            "code": "materials/TOOL_REFUSED",
            "detail": "The tool cannot accept this material.",
            "params": {"reason": "reported-loaded"},
        }
        error = urllib.error.HTTPError(
            "http://localhost", 409, "refused", email.message.Message(), io.BytesIO(json.dumps(failure).encode())
        )
        with patch.object(self.backend, "request", side_effect=error), self.assertRaisesRegex(RuntimeError, "reported-loaded"):
            self.backend.assign_material("0", {"uuid": "material-1"})


if __name__ == "__main__":
    unittest.main()
