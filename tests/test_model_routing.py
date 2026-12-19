#!/usr/bin/env python3
"""Tests for deterministic subagent model routing (no live providers/network)."""
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
MODULE_PATH = ROOT / "files" / "lib" / "model_routing.py"
LAUNCH_SCRIPT = ROOT / "files" / "scripts" / "opencode-parallel-launch"
ROUTING_SCRIPT = ROOT / "files" / "scripts" / "opencode-parallel-routing"


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


mr = load_module("model_routing_under_test", MODULE_PATH)


DEEPSEEK_MODEL = "opencode-go/deepseek-v4.1-flash"
GPT_MODEL = "openai/gpt-6-luna-fast"

DEEPSEEK = mr.ModelInfo(
    provider_id="opencode-go",
    model_id="deepseek-v4.1-flash",
    variants=("low", "high", "max"),
    enabled=True,
    status="ready",
)
GPT = mr.ModelInfo(
    provider_id="openai",
    model_id="gpt-6-luna-fast",
    variants=("none", "low", "medium", "high", "xhigh", "max"),
    enabled=True,
    status="ready",
)
PROVIDER_DEEPSEEK = mr.ProviderInfo(id="opencode-go", activation="enabled")
PROVIDER_OPENAI = mr.ProviderInfo(id="openai", activation="auto")


def pref(model, variant=None):
    provider_id, model_id = model.split("/", 1)
    return mr.ModelPreference(
        model=model,
        provider_id=provider_id,
        model_id=model_id,
        variant=variant,
    )


def make_config(preferences, enabled=True, path="/tmp/model-routing.json"):
    return mr.RoutingConfig(
        enabled=enabled,
        strategy="first-available",
        preferred_models=list(preferences),
        fallback="inherit",
        path=Path(path),
    )


def catalog(models=None, providers=None):
    if models is None:
        models = [DEEPSEEK, GPT]
    if providers is None:
        providers = [PROVIDER_DEEPSEEK, PROVIDER_OPENAI]
    return mr.ModelCatalog(models=list(models), providers=list(providers))


class FakeDiscovery:
    def __init__(self, result):
        self.result = result
        self.calls = 0

    def discover(self):
        self.calls += 1
        if isinstance(self.result, BaseException):
            raise self.result
        return self.result


def write_routing_config(path, routing):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"modelRouting": routing}, indent=2), encoding="utf-8"
    )
    return path


def write_fake_opencode(bin_dir, name="opencode"):
    bin_dir.mkdir(parents=True, exist_ok=True)
    script = bin_dir / name
    script.write_text(
        textwrap.dedent(
            """\
            #!/usr/bin/env python3
            import http.server
            import json
            import os
            import sys

            def serve(args):
                host = "127.0.0.1"
                port = 0
                i = 0
                while i < len(args):
                    if args[i] == "--hostname" and i + 1 < len(args):
                        host = args[i + 1]
                        i += 2
                    elif args[i] == "--port" and i + 1 < len(args):
                        port = int(args[i + 1])
                        i += 2
                    else:
                        i += 1

                class Handler(http.server.BaseHTTPRequestHandler):
                    def do_GET(self):
                        if self.path == "/api/info":
                            body = {"ok": True}
                        elif self.path == "/api/model":
                            body = {
                                "location": {"directory": "/tmp"},
                                "data": [{
                                    "providerID": "opencode-go",
                                    "id": "deepseek-v4.1-flash",
                                    "modelID": "display-name-ignored",
                                    "enabled": True,
                                    "status": "ready",
                                    "variants": [
                                        {"id": "low"}, {"id": "high"}, {"id": "max"}
                                    ],
                                }],
                            }
                        elif self.path == "/api/provider":
                            body = {
                                "location": {"directory": "/tmp"},
                                "data": [{
                                    "id": "opencode-go", "activation": "enabled"
                                }],
                            }
                        else:
                            self.send_response(404)
                            self.end_headers()
                            return
                        raw = json.dumps(body).encode("utf-8")
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(raw)))
                        self.end_headers()
                        self.wfile.write(raw)

                    def log_message(self, *args):
                        pass

                server = http.server.HTTPServer((host, port), Handler)
                try:
                    server.serve_forever()
                finally:
                    server.server_close()
                return 0

            def main():
                args = sys.argv[1:]
                if args and args[0] == "serve":
                    return serve(args[1:])
                if args and args[0] == "models":
                    if args[1:] != ["--standalone"]:
                        print("expected models --standalone", file=sys.stderr)
                        return 2
                    sys.stdout.write("opencode-go/deepseek-v4.1-flash\\n")
                    return 0
                out = os.environ.get("FAKE_OPENCODE_OUT")
                if out:
                    data = {
                        "argv": args,
                        "cwd": os.getcwd(),
                        "env": {
                            "OPENCODE_CONFIG_CONTENT": os.environ.get(
                                "OPENCODE_CONFIG_CONTENT"
                            ),
                            "FAKE_TEST_MARK": os.environ.get("FAKE_TEST_MARK"),
                        },
                    }
                    with open(out, "w", encoding="utf-8") as handle:
                        json.dump(data, handle)
                return 0

            if __name__ == "__main__":
                sys.exit(main())
            """
        ),
        encoding="utf-8",
    )
    os.chmod(script, 0o755)
    return script


def write_failing_serve_opencode(bin_dir):
    bin_dir.mkdir(parents=True, exist_ok=True)
    script = bin_dir / "opencode"
    script.write_text(
        textwrap.dedent(
            """\
            #!/usr/bin/env python3
            import json
            import os
            import sys

            def main():
                args = sys.argv[1:]
                if args and args[0] == "models":
                    sys.stdout.write("opencode-go/deepseek-v4.1-flash\\n")
                    return 0
                if args and args[0] == "serve":
                    return 1
                out = os.environ.get("FAKE_OPENCODE_OUT")
                if out:
                    with open(out, "w", encoding="utf-8") as handle:
                        json.dump({
                            "argv": args,
                            "env": {
                                "OPENCODE_CONFIG_CONTENT": os.environ.get(
                                    "OPENCODE_CONFIG_CONTENT"
                                )
                            },
                        }, handle)
                return 0

            if __name__ == "__main__":
                sys.exit(main())
            """
        ),
        encoding="utf-8",
    )
    os.chmod(script, 0o755)
    return script


def write_sequence_opencode(bin_dir, config):
    bin_dir.mkdir(parents=True, exist_ok=True)
    config_path = bin_dir / "sequence_config.json"
    config_path.write_text(json.dumps(config), encoding="utf-8")
    script = bin_dir / "opencode"
    script.write_text(
        textwrap.dedent(
            """\
            #!/usr/bin/env python3
            import http.server
            import json
            import os
            import sys
            from pathlib import Path

            HERE = Path(__file__).resolve().parent
            CFG = json.loads(
                (HERE / "sequence_config.json").read_text(encoding="utf-8")
            )

            def record_models(args):
                out = CFG.get("record_models")
                if not out:
                    return
                with open(out, "w", encoding="utf-8") as handle:
                    json.dump(
                        {
                            "argv": args,
                            "cwd": os.getcwd(),
                            "env": {
                                "OPENCODE_CONFIG_CONTENT": os.environ.get(
                                    "OPENCODE_CONFIG_CONTENT"
                                ),
                                "OPENCODE_DISABLE_MODELS_FETCH": os.environ.get(
                                    "OPENCODE_DISABLE_MODELS_FETCH"
                                ),
                            },
                        },
                        handle,
                    )

            def serve(args):
                host = "127.0.0.1"
                port = 0
                i = 0
                while i < len(args):
                    if args[i] == "--hostname" and i + 1 < len(args):
                        host = args[i + 1]
                        i += 2
                    elif args[i] == "--port" and i + 1 < len(args):
                        port = int(args[i + 1])
                        i += 2
                    else:
                        i += 1
                state = {"polls": 0, "phase": "early"}
                switch_after = int(CFG.get("switch_after", 6))

                class Handler(http.server.BaseHTTPRequestHandler):
                    def send_json(self, body):
                        raw = json.dumps(body).encode("utf-8")
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(raw)))
                        self.end_headers()
                        self.wfile.write(raw)

                    def do_GET(self):
                        if self.path == "/api/info":
                            self.send_json({"ok": True})
                        elif self.path == "/api/model":
                            state["polls"] += 1
                            if state["polls"] <= switch_after:
                                state["phase"] = "early"
                            else:
                                state["phase"] = "settled"
                            phase = state["phase"]
                            self.send_json({
                                "location": {"directory": "/tmp"},
                                "data": CFG.get(phase + "_models", []),
                            })
                        elif self.path == "/api/provider":
                            phase = state["phase"]
                            self.send_json({
                                "location": {"directory": "/tmp"},
                                "data": CFG.get(phase + "_providers", []),
                            })
                        else:
                            self.send_response(404)
                            self.end_headers()

                    def log_message(self, *args):
                        pass

                server = http.server.HTTPServer((host, port), Handler)
                try:
                    server.serve_forever()
                finally:
                    server.server_close()
                return 0

            def main():
                args = sys.argv[1:]
                if args and args[0] == "models":
                    record_models(args)
                    output = CFG.get("cli_output", "")
                    if output:
                        sys.stdout.write(output)
                    return int(CFG.get("cli_exit", 0))
                if args and args[0] == "serve":
                    return serve(args[1:])
                return 0

            if __name__ == "__main__":
                sys.exit(main())
            """
        ),
        encoding="utf-8",
    )
    os.chmod(script, 0o755)
    return script


