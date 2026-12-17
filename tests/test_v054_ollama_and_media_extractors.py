"""Offline coverage for Ollama discovery, the Panel picker and media extraction."""

from __future__ import annotations

import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from email.message import Message
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from oksoko.adapters.local_openai import OllamaDiscoveryError, discover_ollama_models
from oksoko.adapters.openai_compat import OpenAICompatLocalAdapter
from oksoko.config import resolve_paths
from oksoko.core import OksokoEngine
from oksoko.media_pipeline import MediaExtractor, MediaLimits, MediaPipelineError
from oksoko.panel_i18n import get_catalog
from oksoko.web import OLLAMA_MODELS_PATH, _PanelHandler

from tests.test_v04_onboarding_and_remote import PanelHarness

GIB = 1024**3


class Response(io.BytesIO):
    def __init__(self, status, data=None):
        super().__init__(json.dumps(data).encode())
        self.status = status


class OllamaDiscoveryTests(unittest.TestCase):
    def test_tags_filter_remote_models_and_check_both_budgets(self):
        opener = Mock(return_value=Response(200, {"models": [
            {"name": "fits:latest", "size": 2 * GIB},
            {"model": "bigger:latest", "size": 5 * GIB},
            {"name": "unknown", "size": True},
            {"name": "cloud-CLOUD:latest", "size": 1},
            {"name": "other:cloud", "size": 1},
            {"name": "alias", "model": "alias:cloud"},
            {"name": "looks-local", "remote_host": "https://example.invalid"},
            {"name": "looks-local", "size": 100},
            {"name": "another", "remote_model": "upstream"},
        ]}))
        models = discover_ollama_models("http://localhost:11434/v1/", opener=opener,
                                       ram_reader=lambda: 8 * GIB, max_model_memory_gb=4)
        self.assertEqual({row.name: (row.size_bytes, row.estimated_memory_gb, row.fits_ram) for row in models},
                         {"fits:latest": (2 * GIB, 2, True), "bigger:latest": (5 * GIB, 5, False),
                          "unknown": (None, None, None)})
        self.assertEqual(opener.call_args.args, ("http://127.0.0.1:11434/api/tags",))
        self.assertGreater(opener.call_args.kwargs["timeout"], 0)
        self.assertLessEqual(opener.call_args.kwargs["timeout"], 2)
        for ram, fits in ((GIB, False), (None, None)):
            with self.subTest(ram=ram):
                rows = discover_ollama_models(
                    opener=Mock(return_value=Response(200, {"models": [{"name": "local", "size": 2 * GIB}]})),
                    ram_reader=lambda: ram, max_model_memory_gb=4,
                )
                self.assertIs(rows[0].fits_ram, fits)

    def test_v1_fallback_and_ipv6(self):
        opener = Mock(side_effect=[
            Response(404), Response(200, {"data": [{"id": "qwen:latest"}, {"id": "foo-cloud"}]}),
        ])
        result = discover_ollama_models("http://[::1]:11434", opener=opener, ram_reader=lambda: GIB)
        self.assertEqual([call.args[0] for call in opener.call_args_list],
                         ["http://[::1]:11434/api/tags", "http://[::1]:11434/v1/models"])
        self.assertLessEqual(opener.call_args_list[1].kwargs["timeout"], opener.call_args_list[0].kwargs["timeout"])
        self.assertEqual([(row.name, row.size_bytes, row.fits_ram) for row in result], [("qwen:latest", None, None)])

    def test_invalid_endpoints_are_refused_before_open(self):
        opener = Mock()
        for url in ("http://192.168.1.5:11434", "http://127.0.0.2", "http://127.1",
                    "http://[::ffff:127.0.0.1]", "http://localhost.evil", "http://localhost.",
                    "http://user:password@127.0.0.1", "http://localhost@127.0.0.1",
                    "http://localhost?token=sample", "http://localhost:65536", "https://localhost",
                    "http://localhost/../local", "http://localhost//", "http://localhost\t"):
            with self.subTest(url=url), self.assertRaises(OllamaDiscoveryError):
                discover_ollama_models(url, opener=opener)
        opener.assert_not_called()

    def test_redirects_are_refused_and_secrets_in_errors_are_omitted(self):
        response = Response(307)
        response.headers = {"Location": "http://example.invalid"}
        opener = Mock(return_value=response)
        with self.assertRaisesRegex(OllamaDiscoveryError, "refused"):
            discover_ollama_models(opener=opener)
        opener.assert_called_once()
        with self.assertRaises(OllamaDiscoveryError) as error:
            discover_ollama_models(opener=Mock(side_effect=TimeoutError("fixture private payload")))
        self.assertNotIn("fixture private payload", str(error.exception))

    def test_bounded_read_and_invalid_json(self):
        oversized = Response(200, {"models": []})
        with patch.object(oversized, "read", wraps=oversized.read) as read:
            with self.assertRaisesRegex(OllamaDiscoveryError, "byte limit"):
                discover_ollama_models(opener=Mock(return_value=oversized), max_response_bytes=8)
        read.assert_called_once_with(9)
        with self.assertRaisesRegex(OllamaDiscoveryError, "Invalid"):
            discover_ollama_models(opener=Mock(return_value=Response(200, {"models": {}})))

    def test_deadline_applies_across_fallback_and_body_read(self):
        opener = Mock(side_effect=[Response(404), Response(200, {"data": []})])
        with patch("oksoko.adapters.local_openai.time.monotonic", side_effect=[0, 0.5, 1, 2.1]):
            with self.assertRaisesRegex(OllamaDiscoveryError, "unavailable"):
                discover_ollama_models(opener=opener)
        self.assertEqual([call.kwargs["timeout"] for call in opener.call_args_list], [1.5, 1])

    def test_default_transport_uses_a_pinned_address_and_does_not_follow_redirects(self):
        connection = Mock()
        connection.getresponse.return_value = Response(302)
        with patch("oksoko.adapters.local_openai.http.client.HTTPConnection", return_value=connection) as connect:
            with self.assertRaisesRegex(OllamaDiscoveryError, "refused"):
                discover_ollama_models("http://localhost:11434")
        self.assertEqual(connect.call_args.args, ("127.0.0.1", 11434))
        connection.request.assert_called_once_with(
            "GET", "/api/tags", headers={"Accept": "application/json", "Connection": "close"},
        )
        connection.close.assert_called_once()

    def test_adapter_rejects_the_same_cloud_tags(self):
        for model in ("x-cloud", "x-CLOUD:q4", "x:cloud"):
            with self.subTest(model=model), self.assertRaisesRegex(ValueError, "cloud"):
                OpenAICompatLocalAdapter("local-test", base_url="http://127.0.0.1:11434/v1", model=model)


