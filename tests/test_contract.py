"""Orion Playbook Toolkit app contract: version/status/models list --json, --help, the manifest and its actions.
Nothing here reads secrets.local.json or data/, or talks to an engine: engines and files are replaced."""
import io
import json
import subprocess
import sys
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from benchlm import VERSION, cli, config, contract  # noqa: E402
from benchlm import db as dbm  # noqa: E402
from benchlm.engines.base import AuthRequired  # noqa: E402

PROFILE = {"name": "p", "hash": "h1"}
MACHINE = "TestMac-M0-8GB"


def model(uid, key, size=2 * 1024 ** 3, fp="f1"):
    return {"model_uid": uid, "engine": uid.split(":")[0], "key": key, "_load_key": key, "display_name": key.title(),
            "format": "gguf", "quantization": {"name": "Q4_K_M"}, "size_bytes": size, "fingerprint": fp,
            "source": {"kind": "huggingface", "repo": "acme/" + key}, "description": None}


def fake_engine_class(eid, name, running=True, auth=True, loaded=(), models=(), delay=0.0):
    class Fake:
        def __init__(self, base_url, api_key=""):
            self.id, self.name, self.base_url, self.api_key = eid, name, base_url, api_key

        def available(self):
            time.sleep(delay)
            return running

        def check_auth(self):
            if not auth:
                raise AuthRequired("401")

        def loaded(self):
            return [{"engine": eid, "model_key": k, "config": {"context_length": 8192}} for k in loaded]

        def list_models(self):
            return [dict(m) for m in models]
    return Fake


class NoSecrets:
    """Stands in for config.Secrets so secrets.local.json is never read."""

    def __init__(self, *a, **k):
        pass

    def get(self, section, key, default=""):
        return default


def run_main(argv):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = cli.main(argv)
    return code, out.getvalue(), err.getvalue()


def engines_patch(classes):
    return mock.patch.multiple("benchlm.engines", ENGINE_CLASSES=classes,
                               default_url=lambda eid: f"http://127.0.0.1:1/{eid}")


class VersionTests(unittest.TestCase):
    def test_version_json(self):
        code, out, _ = run_main(["version", "--json"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out), {"tool": "benchmark", "version": VERSION, "contract": 1})

    def test_version_text(self):
        code, out, _ = run_main(["version"])
        self.assertEqual((code, out.strip()), (0, f"benchlm {VERSION}"))

    def test_manifest_agrees(self):
        m = json.loads((ROOT / "orion-tool.json").read_text(encoding="utf-8"))
        self.assertEqual((m["id"], m["contract"], m["kind"], m["ctl"]), (contract.TOOL_ID, contract.CONTRACT, "cli", "bench"))
        self.assertNotIn("mcp", m)
        self.assertNotIn("install", m)
        self.assertIn("status", m["features"])


class HelpTests(unittest.TestCase):
    def test_help_names_contract_commands(self):
        # through the real launcher, as the app runs it
        r = subprocess.run([str(ROOT / "bench"), "--help"], capture_output=True, text=True, timeout=30,
                           stdin=subprocess.DEVNULL, env={"PATH": "/usr/bin:/bin:/usr/local/bin", "NO_COLOR": "1"})
        self.assertEqual(r.returncode, 0, r.stderr)
        for word in ("version", "status", "models", "setup"):
            self.assertRegex(r.stdout, rf"(?<![\w-]){word}(?![\w-])")

    def test_models_without_subcommand_is_usage_error(self):
        code, out, err = run_main(["models"])
        self.assertEqual((code, out), (2, ""))
        self.assertIn("usage", err)


