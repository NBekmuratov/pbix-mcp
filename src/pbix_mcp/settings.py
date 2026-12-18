"""Settings for the desktop app: plain values in a JSON file, secrets in the OS keyring.

Secrets (the Open WebUI API key, the PostgreSQL password) go to Windows
Credential Manager through ``keyring`` and never into the JSON file. Where no
keyring backend exists they come from environment variables
(``PBIX_STUDIO_OWUI_API_KEY``, ``PBIX_STUDIO_PG_PASSWORD``) and a value set in
the app is kept in memory for the session only.
"""

from __future__ import annotations

import json
import os
import sys
import threading
from typing import Any, cast

SERVICE = "pbix-studio"
SECRET_NAMES = ("owui_api_key", "pg_password")
DEFAULTS: dict[str, Any] = {
    "owui_name": "Open WebUI",  # how the app names the server, e.g. the in-house name
    "owui_url": "",
    "owui_model": "",
    "assistant_eval": False,
    "assistant_max_steps": 30,
    "owui_ca_bundle": "",
    "pg_host": "",
    "pg_port": 5432,
    "pg_database": "",
    "pg_user": "",
    "recent": [],
    "pane_widths": {},  # {"viz": px, "data": px}: the right-hand panes, dragged by their left edge
}


def config_dir() -> str:
    base = os.environ.get("APPDATA") if sys.platform == "win32" else os.environ.get(
        "XDG_CONFIG_HOME", os.path.expanduser("~/.config"))
    return os.path.join(base or os.path.expanduser("~"), SERVICE)


class Settings:
    def __init__(self, path: str | None = None) -> None:
        self.path = path or os.path.join(config_dir(), "settings.json")
        self._lock = threading.Lock()
        self._memory_secrets: dict[str, str] = {}
        self.values = dict(DEFAULTS)
        if os.path.isfile(self.path):
            with open(self.path, encoding="utf-8") as fh:
                stored = json.load(fh)
            self.values.update({k: v for k, v in stored.items() if k in DEFAULTS})

    def save(self) -> None:
        with self._lock:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(self.values, fh, indent=2)
            os.replace(tmp, self.path)

    def update(self, changes: dict) -> None:
        for key, value in changes.items():
            if key in DEFAULTS:
                self.values[key] = type(DEFAULTS[key])(value) if DEFAULTS[key] is not None else value
            elif key in SECRET_NAMES and value:
                self.set_secret(key, value)
        self.save()

    def get(self, key: str):
        return self.values.get(key, DEFAULTS.get(key))

    @staticmethod
    def _keyring():
        try:
            import keyring
            from keyring.backends.fail import Keyring as FailKeyring

            if isinstance(keyring.get_keyring(), FailKeyring) and sys.platform == "win32":
                # A frozen .exe can lose the entry points keyring discovers
                # backends through; Credential Manager is always there.
                from keyring.backends.Windows import WinVaultKeyring

                keyring.set_keyring(WinVaultKeyring())
            return None if isinstance(keyring.get_keyring(), FailKeyring) else keyring
        except Exception:  # noqa: BLE001 - no usable backend
            return None

    def secret(self, name: str) -> str:
        ring = self._keyring()
        if ring:
            try:
                value = ring.get_password(SERVICE, name)
                if value:
                    return cast("str", value)
            except Exception:  # noqa: BLE001
                pass
        return self._memory_secrets.get(name) or os.environ.get(f"PBIX_STUDIO_{name.upper()}", "")

    def set_secret(self, name: str, value: str) -> str:
        """Store a secret; returns where it went: "keyring" or "memory"."""
        ring = self._keyring()
        if ring:
            try:
                ring.set_password(SERVICE, name, value)
                return "keyring"
            except Exception:  # noqa: BLE001
                pass
        self._memory_secrets[name] = value
        return "memory"

    def public(self) -> dict:
        """Values safe to show in the UI: secrets only as 'set or not'."""
        return {**self.values, **{f"has_{n}": bool(self.secret(n)) for n in SECRET_NAMES},
                "secret_store": "Windows Credential Manager" if self._keyring() and sys.platform == "win32"
                else ("OS keyring" if self._keyring() else "this session only")}
