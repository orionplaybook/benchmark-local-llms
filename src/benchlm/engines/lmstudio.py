"""LM Studio adapter: native REST API v1 (/api/v1/*)."""
from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import plistlib
import shutil
import subprocess
import time
from typing import Callable, List, Optional
from urllib.parse import urlsplit

from .. import http
from .base import (REASONING_LEVELS, AuthRequired, Engine, EngineUnavailable, OnAnotherComputer, Turn, bits_from_quant,
                   has_qat, hf_source, parse_params)

LMS_HOME = os.path.expanduser("~/.lmstudio")


def _models_dir() -> str:
    try:
        with open(os.path.join(LMS_HOME, "settings.json"), "r", encoding="utf-8") as f:
            return json.load(f).get("downloadsFolder") or os.path.join(LMS_HOME, "models")
    except (OSError, ValueError):
        return os.path.join(LMS_HOME, "models")


def _hub_repos(key: str) -> List[str]:
    """Hugging Face repos behind a catalog model (LM Studio's hub/models/<key>/model.yaml, one per format)."""
    try:
        with open(os.path.join(LMS_HOME, "hub", "models", *key.split("/"), "model.yaml"), "r", encoding="utf-8") as f:
            text = f.read()
    except OSError:
        return []
    return [f"{u}/{r}" for u, r in re.findall(r"user:\s*(\S+)\s*\n\s*repo:\s*(\S+)", text)]


def find_source(key: str, variant: Optional[str], fmt: Optional[str], quant: Optional[str],
                models_dir: Optional[str] = None) -> Optional[dict]:
    """The downloaded Hugging Face repo (and GGUF file) behind an LM Studio model, from its download folder."""
    root = models_dir or _models_dir()
    hub = _hub_repos(key)
    cands = hub or [key]
    if not hub:     # downloaded straight from a repo: the key is the repo name, maybe lower-cased
        name = key.split("/")[-1].lower()
        try:
            for user in os.listdir(root):
                for repo in os.listdir(os.path.join(root, user)) if os.path.isdir(os.path.join(root, user)) else []:
                    if repo.lower() == name:
                        cands = [f"{user}/{repo}"]
        except OSError:
            return None
    want = (variant or quant or "").lower()
    found = []
    for repo in cands:
        try:
            files = os.listdir(os.path.join(root, *repo.split("/")))
        except OSError:
            continue
        ggufs = sorted(f for f in files if f.lower().endswith(".gguf") and "mmproj" not in f.lower())
        if fmt == "gguf" and not ggufs or fmt == "mlx" and not any(f.endswith(".safetensors") for f in files):
            continue
        gguf = next((f for f in ggufs if want and want in f.lower()), ggufs[0] if len(ggufs) == 1 else None)
        found.append((bool(want) and (want in repo.lower() or gguf is not None), repo, gguf))
    if not found:
        return None
    found.sort(key=lambda x: not x[0])
    return hf_source(found[0][1], found[0][2])


_FORMATS = {"safetensors": "mlx", "mlx": "mlx", "gguf": "gguf"}
_ENGINE_LABEL = {"omlx": "oMLX", "mlx-llm": "mlx-engine", "mlx": "mlx-engine", "llama.cpp": "llama.cpp",
                 "splash": "Splash"}


def _engine_of(build: str) -> str:
    """Engine id of a runtime build: 'omlx-mac-arm64-apple-metal-nax-advsimd' -> 'omlx', 'mlx-llm-mac-…' -> 'mlx-llm'."""
    b = (build or "").lower()
    m = re.match(r"(.+?)-(?:mac|win|linux)-", b)
    return m.group(1) if m else b.split("@")[0]


def runtime_label(engine: str, version: Optional[str]) -> str:
    e = _engine_of(engine)
    name = _ENGINE_LABEL.get(e, e)
    return f"{name} {version}" if version else name


def parse_runtime_table(text: str) -> List[dict]:
    """Rows of `lms runtime ls`: 'omlx-mac-arm64-…@0.8.0   ✓   MLX'."""
    rows = []
    for line in re.sub(r"\x1b\[[0-9;]*m", "", text or "").splitlines():
        m = re.match(r"\s*(\S+?)@(\S+)(?:\s+(✓))?(?:\s+(\S+))?\s*$", line)
        if not m or line.strip().upper().startswith("LLM ENGINE"):
            continue
        fmt = _FORMATS.get((m.group(4) or "").lower())
        rows.append({"name": m.group(1), "version": m.group(2), "format": fmt, "selected": bool(m.group(3))})
    return rows


