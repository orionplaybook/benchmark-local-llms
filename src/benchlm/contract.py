"""Machine-readable answers for the Orion Playbook Toolkit app (contract version 1, see README.md).

`bench version --json`, `bench status --json` and `bench models list --json` each print one JSON object on
stdout and nothing else; messages go to stderr. They only read: no prompts, no writes, and engines are asked
with short timeouts so every answer comes within 10 seconds, also when no engine is running."""
from __future__ import annotations

import json
import platform
import re
import shutil
import subprocess
import sys
import threading
import time
from contextlib import redirect_stdout
from pathlib import Path
from typing import Dict, List, Optional
from urllib.parse import urlsplit

from . import VERSION

TOOL_ID = "benchmark"
CONTRACT = 1
DEADLINE_S = 7.0      # all engines are asked at once; whatever has not answered by then counts as not answering
PID_LOOKUP_S = 1.0    # finding an engine's process may add at most this much to status --json
LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}


def emit(obj: dict, stream=None) -> None:
    out = stream or sys.stdout
    out.write(json.dumps(obj) + "\n")
    out.flush()


def error(code: str, message: str, stream=None) -> int:
    emit({"error": {"code": code, "message": message}}, stream)
    return 1


def _probe(eng, want_models: bool, out: dict) -> None:
    """Fills `out` for one engine; runs in its own thread."""
    from .engines.base import AuthRequired
    try:
        if not eng.available():
            out["running"] = False
            return
        out["running"] = True
        try:
            eng.check_auth()
        except AuthRequired:
            out["authorized"] = False
            what = "API token" if eng.id == "lmstudio" else "API key"
            out["_setup"] = f"{eng.name} refused the {what}." if eng.api_key else f"{eng.name} needs an {what}."
            out["error"] = (f"{out['_setup'][:-1]}: run ./bench setup, or add it to secrets.local.json "
                            f"(\"{eng.id}\": {{\"api_key\": \"...\"}}).")
            return
        out["authorized"] = True
        held = eng.loaded()
        out["loaded"] = [i["model_key"] for i in held]
        out["_contexts"] = {i["model_key"]: (i.get("config") or {}).get("context_length") for i in held}
        if want_models:
            out["_models"] = eng.list_models()
    except Exception as ex:   # network or unexpected answer: report it, never fail the whole command
        out["error"] = f"{eng.name}: {ex}"
    finally:
        out["_done"] = True


def local_port(url: str) -> Optional[int]:
    """The TCP port of an engine URL on this Mac; None for another host or a URL that can't be read."""
    try:
        parts = urlsplit(url)
        if (parts.hostname or "").lower() not in LOCAL_HOSTS:
            return None
        return parts.port or {"http": 80, "https": 443}.get(parts.scheme)
    except ValueError:
        return None


