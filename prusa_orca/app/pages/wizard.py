"""Setup wizard: log in to Prusa Connect, pick the printer, take its address and keys, test PrusaLink."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, ClassVar

from ...backends.prusalink import PrusaLinkBackend
from ...setup_wizard import propose
from .base import TabHandler


class SetupWizard(TabHandler):
    COMMANDS: ClassVar[Mapping[str, str]] = {
        "wizard_state": "state",
        "wizard_printers": "printers",
        "wizard_read": "read",
        "wizard_apply": "apply",
        "wizard_test": "test",
    }

    def _post(self, step: str, **data: Any) -> None:
        self.page.post_message({"type": "wizard", "step": step, **data})

    def state(self, message: dict[str, Any]) -> None:
        values = self.rt.settings.values
        self._post(
            "state",
            logged_in=self.rt.connect_logged_in,
            local=self.rt.local_connect,
            local_url=values["connect"].get("local_url", ""),
            automatic=message.get("automatic") is True,
            configured=bool(
                values["prusalink"].get("host")
                or self.rt.connect_printer_uuid
                or (self.rt.local_connect and self.rt.connect_logged_in)
            ),
        )

    def printers(self, message: dict[str, Any]) -> None:
        def work() -> None:
            if not self.rt.connect_logged_in:
                self._post("state", logged_in=False, configured=False)
                return
            self._post("printers", printers=self.rt.connect_backend("").list_printers())

        self.page.in_background(work, "Listing your printers", resource="list-printers")

    def read(self, message: dict[str, Any]) -> None:
        uuid = str(message.get("uuid") or "")

        def work() -> None:
            cloud = self.rt.connect_backend(uuid)
            detail = cloud.fetch_printer()
            try:
                cameras = cloud.list_cameras()
            except Exception:
                cameras = []
            proposal = propose(detail, cameras)
            self._post(
                "proposal", uuid=uuid, patch=proposal.patch, found=proposal.found, missing=proposal.missing, notes=proposal.notes
            )

        self.page.in_background(work, "Reading the printer from Prusa Connect", resource="fill")

    def apply(self, message: dict[str, Any]) -> None:
        patch = message.get("patch") or {}
        if self.rt.local_connect and "printer_uuid" in (patch.get("connect") or {}):
            connect = patch["connect"]
            connect["local_printer_uuid"] = connect.pop("printer_uuid")
        password = str(message.get("password") or "")
        if password:
            patch.setdefault("prusalink", {})["password"] = password
        self.rt.settings.update(patch)
        self.rt.rebuild_backend()
        self.page.post_message({"type": "settings", "data": self.rt.settings.public_view()})
        self.test(message)

    def test(self, message: dict[str, Any]) -> None:
        settings = self.rt.settings
        host = settings.values["prusalink"].get("host", "")
        local_only = message.get("local_only") is True

        def work() -> None:
            if local_only:
                uuid = self.rt.connect_printer_uuid
                try:
                    if not self.rt.local_connect or not self.rt.connect_logged_in or not uuid:
                        raise RuntimeError("Pair with local Connect and select a printer first.")
                    if self.rt.connect_backend(uuid).fetch_printer().get("uuid") != uuid:
                        raise RuntimeError("Local Connect returned a different printer.")
                except Exception as exc:
                    self._post("tested", ok=False, text=f"Could not connect to local Prusa Connect: {exc}")
                    return
                self.rt.refresh_now()
                self._post(
                    "tested",
                    ok=True,
                    text=(
                        "Connected to local Prusa Connect. "
                        + (
                            "Existing PrusaLink settings were kept."
                            if host
                            else "Add PrusaLink in Settings for files and uploads."
                        )
                    ),
                )
                return
            if not host:
                self._post("tested", ok=False, text="No PrusaLink address yet.")
                return
            lan = PrusaLinkBackend(host, settings.lan_secret, settings.values["prusalink"].get("username", "maker"))
            ok, text = lan.check()
            if ok:
                self.rt.refresh_now()
                text = f"Connected to {text} over PrusaLink."
            self._post("tested", ok=ok, text=text)

        self.page.in_background(work, "Testing PrusaLink", resource="wizard-test")