class StatusTests(unittest.TestCase):
    def status(self, classes):
        with engines_patch(classes), mock.patch.object(config, "Secrets", NoSecrets), \
                mock.patch.object(contract, "listening_pids", return_value=[]):
            return run_main(["status", "--json"])

    def test_nothing_running(self):
        classes = {"lmstudio": fake_engine_class("lmstudio", "LM Studio", running=False),
                   "ollama": fake_engine_class("ollama", "Ollama", running=False)}
        code, out, _ = self.status(classes)
        obj = json.loads(out)
        self.assertEqual(code, 0)
        self.assertEqual((obj["installed"], obj["running"]), (True, False))
        self.assertEqual(obj["message"], "No engine is running (LM Studio and Ollama checked).")
        self.assertEqual([e["running"] for e in obj["details"]["engines"]], [False, False])
        self.assertEqual(set(obj) - {"installed", "running", "version", "message", "details", "runs_on", "setup_needed"}, set())
        self.assertIsNone(obj["setup_needed"])  # an engine that is not running is not a missing setup
        self.assertEqual([x["name"] for x in obj["runs_on"]], ["Python"])

    def test_running_and_loaded_and_key_missing(self):
        classes = {"lmstudio": fake_engine_class("lmstudio", "LM Studio", loaded=["a/b"]),
                   "omlx": fake_engine_class("omlx", "oMLX", auth=False)}
        code, out, _ = self.status(classes)
        obj = json.loads(out)
        self.assertEqual(code, 0)
        self.assertFalse(obj["running"])
        self.assertTrue(obj["message"].startswith("LM Studio and oMLX running, 1 model loaded."), obj["message"])
        self.assertTrue(obj["message"].endswith("oMLX needs an API key."), obj["message"])
        self.assertEqual(obj["setup_needed"], "oMLX needs an API key.")
        self.assertIn("run ./bench setup", obj["details"]["engines"][1]["error"])
        self.assertEqual(obj["details"]["loaded"], [{"engine": "lmstudio", "model": "a/b"}])
        omlx = obj["details"]["engines"][1]
        self.assertEqual((omlx["running"], omlx["authorized"]), (True, False))

    def test_a_refused_token_needs_setup_too(self):
        class Saved(NoSecrets):
            def get(self, section, key, default=""):
                return "old-token" if key == "api_key" else default
        with engines_patch({"lmstudio": fake_engine_class("lmstudio", "LM Studio", auth=False)}), \
                mock.patch.object(config, "Secrets", Saved), mock.patch.object(contract, "listening_pids", return_value=[]):
            code, out, _ = run_main(["status", "--json"])
        self.assertEqual((code, json.loads(out)["setup_needed"]), (0, "LM Studio refused the API token."))
        self.assertNotIn("old-token", out)

    def test_a_command_without_the_key_names_setup_first(self):
        from benchlm import engines
        out = io.StringIO()
        with engines_patch({"lmstudio": fake_engine_class("lmstudio", "LM Studio", auth=False)}), redirect_stdout(out):
            self.assertEqual(engines.connect(NoSecrets(), interactive=False), [])
        text = out.getvalue()
        self.assertIn("./bench setup", text)
        self.assertLess(text.index("./bench setup"), text.index("secrets.local.json"))

    def test_stdout_is_one_object_even_when_engines_print(self):
        cls = fake_engine_class("ollama", "Ollama")
        cls.loaded = lambda self: print("chatter from an engine") or []
        code, out, err = self.status({"ollama": cls})
        self.assertEqual(code, 0)
        self.assertEqual(len(out.strip().splitlines()), 1)
        json.loads(out)
        self.assertIn("chatter", err)

    def test_slow_engine_does_not_hold_the_answer(self):
        classes = {"ollama": fake_engine_class("ollama", "Ollama", delay=3)}
        with engines_patch(classes), mock.patch.object(config, "Secrets", NoSecrets):
            t0 = time.monotonic()
            res = contract.probe_engines(deadline_s=0.3)
            self.assertLess(time.monotonic() - t0, 2)
        self.assertIn("did not answer", res[0]["error"])

    def test_unexpected_failure_is_an_error_object(self):
        with mock.patch.object(contract, "probe_engines", side_effect=RuntimeError("boom")):
            code, out, _ = run_main(["status", "--json"])
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out)["error"]["code"], "failed")

    def test_status_without_json_keeps_its_output(self):
        with mock.patch.object(cli, "connect", return_value=[]) as conn, mock.patch.object(cli, "Secrets", NoSecrets):
            code, out, _ = run_main(["status", "--no-input"])
        self.assertEqual(code, 0)
        self.assertIn("engine status", out)
        self.assertIn("No models are loaded.", out)
        conn.assert_called_once()


