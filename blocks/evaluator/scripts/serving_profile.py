#!/usr/bin/env python3
"""What a model served for an evaluation is, and the command that serves it.

An evaluation is only attributable to weights it can name: a base model at a revision, with or without a named
adapter. A serving request says which; this pins both by hash, fixes the server's limits, and turns the profile
into three things: vLLM's arguments, the environment the server runs in, and the `llm_api` values the Evaluator's
proxy points at. The API key is never written: the launcher passes it from its environment.

Usage, from blocks/evaluator:
  python3 scripts/serving_profile.py --request student.json --out student.profile.json --args-file student.args
  SERVING_REQUEST=student.json bash scripts/serve_local_model.sh       # reads all three of these

A request (JSON) and its defaults:
  {"base": "/local/data/yflam1/legoflow/hf/models--Qwen--Qwen3.5-4B/snapshots/<revision>",   or "Qwen/Qwen3.5-4B"
   "revision": null,               a Hub id must be at a revision: given here, or the one copy the cache holds
   "name": "qwen35-4b",            the served name of the base
   "adapter": null,                or {"name": "student", "path": "<a LoRA adapter directory>"}
   "quantization": null,           read from the model's config when null
   "tool_call_parser": "qwen3_coder",
   "thinking": false,              false makes the server apply enable_thinking=false unless a request says otherwise
   "limits": {"max_model_len": 24576, "gpu_memory_utilization": 0.92, "max_num_seqs": 4,
              "max_num_batched_tokens": 4096, "dtype": "bfloat16", "tensor_parallel_size": 1},
   "gpu": [0], "cache_root": "/local/data/yflam1/legoflow", "port": 8100, "bind": "127.0.0.1"}

One endpoint then serves two names when there is an adapter: the base under `name` and the student under the
adapter's name. The Evaluator is pointed at the student (`model: openai/<adapter name>`), and the base under its own
name is what the adapter is compared with. The server binds to localhost: on a shared machine it is reached through
an SSH tunnel, never exposed.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path

SCHEMA = "legoflow.serving_profile.v1"
SUMMARY = "What a model served for an evaluation is, and the command that serves it."
LIMITS = {"max_model_len": 24576, "gpu_memory_utilization": 0.92, "max_num_seqs": 4, "max_num_batched_tokens": 4096,
          "dtype": "bfloat16", "tensor_parallel_size": 1}
ADAPTER_FILES = ("adapter_config.json", "adapter_model.safetensors")
WEIGHTS = (".safetensors", ".bin")


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def shard_identity(path: Path) -> list:
    """A weight file by name, size and its first and last megabyte: hashing whole shards of gigabytes is not worth
    the wait. A change in the middle of a large shard is not seen; the profile says what it pins."""
    size = path.stat().st_size
    with path.open("rb") as handle:
        head = handle.read(1 << 20)
        handle.seek(max(0, size - (1 << 20)))
        tail = b"" if size <= (1 << 20) else handle.read(1 << 20)
    return [path.name, size, hashlib.sha256(head).hexdigest(), hashlib.sha256(tail).hexdigest()]


def base_identity(base: str, revision: str | None, cache_root: Path) -> dict:
    """What the base model is. A directory: its config hashed and its weight files by name, size and content at
    both ends. A Hub id: the revision it is pinned to, and the config of the one copy the cache holds, when it
    holds exactly one."""
    folder = Path(base)
    if folder.is_dir():
        weights = sorted(shard_identity(path) for path in folder.rglob("*")
                         if path.is_file() and not path.is_symlink() and path.name.endswith(WEIGHTS))
        if not weights:
            raise ValueError(f"the base {folder} holds no weight file")
        return {"kind": "directory", "source": str(folder.resolve()), "revision": None,
                "config_sha256": sha256_file(folder / "config.json") if (folder / "config.json").is_file() else None,
                "weights_sha256": digest(weights)}
    name, _, tagged = base.partition("@")
    revision = revision or (tagged or None)
    snapshots = cache_root / "hf" / "hub" / f"models--{name.replace('/', '--')}" / "snapshots"
    held = sorted(path.name for path in snapshots.iterdir() if path.is_dir()) if snapshots.is_dir() else []
    if len(held) == 1 and revision is None:
        revision = held[0]
    if revision is None:
        raise ValueError(f"the base {name!r} is a Hub id and the cache holds no single copy of it: give its revision")
    config = snapshots / revision / "config.json" if revision in held else None
    return {"kind": "hub", "source": name, "revision": revision,
            "config_sha256": sha256_file(config) if config and config.is_file() else None, "weights_sha256": None}


def adapter_of(spec: dict) -> dict:
    """An adapter pinned by the hash of its two files, with its rank and the base it was trained on."""
    folder = Path(spec["path"])
    if not re.fullmatch(r"[A-Za-z0-9._-]+", str(spec.get("name") or "")):
        raise ValueError("an adapter's served name is letters, digits, dots, underscores and hyphens, and not empty: "
                         "the evaluation measures the model under that name")
    for name in ADAPTER_FILES:
        if not (folder / name).is_file():
            raise ValueError(f"the adapter {folder} has no {name}")
    config = json.loads((folder / "adapter_config.json").read_text(encoding="utf-8"))
    return {"name": str(spec["name"]), "path": str(folder.resolve()), "rank": int(config.get("r", 16)),
            "base_model_name_or_path": config.get("base_model_name_or_path"),
            "sha256": {name: sha256_file(folder / name) for name in ADAPTER_FILES}}


def same_base(trained_on: str, base: str, served: str) -> bool:
    """Whether an adapter was trained on this base: the same name, the served name, the Hub id the cache path
    holds, or the name the base's own config gives itself."""
    if trained_on in (base, served) or Path(trained_on).name == Path(base).name:
        return True
    held = re.search(r"models--[^/]+?/snapshots", base)
    if held:
        org, _, repo = held.group(0)[len("models--"):-len("/snapshots")].partition("--")
        if trained_on == f"{org}/{repo}":
            return True
    try:
        return json.loads((Path(base) / "config.json").read_text(encoding="utf-8")).get("_name_or_path") == trained_on
    except (OSError, ValueError, AttributeError):
        return False


