"""Settings tab: PrusaLink host, Prusa Connect login and printer, notifications."""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import webbrowser
from collections.abc import Mapping
from typing import Any, ClassVar

from ...backends.connect import ConnectAuthError, build_authorize_url, code_from_redirect, generate_pkce_pair
from ...backends.connect_local import LocalConnectBackend, server_url
from ...jsonview import integer, obj, text
from ..notices import notify
from ..orca_state import network_host_declared
from .base import TabHandler


class SettingsTab(TabHandler):
    COMMANDS: ClassVar[Mapping[str, str]] = {
        "save_settings": "save",
        "login_start": "login_start",
        "login_finish": "login_finish",
        "logout": "logout",
        "fill_from_connect": "fill_from_connect",
        "list_printers": "list_printers",
        "choose_printer": "choose_printer",
        "test_notify": "test_notify",
        "local_pair": "local_pair",
        "use_cloud": "use_cloud",
    }

    def send_settings(self) -> None:
        self.page.post_message({"type": "settings", "data": self.rt.settings.public_view()})

    def save(self, message: dict[str, Any]) -> None:
        self.rt.settings.update(message.get("patch") or {})
        if message.get("quiet"):
            return
        self.rt.rebuild_backend()
        self.send_settings()
        self.page.say("Settings saved.")

    def login_start(self, message: dict[str, Any]) -> None:
        if self.rt.local_connect:
            self.page.say("Use Pair local server below, or switch to cloud Connect.")
            return
        verifier, challenge = generate_pkce_pair()
        self.rt.pending_verifier = verifier
        webbrowser.open(build_authorize_url(challenge))
        self.page.say(
            "Log in in your browser. The last step tries to open PrusaSlicer: cancel that, "
            "copy the prusaslicer://login?code=... address and paste it above."
        )

    def login_finish(self, message: dict[str, Any]) -> None:
        rt = self.rt
        code = code_from_redirect(str(message.get("code") or ""))
        if not code or not rt.pending_verifier:
            self.page.say("Press Log in first, then paste the redirect address.")
            self.page.post_message(
                {"type": "wizard", "step": "login_failed", "text": "open the login page first, then paste the address it ends on"}
            )
            return
        verifier, rt.pending_verifier = rt.pending_verifier, ""

        def work() -> None:
            try:
                rt.tokens.exchange_code(code, verifier)
                rt.rebuild_backend()
                self.page.say("Logged in to Prusa Connect.")
                self.page.post_message({"type": "wizard", "step": "logged_in"})
            except ConnectAuthError as exc:
                self.page.say(f"Login failed: {exc}. Codes are single-use; press Log in again.")
                self.page.post_message({"type": "wizard", "step": "login_failed", "text": str(exc)})

        self.page.in_background(work, "Logging in to Prusa Connect", resource="login")

    def logout(self, message: dict[str, Any]) -> None:
        with self.rt.pairing_lock:
            if self.rt.pending_local_pairing:
                self.rt.pending_local_pairing.set()
            (self.rt.local_tokens if self.rt.local_connect else self.rt.tokens).clear()
            self.rt.rebuild_backend()
        self.page.say("Logged out of Prusa Connect.")
        self.page.push()

    def list_printers(self, message: dict[str, Any]) -> None:
        def work() -> None:
            if not self.rt.connect_logged_in:
                self.page.say("Log in to Prusa Connect first.")
                return
            self.page.post_message({"type": "printers", "data": self.rt.connect_backend("").list_printers()})

        self.page.in_background(work, "Listing printers", resource="list-printers")

    def choose_printer(self, message: dict[str, Any]) -> None:
        key = "local_printer_uuid" if self.rt.local_connect else "printer_uuid"
        self.rt.settings.update({"connect": {key: str(message.get("uuid") or "")}})
        self.rt.rebuild_backend()
        self.send_settings()
        self.fill_from_connect(message)

    def fill_from_connect(self, message: dict[str, Any]) -> None:
        rt = self.rt
        uuid = rt.connect_printer_uuid
        if not rt.connect_logged_in:
            self.page.say("Log in to Prusa Connect first.")
            return

        def work() -> None:
            try:
                if not uuid:
                    self.page.say("Enter the printer UUID first (Connect > printer > Settings).")
                    return
                filled = rt.settings.fill_from_connect(rt.connect_backend(uuid).fetch_printer())
                rt.rebuild_backend()
                self.send_settings()
                self.page.say("Filled: " + ", ".join(filled) if filled else "Nothing to fill; settings already set.")
            except Exception as exc:
                self.page.say(f"Could not read the printer from Connect: {exc}")

        self.page.in_background(work, "Reading the printer from Connect", resource="fill")

    def local_pair(self, message: dict[str, Any]) -> None:
        import threading

        rt = self.rt
        address = server_url(str(message.get("url") or ""))
        needs_restart = not network_host_declared(address)
        cancel = threading.Event()
        with rt.pairing_lock:
            if rt.pending_local_pairing:
                rt.pending_local_pairing.set()
            rt.pending_local_pairing = None if needs_restart else cancel
            if needs_restart:
                rt.settings.update({"connect": {"local_url": address}})
        if needs_restart:
            self.send_settings()
            notice = "Server address saved. Restart OrcaSlicer, allow network access, then press Pair local server again."
            self.page.say(notice)
            if message.get("wizard") is True:
                self.page.post_message({"type": "wizard", "step": "local_status", "text": notice})
            return

        def work() -> None:
            if cancel.is_set():
                return
            client = LocalConnectBackend(rt.local_tokens, "", server=address)
            issued = obj(
                client.request(
                    "/api/v1/auth/app-pairings",
                    {"app_name": "Prusa for OrcaSlicer", "scopes": ["read", "operate"]},
                    authenticated=False,
                )
            )
            device_code = text(issued, "device_code")
            user_code = text(issued, "user_code")
            interval = integer(issued, "interval")
            expires = integer(issued, "expires_in")
            if not device_code or not user_code or interval < 1 or expires < 1:
                raise RuntimeError("The local server returned an invalid pairing response.")
            if cancel.is_set():
                return
            url = address + "/pair?" + urllib.parse.urlencode({"code": user_code})
            opened = webbrowser.open(url)
            notice = (
                f"Approve pairing code {user_code} in your browser."
                if opened
                else f"Open {url} in your browser and approve pairing code {user_code}."
            )
            self.page.say(notice)
            if message.get("wizard") is True:
                self.page.post_message({"type": "wizard", "step": "local_status", "text": notice})
            deadline = time.monotonic() + min(expires, 600)
            while time.monotonic() < deadline:
                if cancel.wait(min(interval, max(0, deadline - time.monotonic()))) or time.monotonic() >= deadline:
                    break
                try:
                    result = obj(
                        client.request("/api/v1/auth/app-pairings/token", {"device_code": device_code}, authenticated=False)
                    )
                except urllib.error.HTTPError as exc:
                    if exc.code != 400:
                        raise
                    code = text(obj(json.load(exc)), "code")
                    if code == "core.auth/APP_PAIRING_PENDING":
                        continue
                    if code == "core.auth/APP_PAIRING_SLOW_DOWN":
                        interval += 5
                        continue
                    raise RuntimeError(f"Local pairing failed: {code or 'HTTP 400'}") from exc
                token = text(result, "token")
                with rt.pairing_lock:
                    if cancel.is_set():
                        return
                    if rt.local_tokens.server != address:
                        rt.settings.update({"connect": {"local_printer_uuid": ""}})
                    rt.local_tokens.save_pairing(address, token)
                    rt.settings.update({"connect": {"mode": "local", "local_url": address}})
                    rt.rebuild_backend()
                self.send_settings()
                self.page.say("Paired with local Prusa Connect. List printers to select one.")
                if message.get("wizard") is True:
                    self.page.post_message({"type": "wizard", "step": "logged_in", "local": True})
                self.page.push()
                return
            if not cancel.is_set():
                raise TimeoutError("Local pairing expired; try again.")

        self.page.in_background(work, "Pairing local Connect", kind="upload", resource="login")

    def use_cloud(self, message: dict[str, Any]) -> None:
        with self.rt.pairing_lock:
            if self.rt.pending_local_pairing:
                self.rt.pending_local_pairing.set()
            self.rt.settings.update({"connect": {"mode": "cloud"}})
            self.rt.rebuild_backend()
        self.send_settings()
        self.page.push()
        self.page.say("Switched to Prusa Connect cloud.")

    def test_notify(self, message: dict[str, Any]) -> None:
        self.page.in_background(lambda: notify("finished", {"file": "Test print", "progress": 100}))
