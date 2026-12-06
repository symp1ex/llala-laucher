from __future__ import annotations

import json
from pathlib import Path
import queue
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

from internal.app import LEGACY_RUNTIME, LauncherApp
from internal.app_paths import resolve_app_paths
from internal.llama_server import format_windows_command
from internal.model_scanner import ModelScanner
from internal.preset_manager import PresetManager
from internal.web_search_settings import WebSearchSettings
from tests.test_launcher_presets import Variable
from tests.test_llama_cli_completeness import LATEST_SNAPSHOT, SNAPSHOT


class LauncherRuntimeTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = self.enterContext(tempfile.TemporaryDirectory())
        self.paths = resolve_app_paths(Path(temporary), development_root=None)
        self.paths.models.mkdir(parents=True)
        self.paths.server.touch()
        (self.paths.models / "shared.gguf").touch()
        self.model = ModelScanner(self.paths.models).scan()[0]
        self.alternative = self.paths.server_for_runtime("CPU build")
        self.default = self.paths.server_for_runtime("Default")
        self.workers = []
        self.enterContext(patch("internal.app.threading.Thread", side_effect=self._defer_worker))
        self.help = self.enterContext(
            patch("internal.llama_server.subprocess.run", side_effect=self._read_help)
        )

    def _defer_worker(self, *, target, daemon):
        return Mock(start=lambda: self.workers.append(target))

    def _read_help(self, command, **kwargs):
        server = Path(command[0])
        self.assertEqual(command[1:], ["--help"])
        self.assertEqual(kwargs["cwd"], str(server.parent))
        fixture = LATEST_SNAPSHOT if server == self.alternative else SNAPSHOT
        return subprocess.CompletedProcess(command, 0, fixture.read_text(encoding="utf-8"))

    def _make_app(self) -> LauncherApp:
        app = LauncherApp.__new__(LauncherApp)
        app.paths = self.paths
        app.settings = app._load_settings()
        app.runtime_var = Variable(app.settings.get("runtime", ""))
        app.model_var = Variable(self.model.display_name)
        app.preset_var = Variable("test")
        app.use_preset_var = Variable(True)
        app.web_search_settings = WebSearchSettings()
        app.models_by_display = {self.model.display_name: self.model}
        app.preset_manager = PresetManager(self.paths.presets)
        preset = app.preset_manager.path_for_name(self.model, "test")
        app.presets_by_display = {"test": preset}
        app.root = Mock()
        app.root.geometry.return_value = "950x940+1+2"
        app.background_events = queue.Queue()
        app.detection_request = 0
        app.detecting_cli = False
        app.cli_server = None
        app.stopping = False
        app.server_url = None
        app.parameter_controls = {"lazy_mode": Mock(), "cache_type_k": Mock()}
        app.server_status_var = Variable()
        app.run_status_var = Variable()
        app.pid_var = Variable()
        for attr in (
            "runtime_combo", "detect_button", "start_button", "stop_button", "open_web_button",
            "preview_text", "_schedule_preview", "_replace_text", "_append_log",
        ):
            setattr(app, attr, Mock())
        app.server_process = Mock()
        app.server_process.is_running.return_value = False
        app.server_process.start.return_value = 1234
        return app

    def _finish_detection(self, app: LauncherApp, index: int = 0) -> None:
        self.workers.pop(index)()
        app._handle_background_event(*app.background_events.get_nowait())

    def _write_preset(self, app: LauncherApp, **parameters) -> None:
        preset = app.presets_by_display["test"]
        preset.parent.mkdir(parents=True, exist_ok=True)
        preset.write_text(
            json.dumps({"schema_version": 1, "parameters": parameters}), encoding="utf-8"
        )

    @staticmethod
    def _preview(app: LauncherApp) -> str:
        app._update_preview()
        return app._replace_text.call_args.args[1]

    def test_old_settings_and_preset_launch_without_runtime_directory(self) -> None:
        self.paths.settings.write_text('{"last_preset": "test"}', encoding="utf-8")
        app = self._make_app()
        self._write_preset(
            app, port={"enabled": True, "value": 8081}, no_mmap={"enabled": True, "value": "on"}
        )
        app._refresh_runtimes()
        app.runtime_combo.configure.assert_called_once_with(values=[LEGACY_RUNTIME])
        app._start_capability_detection()
        self._finish_detection(app)

        expected = [str(self.paths.server), "-m", str(self.model.path), "--port", "8081", "--no-mmap"]
        self.assertEqual(self._preview(app), format_windows_command(expected))
        app._start_server()
        app.server_process.start.assert_called_once_with(expected, self.paths.server.parent)

    def test_alternative_recheck_argv_and_stop_after_switching_back(self) -> None:
        self.alternative.parent.mkdir(parents=True)
        (self.alternative.parent / "nested").mkdir()
        self.alternative.touch()
        self.default.parent.mkdir()
        self.default.touch()
        app = self._make_app()
        saved = app.preset_manager.save(self.model, "test", {
            "lazy_mode": {"enabled": True, "value": "off"},
            "shard": {"enabled": True, "value": ["a b.gguf", "b.gguf,c.gguf"]},
            "cache_type_k": {"enabled": True, "value": "f8_e4m3"},
            "defrag_thold": {"enabled": True, "value": 0.1},
            "mlock": {"enabled": True, "value": True},
            "no_mmap": {"enabled": True, "value": "on"},
            "direct_io": {"enabled": True, "value": "off"},
            "load_mode": {"enabled": True, "value": "mlock"},
        })
        self.assertEqual(app.presets_by_display["test"], saved)
        app._refresh_runtimes()
        app.runtime_combo.configure.assert_called_once_with(values=["CPU build", "Default"])
        self.assertEqual(app.runtime_var.get(), "Default")
        app.runtime_var.set("CPU build")
        app._on_runtime_selected()
        self._finish_detection(app)
        self.assertEqual(self._make_app().runtime_var.get(), "CPU build")
        app._start_capability_detection()  # Recheck CLI
        self._finish_detection(app)
        self.assertEqual(self.help.call_count, 2)
        self.assertTrue(all(call.args[0][0] == str(self.alternative) for call in self.help.call_args_list))

        expected = [
            str(self.alternative), "-m", str(self.model.path), "-ctk", "f8_e4m3", "--load-mode", "mlock",
            "--lazy-mode", "off", "--shard", "a b.gguf", "--shard", "b.gguf,c.gguf",
        ]
        preview = self._preview(app)
        self.assertEqual(preview.split("\n\n", 1)[0], format_windows_command(expected))
        self.assertIn("Unsupported selected parameters omitted: no_mmap, mlock, defrag_thold, direct_io", preview)
        app._start_server()
        app.server_process.start.assert_called_once_with(expected, self.alternative.parent)

        app.server_process.is_running.return_value = True
        app.runtime_var.set("Default")
        app._on_runtime_selected()
        self._finish_detection(app)
        app.server_process.stop_async.assert_not_called()
        old_preview = self._preview(app)
        self.assertTrue(old_preview.startswith(format_windows_command([str(self.default)])))
        self.assertIn("--defrag-thold", old_preview)
        self.assertIn("--no-direct-io", old_preview)
        self.assertNotIn("--lazy-mode", old_preview)
        self.assertNotIn("f8_e4m3", old_preview)
        self.assertIn("cache_type_k, lazy_mode, shard", old_preview)
        app._stop_server()
        app.server_process.stop_async.assert_called_once_with()

    def test_late_help_cannot_replace_current_or_fallback_capabilities(self) -> None:
        self.alternative.parent.mkdir(parents=True)
        self.alternative.touch()
        app = self._make_app()
        self._write_preset(app, port={"enabled": True, "value": 8082})
        app._refresh_runtimes()
        self.assertEqual(app.runtime_var.get(), "CPU build")
        self.default.parent.mkdir()
        self.default.touch()
        app.runtime_var.set("Default")
        app._start_capability_detection()
        app.runtime_var.set("CPU build")
        app._on_runtime_selected()
        self.assertIn("Reading --help", self._preview(app))
        self._finish_detection(app, index=1)
        self._finish_detection(app)
        self.assertIn("lazy_mode", app.supported_keys)

        app._start_capability_detection()
        self.alternative.unlink()
        app._on_runtime_selected()
        self._finish_detection(app)
        self.assertIsNone(app.supported_keys)
        self.assertTrue(app.detecting_cli)
        self._finish_detection(app)
        self.assertNotIn("lazy_mode", app.supported_keys)
        self.assertEqual(app.cli_server, self.paths.server)
        self.assertIn(str(self.alternative), self._preview(app))
        app.detect_button.configure.assert_called_with(state="normal")

        self.alternative.parent.rmdir()
        self.default.unlink()
        self.default.parent.rmdir()
        self.paths.runtime_root.rmdir()
        restored = self._make_app()
        restored._refresh_runtimes()
        restored.runtime_combo.configure.assert_called_once_with(values=["CPU build"])
        restored._start_capability_detection()
        self._finish_detection(restored)
        self.assertIn(str(self.alternative), restored.server_status_var.get())
        self.assertIn("Using legacy Runtime", restored.server_status_var.get())
        self._write_preset(restored, port={"enabled": True, "value": 8082})
        restored._start_server()
        restored.server_process.start.assert_called_once_with(
            [str(self.paths.server), "-m", str(self.model.path), "--port", "8082"],
            self.paths.server.parent,
        )
        self.paths.server.unlink()
        restored._start_capability_detection()
        with patch("internal.app.messagebox.showerror") as showerror:
            restored._start_server()
        showerror.assert_called_once()
        error = showerror.call_args.args[1]
        self.assertIn(str(self.alternative), error)
        self.assertIn(str(self.paths.server), error)
        self.assertEqual(restored.server_process.start.call_count, 1)

    def test_empty_runtime_directory_reports_missing_default_and_checks_legacy(self) -> None:
        self.paths.runtime_root.mkdir()
        app = self._make_app()
        app._refresh_runtimes()
        self.assertEqual(app.runtime_var.get(), "Default")
        app._start_capability_detection()
        self._finish_detection(app)
        self.assertIn(str(self.default), app.server_status_var.get())
        self.assertIn("Using legacy Runtime", app.server_status_var.get())
        self.assertEqual(app.cli_server, self.paths.server)