def profile_of(request: dict) -> dict:
    """The effective profile of a serving request (see the module's docstring for the request)."""
    cache_root = Path(request.get("cache_root") or ".")
    unknown = set(request.get("limits") or {}) - set(LIMITS)
    if unknown:
        raise ValueError(f"unknown limits {sorted(unknown)}; the limits are {sorted(LIMITS)}")
    limits = LIMITS | {key: value for key, value in (request.get("limits") or {}).items() if value is not None}
    for key in ("max_model_len", "max_num_seqs", "max_num_batched_tokens", "tensor_parallel_size"):
        if not isinstance(limits[key], int) or isinstance(limits[key], bool) or limits[key] < 1:
            raise ValueError(f"the limit {key} is a positive whole number, not {limits[key]!r}")
    if not 0 < limits["gpu_memory_utilization"] <= 1:
        raise ValueError("gpu_memory_utilization is above 0 and at most 1")
    if limits["dtype"] not in ("auto", "bfloat16", "float16", "float32"):
        raise ValueError(f"the dtype {limits['dtype']!r} is not one vLLM takes")
    adapter = adapter_of(request["adapter"]) if request.get("adapter") else None
    base = {"source": request["base"], "revision": request.get("revision"),
            "identity": base_identity(request["base"], request.get("revision"), cache_root)}
    trained_on = adapter["base_model_name_or_path"] if adapter else None
    if trained_on and not same_base(str(trained_on), str(request["base"]), str(request["name"])):
        print(f"WARNING: the adapter was trained on {trained_on}, which is not the base {request['base']}", file=sys.stderr)
    profile = {
        "schema": SCHEMA, "base": base, "adapter": adapter, "name": str(request["name"]),
        "served_names": {"base": str(request["name"])} | ({"student": adapter["name"]} if adapter else {}),
        "quantization": request.get("quantization") or None, "tool_call_parser": request.get("tool_call_parser") or "qwen3_coder",
        "thinking": bool(request.get("thinking", False)), "limits": limits, "gpu": [int(index) for index in request.get("gpu") or [0]],
        "cache_root": str(cache_root), "port": int(request.get("port") or 8000), "bind": request.get("bind") or "127.0.0.1",
    }
    profile["profile_sha256"] = digest(profile)
    return profile