def listening_pids(port: int, timeout_s: float = PID_LOOKUP_S) -> List[int]:
    """Process ids listening on a local TCP port, from lsof (no admin rights needed for the user's own
    processes). Empty on Windows, without lsof, or on any failure or timeout."""
    if platform.system() == "Windows":
        return []
    lsof = shutil.which("lsof") or ("/usr/sbin/lsof" if Path("/usr/sbin/lsof").exists() else None)
    if not lsof:
        return []
    try:
        r = subprocess.run([lsof, "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-t"], capture_output=True, text=True,
                           timeout=timeout_s, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return []
    pids = []
    for line in r.stdout.split():
        if line.isdigit() and int(line) > 0 and int(line) not in pids:
            pids.append(int(line))
    return pids


def _lookup(port: int, out: Dict[int, List[int]]) -> None:
    try:
        out[port] = listening_pids(port)
    except Exception:   # never let finding a process fail status
        out[port] = []


def probe_engines(want_models: bool = False, deadline_s: float = DEADLINE_S, find_pids: bool = False,
                  pid_deadline_s: float = PID_LOOKUP_S) -> List[dict]:
    """Asks every known engine at once. One dict per engine: id, name, url, running, and when it answered:
    authorized, loaded (model keys in memory), error, and _models (normalized models) with want_models.
    With find_pids, for an engine on this Mac it also looks up, at the same time, the process listening on its
    port: a running engine whose process was found gets _pids."""
    from .config import Secrets
    from .engines import ENGINE_CLASSES, default_url
    secrets = Secrets()
    start = time.monotonic()
    jobs = []
    pids: Dict[int, List[int]] = {}
    lookups = {}
    for eid, cls in ENGINE_CLASSES.items():
        eng = cls(secrets.get(eid, "base_url") or default_url(eid), secrets.get(eid, "api_key"))
        out = {"id": eid, "name": eng.name, "url": eng.base_url, "running": False}
        t = threading.Thread(target=_probe, args=(eng, want_models, out), daemon=True)
        t.start()
        jobs.append((t, out))
        port = local_port(eng.base_url)
        if find_pids and port and port not in lookups:
            lookups[port] = threading.Thread(target=_lookup, args=(port, pids), daemon=True)
            lookups[port].start()
    end = start + deadline_s
    result = []
    for t, out in jobs:
        t.join(max(0.0, end - time.monotonic()))
        if out.get("_done"):
            result.append(dict(out))
        else:
            result.append({"id": out["id"], "name": out["name"], "url": out["url"], "running": out.get("running", False),
                           "error": f"{out['name']} did not answer within {deadline_s:g} s."})
    pid_end = start + pid_deadline_s
    for t in lookups.values():
        t.join(max(0.0, pid_end - time.monotonic()))
    for e in result:
        found = pids.get(local_port(e["url"]) or 0) if e.get("running") else None
        if found:
            e["_pids"] = list(found)
    return result


def _and(names: List[str]) -> str:
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def _plural(n: int, word: str) -> str:
    return f"{n} {word}" + ("" if n == 1 else "s")


def status_object(engines: List[dict]) -> dict:
    running = [e for e in engines if e.get("running")]
    loaded = [{"engine": e["id"], "model": k} for e in running for k in e.get("loaded") or []]
    if not running:
        message = f"No engine is running ({_and([e['name'] for e in engines])} checked)."
    else:
        message = (f"{_and([e['name'] for e in running])} running, "
                   f"{_plural(len(loaded), 'model')} loaded.")
        problems = [e for e in running if e.get("error")]
        if problems:
            message += " " + " ".join(e.get("_setup") or e["error"] for e in problems)
    details = {"engines": [{k: v for k, v in e.items() if not k.startswith("_")} for e in engines],
               "loaded": loaded}
    obj = {"installed": True, "running": False, "version": VERSION, "message": message, "details": details,
           "runs_on": [{"name": "Python", "version": platform.python_version()}]}
    # What `bench setup` would solve, for a button next to it; an engine that is not running is not a missing setup.
    obj["setup_needed"] = " ".join(e["_setup"] for e in running if e.get("_setup")) or None
    processes = [{"name": e["name"], "pid": pid, "role": "engine"} for e in running for pid in e.get("_pids") or []]
    if processes:
        obj["processes"] = processes
    return obj


def _run(cmd) -> str:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=3).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def this_machine_id(db: dict) -> Optional[str]:
    """The id this machine has in the results, found quickly. machine.detect() runs system_profiler on a Mac,
    which takes about 10 s, so on a Mac the chip and memory from sysctl pick the recorded machine instead.
    None when it can't be told apart (results then count from any machine)."""
    if platform.system() != "Darwin":
        from . import machine as machine_mod
        return machine_mod.detect()["machine_id"]
    chip = _run(["sysctl", "-n", "machdep.cpu.brand_string"]).strip().replace("Apple ", "")
    mem = _run(["sysctl", "-n", "hw.memsize"]).strip()
    if not chip or not mem.isdigit():
        return None
    suffix = re.sub(r"[^A-Za-z0-9,._-]+", "", f"-{chip}-{round(int(mem) / 1024 ** 3)}GB")
    ids = [k for k in db.get("machines", {}) if k.endswith(suffix)]
    return ids[0] if len(ids) == 1 else None