def model_entry(provider_id, model_id, variants=("low", "high"), enabled=True, status="ready"):
    return {
        "providerID": provider_id,
        "id": model_id,
        "enabled": enabled,
        "status": status,
        "variants": [{"id": variant} for variant in variants],
    }


def provider_entry(provider_id, activation="enabled"):
    return {"id": provider_id, "activation": activation}


def base_script_env(bin_dir, home):
    env = {
        "PATH": str(bin_dir) + os.pathsep + os.environ.get("PATH", ""),
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "FAKE_TEST_MARK": "keep me",
    }
    return env


def run_script(script, args, env, cwd=None):
    return subprocess.run(
        [sys.executable, "-I", str(script)] + list(args),
        env=env,
        cwd=cwd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=20,
    )


class ConfigTests(unittest.TestCase):
    def setUp(self):
        self._temp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._temp.name)

    def tearDown(self):
        self._temp.cleanup()

    def load(self, data=None, raw=None):
        path = self.tmp / "model-routing.json"
        if raw is not None:
            path.write_text(raw, encoding="utf-8")
        elif data is not None:
            path.write_text(json.dumps(data), encoding="utf-8")
        return mr.load_config(path)

    def test_missing_file_means_disabled(self):
        config = mr.load_config(self.tmp / "nope.json")
        self.assertFalse(config.enabled)
        self.assertEqual(config.preferred_models, [])
        self.assertEqual(config.strategy, "first-available")
        self.assertEqual(config.fallback, "inherit")
        self.assertEqual(config.path, self.tmp / "nope.json")

    def test_valid_config_parses_preferences(self):
        config = self.load(
            {
                "modelRouting": {
                    "enabled": True,
                    "strategy": "first-available",
                    "preferredModels": [
                        {"model": DEEPSEEK_MODEL, "variant": "high"},
                        {"model": GPT_MODEL, "variant": "high"},
                    ],
                    "fallback": "inherit",
                }
            }
        )
        self.assertTrue(config.enabled)
        self.assertEqual(config.strategy, "first-available")
        self.assertEqual(config.fallback, "inherit")
        self.assertEqual(len(config.preferred_models), 2)
        first = config.preferred_models[0]
        self.assertEqual(first.model, DEEPSEEK_MODEL)
        self.assertEqual(first.provider_id, "opencode-go")
        self.assertEqual(first.model_id, "deepseek-v4.1-flash")
        self.assertEqual(first.variant, "high")
        self.assertEqual(first.ref, DEEPSEEK_MODEL + "#high")
        second = config.preferred_models[1]
        self.assertEqual(second.provider_id, "openai")
        self.assertEqual(second.model_id, "gpt-6-luna-fast")

    def test_variant_is_optional(self):
        config = self.load(
            {
                "modelRouting": {
                    "enabled": True,
                    "preferredModels": [{"model": GPT_MODEL}],
                }
            }
        )
        self.assertIsNone(config.preferred_models[0].variant)
        self.assertEqual(config.preferred_models[0].ref, GPT_MODEL)

    def test_empty_preference_list_is_allowed_when_enabled(self):
        config = self.load(
            {"modelRouting": {"enabled": True, "preferredModels": []}}
        )
        self.assertTrue(config.enabled)
        self.assertEqual(config.preferred_models, [])

    def test_disabled_config_needs_no_preferences(self):
        config = self.load({"modelRouting": {"enabled": False}})
        self.assertFalse(config.enabled)
        self.assertEqual(config.preferred_models, [])
        self.assertEqual(config.strategy, "first-available")
        self.assertEqual(config.fallback, "inherit")

    def test_unknown_extra_keys_are_ignored(self):
        config = self.load(
            {
                "other": 1,
                "modelRouting": {
                    "enabled": True,
                    "extra": {"x": 1},
                    "preferredModels": [
                        {"model": DEEPSEEK_MODEL, "variant": "high", "note": "ok"}
                    ],
                },
            }
        )
        self.assertEqual(config.preferred_models[0].model, DEEPSEEK_MODEL)

    def test_malformed_json_reports_path_and_position(self):
        with self.assertRaises(mr.ConfigError) as ctx:
            self.load(raw='{"modelRouting": {')
        message = str(ctx.exception)
        self.assertIn("model-routing.json", message)
        self.assertIn("line", message)
        self.assertIn("column", message)

    def test_top_level_must_be_object(self):
        with self.assertRaisesRegex(mr.ConfigError, "top-level"):
            self.load(raw="[]")

    def test_missing_or_invalid_model_routing(self):
        with self.assertRaisesRegex(mr.ConfigError, "modelRouting"):
            self.load({})
        with self.assertRaisesRegex(mr.ConfigError, "modelRouting"):
            self.load({"modelRouting": []})

    def test_missing_or_invalid_enabled(self):
        with self.assertRaisesRegex(mr.ConfigError, "enabled"):
            self.load({"modelRouting": {}})
        with self.assertRaisesRegex(mr.ConfigError, "boolean"):
            self.load({"modelRouting": {"enabled": "true"}})
        with self.assertRaisesRegex(mr.ConfigError, "boolean"):
            self.load({"modelRouting": {"enabled": 1}})

    def test_unsupported_strategy_and_fallback(self):
        with self.assertRaisesRegex(mr.ConfigError, "strategy"):
            self.load(
                {
                    "modelRouting": {
                        "enabled": True,
                        "strategy": "round-robin",
                        "preferredModels": [],
                    }
                }
            )
        with self.assertRaisesRegex(mr.ConfigError, "strategy"):
            self.load(
                {
                    "modelRouting": {
                        "enabled": True,
                        "strategy": 5,
                        "preferredModels": [],
                    }
                }
            )
        with self.assertRaisesRegex(mr.ConfigError, "fallback"):
            self.load(
                {
                    "modelRouting": {
                        "enabled": True,
                        "fallback": "native",
                        "preferredModels": [],
                    }
                }
            )
        with self.assertRaisesRegex(mr.ConfigError, "fallback"):
            self.load(
                {
                    "modelRouting": {
                        "enabled": True,
                        "fallback": False,
                        "preferredModels": [],
                    }
                }
            )

    def test_preferred_models_required_when_enabled_and_must_be_list(self):
        with self.assertRaisesRegex(mr.ConfigError, "preferredModels"):
            self.load({"modelRouting": {"enabled": True}})
        with self.assertRaisesRegex(mr.ConfigError, "list"):
            self.load(
                {
                    "modelRouting": {
                        "enabled": True,
                        "preferredModels": {"model": GPT_MODEL},
                    }
                }
            )

    def test_preference_entry_shape(self):
        bad_entries = [
            "opencode-go/deepseek-v4.1-flash",
            {},
            {"model": 5},
            {"model": ""},
            {"model": "opencode-go/deepseek-v4.1-flash/v2"},
            {"model": "deepseek-v4.1-flash"},
            {"model": "/deepseek-v4.1-flash"},
            {"model": "opencode-go/"},
            {"model": "opencode-go/deepseek#high"},
            {"model": "opencode-go/deepseek v4"},
            {"model": DEEPSEEK_MODEL, "variant": ""},
            {"model": DEEPSEEK_MODEL, "variant": "hi#gh"},
            {"model": DEEPSEEK_MODEL, "variant": " high"},
            {"model": DEEPSEEK_MODEL, "variant": 5},
        ]
        for entry in bad_entries:
            with self.subTest(entry=entry):
                with self.assertRaises(mr.ConfigError):
                    self.load(
                        {
                            "modelRouting": {
                                "enabled": True,
                                "preferredModels": [entry],
                            }
                        }
                    )

    def test_disabled_still_validates_present_fields(self):
        with self.assertRaisesRegex(mr.ConfigError, "strategy"):
            self.load(
                {"modelRouting": {"enabled": False, "strategy": "bad"}}
            )
        with self.assertRaisesRegex(mr.ConfigError, "preferredModels"):
            self.load(
                {
                    "modelRouting": {
                        "enabled": False,
                        "preferredModels": "not a list",
                    }
                }
            )
        with self.assertRaises(mr.ConfigError):
            self.load(
                {
                    "modelRouting": {
                        "enabled": False,
                        "preferredModels": [{"model": "a/b/c"}],
                    }
                }
            )

    def test_default_config_path_uses_xdg_then_home(self):
        self.assertEqual(
            mr.default_config_path(
                {"XDG_CONFIG_HOME": "/x/cfg", "HOME": "/home/u"}
            ),
            Path("/x/cfg/opencode-parallel-workflow/model-routing.json"),
        )
        self.assertEqual(
            mr.default_config_path({"HOME": "/home/u"}),
            Path("/home/u/.config/opencode-parallel-workflow/model-routing.json"),
        )