class OllamaPanelTests(PanelHarness):
    def test_authenticated_read_only_endpoint_and_model_choices(self):
        with tempfile.TemporaryDirectory() as temp:
            engine = OksokoEngine(paths=resolve_paths(Path(temp) / "state"))
            settings = {"base_url": "http://localhost:11434/v1", "model": "fixture"}
            engine.config.adapter_configs["local-fixture"] = {"enabled": True, **settings}
            engine.registry.register(OpenAICompatLocalAdapter("local-fixture", **settings))
            limited = {**settings, "max_model_memory_gb": 0.5}
            engine.config.adapter_configs["local-limited"] = {"enabled": True, **limited}
            engine.registry.register(OpenAICompatLocalAdapter("local-limited", **limited))
            handler = _PanelHandler.__new__(_PanelHandler)
            handler.server = SimpleNamespace(token="fixture", jobs=SimpleNamespace(engine=engine))
            handler._json = Mock()

            def request(method="GET", path=OLLAMA_MODELS_PATH, auth=True, lang="en"):
                handler.command = method
                handler.path = path
                handler.headers = Message()
                handler.headers["Accept-Language"] = lang
                handler.headers["X-Oksoko-UI-Mode"] = "expert"
                if auth:
                    handler.headers["Authorization"] = "Bearer fixture"
                handler._json.reset_mock()
                handler._api()
                handler._json.assert_called_once()
                return handler._json.call_args.args

            with patch("oksoko.adapters.local_openai._open_ollama", side_effect=lambda *_a, **_kw: Response(
                200, {"models": [{"name": "fixture:latest", "size": GIB}, {"name": "unconfigured:latest"}]},
            )) as opener, patch("oksoko.adapters.local_openai.host_ram_bytes", return_value=3 * GIB):
                self.assertEqual(request(auth=False)[0], 401)
                self.assertEqual(request("POST")[0], 405)
                self.assertEqual(request(path=OLLAMA_MODELS_PATH + "?url=http://example.invalid")[0], 400)
                self.assertEqual(request(path=OLLAMA_MODELS_PATH + "?provider=local-missing")[0], 400)
                opener.assert_not_called()
                with patch.object(engine.store, "_read_only", True):
                    status, payload = request(path=OLLAMA_MODELS_PATH + "?provider=local-fixture")
                self.assertEqual(status, 200, payload)
                self.assertEqual(payload["models"][0]["providers"], ["local-fixture"])
                self.assertEqual(payload["models"][0]["size_bytes"], GIB)
                self.assertEqual(payload["models"][1]["providers"], [])
                self.assertTrue(payload["models"][0]["fits_ram"])
                status, limited_payload = request(path=OLLAMA_MODELS_PATH + "?provider=local-limited")
                self.assertEqual(status, 200)
                self.assertFalse(limited_payload["models"][0]["fits_ram"])
                self.assertEqual(opener.call_args.args, ("http://127.0.0.1:11434/api/tags",))
            with patch("oksoko.adapters.local_openai._open_ollama", side_effect=OSError):
                for lang in ("en", "tr"):
                    self.assertEqual(request(lang=lang),
                                     (503, {"error": get_catalog(lang)["setup.ollama_unavailable"]}))

    def test_ollama_catalog_translations(self):
        for key in ("discover", "model", "select", "loading", "empty", "unavailable", "unconfigured",
                    "over_budget", "fit_unknown", "memory"):
            key = f"setup.ollama_{key}"
            self.assertTrue(get_catalog("en")[key])
            self.assertNotEqual(get_catalog("en")[key], get_catalog("tr")[key])

    def test_served_agents_view_renders_ollama_discovery_results(self):
        agents = self.browser_script("/app/js/views/agents.js")
        self.assertIn('id: "agent-ollama"', agents)
        self.assertIn(f'get("{OLLAMA_MODELS_PATH}")', agents)
        self.assertIn("run(discover, error, findModels)", agents)
        self.assertIn('models.map(model => h("li", null, model.name', agents)
        self.assertIn('t("noModels")', agents)


