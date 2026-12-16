"""Desktop shell: native dialog wiring and the --selftest the .exe build runs."""

from __future__ import annotations

import enum
import os
import sys
import types

from pbix_mcp import desktop


class _Window:
    def __init__(self, answer):
        self.answer, self.calls = answer, []

    def create_file_dialog(self, dialog_type, **kw):
        self.calls.append((dialog_type, kw))
        return self.answer


def _fake_webview(monkeypatch, modern=True):
    mod = types.ModuleType("webview")
    if modern:
        class FileDialog(enum.IntEnum):
            OPEN = 10
            FOLDER = 20
            SAVE = 30
        mod.FileDialog = FileDialog
    else:
        mod.OPEN_DIALOG, mod.SAVE_DIALOG = 10, 30
    monkeypatch.setitem(sys.modules, "webview", mod)


def test_dialogs_use_filedialog_enum(monkeypatch):
    _fake_webview(monkeypatch)
    api = desktop.DialogApi()
    api.window = _Window(("C:\\Reports\\a.pbix",))
    assert api.open_pbix() == "C:\\Reports\\a.pbix"
    assert api.window.calls[0][0] == 10
    api.window = _Window(os.path.join("Reports", "b"))
    assert api.save_pbix(os.path.join("Reports", "a.pbix")) == os.path.join("Reports", "b.pbix")
    kind, kw = api.window.calls[0]
    assert kind == 30 and kw["save_filename"] == "a.pbix"
    api.window = _Window(None)
    assert api.open_excel() == ""


def test_dialogs_fall_back_to_old_constants(monkeypatch):
    _fake_webview(monkeypatch, modern=False)
    api = desktop.DialogApi()
    api.window = _Window(["x.pbix"])
    assert api.open_pbix() == "x.pbix" and api.window.calls[0][0] == 10


def test_selftest_serves_the_editor(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("APPDATA", str(tmp_path))
    assert desktop.selftest() == 0
    assert "selftest: ok" in capsys.readouterr().out