def runtimes_from_preferences(path: str) -> List[dict]:
    """The selected engine per format from LM Studio's backend-preferences-v2.json (fallback when lms is missing)."""
    try:
        with open(path, "r", encoding="utf-8") as f:
            d = json.load(f)
    except (OSError, ValueError):
        return []
    versions = d.get("versions") or {}
    return [{"name": name, "version": versions.get(name), "format": _FORMATS.get(str(fmt).lower()), "selected": True}
            for fmt, name in (d.get("formatDefaults") or {}).items()]


class LMStudio(Engine):
    id = "lmstudio"
    name = "LM Studio"
    stops_on_disconnect = True   # measured 2026-10-21: GPU idle ~1 s (MLX), ~2 s (llama.cpp) after a cancel mid-prefill

    def __init__(self, base_url: str, api_key: str = ""):
        super().__init__(base_url, api_key)
        self._places: dict = {}     # loaded instance id -> where it is: None for here, "elsewhere", or both

    def _headers(self):
        return {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}

    def _get(self, path, timeout=30):
        try:
            return http.get_json(self.base_url + path, self._headers(), timeout)
        except http.HTTPError as e:
            if e.status in (401, 403):
                raise AuthRequired(e.body) from None
            raise

    def _post(self, path, payload, timeout=900):
        try:
            return http.post_json(self.base_url + path, payload, self._headers(), timeout)
        except http.HTTPError as e:
            if e.status in (401, 403):
                raise AuthRequired(e.body) from None
            raise

    # --- discovery -------------------------------------------------------
    def available(self) -> bool:
        return http.port_open(self.base_url)

    def check_auth(self) -> None:
        self._get("/api/v1/models", timeout=10)

    def _app_version(self) -> Optional[str]:
        if platform.system() == "Darwin":
            p = "/Applications/LM Studio.app/Contents/Info.plist"
            try:
                with open(p, "rb") as f:
                    return plistlib.load(f).get("CFBundleShortVersionString")
            except (OSError, ValueError):
                pass
        lms = self._lms()
        if lms:
            try:
                out = subprocess.run([lms, "version"], capture_output=True, text=True, timeout=15).stdout
                for line in out.splitlines():
                    if "version" in line.lower() and any(c.isdigit() for c in line):
                        return line.strip()
            except (OSError, subprocess.SubprocessError):
                pass
        return None

    def _lms(self) -> Optional[str]:
        cand = os.path.expanduser("~/.lmstudio/bin/lms")
        if platform.system() == "Windows":
            cand += ".exe"
        return cand if os.path.exists(cand) else shutil.which("lms")

    # --- LM Link: other computers' models, listed among this one's ---------
    _linked: Optional[bool] = None

    def _ask_lms(self, *args):
        """The JSON answer of `lms <args> --json`, or None."""
        lms = self._lms()
        if not lms:
            return None
        try:
            out = subprocess.run([lms, *args, "--json"], capture_output=True, text=True, timeout=15,
                                 stdin=subprocess.DEVNULL)
            return json.loads(out.stdout) if out.returncode == 0 else None
        except (OSError, ValueError, subprocess.SubprocessError):
            return None

    def _has_links(self) -> bool:
        """Whether LM Studio knows other computers. Asked once: without any, nothing more is ever asked."""
        if self._linked is None:
            here = (urlsplit(self.base_url).hostname or "") in ("localhost", "127.0.0.1", "::1")
            status = self._ask_lms("link", "status") if here else None
            self._linked = bool(isinstance(status, dict) and status.get("peers"))
        return self._linked

    def _devices(self, command: str, key: str) -> dict:
        """{name: {None for this computer, or another one's identifier}} from `lms ls` or `lms ps`."""
        out: dict = {}
        rows = self._ask_lms(command)
        for m in rows if isinstance(rows, list) else []:
            if isinstance(m, dict) and m.get(key):
                out.setdefault(m[key], set()).add(m.get("deviceIdentifier"))
        return out

    def _is_elsewhere(self, instance_id: str) -> bool:
        return self._places.get(instance_id, {None}) == {"elsewhere"}

    def _locate(self, instance_ids) -> None:
        """Note where these instances are. Known ones are not asked again, so that watching for other models
        during a test costs nothing."""
        ids = set(instance_ids)
        self._places = {i: p for i, p in self._places.items() if i in ids}
        if ids - set(self._places) and self._has_links():
            held = self._devices("ps", "identifier")
            for i in ids - set(self._places):
                if i in held:
                    self._places[i] = {None if d is None else "elsewhere" for d in held[i]}

    def _check_here(self, instance_id: str, before: set) -> None:
        """Raise when a model just loaded is on another computer, after taking it out of there again."""
        if not self._has_links():
            return
        self._places.pop(instance_id, None)
        self._locate(set(self._places) | {instance_id})
        if self._places.get(instance_id, {None}) == {None}:
            return
        if self._is_elsewhere(instance_id) and instance_id not in before:
            try:
                self._post("/api/v1/models/unload", {"instance_id": instance_id}, timeout=120)
            except Exception:
                pass
        raise OnAnotherComputer("LM Studio uses this model on another computer through LM Link, so it was not measured. Turn "
                                "LM Link off during the benchmark (`lms link disable`, then `lms link enable`)")

    def _installed_runtimes(self) -> List[dict]:
        """LM Studio's engines: [{name, version, format, selected}] from `lms runtime ls` (a table since LM Studio
        0.4.30, which dropped --json), else from its engine settings file."""
        lms = self._lms()
        if lms:
            try:
                out = subprocess.run([lms, "runtime", "ls"], capture_output=True, text=True, timeout=20).stdout
                rows = parse_runtime_table(out)
                if rows:
                    return rows
            except (OSError, subprocess.SubprocessError):
                pass
        return runtimes_from_preferences(os.path.join(LMS_HOME, ".internal", "backend-preferences-v2.json"))

    def _runtimes(self) -> dict:
        """The selected engine per model format: {"mlx": "oMLX 0.8.0", "gguf": "llama.cpp 2.86.1"}."""
        return {r["format"]: runtime_label(r["name"], r["version"])
                for r in self._installed_runtimes() if r.get("selected") and r.get("format")}

    def info(self) -> dict:
        return {"id": self.id, "name": self.name, "version": self._app_version(),
                "base_url": self.base_url, "runtimes": self._runtimes()}

    def instance_runtime(self, instance_id: str, model: dict) -> Optional[dict]:
        """The engine LM Studio actually loaded this instance with (as its API reports it, e.g. "omlx"), and that
        engine's selected version. None when LM Studio doesn't say."""
        try:
            data = self._get("/api/v1/models", timeout=10)
        except Exception:
            return None
        engine = None
        for m in data.get("models", []):
            for inst in m.get("loaded_instances") or []:
                if inst.get("id") == instance_id:
                    engine = inst.get("engine")
        if not engine:
            return None
        fmt = (model.get("format") or "").lower()
        rts = self._installed_runtimes()
        match = [r for r in rts if r.get("selected") and _engine_of(r["name"]) == str(engine).lower()]
        match.sort(key=lambda r: r.get("format") != fmt)
        version = match[0]["version"] if match else None
        return {"runtime": runtime_label(engine, version), "runtime_engine": str(engine), "runtime_version": version,
                "runtime_build": match[0]["name"] if match else None,
                "runtime_source": "LM Studio API (loaded instance) + lms runtime ls"}

    def list_models(self) -> List[dict]:
        data = self._get("/api/v1/models")
        places = self._devices("ls", "modelKey") if self._has_links() else {}
        out, seen, self.elsewhere = [], set(), []
        for m in data.get("models", []):
            if m.get("type") != "llm":
                continue
            if None not in places.get(m.get("key"), {None}):
                self.elsewhere.append(m.get("key"))
                continue
            model = self._normalize(m)
            if places and model["model_uid"] in seen:   # the other computer's copy of a model that is here too
                continue
            seen.add(model["model_uid"])
            out.append(model)
        return out

    def _normalize(self, m: dict) -> dict:
        key = m.get("key")
        variant_full = m.get("selected_variant") or key
        variant = variant_full.split("@", 1)[1] if "@" in variant_full else None
        q = m.get("quantization") or {}
        total, active = parse_params(m.get("params_string") or "", key, m.get("display_name") or "")
        caps = m.get("capabilities") or {}
        fmt = (m.get("format") or "").lower() or None
        fp = hashlib.sha1(f"{key}|{variant}|{m.get('size_bytes')}".encode()).hexdigest()[:12]
        return {
            "model_uid": f"lmstudio:{key}@{variant}" if variant else f"lmstudio:{key}",
            "engine": "lmstudio", "key": key, "variant": variant,
            "display_name": m.get("display_name") or key, "publisher": m.get("publisher"),
            "architecture": m.get("architecture"), "params_string": m.get("params_string"),
            "params_total_b": total, "params_active_b": active,
            # LM Studio doesn't report experts; MoE shows in the name (A3B) or the architecture (glm4_moe_lite).
            # gpt-oss has neither: Hugging Face's config.json fills it in (bench enrich).
            "is_moe": active is not None or "moe" in (m.get("architecture") or "").lower(),
            "params_active_source": "name" if active is not None else None,
            "format": fmt,
            "quantization": {"name": q.get("name"), "bits": q.get("bits_per_weight") or bits_from_quant(q.get("name"))},
            "qat": has_qat(key, m.get("display_name") or ""),
            "size_bytes": m.get("size_bytes"), "max_context_length": m.get("max_context_length"),
            "capabilities": {"vision": bool(caps.get("vision")), "tool_use": bool(caps.get("trained_for_tool_use")),
                             "reasoning": caps.get("reasoning")},
            "description": m.get("description"),
            "fingerprint": fp,
            "source": find_source(key, variant, fmt, q.get("name")),
            "_load_key": variant_full,
        }

    def loaded(self) -> List[dict]:
        data = self._get("/api/v1/models", timeout=10)
        out = []
        for m in data.get("models", []):
            for inst in m.get("loaded_instances") or []:
                out.append({"engine": self.id, "model_key": m.get("key"), "instance_id": inst.get("id"),
                            "type": m.get("type"), "config": inst.get("config") or {}})
        self._locate(i["instance_id"] for i in out)
        return [i for i in out if not self._is_elsewhere(i["instance_id"])]   # never another computer's

    # --- lifecycle -------------------------------------------------------
    def load(self, model: dict, profile: dict) -> dict:
        payload = {"model": model.get("_load_key") or model["key"],
                   "context_length": int(profile["context_length"]), "echo_load_config": True}
        if model.get("format") == "gguf":
            for k in ("flash_attention", "offload_kv_cache_to_gpu", "eval_batch_size"):
                if profile.get(k) is not None:
                    payload[k] = profile[k]
        before = set(self._devices("ps", "identifier")) if self._has_links() else set()
        t0 = time.perf_counter()
        try:
            r = self._post("/api/v1/models/load", payload, timeout=1800)
        except http.HTTPError as e:
            if e.status != 404 or payload["model"] == model["key"]:
                raise
            payload["model"] = model["key"]          # single-variant models load by plain key
            t0 = time.perf_counter()
            r = self._post("/api/v1/models/load", payload, timeout=1800)
        client = time.perf_counter() - t0
        self._check_here(r.get("instance_id"), before)
        return {"instance_id": r.get("instance_id"), "load_time_s": r.get("load_time_seconds") or client,
                "client_load_time_s": client, "load_config": r.get("load_config") or {}}

    def unload(self, instance: dict) -> None:
        if len(self._places.get(instance["instance_id"], ())) > 1:   # one name, two computers: which would it be?
            raise RuntimeError("another computer has a model in memory under the same name")
        self._post("/api/v1/models/unload", {"instance_id": instance["instance_id"]}, timeout=120)

    def restore(self, instance: dict) -> None:
        cfg = instance.get("config") or {}
        payload = {"model": instance["model_key"]}
        for k in ("context_length", "flash_attention", "offload_kv_cache_to_gpu", "eval_batch_size", "num_experts"):
            if cfg.get(k) is not None:
                payload[k] = cfg[k]
        before = set(self._devices("ps", "identifier")) if self._has_links() else set()
        r = self._post("/api/v1/models/load", payload, timeout=1800)
        self._check_here((r or {}).get("instance_id"), before)

    def unload_hint(self, instance: dict) -> str:
        return (f'LM Studio: eject "{instance["model_key"]}" in the Developer tab, or run: '
                f'lms unload "{instance["instance_id"]}"')

    # --- inference -------------------------------------------------------
    def resolve_reasoning(self, model: dict, mode: str) -> Optional[str]:
        r = (model.get("capabilities") or {}).get("reasoning") or {}
        allowed = r.get("allowed_options") or []
        if not allowed:
            if mode == "off":
                return None
            raise ValueError("model has no configurable reasoning")
        if mode == "off":
            if "off" in allowed:
                return "off"
            for lvl in REASONING_LEVELS:          # lowest available
                if lvl in allowed:
                    return lvl
            return None
        for lvl in ("high", "on", "xhigh", "medium"):
            if lvl in allowed:
                return lvl
        raise ValueError("no high reasoning option")

    def chat(self, instance_id, model, system_prompt, user_text, state, reasoning, max_tokens, profile,
             on_phase: Optional[Callable[[str], None]] = None, cancel: Optional[http.Cancel] = None) -> Turn:
        payload = {"model": instance_id, "input": user_text, "stream": True, "store": True,
                   "temperature": profile["temperature"], "top_p": profile["top_p"], "top_k": profile["top_k"],
                   "min_p": profile.get("min_p", 0), "repeat_penalty": profile.get("repeat_penalty", 1),
                   "max_output_tokens": int(max_tokens)}
        if state:
            payload["previous_response_id"] = state
        elif system_prompt:
            payload["system_prompt"] = system_prompt
        if reasoning:
            payload["reasoning"] = reasoning
        t = Turn()
        t.t_send = time.perf_counter()
        pp_start = None
        try:
            for ev, data in http.stream_sse(self.base_url + "/api/v1/chat", payload, self._headers(),
                                            timeout=profile.get("request_timeout_s", 1800), cancel=cancel):
                if ev == "reasoning.delta":
                    t.mark_token(False)
                    t.reasoning_text += data.get("content", "")
                elif ev == "message.delta":
                    t.mark_token(True)
                    t.text += data.get("content", "")
                elif ev == "prompt_processing.start":
                    pp_start = time.perf_counter()
                    if on_phase:
                        on_phase("prefill")
                elif ev == "prompt_processing.end":
                    if pp_start:
                        t.prompt_processing_s = time.perf_counter() - pp_start
                    if on_phase:
                        on_phase("decode")
                elif ev == "model_load.end":
                    t.load_time_s = data.get("load_time_seconds")
                elif ev == "error":
                    raise RuntimeError(f"LM Studio error: {data.get('error')}")
                elif ev == "chat.end":
                    res = data.get("result") or {}
                    st = res.get("stats") or {}
                    t.prompt_tokens = st.get("input_tokens")
                    t.completion_tokens = st.get("total_output_tokens")
                    t.reasoning_tokens = st.get("reasoning_output_tokens") or 0
                    t.server_ttft_s = st.get("time_to_first_token_seconds")
                    t.server_decode_tps = st.get("tokens_per_second")
                    if st.get("model_load_time_seconds"):
                        t.load_time_s = st.get("model_load_time_seconds")
                    t.state = res.get("response_id")
                    if not t.text:
                        for item in res.get("output") or []:
                            if item.get("type") == "message":
                                t.text += item.get("content") or ""
                            elif item.get("type") == "reasoning" and not t.reasoning_text:
                                t.reasoning_text += item.get("content") or ""
        except http.HTTPError as e:
            if e.status in (401, 403):
                raise AuthRequired(e.body) from None
            raise
        t.total_s = time.perf_counter() - t.t_send
        if t.completion_tokens is not None and t.completion_tokens >= int(max_tokens) - 1:
            t.finish_reason = "length"
        else:
            t.finish_reason = "stop"
        return t

    # --- memory ----------------------------------------------------------
    def process_match(self, cmdline: str) -> bool:
        exe = self.executable(cmdline)
        return ".lmstudio" in exe or "lm studio" in exe or "lmstudio" in exe or "llmster" in exe