class MediaExtractionTests(unittest.TestCase):
    def setUp(self):
        temp = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root = temp / "workspace"
        self.root.mkdir()
        self.bin = temp / "executables"
        self.bin.mkdir(mode=0o700)
        for name in ("pdftotext", "ffprobe", "ffmpeg", "whisper", "magick"):
            executable = self.bin / name
            executable.write_bytes(b"fixture")
            executable.chmod(0o700)
        self.weights = temp / "tiny.pt"
        self.weights.write_bytes(b"fixture checkpoint")
        self.weights.chmod(0o600)

    def resolver(self, name):
        return self.bin / name

    def extractor(self, runner, **settings):
        return MediaExtractor(self.root, process_runner=runner, **{
            "binary_resolver": self.resolver, "whisper_model": self.weights, **settings,
        })

    def fixture(self, name, data):
        file = self.root / name
        file.write_bytes(data)
        return name

    def test_successful_extractors_use_only_staged_inputs_and_safe_arguments(self):
        pdf = self.fixture("-layout.pdf", b"%PDF-1.4\n")
        audio = self.fixture("-filter.wav", b"RIFF1234WAVE")
        video = self.fixture("-input.mp4", b"1234ftyp")
        image = self.fixture("-write[0].png", b"\x89PNG\r\n\x1a\n")
        calls = []

        def run(argv, *, cwd, env, shell, timeout, max_output_bytes):
            tool = Path(argv[0]).name
            calls.append((tool, cwd))
            self.assertEqual(Path(argv[0]), self.bin / tool)
            self.assertFalse(shell)
            self.assertEqual(cwd.parent, self.root)
            self.assertEqual(stat.S_IMODE(cwd.stat().st_mode), 0o700)
            self.assertEqual(env["HOME"], str(cwd))
            self.assertEqual(env["TMPDIR"], str(cwd))
            self.assertGreater(timeout, 0)
            self.assertLessEqual(timeout, 10)
            self.assertEqual(max_output_bytes, MediaLimits().max_output_bytes)
            for user_filename in (pdf, audio, video, image):
                self.assertFalse(any(user_filename in arg for arg in argv))
            if tool == "pdftotext":
                self.assertEqual(Path(argv[-2]).read_bytes(), (self.root / pdf).read_bytes())
                data = b"An extracted PDF.\n"
            elif tool == "ffprobe":
                self.assertIn("-protocol_whitelist", argv)
                self.assertEqual(Path(argv[-1]), cwd / "input.mp4")
                data = b'{"streams":[{"codec_type":"video"}]}'
            elif tool == "ffmpeg":
                self.assertIn("-nostdin", argv)
                self.assertEqual(Path(argv[argv.index("-i") + 1]).parent, cwd)
                self.assertEqual(Path(argv[-1]), cwd / "audio.wav")
                Path(argv[-1]).write_bytes(b"RIFF1234WAVE")
                data = b""
            elif tool == "whisper":
                self.assertEqual(argv[-2:], ["--", str(cwd / "audio.wav")])
                self.assertEqual(Path(argv[argv.index("--model") + 1]), self.weights)
                self.assertEqual((Path(env["PATH"].split(os.pathsep)[0]) / "ffmpeg").resolve(), self.bin / "ffmpeg")
                (cwd / "audio.txt").write_text("An offline transcript.\n")
                data = b""
            else:
                self.assertIn("PNG:./input.png[0]", argv)
                self.assertIn('domain="delegate" rights="none"', (cwd / "policy.xml").read_text())
                data = b'{"format":"PNG","width":10,"height":20}' if argv[1] == "identify" else b"JPEG bytes"
            return subprocess.CompletedProcess(argv, 0, data)

        extractor = self.extractor(run)
        self.assertEqual(extractor.extract_pdf_text(pdf), "An extracted PDF.\n")
        self.assertEqual(extractor.probe_media(video), {"streams": [{"codec_type": "video"}]})
        self.assertEqual(extractor.extract_audio(video), b"RIFF1234WAVE")
        self.assertEqual(extractor.transcribe_audio(audio), "An offline transcript.\n")
        self.assertEqual(extractor.inspect_image(image), {"format": "PNG", "width": 10, "height": 20})
        self.assertEqual(extractor.convert_image(image, output_format="jpeg"), b"JPEG bytes")
        self.assertEqual([name for name, _ in calls], ["pdftotext", "ffprobe", "ffmpeg", "ffmpeg",
                                                      "whisper", "magick", "magick"])
        self.assertTrue(all(not directory.exists() for _, directory in calls))

    def test_missing_tools_are_structured_errors_and_never_launch(self):
        run = Mock()
        extractor = self.extractor(run, binary_resolver=lambda _: None)
        pdf = self.fixture("input.pdf", b"%PDF-1.4\n")
        wav = self.fixture("input.wav", b"RIFF1234WAVE")
        png = self.fixture("input.png", b"\x89PNG\r\n\x1a\n")
        for method, name, tool in (
            (extractor.extract_pdf_text, pdf, "pdftotext"), (extractor.probe_media, wav, "ffprobe"),
            (extractor.extract_audio, wav, "ffmpeg"), (extractor.transcribe_audio, wav, "whisper"),
            (extractor.inspect_image, png, "magick"), (extractor.convert_image, png, "magick"),
        ):
            with self.subTest(tool=tool), self.assertRaises(MediaPipelineError) as error:
                method(name)
            self.assertEqual((error.exception.code, error.exception.tool), ("missing_tool", tool))
        extractor = self.extractor(run, binary_resolver=lambda name: self.resolver(name) if name == "whisper" else None)
        with self.assertRaises(MediaPipelineError) as error:
            extractor.transcribe_audio(wav)
        self.assertEqual(error.exception.tool, "ffmpeg")
        run.assert_not_called()

    def test_paths_binary_and_input_bounds_are_enforced(self):
        name = self.fixture("input.pdf", b"%PDF-1.4\n")
        (self.root / "symlink.pdf").symlink_to(name)
        (self.root / "outside").symlink_to(self.root.parent, target_is_directory=True)
        alias = self.root.parent / "alias"
        alias.symlink_to(self.root.parent, target_is_directory=True)
        run = Mock()
        extractor = self.extractor(run, limits=MediaLimits(max_bytes={"pdf": 5}))
        for path in ("symlink.pdf", "outside/workspace/input.pdf", "../input.pdf", "C:input.pdf",
                     "dir/../input.pdf", str(self.root / name), name):
            with self.subTest(path=path), self.assertRaises(MediaPipelineError):
                extractor.extract_pdf_text(path)
        hardlink = self.root / "hardlink.pdf"
        hardlink.hardlink_to(self.root / name)
        with self.assertRaisesRegex(MediaPipelineError, "hard links"):
            self.extractor(run).extract_pdf_text("hardlink.pdf")
        hardlink.unlink()
        with self.assertRaisesRegex(MediaPipelineError, "symlink"):
            MediaExtractor(alias / "workspace", process_runner=run).extract_pdf_text(name)
        fake = self.root / "pdftotext"
        fake.write_bytes(b"fixture")
        fake.chmod(0o700)
        symlink = self.bin / "alias"
        symlink.symlink_to(self.resolver("pdftotext"))
        for path in (fake, symlink, "-flag", self.bin / "missing"):
            with self.subTest(path=path), self.assertRaises(MediaPipelineError) as error:
                self.extractor(run, binary_resolver=lambda _: path).extract_pdf_text(name)
            self.assertEqual(error.exception.code, "unsafe_tool")
        run.assert_not_called()

    @unittest.skipIf(os.name == "nt", "POSIX directory mode bits")
    def test_trusted_tool_path_ancestor_directory_modes(self):
        from oksoko.media_pipeline import _trusted_tool_path

        cases = (
            (0o700, True),
            (0o1777, True),
            (0o775, False),
            (0o777, False),
        )
        for mode, accepted in cases:
            with self.subTest(mode=oct(mode)):
                tool_dir = self.bin.parent / f"tools-{mode:o}"
                tool_dir.mkdir(mode=0o700)
                tool = tool_dir / "pdftotext"
                tool.write_bytes(b"fixture")
                tool.chmod(0o700)
                tool_dir.chmod(mode)
                try:
                    if accepted:
                        self.assertEqual(_trusted_tool_path(tool, self.root, executable=True), tool)
                        self.assertEqual(
                            self.extractor(Mock(), binary_resolver=lambda _: tool)._binary("pdftotext", self.root),
                            tool,
                        )
                    else:
                        with self.assertRaisesRegex(
                            ValueError, r"non-sticky group/world-writable parent directory \(mode %04o\)" % mode,
                        ) as direct:
                            _trusted_tool_path(tool, self.root, executable=True)
                        self.assertNotIn(str(tool_dir), str(direct.exception))
                        with self.assertRaises(MediaPipelineError) as error:
                            self.extractor(Mock(), binary_resolver=lambda _: tool)._binary("pdftotext", self.root)
                        self.assertEqual((error.exception.code, error.exception.tool), ("unsafe_tool", "pdftotext"))
                        self.assertIn("non-sticky group/world-writable parent directory", str(error.exception))
                        self.assertNotIn(str(tool_dir), str(error.exception))
                finally:
                    tool_dir.chmod(0o700)

    def test_timeout_output_limits_and_unsafe_output_files(self):
        pdf = self.fixture("input.pdf", b"%PDF-1.4\n")
        wav = self.fixture("input.wav", b"RIFF1234WAVE")
        limits = MediaLimits(timeout_seconds=0.5, max_output_bytes=8)
        runner = Mock(side_effect=subprocess.TimeoutExpired("pdftotext", 0.5))
        with self.assertRaises(MediaPipelineError) as error:
            self.extractor(runner, limits=limits).extract_pdf_text(pdf)
        self.assertEqual((error.exception.code, error.exception.tool), ("timeout", "pdftotext"))
        self.assertLessEqual(runner.call_args.kwargs["timeout"], 0.5)
        self.assertFalse(runner.call_args.kwargs["cwd"].exists())
        runner = Mock(return_value=subprocess.CompletedProcess([], 0, b"x" * 9))
        with self.assertRaises(MediaPipelineError) as error:
            self.extractor(runner, limits=limits).extract_pdf_text(pdf)
        self.assertEqual(error.exception.code, "output_limit")

        for symlink, code in ((False, "output_limit"), (True, "invalid_output")):
            def run(argv, **kwargs):
                output = Path(argv[-1])
                if symlink:
                    output.symlink_to(self.weights)
                else:
                    output.write_bytes(b"x" * 9)
                return subprocess.CompletedProcess(argv, 0, b"")

            with self.subTest(symlink=symlink), self.assertRaises(MediaPipelineError) as error:
                self.extractor(run, limits=limits).extract_audio(wav)
            self.assertEqual(error.exception.code, code)
        self.assertFalse(list(self.root.glob(".oksoko-media-*")))

    def test_input_changed_after_validation_is_refused(self):
        name = self.fixture("input.pdf", b"%PDF-1.4\n")
        run = Mock()

        def change_then_resolve(tool):
            (self.root / name).write_bytes(b"%PDF-1.5\n")
            return self.resolver(tool)

        with self.assertRaisesRegex(MediaPipelineError, "changed"):
            self.extractor(run, binary_resolver=change_then_resolve).extract_pdf_text(name)
        run.assert_not_called()

    @unittest.skipUnless(os.name == "posix", "POSIX bounded runner")
    def test_real_process_runner_bounds_stdout_and_kills_timeouts(self):
        name = self.fixture("input.pdf", b"%PDF-1.4\n")
        binary = self.resolver("pdftotext")
        for code, body in (("output_limit", "os.write(1, b'x' * 4096)"), ("timeout", "time.sleep(10)")):
            binary.write_text(f"#!{sys.executable}\nimport os, time\n{body}\n")
            extractor = MediaExtractor(self.root, binary_resolver=self.resolver,
                                       limits=MediaLimits(max_output_bytes=32, timeout_seconds=0.5))
            with self.subTest(code=code), self.assertRaises(MediaPipelineError) as error:
                extractor.extract_pdf_text(name)
            self.assertEqual(error.exception.code, code)
            self.assertFalse(list(self.root.glob(".oksoko-media-*")))