class ProcessTests(unittest.TestCase):
    """status --json lists the process listening on each local engine's port (spec 0008, AC4)."""

    def status(self, classes, urls, lookup):
        with mock.patch.multiple("benchlm.engines", ENGINE_CLASSES=classes, default_url=lambda eid: urls[eid]), \
                mock.patch.object(config, "Secrets", NoSecrets), \
                mock.patch.object(contract, "listening_pids", side_effect=lookup) as lp:
            code, out, _ = run_main(["status", "--json"])
        self.assertEqual(code, 0)
        return json.loads(out), lp

    def test_local_engine_is_listed(self):
        classes = {"lmstudio": fake_engine_class("lmstudio", "LM Studio", loaded=["a/b"]),
                   "ollama": fake_engine_class("ollama", "Ollama", running=False)}
        urls = {"lmstudio": "http://localhost:1234", "ollama": "http://127.0.0.1:11434"}
        obj, lp = self.status(classes, urls, lambda port: {1234: [4321], 11434: [999]}[port])
        self.assertEqual(obj["processes"], [{"name": "LM Studio", "pid": 4321, "role": "engine"}])
        self.assertEqual(sorted(c.args[0] for c in lp.call_args_list), [1234, 11434])
        self.assertNotIn("_pids", json.dumps(obj))

    def test_engine_on_another_host_has_no_entry(self):
        classes = {"lmstudio": fake_engine_class("lmstudio", "LM Studio"), "omlx": fake_engine_class("omlx", "oMLX")}
        urls = {"lmstudio": "http://192.0.2.20:1234", "omlx": "http://[::1]:8000"}
        obj, lp = self.status(classes, urls, lambda port: [77])
        self.assertEqual(obj["processes"], [{"name": "oMLX", "pid": 77, "role": "engine"}])
        self.assertEqual([c.args[0] for c in lp.call_args_list], [8000])

    def test_failing_lookup_leaves_the_entry_out(self):
        classes = {"ollama": fake_engine_class("ollama", "Ollama")}
        obj, _ = self.status(classes, {"ollama": "http://127.0.0.1:11434"},
                             lambda port: (_ for _ in ()).throw(RuntimeError("lsof broke")))
        self.assertNotIn("processes", obj)
        self.assertTrue(obj["details"]["engines"][0]["running"])

    def test_slow_lookup_is_left_out_within_a_second(self):
        classes = {"ollama": fake_engine_class("ollama", "Ollama")}
        with mock.patch.multiple("benchlm.engines", ENGINE_CLASSES=classes,
                                 default_url=lambda eid: "http://127.0.0.1:11434"), \
                mock.patch.object(config, "Secrets", NoSecrets), \
                mock.patch.object(contract, "listening_pids", side_effect=lambda port: time.sleep(3) or [5]):
            t0 = time.monotonic()
            res = contract.probe_engines(find_pids=True, pid_deadline_s=0.3)
            self.assertLess(time.monotonic() - t0, 1.0)
        self.assertTrue(res[0]["running"])
        self.assertNotIn("_pids", res[0])

    def test_lsof_timeout_or_failure_gives_nothing(self):
        with mock.patch.object(contract.platform, "system", return_value="Darwin"), \
                mock.patch.object(contract.shutil, "which", return_value="/usr/sbin/lsof"):
            with mock.patch.object(contract.subprocess, "run",
                                   side_effect=subprocess.TimeoutExpired("lsof", 1)):
                self.assertEqual(contract.listening_pids(1234), [])
            with mock.patch.object(contract.subprocess, "run", side_effect=OSError("no lsof")):
                self.assertEqual(contract.listening_pids(1234), [])
            done = subprocess.CompletedProcess([], 0, stdout="4321\n4321\n88\n", stderr="")
            with mock.patch.object(contract.subprocess, "run", return_value=done) as run:
                self.assertEqual(contract.listening_pids(1234), [4321, 88])
            self.assertEqual(run.call_args.args[0][1:], ["-nP", "-iTCP:1234", "-sTCP:LISTEN", "-t"])
            self.assertEqual(run.call_args.kwargs["timeout"], contract.PID_LOOKUP_S)

    def test_windows_skips_the_lookup(self):
        with mock.patch.object(contract.platform, "system", return_value="Windows"), \
                mock.patch.object(contract.subprocess, "run") as run:
            self.assertEqual(contract.listening_pids(1234), [])
        run.assert_not_called()

    def test_models_list_does_not_look_up_processes(self):
        classes = {"ollama": fake_engine_class("ollama", "Ollama")}
        with engines_patch(classes), mock.patch.object(config, "Secrets", NoSecrets), \
                mock.patch.object(contract, "listening_pids") as lp:
            contract.probe_engines(want_models=True)
        lp.assert_not_called()

    def test_local_port(self):
        self.assertEqual(contract.local_port("http://localhost:1234"), 1234)
        self.assertEqual(contract.local_port("http://127.0.0.1"), 80)
        self.assertIsNone(contract.local_port("http://studio.lan:1234"))
        self.assertIsNone(contract.local_port("http://127.0.0.1:notaport"))


