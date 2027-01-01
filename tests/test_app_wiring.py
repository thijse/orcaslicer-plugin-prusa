"""The Orca-facing layer imports and routes every page command, with a stub `orca` module."""

import email.message
import importlib
import io
import json
import os
import sys
import tempfile
import types
import unittest
import urllib.error
from unittest.mock import Mock, PropertyMock, patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)


def _stub_orca() -> types.ModuleType:
    class Base:
        def __init__(self, *args, **kwargs):
            self.posted = []

        def post_message(self, message):
            self.posted.append(message)

    orca = types.ModuleType("orca")
    vars(orca).update(
        printer_agent=types.SimpleNamespace(
            PrinterAgentBase=Base,
            AgentInfo=lambda *a: a,
            FilamentSyncMode=types.SimpleNamespace(Subscription=1),
            CameraStreamMode=types.SimpleNamespace(RTSP=1, HTTP_SNAPSHOT=2, None_=0),
        ),
        pages=types.SimpleNamespace(PagesPluginCapabilityBase=Base),
        register_capability=lambda cls: None,
        request_permissions=lambda **kw: None,
        plugin=lambda cls: cls,
        base=object,
    )
    return orca


class TestAppWiring(unittest.TestCase):
    def setUp(self):
        self._saved = {k: v for k, v in sys.modules.items() if k == "orca" or k.startswith("prusa_orca.app")}
        for k in list(self._saved):
            del sys.modules[k]
        sys.modules["orca"] = _stub_orca()

    def tearDown(self):
        for k in [k for k in sys.modules if k == "orca" or k.startswith("prusa_orca.app")]:
            del sys.modules[k]
        sys.modules.update(self._saved)

    def test_page_routes_every_command_the_html_sends(self):
        import re

        page_mod = importlib.import_module("prusa_orca.app.page")
        importlib.import_module("prusa_orca.app.agent")
        from prusa_orca.ui.page_html import PAGES_HTML

        page = page_mod.PrusaPage()
        sent = set(re.findall(r"command:\s*'(\w+)'", PAGES_HTML))
        self.assertTrue(sent, "no commands found in the page")
        self.assertEqual(sorted(sent - set(page._routes)), [])
        self.assertTrue(os.path.isfile(page.get_icon()))

    def test_command_tables_point_at_methods(self):
        from prusa_orca.app.pages import TABS

        for tab in TABS:
            for method in tab.COMMANDS.values():
                self.assertTrue(callable(getattr(tab, method, None)), f"{tab.__name__}.{method}")

    def test_page_initializes_runtime_only_from_callback(self):
        page_mod = importlib.import_module("prusa_orca.app.page")
        runtime_mod = importlib.import_module("prusa_orca.app.runtime")
        with tempfile.TemporaryDirectory() as folder:
            rt = runtime_mod.Runtime(folder)
            with patch.object(page_mod, "runtime", side_effect=RuntimeError("storage unavailable during discovery")):
                page = page_mod.PrusaPage()
            with (
                patch.object(page_mod, "runtime", return_value=rt),
                patch.object(page_mod, "collect_filament_presets", return_value=[]),
                patch.object(rt, "start"),
                patch.object(page, "push"),
            ):
                page._init({})
                watch = page._watch
                page._init({})
            self.assertIs(page._watch, watch)
            self.assertIs(watch.rt, rt)

    def test_new_local_server_requires_permission_at_next_discovery(self):
        settings_mod = importlib.import_module("prusa_orca.app.pages.settings")
        runtime_mod = importlib.import_module("prusa_orca.app.runtime")
        state_mod = importlib.import_module("prusa_orca.app.orca_state")
        messages = []
        posted = []
        with tempfile.TemporaryDirectory() as folder:
            rt = runtime_mod.Runtime(folder)
            page = types.SimpleNamespace(
                say=messages.append,
                post_message=posted.append,
                push=lambda: None,
                in_background=lambda fn, *args, **kwargs: fn(),
            )
            handler = settings_mod.SettingsTab(page)
            with (
                patch.object(settings_mod.SettingsTab, "rt", new_callable=PropertyMock, return_value=rt),
                patch.object(sys.modules["orca"], "request_permissions", side_effect=ValueError("outside discovery")),
                patch.object(settings_mod.LocalConnectBackend, "request") as request,
            ):
                handler.local_pair({"url": "http://localhost:8080/", "wizard": True})
                handler.local_pair({"url": "http://localhost:8080"})
            request.assert_not_called()
            self.assertFalse(rt.local_connect)
            self.assertFalse(rt.local_tokens.logged_in)
            self.assertEqual(rt.settings.values["connect"]["local_url"], "http://localhost:8080")
            self.assertIn("restart", messages[-1].lower())
            self.assertTrue(any(m.get("step") == "local_status" and "Restart" in m.get("text", "") for m in posted))

            sys.modules.pop("prusa_plugin", None)
            self.addCleanup(sys.modules.pop, "prusa_plugin", None)
            plugin = importlib.import_module("prusa_plugin")
            with (
                patch.object(
                    sys.modules["orca"],
                    "host",
                    types.SimpleNamespace(
                        plugin=types.SimpleNamespace(storage=Mock(side_effect=RuntimeError("outside callback")))
                    ),
                    create=True,
                ),
                patch.object(state_mod, "default_data_dir", return_value=folder),
                patch.object(sys.modules["orca"], "request_permissions") as permissions,
            ):
                plugin.PrusaPlugin().register_capabilities()
            self.assertIn("http://localhost:8080", permissions.call_args.kwargs["network"])
            self.assertTrue(state_mod.network_host_declared("http://localhost:8080"))
            issued = {"device_code": "secret", "user_code": "ABCD-EFGH", "interval": 1, "expires_in": 20}
            with (
                patch.object(settings_mod.SettingsTab, "rt", new_callable=PropertyMock, return_value=rt),
                patch.object(sys.modules["orca"], "request_permissions", side_effect=ValueError("outside discovery")),
                patch.object(settings_mod.LocalConnectBackend, "request", side_effect=[issued, {"token": "paired"}]),
                patch("threading.Event.wait", return_value=False),
                patch.object(settings_mod.webbrowser, "open"),
            ):
                handler.local_pair({"url": "http://localhost:8080"})
            self.assertTrue(rt.local_connect)
            self.assertEqual(rt.local_tokens.bearer_for("http://localhost:8080"), "paired")

    def test_wizard_recognizes_a_paired_local_server_as_configured(self):
        wizard_mod = importlib.import_module("prusa_orca.app.pages.wizard")
        runtime_mod = importlib.import_module("prusa_orca.app.runtime")
        messages = []
        with tempfile.TemporaryDirectory() as folder:
            rt = runtime_mod.Runtime(folder)
            wizard = wizard_mod.SetupWizard(types.SimpleNamespace(post_message=messages.append))
            with patch.object(wizard_mod.SetupWizard, "rt", new_callable=PropertyMock, return_value=rt):
                wizard.state({"automatic": True})
                self.assertFalse(messages[-1]["configured"])
                rt.local_tokens.save_pairing("http://localhost:8080", "test-token")
                rt.settings.update({"connect": {"mode": "local", "local_url": "http://localhost:8080"}})
                wizard.state({"automatic": True})
            self.assertTrue(messages[-1]["configured"])
            self.assertTrue(messages[-1]["automatic"])
            self.assertTrue(messages[-1]["local"])

    def test_wizard_can_finish_local_setup_without_prusalink(self):
        wizard_mod = importlib.import_module("prusa_orca.app.pages.wizard")
        runtime_mod = importlib.import_module("prusa_orca.app.runtime")
        messages = []
        with tempfile.TemporaryDirectory() as folder:
            rt = runtime_mod.Runtime(folder)
            rt.local_tokens.save_pairing("http://localhost:8080", "test-token")
            rt.settings.update({"connect": {"mode": "local", "local_url": "http://localhost:8080"}})
            page = types.SimpleNamespace(post_message=messages.append, in_background=lambda fn, *args, **kwargs: fn())
            wizard = wizard_mod.SetupWizard(page)
            backend = types.SimpleNamespace(fetch_printer=Mock(return_value={"uuid": "local-printer"}))
            with (
                patch.object(wizard_mod.SetupWizard, "rt", new_callable=PropertyMock, return_value=rt),
                patch.object(rt, "connect_backend", return_value=backend),
                patch.object(rt, "refresh_now"),
            ):
                wizard.apply({"patch": {"connect": {"printer_uuid": "local-printer"}}, "local_only": True})
                self.assertEqual(rt.connect_printer_uuid, "local-printer")
                self.assertEqual(rt.settings.values["prusalink"]["host"], "")
                self.assertTrue(messages[-1]["ok"])
                backend.fetch_printer.return_value = {"uuid": "another-printer"}
                wizard.test({"local_only": True})
                self.assertFalse(messages[-1]["ok"])
                self.assertIn("different printer", messages[-1]["text"])

    def test_local_pairing_waits_for_approval_and_selects_local_mode(self):
        settings_mod = importlib.import_module("prusa_orca.app.pages.settings")
        runtime_mod = importlib.import_module("prusa_orca.app.runtime")
        state_mod = importlib.import_module("prusa_orca.app.orca_state")
        with tempfile.TemporaryDirectory() as folder:
            rt = runtime_mod.Runtime(folder)
            messages = []
            page = types.SimpleNamespace(
                in_background=lambda fn, *args, **kwargs: fn(),
                say=lambda text: None,
                post_message=messages.append,
                push=lambda: None,
            )
            handler = settings_mod.SettingsTab(page)
            issued = {"device_code": "secret", "user_code": "ABCD-EFGH", "interval": 1, "expires_in": 20}
            pending = urllib.error.HTTPError(
                "http://localhost",
                400,
                "pending",
                email.message.Message(),
                io.BytesIO(json.dumps({"code": "core.auth/APP_PAIRING_PENDING"}).encode()),
            )
            with (
                patch.object(settings_mod.SettingsTab, "rt", new_callable=PropertyMock, return_value=rt),
                patch.object(settings_mod.LocalConnectBackend, "request", side_effect=[issued, pending, {"token": "paired"}]),
                patch("threading.Event.wait", return_value=False),
                patch.object(settings_mod.webbrowser, "open") as browser,
                patch.object(state_mod, "_declared_network_hosts", frozenset({"http://localhost:8080"})),
            ):
                handler.local_pair({"url": "http://localhost:8080/", "wizard": True})
            self.assertTrue(rt.local_connect)
            self.assertEqual(rt.local_tokens.bearer_for("http://localhost:8080"), "paired")
            browser.assert_called_once_with("http://localhost:8080/pair?code=ABCD-EFGH")
            self.assertEqual(rt.settings.values["connect"]["local_url"], "http://localhost:8080")
            self.assertTrue(any(m.get("step") == "logged_in" and m.get("local") for m in messages))

    def test_local_job_controls_use_local_backend(self):
        status_mod = importlib.import_module("prusa_orca.app.pages.status")
        calls = []
        cloud = types.SimpleNamespace(command=lambda name, **kwargs: calls.append(name))
        backend = types.SimpleNamespace(lan=object(), cloud=cloud, identity_error="")
        rt = types.SimpleNamespace(backend=backend, local_connect=True, refresh_now=lambda: None)
        page = types.SimpleNamespace(say=lambda text: None)
        handler = status_mod.StatusTab(page)
        with patch.object(status_mod.StatusTab, "rt", new_callable=PropertyMock, return_value=rt):
            handler._job("pause")
        self.assertEqual(calls, ["PAUSE_PRINT"])

    def test_local_material_assignment_uses_selected_catalogue_id_and_tool(self):
        runtime_mod = importlib.import_module("prusa_orca.app.runtime")
        from prusa_orca.model import PrinterTelemetry, ToolState

        with tempfile.TemporaryDirectory() as folder:
            rt = runtime_mod.Runtime(folder)
            rt.settings.update({"connect": {"mode": "local"}})
            cloud = Mock()
            rt.backend = types.SimpleNamespace(
                cloud=cloud,
                identity_error="",
                last_snapshot=PrinterTelemetry(tools=[ToolState(index=1, tool_number=2, connect_id="0.1")]),
                refresh_tools=Mock(),
            )
            result = rt.assign_tool_material(1, "Example", "Silk Blue", "PLA", "#123456", material_uuid="chosen")
            cloud.search_materials.assert_not_called()
            self.assertEqual(cloud.assign_material.call_args.args[0], "0.1")
            self.assertEqual(cloud.assign_material.call_args.args[1]["uuid"], "chosen")
            self.assertEqual(result, "Example Silk Blue")
            with self.assertRaisesRegex(RuntimeError, "tool is unavailable"):
                rt.assign_tool_material(4, "Example", "Silk Blue", "PLA", "#123456", material_uuid="chosen")
            cloud.assign_material.reset_mock()
            cloud.search_materials.return_value = [
                {"uuid": "blue", "material": {"name": "PLA Silk Blue", "abbreviation": "PLA", "brand": {"name": "Example"}}},
                {"uuid": "red", "material": {"name": "PLA Silk Red", "abbreviation": "PLA", "brand": {"name": "Example"}}},
            ]
            with self.assertRaisesRegex(RuntimeError, "choose the specific material"):
                rt.assign_tool_material(1, "Example", "Example PLA Silk", "PLA", "")
            cloud.assign_material.assert_not_called()

    def test_local_catalogue_choice_forwards_the_selected_material(self):
        catalog_mod = importlib.import_module("prusa_orca.app.pages.catalog")
        from prusa_orca.catalog import SOURCE_CONNECT, CatalogEntry
        from prusa_orca.materials import FilamentPreset
        from prusa_orca.model import PrinterTelemetry, ToolState

        entry = CatalogEntry(
            brand="Example", name="PLA Silk Blue", type="PLA", source=SOURCE_CONNECT, key="chosen", connect_uuid="chosen"
        )
        tool = ToolState(index=1, tool_number=2, material="PLA", is_loaded=True, connect_id="0.1")
        rt = types.SimpleNamespace(
            snapshot=PrinterTelemetry(tools=[tool]),
            local_connect=True,
            connect_logged_in=True,
            settings=types.SimpleNamespace(data_dir="/unused"),
            assign_tool_material=Mock(return_value="Example PLA Silk Blue"),
        )
        page = types.SimpleNamespace(say=Mock(), post_message=Mock(), in_background=lambda fn, *args, **kwargs: fn())
        handler = catalog_mod.CatalogTab(page)
        handler._results[entry.id] = entry
        orca = types.SimpleNamespace(
            host=types.SimpleNamespace(
                preset=types.SimpleNamespace(
                    bundles=types.SimpleNamespace(reload_local=Mock()), filament=types.SimpleNamespace(begin_update=Mock())
                )
            )
        )
        with (
            patch.object(catalog_mod.CatalogTab, "rt", new_callable=PropertyMock, return_value=rt),
            patch.object(catalog_mod, "collect_base_presets", return_value=[]),
            patch.object(catalog_mod.catalog, "pick_base", return_value=(FilamentPreset(name="base"), "")),
            patch.object(catalog_mod.catalog, "preset_values", return_value={}),
            patch.object(catalog_mod, "local_bundle_dir", return_value="/unused"),
            patch.object(catalog_mod, "write_preset"),
            patch.object(catalog_mod, "recent"),
            patch.object(catalog_mod, "orca", orca),
        ):
            handler.use({"key": entry.id, "tool": 2})
        self.assertEqual(rt.assign_tool_material.call_args.kwargs["material_uuid"], "chosen")

    def test_denied_local_pairing_does_not_replace_cloud(self):
        settings_mod = importlib.import_module("prusa_orca.app.pages.settings")
        runtime_mod = importlib.import_module("prusa_orca.app.runtime")
        state_mod = importlib.import_module("prusa_orca.app.orca_state")
        with tempfile.TemporaryDirectory() as folder:
            rt = runtime_mod.Runtime(folder)
            page = types.SimpleNamespace(in_background=lambda fn, *args, **kwargs: fn(), say=lambda text: None)
            handler = settings_mod.SettingsTab(page)
            issued = {"device_code": "secret", "user_code": "ABCD-EFGH", "interval": 1, "expires_in": 20}
            denied = urllib.error.HTTPError(
                "http://localhost",
                400,
                "denied",
                email.message.Message(),
                io.BytesIO(json.dumps({"code": "core.auth/APP_PAIRING_DENIED"}).encode()),
            )
            with (
                patch.object(settings_mod.SettingsTab, "rt", new_callable=PropertyMock, return_value=rt),
                patch.object(settings_mod.LocalConnectBackend, "request", side_effect=[issued, denied]),
                patch("threading.Event.wait", return_value=False),
                patch.object(settings_mod.webbrowser, "open"),
                patch.object(state_mod, "_declared_network_hosts", frozenset({"http://localhost:8080"})),
                self.assertRaisesRegex(RuntimeError, "APP_PAIRING_DENIED"),
            ):
                handler.local_pair({"url": "http://localhost:8080"})
            self.assertFalse(rt.local_connect)
            self.assertFalse(rt.local_tokens.logged_in)


if __name__ == "__main__":
    unittest.main()