class ResolutionTests(unittest.TestCase):
    def resolve(self, preferences, discovery):
        config = make_config(preferences)
        resolution = mr.resolve_config(config, discovery)
        self.assertEqual(discovery.calls, 1)
        return resolution

    def test_both_eligible_selects_first_deepseek(self):
        discovery = FakeDiscovery(catalog())
        resolution = self.resolve(
            [pref(DEEPSEEK_MODEL, "high"), pref(GPT_MODEL, "high")], discovery
        )
        self.assertTrue(resolution.enabled)
        self.assertEqual(resolution.selected_model, DEEPSEEK_MODEL)
        self.assertEqual(resolution.selected_variant, "high")
        self.assertIsNone(resolution.fallback_reason)
        self.assertIsNone(resolution.discovery_error)
        self.assertEqual(resolution.models_discovered, 2)
        self.assertEqual(
            [c.reason for c in resolution.candidates], ["eligible", "eligible"]
        )
        self.assertTrue(all(c.eligible for c in resolution.candidates))

    def test_only_deepseek_available(self):
        resolution = self.resolve(
            [pref(DEEPSEEK_MODEL, "high"), pref(GPT_MODEL, "high")],
            FakeDiscovery(catalog(models=[DEEPSEEK])),
        )
        self.assertEqual(resolution.selected_model, DEEPSEEK_MODEL)
        self.assertFalse(resolution.candidates[1].eligible)
        self.assertEqual(
            resolution.candidates[1].reason, "model not in effective list"
        )

    def test_only_gpt_available(self):
        resolution = self.resolve(
            [pref(DEEPSEEK_MODEL, "high"), pref(GPT_MODEL, "high")],
            FakeDiscovery(catalog(models=[GPT])),
        )
        self.assertEqual(resolution.selected_model, GPT_MODEL)
        self.assertEqual(resolution.candidates[0].reason, "model not in effective list")

    def test_neither_available_falls_back_to_inherit(self):
        resolution = self.resolve(
            [pref(DEEPSEEK_MODEL, "high"), pref(GPT_MODEL, "high")],
            FakeDiscovery(catalog(models=[])),
        )
        self.assertIsNone(resolution.selected)
        self.assertIsNone(resolution.selected_model)
        self.assertIsNone(resolution.selected_variant)
        self.assertIn("inherit", resolution.fallback_reason)
        self.assertEqual(resolution.models_discovered, 0)
        self.assertEqual(
            [c.reason for c in resolution.candidates],
            ["model not in effective list", "model not in effective list"],
        )

    def test_deepseek_without_high_falls_to_gpt(self):
        deepseek = mr.ModelInfo(
            provider_id="opencode-go",
            model_id="deepseek-v4.1-flash",
            variants=("low", "max"),
            enabled=True,
            status="ready",
        )
        resolution = self.resolve(
            [pref(DEEPSEEK_MODEL, "high"), pref(GPT_MODEL, "high")],
            FakeDiscovery(catalog(models=[deepseek, GPT])),
        )
        self.assertEqual(resolution.selected_model, GPT_MODEL)
        reason = resolution.candidates[0].reason
        self.assertIn("variant 'high' unsupported", reason)
        self.assertIn("low", reason)
        self.assertIn("max", reason)
        self.assertTrue(resolution.candidates[1].eligible)

    def test_both_without_high_falls_back_to_inherit(self):
        deepseek = mr.ModelInfo(
            provider_id="opencode-go",
            model_id="deepseek-v4.1-flash",
            variants=("low",),
            enabled=True,
            status="ready",
        )
        gpt = mr.ModelInfo(
            provider_id="openai",
            model_id="gpt-6-luna-fast",
            variants=("low", "max"),
            enabled=True,
            status="ready",
        )
        resolution = self.resolve(
            [pref(DEEPSEEK_MODEL, "high"), pref(GPT_MODEL, "high")],
            FakeDiscovery(catalog(models=[deepseek, gpt])),
        )
        self.assertIsNone(resolution.selected)
        self.assertIn("variant 'high' unsupported", resolution.candidates[0].reason)
        self.assertIn("variant 'high' unsupported", resolution.candidates[1].reason)
        self.assertIn("falling back to inherit", resolution.fallback_reason)

    def test_reversed_order_selects_gpt(self):
        resolution = self.resolve(
            [pref(GPT_MODEL, "high"), pref(DEEPSEEK_MODEL, "high")],
            FakeDiscovery(catalog()),
        )
        self.assertEqual(resolution.selected_model, GPT_MODEL)
        self.assertEqual(resolution.selected_variant, "high")

    def test_unknown_model_skipped_with_reason(self):
        resolution = self.resolve(
            [
                pref("acme/unknown-model", "high"),
                pref(DEEPSEEK_MODEL, "high"),
            ],
            FakeDiscovery(catalog()),
        )
        self.assertEqual(resolution.selected_model, DEEPSEEK_MODEL)
        self.assertEqual(resolution.candidates[0].reason, "model not in effective list")
        self.assertFalse(resolution.candidates[0].eligible)

    def test_model_disabled_reason(self):
        disabled = mr.ModelInfo(
            provider_id="opencode-go",
            model_id="deepseek-v4.1-flash",
            variants=("high",),
            enabled=False,
            status="disabled",
        )
        resolution = self.resolve(
            [pref(DEEPSEEK_MODEL, "high"), pref(GPT_MODEL, "high")],
            FakeDiscovery(catalog(models=[disabled, GPT])),
        )
        self.assertEqual(resolution.selected_model, GPT_MODEL)
        self.assertEqual(resolution.candidates[0].reason, "model disabled")

    def test_provider_disabled_and_missing_reasons(self):
        resolution = self.resolve(
            [pref(DEEPSEEK_MODEL, "high"), pref(GPT_MODEL, "high")],
            FakeDiscovery(
                catalog(
                    providers=[
                        mr.ProviderInfo(id="opencode-go", activation="disabled"),
                        PROVIDER_OPENAI,
                    ]
                )
            ),
        )
        self.assertEqual(resolution.candidates[0].reason, "provider disabled")
        self.assertEqual(resolution.selected_model, GPT_MODEL)

        resolution = self.resolve(
            [pref(DEEPSEEK_MODEL, "high"), pref(GPT_MODEL, "high")],
            FakeDiscovery(catalog(providers=[PROVIDER_OPENAI])),
        )
        self.assertEqual(resolution.candidates[0].reason, "provider unavailable")

    def test_exact_matching_no_fuzzy_and_variant_case_sensitive(self):
        for model in (
            "opencode-go/deepseek",
            "opencode-go/deepseek-v4.1-flash-extra",
            "opencode-go/deepseek-v4.1",
            "OPENCODE-GO/deepseek-v4.1-flash",
            "openai/deepseek-v4.1-flash",
        ):
            with self.subTest(model=model):
                resolution = self.resolve(
                    [pref(model, "high")], FakeDiscovery(catalog())
                )
                self.assertIsNone(resolution.selected)
                self.assertEqual(
                    resolution.candidates[0].reason, "model not in effective list"
                )
        resolution = self.resolve(
            [pref(DEEPSEEK_MODEL, "HIGH")], FakeDiscovery(catalog())
        )
        self.assertIsNone(resolution.selected)
        self.assertIn("variant 'HIGH' unsupported", resolution.candidates[0].reason)

    def test_no_variant_requested_accepts_model_regardless_of_variants(self):
        model = mr.ModelInfo(
            provider_id="opencode-go",
            model_id="deepseek-v4.1-flash",
            variants=(),
            enabled=True,
            status="ready",
        )
        resolution = self.resolve(
            [pref(DEEPSEEK_MODEL)], FakeDiscovery(catalog(models=[model]))
        )
        self.assertEqual(resolution.selected_model, DEEPSEEK_MODEL)
        self.assertIsNone(resolution.selected_variant)

    def test_discovery_error_falls_back_without_raising(self):
        resolution = self.resolve(
            [pref(DEEPSEEK_MODEL, "high")],
            FakeDiscovery(mr.DiscoveryError("private server failed")),
        )
        self.assertIsNone(resolution.selected)
        self.assertIsNone(resolution.selected_model)
        self.assertEqual(resolution.discovery_error, "private server failed")
        self.assertIn("discovery failed", resolution.fallback_reason)
        self.assertIn("inherit", resolution.fallback_reason)
        self.assertEqual(resolution.candidates[0].reason, "discovery failed")
        self.assertEqual(resolution.models_discovered, 0)

    def test_unexpected_discovery_exception_also_falls_back(self):
        resolution = self.resolve(
            [pref(DEEPSEEK_MODEL, "high")],
            FakeDiscovery(RuntimeError("kaboom")),
        )
        self.assertIsNone(resolution.selected)
        self.assertIn("kaboom", resolution.discovery_error)

    def test_malformed_catalog_falls_back(self):
        resolution = self.resolve(
            [pref(DEEPSEEK_MODEL, "high")], FakeDiscovery(object())
        )
        self.assertIsNone(resolution.selected)
        self.assertIn("invalid model catalog", resolution.discovery_error)

    def test_empty_catalog_reports_models_count_and_reason(self):
        resolution = self.resolve([] , FakeDiscovery(catalog(models=[])))
        self.assertIsNone(resolution.selected)
        self.assertEqual(resolution.models_discovered, 0)
        self.assertIn("model catalog is empty", resolution.fallback_reason)
        self.assertIn("inherit", resolution.fallback_reason)

    def test_empty_preferences_enabled_falls_back_to_inherit(self):
        resolution = self.resolve([], FakeDiscovery(catalog()))
        self.assertIsNone(resolution.selected)
        self.assertEqual(resolution.candidates, [])
        self.assertIn("no preferred models configured", resolution.fallback_reason)
        self.assertEqual(resolution.models_discovered, 2)

    def test_custom_preference_order(self):
        resolution = self.resolve(
            [
                pref("acme/one"),
                pref(GPT_MODEL, "max"),
                pref(DEEPSEEK_MODEL, "low"),
            ],
            FakeDiscovery(catalog()),
        )
        self.assertEqual(resolution.selected_model, GPT_MODEL)
        self.assertEqual(resolution.selected_variant, "max")
        self.assertEqual(
            [c.preference.model for c in resolution.candidates],
            ["acme/one", GPT_MODEL, DEEPSEEK_MODEL],
        )
        self.assertEqual(resolution.models_discovered, 2)

    def test_disabled_resolution_skips_discovery(self):
        config = make_config([pref(DEEPSEEK_MODEL, "high")], enabled=False)
        discovery = FakeDiscovery(RuntimeError("must not be called"))
        resolution = mr.resolve_config(config, discovery)
        self.assertEqual(discovery.calls, 0)
        self.assertFalse(resolution.enabled)
        self.assertIsNone(resolution.selected)
        self.assertIsNone(resolution.discovery_error)
        self.assertEqual(resolution.candidates[0].reason, "routing disabled")

    def test_resolution_to_dict_has_expected_keys(self):
        resolution = self.resolve(
            [pref(DEEPSEEK_MODEL, "high"), pref(GPT_MODEL, "high")],
            FakeDiscovery(catalog(models=[DEEPSEEK])),
        )
        data = resolution.to_dict()
        self.assertEqual(
            set(data.keys()),
            {
                "configPath",
                "routing",
                "strategy",
                "fallback",
                "preferredModels",
                "selected",
                "fallbackReason",
                "discovery",
            },
        )
        self.assertEqual(data["configPath"], "/tmp/model-routing.json")
        self.assertEqual(data["routing"], "enabled")
        self.assertEqual(data["strategy"], "first-available")
        self.assertEqual(data["fallback"], "inherit")
        self.assertEqual(
            data["preferredModels"],
            [
                {
                    "model": DEEPSEEK_MODEL,
                    "variant": "high",
                    "eligible": True,
                    "reason": "eligible",
                },
                {
                    "model": GPT_MODEL,
                    "variant": "high",
                    "eligible": False,
                    "reason": "model not in effective list",
                },
            ],
        )
        self.assertEqual(
            data["selected"], {"model": DEEPSEEK_MODEL, "variant": "high"}
        )
        self.assertIsNone(data["fallbackReason"])
        self.assertEqual(data["discovery"], {"modelsFound": 1, "error": None})
        json.dumps(data)  # JSON-safe

    def test_selected_without_variant_to_dict(self):
        resolution = self.resolve([pref(GPT_MODEL)], FakeDiscovery(catalog()))
        self.assertEqual(
            resolution.to_dict()["selected"], {"model": GPT_MODEL, "variant": None}
        )