class ModelsListTests(unittest.TestCase):
    def setUp(self):
        self.done = model("ollama:qwen:7b", "qwen:7b")
        self.new = model("ollama:llama:8b", "llama:8b", size=None)
        db = dbm.empty_db()
        db["machines"][MACHINE] = {}
        db["runs"].append({"run_id": "r1", "model_uid": self.done["model_uid"], "machine_id": MACHINE,
                           "status": "complete", "suite_version": "1", "profile_hash": "h1",
                           "model_fingerprint": "f1", "started_at": "2026-12-01T00:00:00Z"})
        self.db = db

    def models(self, classes, db=None, machine=MACHINE):
        suite = mock.Mock(version="1")
        with engines_patch(classes), mock.patch.object(config, "Secrets", NoSecrets), \
                mock.patch.object(dbm, "load", return_value=db or self.db), \
                mock.patch.object(config, "load_profile", return_value=dict(PROFILE)), \
                mock.patch("benchlm.suite.Suite", return_value=suite), \
                mock.patch.object(contract, "this_machine_id", return_value=machine):
            return run_main(["models", "list", "--json"])

    def test_lists_models_with_benchmark_status(self):
        classes = {"ollama": fake_engine_class("ollama", "Ollama", loaded=["qwen:7b"], models=[self.done, self.new])}
        code, out, _ = self.models(classes)
        self.assertEqual(code, 0)
        models = {m["name"]: m for m in json.loads(out)["models"]}
        self.assertEqual(set(models), {"ollama:qwen:7b", "ollama:llama:8b"})
        q, ll = models["ollama:qwen:7b"], models["ollama:llama:8b"]
        self.assertEqual((q["kind"], q["default"], q["loaded"], q["size_gb"], q["repo"]),
                         ("llm", False, True, 2.0, "acme/qwen:7b"))
        self.assertEqual((q["details"]["benchmarked"], q["details"]["status"]), (True, "done"))
        self.assertEqual((ll["details"]["benchmarked"], ll["details"]["status"], ll["size_gb"], ll["loaded"]),
                         (False, "new", None, False))

    def test_loaded_model_memory_context_and_figure(self):
        classes = {"ollama": fake_engine_class("ollama", "Ollama", loaded=["qwen:7b"], models=[self.done, self.new])}
        code, out, _ = self.models(classes)
        obj = json.loads(out)
        models = {m["name"]: m for m in obj["models"]}
        q, ll = models["ollama:qwen:7b"], models["ollama:llama:8b"]
        self.assertEqual((q["memory_gb"], q["context_length"]), (2.0, 8192))
        self.assertNotIn("memory_gb", ll)
        fig = obj["figures"][0]
        self.assertEqual((fig["label"], fig["value"]), ("Benchmarked", "1 model"))
        self.assertIn("Of the 2 downloaded now, 1 is up to date", fig["help"])

    def test_models_benchmarked_earlier(self):
        classes = {"ollama": fake_engine_class("ollama", "Ollama", models=[self.new])}
        code, out, _ = self.models(classes)
        obj = json.loads(out)
        self.assertEqual([m["name"] for m in obj["models"]], ["ollama:llama:8b"])
        self.assertEqual(obj["earlier"], [{"name": "ollama:qwen:7b", "used_by": ["show", "enrich"]}])
        # one that is still there is not listed twice
        classes = {"ollama": fake_engine_class("ollama", "Ollama", models=[self.done])}
        self.assertEqual(json.loads(self.models(classes)[1])["earlier"], [])

    def test_other_machine_does_not_count(self):
        classes = {"ollama": fake_engine_class("ollama", "Ollama", models=[self.done])}
        code, out, _ = self.models(classes, machine="OtherMac-M9-512GB")
        self.assertFalse(json.loads(out)["models"][0]["details"]["benchmarked"])

    def test_no_engine_gives_empty_list(self):
        code, out, _ = self.models({"ollama": fake_engine_class("ollama", "Ollama", running=False)})
        obj = json.loads(out)
        self.assertEqual((code, obj["models"]), (0, []))
        self.assertIn("None is downloaded", obj["figures"][0]["help"])

    def test_unreadable_results_is_an_error(self):
        with mock.patch.object(dbm, "load", side_effect=ValueError("bad json")):
            code, out, _ = run_main(["models", "list", "--json"])
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out)["error"]["code"], "unreadable_results")

    def test_without_json_is_the_list_command(self):
        with mock.patch.object(cli, "cmd_list", return_value=0) as lst:
            code, _, _ = run_main(["models", "list", "--no-input"])
        self.assertEqual(code, 0)
        self.assertTrue(lst.call_args[0][0].no_input)

    def test_machine_id_from_recorded_machines(self):
        db = {"machines": {"Mac1,1-M0-8GB": {}, "Mac2,2-M0Max-128GB": {}}}
        out = {"machdep.cpu.brand_string": "Apple M0\n", "hw.memsize": str(8 * 1024 ** 3) + "\n"}
        with mock.patch.object(contract.platform, "system", return_value="Darwin"), \
                mock.patch.object(contract, "_run", side_effect=lambda cmd: out[cmd[-1]]):
            self.assertEqual(contract.this_machine_id(db), "Mac1,1-M0-8GB")
            self.assertIsNone(contract.this_machine_id({"machines": {}}))