def model_entry(engine: dict, mod: dict, status: str) -> dict:
    loaded = set(engine.get("loaded") or [])
    key = mod.get("key") if mod.get("key") in loaded else mod.get("_load_key")
    is_loaded = key in loaded
    size = mod.get("size_bytes")
    source = mod.get("source") or {}
    size_gb = round(size / 1024 ** 3, 2) if isinstance(size, (int, float)) and size > 0 else None
    entry = {
        "name": mod["model_uid"],
        "kind": "llm",
        "repo": source.get("repo"),
        "default": False,
        "loaded": is_loaded,
        "size_gb": size_gb,
        "description": mod.get("description"),
        "removable": False,
        "details": {
            "display_name": mod.get("display_name"),
            "engine": engine["id"],
            "format": mod.get("format"),
            "quantization": (mod.get("quantization") or {}).get("name"),
            "status": status,
            "benchmarked": status == "done",
        },
    }
    if is_loaded:   # a model in memory takes about its size on disk; the engine says its context
        context = (engine.get("_contexts") or {}).get(key)
        entry["memory_gb"] = size_gb
        entry["context_length"] = context if isinstance(context, int) and context > 0 else None
    return entry


def models_object(engines: List[dict], db: dict, profile: dict, suite_version: str,
                  machine_id: Optional[str]) -> dict:
    from . import db as dbm
    models = []
    for e in engines:
        for mod in sorted(e.get("_models") or [], key=lambda m: m["model_uid"]):
            st = dbm.status_for(db, mod, machine_id, profile, suite_version)
            models.append(model_entry(e, mod, st))
    here = {m["name"] for m in models}
    # `show` and `enrich` also take a model that was benchmarked and is gone now; `run` can't.
    earlier = sorted({r["model_uid"] for r in dbm.merged_view(db)["runs"]} - here)
    return {"models": models, "figures": [benchmarked_figure(db, models, machine_id)],
            "earlier": [{"name": n, "used_by": ["show", "enrich"]} for n in earlier]}


def benchmarked_figure(db: dict, models: List[dict], machine_id: Optional[str]) -> dict:
    """All the models with a finished benchmark on this Mac, ever, whether still downloaded or not;
    the tooltip adds how many of those downloaded now are up to date."""
    ever = {r["model_uid"] for r in db.get("runs", [])
            if r.get("status") == "complete" and not r.get("subset")
            and (machine_id is None or r.get("machine_id") == machine_id)}
    done = sum(1 for m in models if m["details"]["benchmarked"])
    now = (f" Of the {len(models)} downloaded now, {done} {'is' if done == 1 else 'are'} up to date "
           f"with the current suite." if models else " None is downloaded in a running engine now.")
    return {"label": "Benchmarked", "value": f"{len(ever)} model{'' if len(ever) == 1 else 's'}",
            "help": f"{len(ever)} model{'' if len(ever) == 1 else 's'} benchmarked on this Mac so far." + now}


# ---------------------------------------------------------------- commands
def cmd_version(args) -> int:
    if args.json:
        emit({"tool": TOOL_ID, "version": VERSION, "contract": CONTRACT})
    else:
        print(f"benchlm {VERSION}")
    return 0


def cmd_status_json(args) -> int:
    real = sys.stdout
    try:
        with redirect_stdout(sys.stderr):
            obj = status_object(probe_engines(find_pids=True))
    except Exception as ex:
        return error("failed", f"Could not check the engines: {ex}", real)
    emit(obj, real)
    return 0


def cmd_models_list_json(args) -> int:
    from . import db as dbm
    from .config import load_profile
    from .suite import Suite
    real = sys.stdout
    with redirect_stdout(sys.stderr):
        try:
            db = dbm.load()
        except (OSError, ValueError) as ex:
            return error("unreadable_results", f"The results file data/results.json could not be read: {ex}", real)
        try:
            profile = load_profile()
            suite = Suite()
        except (OSError, ValueError) as ex:
            return error("broken_install", f"The benchmark profile or suite could not be read: {ex}", real)
        try:
            engines = probe_engines(want_models=True)
            obj = models_object(engines, db, profile, suite.version, this_machine_id(db))
        except Exception as ex:
            return error("failed", f"Could not list the downloaded models: {ex}", real)
    emit(obj, real)
    return 0