class OverlayTests(unittest.TestCase):
    def setUp(self):
        self.selected = pref(DEEPSEEK_MODEL, "high")

    def test_build_overlay_sets_exactly_five_subagents(self):
        overlay = mr.build_overlay(self.selected)
        self.assertEqual(set(overlay.keys()), {"agents"})
        agents = overlay["agents"]
        self.assertEqual(set(agents.keys()), set(mr.SUBAGENT_AGENTS))
        self.assertNotIn("orchestrator", agents)
        self.assertNotIn("build", agents)
        expected = {
            "providerID": "opencode-go",
            "model": "deepseek-v4.1-flash",
            "variant": "high",
        }
        for name in mr.SUBAGENT_AGENTS:
            self.assertEqual(agents[name], {"model": expected})
            self.assertNotIn("permissions", agents[name])
            self.assertNotIn("mode", agents[name])

    def test_build_overlay_omits_variant_when_not_requested(self):
        overlay = mr.build_overlay(pref(GPT_MODEL))
        for name in mr.SUBAGENT_AGENTS:
            self.assertEqual(
                overlay["agents"][name],
                {"model": {"providerID": "openai", "model": "gpt-6-luna-fast"}},
            )

    def test_build_overlay_rejects_no_selection(self):
        with self.assertRaises(mr.OverlayError):
            mr.build_overlay(None)

    def test_merge_preserves_unrelated_config_and_agent_settings(self):
        existing = textwrap.dedent(
            """\
            // user's config
            {
              "theme": "dark",
              "provider": {"acme": {"options": {"apiKey": "{env:ACME_KEY}"}}},
              "agents": {
                /* keep these */
                "reviewer": {
                  "mode": "subagent",
                  "permissions": [{"action": "edit", "resource": "*", "effect": "deny"}],
                },
                "build": {
                  "permissions": [{"action": "shell", "resource": "rm *", "effect": "deny"}],
                },
                "explore": {
                  "mode": "subagent",
                  "model": "old/model#low",
                },
              },
            }
            """
        )
        merged_text = mr.merge_config_content(
            existing, mr.build_overlay(self.selected)
        )
        merged = json.loads(merged_text)
        self.assertEqual(merged["theme"], "dark")
        self.assertEqual(
            merged["provider"]["acme"]["options"]["apiKey"], "{env:ACME_KEY}"
        )
        self.assertEqual(
            merged["agents"]["build"],
            {"permissions": [{"action": "shell", "resource": "rm *", "effect": "deny"}]},
        )
        reviewer = merged["agents"]["reviewer"]
        self.assertEqual(reviewer["mode"], "subagent")
        self.assertEqual(
            reviewer["permissions"],
            [{"action": "edit", "resource": "*", "effect": "deny"}],
        )
        self.assertEqual(
            reviewer["model"],
            {
                "providerID": "opencode-go",
                "model": "deepseek-v4.1-flash",
                "variant": "high",
            },
        )
        explore = merged["agents"]["explore"]
        self.assertEqual(explore["mode"], "subagent")
        self.assertEqual(explore["model"], reviewer["model"])
        for name in mr.SUBAGENT_AGENTS:
            self.assertEqual(merged["agents"][name]["model"], reviewer["model"])
        self.assertNotIn("orchestrator", merged["agents"])

    def test_merge_absent_existing_returns_overlay(self):
        overlay = mr.build_overlay(self.selected)
        self.assertEqual(json.loads(mr.merge_config_content(None, overlay)), overlay)
        self.assertEqual(json.loads(mr.merge_config_content("", overlay)), overlay)

    def test_merge_malformed_existing_raises_overlay_error(self):
        overlay = mr.build_overlay(self.selected)
        for existing in (
            "{",
            "not json",
            "[]",
            '"string"',
            '{"a": 1,,}',
            "/* unterminated",
        ):
            with self.subTest(existing=existing):
                with self.assertRaises(mr.OverlayError):
                    mr.merge_config_content(existing, overlay)

    def test_strip_jsonc_keeps_comment_markers_in_strings(self):
        text = '{"url": "http://example.invalid/a//b", "x": 1, // tail\n}'
        self.assertEqual(
            json.loads(mr.strip_jsonc(text)),
            {"url": "http://example.invalid/a//b", "x": 1},
        )

    def test_build_launch_env_fallback_preserves_env_unchanged(self):
        disabled = mr.resolve_config(
            make_config([pref(DEEPSEEK_MODEL, "high")], enabled=False), None
        )
        fallback = mr.resolve_config(
            make_config([pref(GPT_MODEL, "high")]),
            FakeDiscovery(catalog(models=[DEEPSEEK])),
        )
        for resolution in (disabled, fallback):
            base = {
                "PATH": "/bin",
                "OPENCODE_CONFIG_CONTENT": "{malformed on purpose",
            }
            env = mr.build_launch_env(base, resolution)
            self.assertEqual(env, base)
            self.assertIsNot(env, base)

    def test_build_launch_env_selected_merges_without_mutating_base(self):
        resolution = mr.resolve_config(
            make_config([pref(DEEPSEEK_MODEL, "high")]), FakeDiscovery(catalog())
        )
        base = {
            "PATH": "/bin",
            "OPENCODE_CONFIG_CONTENT": '{"theme":"dark","agents":{"build":{"mode":"primary"}}}',
        }
        original = dict(base)
        env = mr.build_launch_env(base, resolution)
        self.assertEqual(base, original)
        merged = json.loads(env["OPENCODE_CONFIG_CONTENT"])
        self.assertEqual(merged["theme"], "dark")
        self.assertEqual(merged["agents"]["build"], {"mode": "primary"})
        for name in mr.SUBAGENT_AGENTS:
            self.assertEqual(
                merged["agents"][name]["model"],
                {
                    "providerID": "opencode-go",
                    "model": "deepseek-v4.1-flash",
                    "variant": "high",
                },
            )

    def test_build_launch_env_raises_only_on_unmergeable_existing(self):
        resolution = mr.resolve_config(
            make_config([pref(DEEPSEEK_MODEL, "high")]), FakeDiscovery(catalog())
        )
        with self.assertRaises(mr.OverlayError):
            mr.build_launch_env(
                {"OPENCODE_CONFIG_CONTENT": "[1,2,3]"}, resolution
            )