class ActionTests(unittest.TestCase):
    """Every action in the manifest must parse with the real CLI and must not push or publish."""

    def setUp(self):
        self.manifest = json.loads((ROOT / "orion-tool.json").read_text(encoding="utf-8"))
        self.parser = cli.build_parser()

    def test_required_actions_present(self):
        ids = {a["id"] for a in self.manifest["actions"]}
        self.assertTrue({"run-next", "run", "show", "enrich", "export"} <= ids)
        self.assertTrue(all(a["args"][0] not in ("sync", "publish", "setup") for a in self.manifest["actions"]))
        self.assertTrue(all(a.get("long") for a in self.manifest["actions"] if a["args"][0] in ("run", "enrich")))

    def test_every_param_is_a_real_option(self):
        for a in self.manifest["actions"]:
            argv = list(a["args"])
            for prm in a.get("params", []):
                if prm["type"] == "boolean":
                    argv.append("--" + prm["name"])
                    continue
                value = prm.get("choices", ["2" if prm["type"] in ("integer", "number") else "x"])[0]
                argv += [value] if prm.get("positional") else ["--" + prm["name"], value]
            with self.subTest(action=a["id"]), redirect_stderr(io.StringIO()):
                try:
                    self.parser.parse_args(argv)
                except SystemExit:
                    self.fail(f"{a['id']}: {' '.join(argv)} is not accepted by bench")


if __name__ == "__main__":
    unittest.main()
