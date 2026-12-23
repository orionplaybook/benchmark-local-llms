"""Enrichment fixes of 2026-12-07 (Qwen4 35B A3B): Hugging Face eval results, links to other models, parameter
counts, and LM Studio's engine.   python3 -m unittest discover -s tests   (from benchmark-local-llms/).
Nothing here reaches the network or writes outside a temporary folder: every source is mocked."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from benchlm import enrich  # noqa: E402
from benchlm.engines import lmstudio  # noqa: E402
from benchlm.enrich import sources  # noqa: E402
from benchlm.enrich.cardparse import extract_benchmarks  # noqa: E402

REPO = "Qwen/Qwen4-35B-A3B"

# A card like Qwen4's: the benchmark table is an image, the parameters are stated in a list, and it links the
# blog of a bigger sibling model.
CARD = """---
license: apache-2.0
pipeline_tag: image-text-to-text
---
# Qwen4-35B-A3B

Read about the family on [our blog](https://qwen.ai/blog?id=qwen4-max) and run it with
[GitHub](https://github.com/QwenLM/Qwen4).

## Model Overview
- Language Model
    - Number of Parameters: 35B with 3B activated, plus 20B n-gram embedding and 2B MTP
    - Number of Experts: 256

## Benchmark Results

![Qwen4-35B-A3B Benchmark Results](https://example.invalid/qwen4-35ba3b/score.png)
"""

CONFIG = {"text_config": {"num_experts": 256, "num_experts_per_tok": 8, "moe_intermediate_size": 512,
                          "num_hidden_layers": 40, "hidden_size": 2048}}

INFO = {"id": REPO, "cardData": {"license": "apache-2.0"}, "tags": ["eval-results"], "createdAt": "2026-12-03T00:00:00Z",
        "safetensors": {"total": 56_823_261_843}, "pipeline_tag": "image-text-to-text", "model-index": None}


def _eval(file, did, task, value, source, notes, pr=47):
    e = {"filename": file, "verified": False,
         "data": {"dataset": {"id": did, "task_id": task}, "value": value, "source": source, "notes": notes}}
    if pr is not None:
        e["pullRequest"] = pr
    return e


CARD_SRC = {"url": f"https://huggingface.co/{REPO}", "name": "Model Card"}
EVALS = [
    _eval(".eval_results/gpqa.yaml", "Idavidrein/gpqa", "diamond", 86.9, CARD_SRC, "GPQA Diamond."),
    _eval(".eval_results/deep-swe.yaml", "datacurve/deep-swe", "deep_swe", 61.8, CARD_SRC, "DeepSWE v1.1."),
    _eval(".eval_results/terminal-bench-4.1.yaml", "harborframework/terminal-bench", "terminalbench_4_1", 21.2,
          {"url": "https://artificialanalysis.ai/", "name": "Artificial Analysis (Terminal-Bench 4.1)"},
          "Scored by Artificial Analysis, not the model authors."),
    _eval(".eval_results/lhtb2_solved.yaml", "IntelligenceLab/Long-Horizon-Terminal-Bench", "lhtb2_solved", 13,
          {"url": "https://github.com/example/LHTB/issues/38", "name": "LHTB GitHub issue"},
          "13/77 tasks solved at reward >= 0.95 (pass@0.95); LHTB 2.0 (77 tasks)"),
    _eval(".eval_results/ple.yaml", "google/physical-engineerings-last-exam", "overall-score", 24.8,
          {"url": "https://github.com/example/ple-results.md", "name": "harbor-hf-jobs PLE results"},
          "Harness: Codex 0.162.1 (reasoning effort high), 6-hour limit per task."),
    _eval(".eval_results/ple.yaml", "google/physical-engineerings-last-exam", "overall-score", 27.7,
          {"url": "https://github.com/example/ple-results.md", "name": "harbor-hf-jobs PLE results"},
          "Harness: Harbor terminus-2 with a 150-turn cap, no image input."),
]

MODEL = {"model_uid": "lmstudio:qwen/qwen4-35b-a3b@4bit", "engine": "lmstudio", "key": "qwen/qwen4-35b-a3b",
         "variant": "4bit", "display_name": "Qwen4 35B A3B", "publisher": "qwen", "params_total_b": 35.0,
         "params_active_b": 3.0, "params_active_source": "name", "is_moe": True, "format": "mlx",
         "capabilities": {"vision": True}}


class NoSecrets:
    def get(self, *_):
        return ""


def run_enrich(model=MODEL, card=CARD, evals=EVALS, pr_status="open", info=INFO):
    fetched = []

    def fetch(url):
        fetched.append(url)
        return "<html><title>Qwen4-35B-A3B recipe</title><body>no scores</body></html>"

    with mock.patch.object(sources, "find_hf_repo", return_value={"repo": REPO, "score": 1, "candidates": [REPO]}), \
            mock.patch.object(sources, "hf_model_info", return_value=info), \
            mock.patch.object(sources, "hf_readme", return_value=card), \
            mock.patch.object(sources, "hf_config", return_value=CONFIG), \
            mock.patch.object(sources, "hf_eval_results", return_value=evals), \
            mock.patch.object(sources, "hf_pr_status", return_value=pr_status), \
            mock.patch.object(sources, "fetch_page", side_effect=fetch), \
            mock.patch.object(sources, "epoch_benchmarks", return_value=[]), \
            mock.patch.object(sources, "search", side_effect=AssertionError("no web search in tests")):
        pub = enrich.enrich_model(dict(model), NoSecrets(), refresh=False, web=False, verbose=False)
    return pub, fetched


class EvalResultsTests(unittest.TestCase):
    def test_image_card_has_no_table_scores(self):
        self.assertEqual(extract_benchmarks(CARD, ["Qwen4-35B-A3B"]), [])

    def test_open_pull_request_results_are_kept_marked_unmerged_with_their_sources(self):
        pub, _ = run_enrich()
        by = {b["name"]: b for b in pub["benchmarks"]}
        g = by["GPQA Diamond"]
        self.assertEqual((g["score"], g["method"], g["unmerged"], g["pull_request"], g["verified"]),
                         (86.9, "hf-eval-pr", True, 47, False))
        self.assertEqual(g["source_name"], "Model Card")
        self.assertEqual(g["pr_url"], f"https://huggingface.co/{REPO}/discussions/47")
        self.assertEqual(by["DeepSWE"]["score"], 61.8)
        self.assertEqual(by["Terminal-Bench"]["source_name"], "Artificial Analysis (Terminal-Bench 4.1)")
        lhtb = by["LHTB (Long-Horizon Terminal-Bench)"]
        self.assertEqual((lhtb["score"], lhtb["unit"]), (13.0, "of 77 tasks"))   # a count, not a percentage
        # both harness setups of the same benchmark are kept, labeled
        self.assertEqual(by["Physical Engineering Last Exam (Codex 0.162.1)"]["score"], 24.8)
        self.assertEqual(by["Physical Engineering Last Exam (Harbor terminus-2)"]["score"], 27.7)
        self.assertIn("hf eval results: 6 of 6 values kept (known benchmarks) (6 from unmerged pull requests)", pub["sources_tried"])

    def test_merged_results_and_closed_pull_requests(self):
        merged = [dict(e, pullRequest=None) for e in EVALS[:1]]
        for e in merged:
            del e["pullRequest"]
        pub, _ = run_enrich(evals=merged + EVALS[1:2], pr_status="closed")
        names = {b["name"]: b for b in pub["benchmarks"]}
        self.assertEqual((names["GPQA Diamond"]["method"], names["GPQA Diamond"]["unmerged"]), ("hf-eval", False))
        self.assertNotIn("DeepSWE", names)      # proposed in a pull request that was closed unmerged

    def test_repeated_runs_are_labeled_by_source_and_counted_once(self):
        a = _eval("a.yaml", "Idavidrein/gpqa", "diamond", 58.0, {"name": "Community run A"}, "", pr=1)
        b = _eval("b.yaml", "Idavidrein/gpqa", "diamond", 67.1, {"name": "Community run B"}, "", pr=2)
        c = _eval("c.yaml", "Idavidrein/gpqa", "diamond", 66.0, {"name": "Community run B"}, "", pr=3)
        pub, _ = run_enrich(evals=[a, b, c])
        names = sorted(b["name"] for b in pub["benchmarks"])
        self.assertEqual(names, ["GPQA Diamond (Community run A)", "GPQA Diamond (Community run B #1)",
                                 "GPQA Diamond (Community run B #2)"])
        self.assertEqual({b["variant_of"] for b in pub["benchmarks"]}, {"GPQA Diamond"})

    def test_unknown_pull_request_status_drops_its_results(self):
        rows = sources.eval_results_benchmarks(EVALS[:1], {})
        self.assertEqual(rows, [])

    def test_an_independent_score_wins_over_an_unmerged_one(self):
        rows = [enrich._norm_entry({"raw_name": "GPQA Diamond", "score": 80.0}, "api", "https://aa", "base"),
                enrich._norm_entry({"raw_name": "gpqa diamond", "score": 86.9, "unmerged": True}, "hf-eval-pr", "u", "base")]
        merged = enrich._merge(rows)
        self.assertEqual([(b["name"], b["score"]) for b in merged], [("GPQA Diamond", 80.0)])


class LinkIdentityTests(unittest.TestCase):
    NAMES = ["qwen4-35b-a3b", "Qwen4-35B-A3B", "Qwen4 35B A3B"]

    def test_sibling_model_pages_are_rejected_with_a_reason(self):
        why = sources.page_model_mismatch("https://qwen.ai/blog?id=qwen4-max", "", self.NAMES)
        self.assertIn("qwen4-max", why)
        self.assertIn("variant", why)
        self.assertIn("size", sources.page_model_mismatch("https://example.org/Qwen4-397B-A17B", "", self.NAMES))
        self.assertIn("version", sources.page_model_mismatch("https://qwen.ai/blog?id=qwen3.5", "", self.NAMES))
        page = "<html><head><title>Qwen4-Max: our biggest model</title></head></html>"
        self.assertIn("variant", sources.page_model_mismatch("https://qwen.ai/research/post", page, self.NAMES))

    def test_pages_about_this_model_or_no_model_are_kept(self):
        for url in ("https://recipes.vllm.ai/Qwen/Qwen4-35B-A3B", "https://github.com/vllm-project/vllm/pull/34330",
                    "https://qwen.ai/blog?id=qwen4", "https://example.org/Qwen4-35B-A3B-Instruct"):
            self.assertIsNone(sources.page_model_mismatch(url, "", self.NAMES), url)

    def test_enrich_never_fetches_or_extracts_from_the_other_model(self):
        pub, fetched = run_enrich(evals=[])      # card links are only followed when other sources found little
        self.assertIn("https://github.com/QwenLM/Qwen4", fetched)
        self.assertNotIn("https://qwen.ai/blog?id=qwen4-max", fetched)
        self.assertNotIn("https://qwen.ai/blog?id=qwen4-max", [p["url"] for p in pub["_pages"]])
        rej = pub["rejected_links"]
        self.assertEqual(rej[0]["url"], "https://qwen.ai/blog?id=qwen4-max")
        self.assertIn("variant", rej[0]["reason"])
        self.assertTrue(any(s.startswith("rejected https://qwen.ai/blog?id=qwen4-max") for s in pub["sources_tried"]))


class ParamsTests(unittest.TestCase):
    def test_card_wording_with_activated(self):
        self.assertEqual(sources.params_from_card("Number of Parameters: 35B with 3B activated, plus 20B", 35), (35, 3))

    def test_name_beats_safetensors_total_and_config_estimate(self):
        pub, _ = run_enrich()
        self.assertEqual((pub["params_b"], pub["params_source"], pub["params_safetensors_b"]), (35.0, "name", 56.82))
        self.assertEqual((pub["moe"]["params_active_b"], pub["moe"]["active_source"]), (3.0, "model card"))
        fields = {c["field"]: c for c in pub["params_conflicts"]}
        self.assertEqual((fields["params_b"]["kept"], fields["params_b"]["other"]), (35.0, 56.82))

    def test_name_beats_a_config_estimate_when_the_card_says_nothing(self):
        card = "# A mixture-of-experts model\n\nNo parameter counts stated here.\n"
        pub, _ = run_enrich(card=card)
        moe = pub["moe"]
        self.assertEqual((moe["params_active_b"], moe["active_source"]), (3.0, "name"))
        c = [c for c in pub["params_conflicts"] if c["field"] == "params_active_b"]
        self.assertEqual(len(c), 1)
        self.assertEqual(c[0]["other_source"], "estimated from config.json")

    def test_safetensors_total_is_kept_when_it_agrees_with_the_name(self):
        info = dict(INFO, safetensors={"total": 35_950_000_000})
        pub, _ = run_enrich(info=info)
        self.assertEqual((pub["params_b"], pub["params_source"]), (35.95, "safetensors"))
        self.assertFalse([c for c in pub.get("params_conflicts", []) if c["field"] == "params_b"])

    def test_without_a_name_size_the_card_total_is_used(self):
        model = dict(MODEL, key="qwen/qwen4-moe", display_name="Qwen4 MoE", params_total_b=None, params_active_b=None,
                     params_active_source=None)
        pub, _ = run_enrich(model=model, card=CARD.replace("# Qwen4-35B-A3B", "# Qwen4 MoE"))
        # no name size: the card is checked against the safetensors count (56.82, more than 20% away), so it
        # can't be matched; the count stays, as before
        self.assertEqual(pub["params_source"], "safetensors")


class NameSizeTests(unittest.TestCase):
    def test_experts_times_size_is_not_a_total(self):
        from benchlm.engines.base import parse_params
        self.assertEqual(parse_params("345x8.1B", "nvidia-nemotron-3.5-bolt-74b-a9b"), (74.0, 9.0))

    def test_effective_size_gives_no_total(self):
        self.assertEqual(enrich.name_params({"key": "google/gemma-4-e4b", "display_name": "Gemma 4 E4B"}), (None, None))
        info = dict(INFO, safetensors={"total": 8_000_000_000})
        model = dict(MODEL, key="google/gemma-4-e4b", display_name="Gemma 4 E4B", params_total_b=4.0,
                     params_active_b=None, params_active_source=None)
        pub, _ = run_enrich(model=model, card="# Gemma 4 E4B\n", evals=[], info=info)
        self.assertEqual((pub["params_b"], pub["params_source"]), (8.0, "safetensors"))

    def test_engine_metadata_is_not_the_name(self):
        info = dict(INFO, safetensors={"total": 74_890_000_000})
        model = dict(MODEL, key="nvidia-nemotron-3.5-bolt-74b-a9b", display_name="NVIDIA Nemotron 3.5 Bolt 74B A9B",
                     params_total_b=8.1, params_active_b=9.0)
        pub, _ = run_enrich(model=model, card="# Bolt\n", evals=[], info=info)
        self.assertEqual((pub["params_b"], pub["params_source"]), (74.89, "safetensors"))
        self.assertFalse([c for c in pub.get("params_conflicts", []) if c["field"] == "params_b"])

    def test_unknown_eval_benchmarks_are_not_kept(self):
        odd = _eval(".eval_results/x.yaml", "someone/obscure-eval", "t1", 55.0, CARD_SRC, "")
        pub, _ = run_enrich(evals=[odd] + EVALS[:1])
        self.assertEqual([b["name"] for b in pub["benchmarks"]], ["GPQA Diamond"])
        self.assertIn("hf eval results: 1 of 2 values kept (known benchmarks) (1 from unmerged pull requests)",
                      pub["sources_tried"])


RUNTIME_TABLE = """LLM ENGINE                                          SELECTED    MODEL FORMAT
llama.cpp-mac-arm64-apple-metal-advsimd@2.86.1         ✓            GGUF
llama.cpp-mac-arm64-apple-metal-advsimd@2.84.0                      GGUF
mlx-llm-mac-arm64-apple-metal-nax-advsimd@1.16.0                    MLX
omlx-mac-arm64-apple-metal-nax-advsimd@0.8.0           ✓            MLX
omlx-mac-arm64-apple-metal-nax-advsimd@0.7.0                        MLX
splash-mac-arm64-apple-metal-advsimd@1.7.7
"""


class LMStudioRuntimeTests(unittest.TestCase):
    def test_runtime_table(self):
        rows = lmstudio.parse_runtime_table("\x1b[1m" + RUNTIME_TABLE + "\x1b[0m")
        sel = [(r["name"], r["version"], r["format"]) for r in rows if r["selected"]]
        self.assertEqual(sel, [("llama.cpp-mac-arm64-apple-metal-advsimd", "2.86.1", "gguf"),
                               ("omlx-mac-arm64-apple-metal-nax-advsimd", "0.8.0", "mlx")])
        self.assertEqual(len(rows), 6)

    def test_selected_runtime_per_format(self):
        eng = lmstudio.LMStudio("http://localhost:1234")
        with mock.patch.object(eng, "_installed_runtimes", return_value=lmstudio.parse_runtime_table(RUNTIME_TABLE)):
            self.assertEqual(eng._runtimes(), {"gguf": "llama.cpp 2.86.1", "mlx": "oMLX 0.8.0"})

    def test_preferences_file_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "backend-preferences-v2.json"
            p.write_text(json.dumps({"formatDefaults": {"gguf": "llama.cpp-mac-arm64-apple-metal-advsimd",
                                                        "safetensors": "omlx-mac-arm64-apple-metal-nax-advsimd"},
                                     "versions": {"llama.cpp-mac-arm64-apple-metal-advsimd": "2.86.1",
                                                  "omlx-mac-arm64-apple-metal-nax-advsimd": "0.8.0"}}))
            rows = lmstudio.runtimes_from_preferences(str(p))
        self.assertIn({"name": "omlx-mac-arm64-apple-metal-nax-advsimd", "version": "0.8.0", "format": "mlx",
                       "selected": True}, rows)

    def test_loaded_instance_engine_and_version(self):
        eng = lmstudio.LMStudio("http://localhost:1234")
        api = {"models": [{"key": "thinkingmachines/inkling-2-mini", "loaded_instances": [
            {"id": "thinkingmachines/inkling-2-mini", "engine": "omlx", "config": {"context_length": 4096}}]}]}
        with mock.patch.object(eng, "_get", return_value=api), \
                mock.patch.object(eng, "_installed_runtimes", return_value=lmstudio.parse_runtime_table(RUNTIME_TABLE)):
            rt = eng.instance_runtime("thinkingmachines/inkling-2-mini", {"format": "mlx"})
            self.assertEqual((rt["runtime"], rt["runtime_engine"], rt["runtime_version"]), ("oMLX 0.8.0", "omlx", "0.8.0"))
            self.assertIsNone(eng.instance_runtime("not-loaded", {"format": "mlx"}))

    def test_labels(self):
        self.assertEqual(lmstudio.runtime_label("mlx-llm-mac-arm64-apple-metal-nax-advsimd", "1.16.0"), "mlx-engine 1.16.0")
        self.assertEqual(lmstudio.runtime_label("llama.cpp", None), "llama.cpp")


class LMLinkTests(unittest.TestCase):
    """Other computers' models are never listed, unloaded or measured (toolkit spec 0033)."""

    def engine(self, ls=(), ps=(), peers=({"deviceIdentifier": "d1"},), api=()):
        eng = lmstudio.LMStudio("http://localhost:1234")
        self.asked, self.posted = [], []
        self.ps = list(ps)
        row = lambda key, device, name=None: {"modelKey": key, "identifier": name or key, "deviceIdentifier": device}

        def ask(*args):
            self.asked.append(args)
            return {("link", "status"): {"peers": list(peers)}, ("ls",): [row(*r) for r in ls],
                    ("ps",): [row(*r) for r in self.ps]}[args]

        def post(path, payload, timeout=0):
            self.posted.append((path.rsplit("/", 1)[1], payload.get("instance_id") or payload.get("model")))
            if path.endswith("/load"):
                self.ps.append(self.lands)
                return {"instance_id": self.lands[-1]}
            return {}
        eng._ask_lms, eng._post = ask, post
        eng._get = lambda path, timeout=0: {"models": [
            {"type": "llm", "key": k, "loaded_instances": [{"id": i} for i in ids]} for k, ids in api]}
        return eng

    def test_only_this_computers_models_are_listed(self):
        eng = self.engine(ls=[("a", None), ("a", "d1"), ("b", "d1")], api=[("a", []), ("a", []), ("b", []), ("new", [])])
        self.assertEqual([m["key"] for m in eng.list_models()], ["a", "new"])
        self.assertEqual(eng.elsewhere, ["b"])

    def test_what_another_computer_holds_is_left_alone(self):
        eng = self.engine(ps=[("a", None), ("b", "d1"), ("c", None), ("c", "d1")], api=[("a", ["a"]), ("b", ["b"]), ("c", ["c"])])
        self.assertEqual([i["instance_id"] for i in eng.loaded()], ["a", "c"])
        eng.unload({"instance_id": "a"})
        with self.assertRaises(RuntimeError):
            eng.unload({"instance_id": "c"})   # one name, two computers
        self.assertEqual(self.posted, [("unload", "a")])
        self.asked.clear()
        eng.loaded()   # watching during a test asks nothing more
        self.assertEqual(self.asked, [])

    def test_a_load_that_lands_elsewhere_is_refused_and_undone(self):
        profile = {"context_length": 4096}
        eng = self.engine()
        self.lands = ("a", None, "a")
        self.assertEqual(eng.load({"key": "a"}, profile)["instance_id"], "a")
        self.lands = ("b", "d1", "b")
        for again in (lambda: eng.load({"key": "b"}, profile), lambda: eng.restore({"model_key": "b"})):
            self.ps, self.posted = [], []
            with self.assertRaises(lmstudio.OnAnotherComputer):
                again()
            self.assertEqual(self.posted, [("load", "b"), ("unload", "b")])
        self.ps, self.posted = [("b", "d1", "b")], []   # it was in use there before: it stays
        with self.assertRaises(lmstudio.OnAnotherComputer):
            eng.load({"key": "b"}, profile)
        self.assertEqual(self.posted, [("load", "b")])

    def test_without_links_nothing_more_is_asked(self):
        eng = self.engine(peers=(), api=[("a", ["a"])])
        self.lands = ("a", None, "a")
        eng.list_models(), eng.loaded(), eng.load({"key": "a"}, {"context_length": 1})
        self.assertEqual(self.asked, [("link", "status")])
        far = lmstudio.LMStudio("http://studio.example:1234")
        far._ask_lms = lambda *a: self.fail("asked this computer about another's LM Studio")
        self.assertFalse(far._has_links())


if __name__ == "__main__":
    unittest.main()