class ReportTests(unittest.TestCase):
    def test_text_report_contains_preference_eligibility_selection_and_fallback(self):
        resolution = mr.resolve_config(
            make_config([pref(DEEPSEEK_MODEL, "high"), pref(GPT_MODEL, "high")]),
            FakeDiscovery(catalog(models=[DEEPSEEK])),
        )
        report = mr.format_report(resolution)
        self.assertIn("Model routing: enabled", report)
        self.assertIn("opencode-go/deepseek-v4.1-flash (variant: high)", report)
        self.assertIn("eligible: eligible", report)
        self.assertIn("openai/gpt-6-luna-fast (variant: high)", report)
        self.assertIn("ineligible: model not in effective list", report)
        self.assertIn("Selected model: opencode-go/deepseek-v4.1-flash", report)
        self.assertIn("Selected variant: high", report)
        self.assertIn("Fallback reason: none", report)
        self.assertIn("Discovery models: 1", report)
        self.assertLess(
            report.index(DEEPSEEK_MODEL), report.index(GPT_MODEL)
        )
        lowered = report.lower()
        for secret_word in (
            "password",
            "token",
            "secret",
            "authorization",
            "apikey",
        ):
            self.assertNotIn(secret_word, lowered)

    def test_text_report_includes_fallback_reason_and_discovery_error(self):
        resolution = mr.resolve_config(
            make_config([pref(DEEPSEEK_MODEL, "high")]),
            FakeDiscovery(mr.DiscoveryError("server did not start")),
        )
        report = mr.format_report(resolution)
        self.assertIn("Selected model: none", report)
        self.assertIn("Fallback reason:", report)
        self.assertIn("server did not start", report)
        self.assertIn("inherit", report)
        self.assertIn("Discovery error: server did not start", report)
        self.assertIn("ineligible: discovery failed", report)

    def test_json_report_is_machine_readable_and_secret_free(self):
        resolution = mr.resolve_config(
            make_config([pref(DEEPSEEK_MODEL, "high"), pref(GPT_MODEL, "high")]),
            FakeDiscovery(catalog()),
        )
        report_text = mr.format_report(resolution, as_json=True)
        data = json.loads(report_text)
        self.assertEqual(data, resolution.to_dict())
        self.assertEqual(data["routing"], "enabled")
        self.assertEqual(
            data["selected"], {"model": DEEPSEEK_MODEL, "variant": "high"}
        )
        lowered = report_text.lower()
        for secret_word in (
            "password",
            "token",
            "secret",
            "authorization",
            "apikey",
        ):
            self.assertNotIn(secret_word, lowered)


class FindBinaryTests(unittest.TestCase):
    def setUp(self):
        self._temp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._temp.name)

    def tearDown(self):
        self._temp.cleanup()

    def make_exe(self, path, executable=True):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        os.chmod(path, 0o755 if executable else 0o644)
        return path

    def test_finds_in_path_and_skips_exclude(self):
        first = self.make_exe(self.tmp / "one" / "opencode")
        second = self.make_exe(self.tmp / "two" / "opencode")
        env = {"PATH": f"{first.parent}{os.pathsep}{second.parent}"}
        self.assertEqual(mr.find_opencode_binary(env=env), str(first))
        self.assertEqual(
            mr.find_opencode_binary(exclude=first, env=env), str(second)
        )
        self.assertIsNone(
            mr.find_opencode_binary(exclude=[first, second], env=env)
        )

    def test_skips_non_executable_and_directories(self):
        dir1 = self.tmp / "one"
        (dir1 / "opencode").mkdir(parents=True)
        self.make_exe(self.tmp / "two" / "opencode", executable=False)
        good = self.make_exe(self.tmp / "three" / "opencode")
        env = {
            "PATH": os.pathsep.join(
                [str(dir1), str(self.tmp / "two"), str(self.tmp / "three")]
            )
        }
        self.assertEqual(mr.find_opencode_binary(env=env), str(good))

    def test_returns_none_when_missing_and_uses_env_path_only(self):
        self.assertIsNone(
            mr.find_opencode_binary(env={"PATH": str(self.tmp / "empty")})
        )