def vllm_arguments(profile: dict) -> list[str]:
    """vLLM's arguments after the base model's path; the key and the caches are not among them."""
    limits = profile["limits"]
    args = ["--served-model-name", profile["served_names"]["base"], "--host", profile["bind"], "--port", str(profile["port"]),
            "--tensor-parallel-size", str(limits["tensor_parallel_size"]), "--max-model-len", str(limits["max_model_len"]),
            "--gpu-memory-utilization", str(limits["gpu_memory_utilization"]), "--max-num-seqs", str(limits["max_num_seqs"]),
            "--max-num-batched-tokens", str(limits["max_num_batched_tokens"]), "--dtype", limits["dtype"],
            "--trust-remote-code", "--enable-prefix-caching", "--enable-auto-tool-choice",
            "--tool-call-parser", profile["tool_call_parser"]]
    if not profile["thinking"]:
        args += ["--default-chat-template-kwargs", '{"enable_thinking": false}']
    if profile["quantization"]:
        args += ["--quantization", profile["quantization"]]
    if profile["base"]["identity"]["kind"] == "hub" and profile["base"]["identity"]["revision"]:
        args += ["--revision", profile["base"]["identity"]["revision"]]
    adapter = profile["adapter"]
    if adapter:
        args += ["--enable-lora", "--lora-modules", f"{adapter['name']}={adapter['path']}", "--max-lora-rank", str(adapter["rank"])]
    return args


def environment_of(profile: dict) -> dict[str, str]:
    """The environment the server runs in: its GPUs, and every cache under the request's root (never a home
    directory with a quota)."""
    root = Path(profile["cache_root"])
    return {"CUDA_VISIBLE_DEVICES": ",".join(str(index) for index in profile["gpu"]), "HF_HOME": str(root / "hf"),
            "XDG_CACHE_HOME": str(root / "cache"), "VLLM_CACHE_ROOT": str(root / "cache" / "vllm"),
            "TORCHINDUCTOR_CACHE_DIR": str(root / "cache" / "inductor"), "TRITON_CACHE_DIR": str(root / "cache" / "triton")}


def llm_api_of(profile: dict, api_base_url: str) -> dict:
    """The Evaluator's `llm_api` for this server; the key is added from the environment, never here."""
    return {"api_base_url": api_base_url, "model": f"openai/{profile['served_names'].get('student') or profile['served_names']['base']}",
            "input_cost_per_token": 0.0, "output_cost_per_token": 0.0,
            "chat_template_kwargs": {} if profile["thinking"] else {"enable_thinking": False}}


def shell_lines(profile: dict, args_file: Path) -> list[str]:
    """`KEY=VALUE` lines for a launcher to read one by one (never to eval)."""
    values = {"MODEL_PATH": profile["base"]["identity"]["source"], "MODEL_NAME": profile["served_names"]["base"],
              "EVAL_MODEL_NAME": profile["served_names"].get("student") or profile["served_names"]["base"],
              "PORT": str(profile["port"]), "ARGS_FILE": str(args_file)} | environment_of(profile)
    return [f"{key}={value}" for key, value in values.items()]


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=SUMMARY)
    parser.add_argument("--request", type=Path, required=True, help="the serving request (JSON)")
    parser.add_argument("--out", type=Path, help="where the profile is written as JSON")
    parser.add_argument("--args-file", type=Path, help="where vLLM's arguments are written, one a line")
    parser.add_argument("--print", choices=("profile", "args", "sh", "llm_api"), help="print instead of writing")
    parser.add_argument("--api-base-url", default="http://127.0.0.1:8000/v1", help="for --print llm_api")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv if argv is not None else sys.argv[1:])
    try:
        request = json.loads(args.request.read_text(encoding="utf-8"))
        if not isinstance(request, dict) or not request.get("base") or not request.get("name"):
            raise ValueError(f"{args.request} must name a base and a served name")
        profile = profile_of(request)
    except (OSError, ValueError, KeyError, TypeError) as failure:
        print(f"ERROR: {failure}", file=sys.stderr)
        return 2
    shown = {"profile": json.dumps(profile, indent=1, sort_keys=True), "args": "\n".join(vllm_arguments(profile)),
             "sh": "\n".join(shell_lines(profile, args.args_file or Path("vllm.args"))),
             "llm_api": json.dumps(llm_api_of(profile, args.api_base_url), indent=1)}
    if args.out:
        args.out.write_text(shown["profile"] + "\n", encoding="utf-8")
    if args.args_file:
        args.args_file.write_text(shown["args"] + "\n", encoding="utf-8")
    if args.print:
        print(shown[args.print])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