class ScriptBehaviorTests(unittest.TestCase):
    def setUp(self):
        self._temp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._temp.name)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.bin_dir = self.tmp / "bin"
        write_fake_opencode(self.bin_dir)
        self.config_path = (
            self.home
            / ".config"
            / "opencode-parallel-workflow"
            / "model-routing.json"
        )
        self.out_path = self.tmp / "opencode-out.json"

    def tearDown(self):
        self._temp.cleanup()

    def env(self):
        env = base_script_env(self.bin_dir, self.home)
        env["FAKE_OPENCODE_OUT"] = str(self.out_path)
        return env

    def test_launcher_disabled_is_transparent_for_args_and_env(self):
        env = self.env()
        env["OPENCODE_CONFIG_CONTENT"] = '{"theme":"keep"}'
        args = ["--help", "--version", "--", "two words", "spaced arg"]
        result = run_script(LAUNCH_SCRIPT, args, env, cwd=str(self.tmp))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertEqual(result.stderr, "")
        self.assertTrue(self.out_path.exists())
        data = json.loads(self.out_path.read_text(encoding="utf-8"))
        self.assertEqual(data["argv"], args)
        self.assertEqual(data["cwd"], str(self.tmp))
        self.assertEqual(data["env"]["OPENCODE_CONFIG_CONTENT"], '{"theme":"keep"}')
        self.assertEqual(data["env"]["FAKE_TEST_MARK"], "keep me")

    def test_launcher_config_error_exits_1_without_launching(self):
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        self.config_path.write_text('{"modelRouting": {', encoding="utf-8")
        result = run_script(LAUNCH_SCRIPT, ["--version"], self.env())
        self.assertEqual(result.returncode, 1)
        self.assertIn("model-routing.json", result.stderr)
        self.assertIn("line", result.stderr)
        self.assertFalse(self.out_path.exists())

    def test_launcher_enabled_success_merges_overlay_and_preserves_args(self):
        write_routing_config(
            self.config_path,
            {
                "enabled": True,
                "strategy": "first-available",
                "preferredModels": [
                    {"model": DEEPSEEK_MODEL, "variant": "high"}
                ],
                "fallback": "inherit",
            },
        )
        env = self.env()
        env["OPENCODE_CONFIG_CONTENT"] = textwrap.dedent(
            """\
            // user content
            {
              "theme": "dark",
              "agents": {
                "reviewer": {
                  "mode": "subagent",
                  "permissions": [{"action": "edit", "resource": "*", "effect": "deny"}],
                },
                "build": {"mode": "primary"},
              },
            }
            """
        )
        args = ["--help", "--", "a b"]
        result = run_script(LAUNCH_SCRIPT, args, env, cwd=str(self.tmp))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        data = json.loads(self.out_path.read_text(encoding="utf-8"))
        self.assertEqual(data["argv"], ["--standalone"] + args)
        merged = json.loads(data["env"]["OPENCODE_CONFIG_CONTENT"])
        self.assertEqual(merged["theme"], "dark")
        self.assertEqual(merged["agents"]["build"], {"mode": "primary"})
        self.assertEqual(merged["agents"]["reviewer"]["mode"], "subagent")
        self.assertEqual(
            merged["agents"]["reviewer"]["permissions"],
            [{"action": "edit", "resource": "*", "effect": "deny"}],
        )
        self.assertNotIn("orchestrator", merged["agents"])
        for name in mr.SUBAGENT_AGENTS:
            self.assertEqual(
                merged["agents"][name]["model"],
                {
                    "providerID": "opencode-go",
                    "model": "deepseek-v4.1-flash",
                    "variant": "high",
                },
            )

    def test_launcher_enabled_malformed_existing_content_warns_and_preserves(self):
        write_routing_config(
            self.config_path,
            {
                "enabled": True,
                "preferredModels": [{"model": DEEPSEEK_MODEL, "variant": "high"}],
            },
        )
        env = self.env()
        malformed = "{this is not json"
        env["OPENCODE_CONFIG_CONTENT"] = malformed
        result = run_script(LAUNCH_SCRIPT, ["--version"], env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("warning", result.stderr.lower())
        self.assertIn("OPENCODE_CONFIG_CONTENT", result.stderr)
        data = json.loads(self.out_path.read_text(encoding="utf-8"))
        self.assertEqual(data["argv"], ["--version"])
        self.assertEqual(data["env"]["OPENCODE_CONFIG_CONTENT"], malformed)

    def test_launcher_enabled_fallback_prints_reason_and_keeps_env(self):
        write_routing_config(
            self.config_path,
            {
                "enabled": True,
                "preferredModels": [{"model": GPT_MODEL, "variant": "high"}],
            },
        )
        env = self.env()
        malformed = "{broken but must survive"
        env["OPENCODE_CONFIG_CONTENT"] = malformed
        result = run_script(LAUNCH_SCRIPT, ["--version"], env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("fell back", result.stderr)
        self.assertIn("inherit", result.stderr)
        self.assertIn("no preferred model eligible", result.stderr)
        data = json.loads(self.out_path.read_text(encoding="utf-8"))
        self.assertEqual(data["argv"], ["--version"])
        self.assertEqual(data["env"]["OPENCODE_CONFIG_CONTENT"], malformed)

    def test_launcher_discovery_failure_falls_back_cleanly(self):
        bad_bin = self.tmp / "badbin"
        write_failing_serve_opencode(bad_bin)
        write_routing_config(
            self.config_path,
            {
                "enabled": True,
                "preferredModels": [{"model": DEEPSEEK_MODEL, "variant": "high"}],
            },
        )
        env = self.env()
        env["PATH"] = str(bad_bin) + os.pathsep + os.environ.get("PATH", "")
        result = run_script(LAUNCH_SCRIPT, ["--version"], env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("discovery", result.stderr)
        self.assertIn("inherit", result.stderr)
        data = json.loads(self.out_path.read_text(encoding="utf-8"))
        self.assertEqual(data["argv"], ["--version"])
        self.assertIsNone(data["env"]["OPENCODE_CONFIG_CONTENT"])

    def test_routing_cli_disabled_text_and_json(self):
        env = self.env()
        result = run_script(ROUTING_SCRIPT, [], env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Model routing: disabled", result.stdout)
        self.assertIn("Preferred models: (none)", result.stdout)
        self.assertIn("Selected model: none", result.stdout)

        result_json = run_script(ROUTING_SCRIPT, ["--json"], env)
        self.assertEqual(result_json.returncode, 0, result_json.stderr)
        data = json.loads(result_json.stdout)
        self.assertEqual(data["routing"], "disabled")
        self.assertIsNone(data["selected"])

    def test_routing_cli_config_error_exit_1(self):
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        self.config_path.write_text(
            '{"modelRouting": {"enabled": "yes"}}', encoding="utf-8"
        )
        result = run_script(ROUTING_SCRIPT, [], self.env())
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, "")
        self.assertIn("boolean", result.stderr)

    def test_routing_cli_usage_error_exit_2(self):
        result = run_script(ROUTING_SCRIPT, ["--not-an-option"], self.env())
        self.assertEqual(result.returncode, 2)
        self.assertIn("usage", result.stderr.lower())

    def test_routing_cli_enabled_reports_selection_and_variant(self):
        write_routing_config(
            self.config_path,
            {
                "enabled": True,
                "strategy": "first-available",
                "preferredModels": [
                    {"model": DEEPSEEK_MODEL, "variant": "high"},
                    {"model": GPT_MODEL, "variant": "high"},
                ],
                "fallback": "inherit",
            },
        )
        env = self.env()
        result = run_script(ROUTING_SCRIPT, [], env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Preferred models:", result.stdout)
        self.assertIn("Selected model: opencode-go/deepseek-v4.1-flash", result.stdout)
        self.assertIn("Selected variant: high", result.stdout)
        self.assertIn("eligible: eligible", result.stdout)
        self.assertIn("model not in effective list", result.stdout)
        self.assertLess(
            result.stdout.index(DEEPSEEK_MODEL), result.stdout.index(GPT_MODEL)
        )
        lowered = result.stdout.lower()
        for secret_word in (
            "password",
            "token",
            "secret",
            "authorization",
            "apikey",
        ):
            self.assertNotIn(secret_word, lowered)

        result_json = run_script(ROUTING_SCRIPT, ["--json"], env)
        self.assertEqual(result_json.returncode, 0, result_json.stderr)
        data = json.loads(result_json.stdout)
        self.assertEqual(
            data["selected"], {"model": DEEPSEEK_MODEL, "variant": "high"}
        )
        self.assertEqual(data["discovery"], {"modelsFound": 1, "error": None})
        self.assertEqual(len(data["preferredModels"]), 2)
        self.assertEqual(
            data["preferredModels"][0],
            {
                "model": DEEPSEEK_MODEL,
                "variant": "high",
                "eligible": True,
                "reason": "eligible",
            },
        )

    def test_routing_cli_enabled_fallback_and_custom_config(self):
        custom = self.tmp / "custom-routing.json"
        write_routing_config(
            custom,
            {
                "enabled": True,
                "preferredModels": [{"model": GPT_MODEL, "variant": "high"}],
            },
        )
        env = self.env()
        result = run_script(
            ROUTING_SCRIPT, ["--config", str(custom), "--json"], env
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(result.stdout)
        self.assertEqual(data["configPath"], str(custom))
        self.assertIsNone(data["selected"])
        self.assertIn("model not in effective list", data["preferredModels"][0]["reason"])
        self.assertIn("inherit", data["fallbackReason"])

    def test_routing_cli_missing_binary_reports_discovery_error(self):
        write_routing_config(
            self.config_path,
            {
                "enabled": True,
                "preferredModels": [{"model": DEEPSEEK_MODEL, "variant": "high"}],
            },
        )
        env = self.env()
        empty = self.tmp / "emptybin"
        empty.mkdir()
        env["PATH"] = str(empty)
        result = run_script(ROUTING_SCRIPT, ["--json"], env)
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(result.stdout)
        self.assertIsNone(data["selected"])
        self.assertIn("not found", data["discovery"]["error"])
        self.assertIn("discovery failed", data["fallbackReason"])

    def test_discovery_class_uses_id_and_variants_and_ignores_modelID(self):
        discovery = mr.OpenCodeDiscovery(str(self.bin_dir / "opencode"), timeout=10)
        cat = discovery.discover()
        self.assertEqual(len(cat.models), 1)
        model = cat.models[0]
        self.assertEqual(model.provider_id, "opencode-go")
        self.assertEqual(model.model_id, "deepseek-v4.1-flash")
        self.assertNotEqual(model.model_id, "display-name-ignored")
        self.assertEqual(tuple(model.variants), ("low", "high", "max"))
        self.assertTrue(model.enabled)
        self.assertEqual(len(cat.providers), 1)
        self.assertEqual(cat.providers[0].id, "opencode-go")
        self.assertEqual(cat.providers[0].activation, "enabled")


class DiscoverySettlementTests(unittest.TestCase):
    def setUp(self):
        self._temp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._temp.name)

    def tearDown(self):
        self._temp.cleanup()

    def settled_catalogs(self):
        early_models = [
            model_entry("openai", f"gpt-early-{i}") for i in range(18)
        ] + [
            model_entry("opencode", f"free-early-{i}") for i in range(90)
        ]
        settled_models = (
            [model_entry("openai", f"gpt-settled-{i}") for i in range(18)]
            + [model_entry("opencode", f"free-settled-{i}") for i in range(10)]
            + [model_entry("opencode-go", f"go-model-{i}") for i in range(29)]
            + [
                model_entry(
                    "opencode-go",
                    "deepseek-v4.1-flash",
                    variants=("low", "high", "max"),
                )
            ]
        )
        cli_output = "".join(
            f"{entry['providerID']}/{entry['id']}\n" for entry in settled_models
        )
        return early_models, settled_models, cli_output

    def test_early_stable_subset_is_not_accepted_before_settled_catalog(self):
        early_models, settled_models, cli_output = self.settled_catalogs()
        self.assertEqual(len(early_models), 108)
        self.assertEqual(len(settled_models), 58)
        bin_dir = self.tmp / "bin"
        write_sequence_opencode(
            bin_dir,
            {
                "cli_output": cli_output,
                "switch_after": 6,
                "early_models": early_models,
                "early_providers": [
                    provider_entry("openai", "auto"),
                    provider_entry("opencode", "enabled"),
                ],
                "settled_models": settled_models,
                "settled_providers": [
                    provider_entry("openai", "auto"),
                    provider_entry("opencode", "enabled"),
                    provider_entry("opencode-go", "enabled"),
                ],
            },
        )
        cat = mr.OpenCodeDiscovery(str(bin_dir / "opencode"), timeout=10).discover()
        self.assertEqual(len(cat.models), 58)
        keys = {model.key for model in cat.models}
        self.assertEqual(
            keys, {f"{entry['providerID']}/{entry['id']}" for entry in settled_models}
        )
        self.assertIn(DEEPSEEK_MODEL, keys)
        deepseek = next(model for model in cat.models if model.key == DEEPSEEK_MODEL)
        self.assertEqual(tuple(deepseek.variants), ("low", "high", "max"))
        self.assertEqual(
            {provider.id for provider in cat.providers},
            {"openai", "opencode", "opencode-go"},
        )

    def test_mismatched_expected_model_set_is_never_accepted(self):
        bin_dir = self.tmp / "bin"
        write_sequence_opencode(
            bin_dir,
            {
                "cli_output": (
                    "opencode-go/deepseek-v4.1-flash\n"
                    "openai/gpt-6-luna-fast\n"
                ),
                "switch_after": 0,
                "early_models": [],
                "early_providers": [],
                "settled_models": [
                    model_entry(
                        "opencode-go",
                        "deepseek-v4.1-flash",
                        variants=("low", "high", "max"),
                    )
                ],
                "settled_providers": [provider_entry("opencode-go", "enabled")],
            },
        )
        discovery = mr.OpenCodeDiscovery(str(bin_dir / "opencode"), timeout=1.0)
        with self.assertRaises(mr.DiscoveryError) as ctx:
            discovery.discover()
        self.assertIn("timed out", str(ctx.exception))
        self.assertIn("settled", str(ctx.exception))

    def test_cli_failure_empty_and_malformed_output_raise_discovery_error(self):
        cases = [
            ({"cli_exit": 3, "cli_output": ""}, "exit status 3"),
            ({"cli_output": " \n\t\n"}, "empty model list"),
            ({"cli_output": "not a model\n"}, "malformed line 1"),
        ]
        for index, (overrides, expected) in enumerate(cases):
            config = {
                "cli_output": "",
                "switch_after": 0,
                "early_models": [],
                "early_providers": [],
                "settled_models": [],
                "settled_providers": [],
            }
            config.update(overrides)
            bin_dir = self.tmp / f"bin-{index}"
            write_sequence_opencode(bin_dir, config)
            discovery = mr.OpenCodeDiscovery(
                str(bin_dir / "opencode"), timeout=5
            )
            with self.subTest(expected=expected):
                with self.assertRaises(mr.DiscoveryError) as ctx:
                    discovery.discover()
                self.assertIn(expected, str(ctx.exception))

    def test_models_command_receives_preserved_env_and_cwd(self):
        _early, settled_models, cli_output = self.settled_catalogs()
        bin_dir = self.tmp / "bin"
        record_path = self.tmp / "models-record.json"
        write_sequence_opencode(
            bin_dir,
            {
                "cli_output": cli_output,
                "record_models": str(record_path),
                "switch_after": 6,
                "early_models": [model_entry("openai", "early-only")],
                "early_providers": [provider_entry("openai", "auto")],
                "settled_models": settled_models,
                "settled_providers": [
                    provider_entry("openai", "auto"),
                    provider_entry("opencode", "enabled"),
                    provider_entry("opencode-go", "enabled"),
                ],
            },
        )
        workdir = self.tmp / "work"
        workdir.mkdir()
        with mock.patch.dict(
            os.environ,
            {
                "OPENCODE_CONFIG_CONTENT": '{"theme":"keep"}',
                "OPENCODE_DISABLE_MODELS_FETCH": "0",
            },
            clear=False,
        ):
            cat = mr.OpenCodeDiscovery(
                str(bin_dir / "opencode"), cwd=str(workdir), timeout=10
            ).discover()
        self.assertEqual(len(cat.models), 58)
        record = json.loads(record_path.read_text(encoding="utf-8"))
        self.assertEqual(record["argv"], ["models", "--standalone"])
        self.assertEqual(record["cwd"], str(workdir))
        self.assertEqual(
            record["env"]["OPENCODE_CONFIG_CONTENT"], '{"theme":"keep"}'
        )
        self.assertEqual(record["env"]["OPENCODE_DISABLE_MODELS_FETCH"], "1")

    def test_settled_tracker_requires_expected_keys_providers_and_stability(self):
        early = [mr.ModelInfo("opencode", "early", variants=("low",))]
        tracker = mr._SettledCatalogTracker({DEEPSEEK.key}, required_stable=3)
        for _ in range(5):
            self.assertIsNone(
                tracker.observe(early, [mr.ProviderInfo("opencode", "enabled")])
            )
        self.assertIsNone(tracker.observe([DEEPSEEK], [PROVIDER_DEEPSEEK]))
        self.assertIsNone(tracker.observe([DEEPSEEK], []))
        self.assertIsNone(tracker.observe([DEEPSEEK], [PROVIDER_DEEPSEEK]))
        self.assertIsNone(tracker.observe([DEEPSEEK], [PROVIDER_DEEPSEEK]))
        self.assertIsNone(
            tracker.observe(
                [DEEPSEEK], [mr.ProviderInfo("opencode-go", "disabled")]
            )
        )
        for _ in range(2):
            self.assertIsNone(tracker.observe([DEEPSEEK], [PROVIDER_DEEPSEEK]))
        accepted = tracker.observe([DEEPSEEK], [PROVIDER_DEEPSEEK])
        self.assertIsNotNone(accepted)
        self.assertEqual([model.key for model in accepted.models], [DEEPSEEK.key])
        self.assertEqual([provider.id for provider in accepted.providers], ["opencode-go"])


class DiscoveryParserTests(unittest.TestCase):
    def test_expected_models_output_parsing(self):
        keys = mr._parse_expected_models_output(
            "\n opencode-go/deepseek-v4.1-flash \r\nopenai/gpt-6-luna-fast\n\n"
        )
        self.assertEqual(
            keys,
            {"opencode-go/deepseek-v4.1-flash", "openai/gpt-6-luna-fast"},
        )
        for malformed in ("", " \n\t\n", "not-a-model\n", "a/b/c\n", "a/ \n", "a b/c\n"):
            with self.subTest(output=malformed):
                with self.assertRaises(mr.DiscoveryError):
                    mr._parse_expected_models_output(malformed)

    def test_malformed_payloads_raise_discovery_error(self):
        with self.assertRaises(mr.DiscoveryError):
            mr._parse_models_payload({"data": "not a list"})
        with self.assertRaises(mr.DiscoveryError):
            mr._parse_models_payload({"data": [{"providerID": "p"}]})
        with self.assertRaises(mr.DiscoveryError):
            mr._parse_models_payload(
                {"data": [{"providerID": "p", "id": "m", "enabled": "yes"}]}
            )
        with self.assertRaises(mr.DiscoveryError):
            mr._parse_providers_payload({"data": {}})
        with self.assertRaises(mr.DiscoveryError):
            mr._parse_providers_payload({"data": [{"id": "p"}]})

    def test_models_payload_identifies_by_providerID_and_id(self):
        models = mr._parse_models_payload(
            {
                "data": [
                    {
                        "providerID": "p",
                        "id": "real-id",
                        "modelID": "other",
                        "enabled": False,
                        "status": "disabled",
                        "variants": [{"id": "high"}],
                    }
                ]
            }
        )
        self.assertEqual(models[0].provider_id, "p")
        self.assertEqual(models[0].model_id, "real-id")
        self.assertEqual(models[0].key, "p/real-id")
        self.assertFalse(models[0].enabled)
        self.assertEqual(mr._variant_ids(models[0]), ["high"])


class LaunchArgumentTests(unittest.TestCase):
    def assertInject(self, args, target):
        analysis = mr.analyze_launch_args(args)
        self.assertEqual(analysis.target, target)
        self.assertTrue(analysis.injectable)
        self.assertTrue(analysis.inject_standalone)
        self.assertFalse(analysis.has_standalone)
        self.assertFalse(analysis.has_server)

    def assertNoInject(self, args, target):
        analysis = mr.analyze_launch_args(args)
        self.assertEqual(analysis.target, target)
        self.assertFalse(analysis.inject_standalone)

    def test_root_tui_and_global_flags_inject(self):
        for args in ([], ["/some/dir"], ["--prompt", "hi"], ["-c"]):
            with self.subTest(args=args):
                self.assertInject(args, "root")

    def test_injectable_subcommands(self):
        cases = [
            (["run"], "run"),
            (["run", "--agent", "explore", "hello"], "run"),
            (["mini"], "mini"),
            (["api"], "api"),
            (["debug", "agents"], "debug agents"),
            (["debug", "config"], "debug config"),
            (["--log-level", "debug", "run", "--agent", "explore"], "run"),
            (["--session", "abc", "run"], "run"),
        ]
        for args, target in cases:
            with self.subTest(args=args):
                self.assertInject(args, target)

    def test_non_injectable_subcommands(self):
        cases = [
            (["debug", "paths"], "debug paths"),
            (["debug", "heap-dump"], "debug heap-dump"),
            (["service", "status"], "service"),
            (["serve"], "serve"),
            (["upgrade"], "upgrade"),
            (["auth", "list"], "auth"),
            (["models"], "models"),
            (["session", "list"], "session"),
            (["mcp", "add"], "mcp"),
            (["plugin", "remove"], "plugin"),
        ]
        for args, target in cases:
            with self.subTest(args=args):
                analysis = mr.analyze_launch_args(args)
                self.assertEqual(analysis.target, target)
                self.assertNoInject(args, target)
                self.assertFalse(analysis.injectable)

    def test_existing_standalone_is_not_duplicated(self):
        for args, target in (
            (["--standalone", "run"], "run"),
            (["run", "--standalone"], "run"),
            (["--standalone", "debug", "agents"], "debug agents"),
        ):
            with self.subTest(args=args):
                analysis = mr.analyze_launch_args(args)
                self.assertEqual(analysis.target, target)
                self.assertTrue(analysis.has_standalone)
                self.assertFalse(analysis.inject_standalone)

    def test_standalone_after_terminator_still_injects(self):
        analysis = mr.analyze_launch_args(["run", "--", "--standalone"])
        self.assertEqual(analysis.target, "run")
        self.assertFalse(analysis.has_standalone)
        self.assertTrue(analysis.inject_standalone)

    def test_server_disables_injection_without_changing_args(self):
        for args in (
            ["--server", "http://127.0.0.1:49374"],
            ["--server=http://127.0.0.1:49374"],
            ["--server", "http://127.0.0.1:49374", "run"],
            ["run", "--server=http://127.0.0.1:49374"],
            ["--server", "http://a", "--server=http://b"],
        ):
            with self.subTest(args=args):
                analysis = mr.analyze_launch_args(args)
                self.assertTrue(analysis.has_server)
                self.assertFalse(analysis.inject_standalone)

    def test_server_after_terminator_is_not_a_server_flag(self):
        analysis = mr.analyze_launch_args(["run", "--", "--server", "x"])
        self.assertFalse(analysis.has_server)
        self.assertTrue(analysis.inject_standalone)

    def test_value_taking_global_flags_are_skipped_before_subcommand(self):
        analysis = mr.analyze_launch_args(
            ["--completions", "bash", "--prompt", "hi", "--log-level", "debug", "run"]
        )
        self.assertEqual(analysis.target, "run")
        self.assertTrue(analysis.inject_standalone)

    def test_unknown_first_positional_is_root_directory(self):
        analysis = mr.analyze_launch_args(["/tmp/project"])
        self.assertEqual(analysis.target, "root")
        self.assertTrue(analysis.inject_standalone)


class LaunchScriptStandaloneTests(unittest.TestCase):
    def setUp(self):
        self._temp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._temp.name)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.bin_dir = self.tmp / "bin"
        write_fake_opencode(self.bin_dir)
        self.config_path = (
            self.home
            / ".config"
            / "opencode-parallel-workflow"
            / "model-routing.json"
        )
        self.out_path = self.tmp / "opencode-out.json"

    def tearDown(self):
        self._temp.cleanup()

    def env(self):
        env = base_script_env(self.bin_dir, self.home)
        env["FAKE_OPENCODE_OUT"] = str(self.out_path)
        return env

    def enable_routing(self):
        write_routing_config(
            self.config_path,
            {
                "enabled": True,
                "preferredModels": [
                    {"model": DEEPSEEK_MODEL, "variant": "high"}
                ],
            },
        )

    def read_out(self):
        return json.loads(self.out_path.read_text(encoding="utf-8"))

    def test_enabled_injects_standalone_and_preserves_all_args_in_order(self):
        self.enable_routing()
        args = ["run", "--agent", "explore", "--", "two words", "--server", "x"]
        result = run_script(LAUNCH_SCRIPT, args, self.env(), cwd=str(self.tmp))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        data = self.read_out()
        self.assertEqual(data["argv"], ["--standalone"] + args)
        self.assertEqual(
            data["env"]["OPENCODE_CONFIG_CONTENT"] is not None, True
        )

    def test_enabled_existing_standalone_not_duplicated_and_overlay_applies(self):
        self.enable_routing()
        args = ["debug", "agents", "--standalone"]
        result = run_script(LAUNCH_SCRIPT, args, self.env())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        data = self.read_out()
        self.assertEqual(data["argv"], args)
        self.assertIsNotNone(data["env"]["OPENCODE_CONFIG_CONTENT"])

    def test_enabled_non_injectable_target_gets_no_standalone(self):
        self.enable_routing()
        args = ["debug", "paths"]
        result = run_script(LAUNCH_SCRIPT, args, self.env())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        data = self.read_out()
        self.assertEqual(data["argv"], args)
        self.assertIsNotNone(data["env"]["OPENCODE_CONFIG_CONTENT"])

    def test_enabled_server_warns_and_preserves_env_byte_for_byte(self):
        self.enable_routing()
        original = '{ // keep\n "theme": "dark" }'
        for args in (
            ["--server", "http://127.0.0.1:49374", "run"],
            ["run", "--server=http://127.0.0.1:49374"],
        ):
            with self.subTest(args=args):
                self.out_path.unlink(missing_ok=True)
                env = self.env()
                env["OPENCODE_CONFIG_CONTENT"] = original
                result = run_script(LAUNCH_SCRIPT, args, env)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("--server", result.stderr)
                self.assertIn("warning", result.stderr.lower())
                data = self.read_out()
                self.assertEqual(data["argv"], args)
                self.assertEqual(
                    data["env"]["OPENCODE_CONFIG_CONTENT"], original
                )

    def test_disabled_and_fallback_do_not_inject_standalone(self):
        args = ["run", "hello"]
        result = run_script(LAUNCH_SCRIPT, args, self.env())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.read_out()["argv"], args)
        self.assertIsNone(self.read_out()["env"]["OPENCODE_CONFIG_CONTENT"])

        write_routing_config(
            self.config_path,
            {
                "enabled": True,
                "preferredModels": [{"model": GPT_MODEL, "variant": "high"}],
            },
        )
        self.out_path.unlink()
        result = run_script(LAUNCH_SCRIPT, args, self.env())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("fell back", result.stderr)
        self.assertEqual(self.read_out()["argv"], args)

    def test_malformed_existing_content_does_not_inject_standalone(self):
        self.enable_routing()
        env = self.env()
        env["OPENCODE_CONFIG_CONTENT"] = "{broken"
        args = ["run", "hello"]
        result = run_script(LAUNCH_SCRIPT, args, env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("warning", result.stderr.lower())
        data = self.read_out()
        self.assertEqual(data["argv"], args)
        self.assertEqual(data["env"]["OPENCODE_CONFIG_CONTENT"], "{broken")


if __name__ == "__main__":
    unittest.main(verbosity=2)
