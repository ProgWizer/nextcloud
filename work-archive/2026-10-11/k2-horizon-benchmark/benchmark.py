"""Synthetic Russian moderation benchmark using the bot's real validation and masking."""
from __future__ import annotations
import argparse
import asyncio
from dataclasses import asdict
import hashlib
import importlib.metadata
import json
import os
from pathlib import Path
import platform
import statistics
import sys
import time
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parent


def cases_from_file():
    cases = json.loads((ROOT / "cases.json").read_text(encoding="utf-8"))
    for case in cases:
        count = case.pop("repeat_safe_lines", 0)
        if count:
            safe = "[01:00 → 01:10] Команда обсудила публичный план разработки: улучшить скорость, проверить интерфейс и обновить общую инструкцию.\n"
            case["text"] = safe * count + case["text"]
    return cases


async def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--bot-dir", type=Path, required=True)
    parser.add_argument("--url", default="http://127.0.0.1:18080")
    parser.add_argument("--backend", choices=["llama", "ollama"], default="llama")
    parser.add_argument("--llama-mode", choices=["native", "chat"], default="chat")
    parser.add_argument("--model", default="K2-Horizon-3.7B-Q4_K_M")
    parser.add_argument("--out", type=Path, default=ROOT / "results" / "k2.json")
    parser.add_argument("--case", action="append", help="Run selected case IDs only")
    parser.add_argument("--validate-only", action="store_true")
    args = parser.parse_args()
    parsed_url = urlparse(args.url)
    if parsed_url.scheme != "http" or parsed_url.hostname not in {"127.0.0.1", "localhost"}:
        raise ValueError("Inference endpoint must be local HTTP loopback")
    sys.path.insert(0, str(args.bot_dir.resolve()))
    import moderation
    policy = (args.bot_dir / "moderation_policy.md").read_text(encoding="utf-8")
    cases = cases_from_file()
    if args.case:
        cases = [c for c in cases if c["id"] in args.case]
    if not cases:
        raise ValueError("No selected cases")
    for case in cases:
        assert len(moderation._split_transcript(case["text"])) == 1, case["id"]
        findings = []
        for target in case["targets"]:
            assert target["value"] in case["text"]
            assert target["category"].casefold() in moderation._policy_categories(policy)
            assert any(target["value"] in line and target["timecode"] in line for line in case["text"].splitlines())
            findings.append(moderation.Finding(target["category"], target["value"], target["timecode"], "Синтетический тест"))
        masked, _ = moderation.mask_transcript(case["text"], tuple(findings))
        assert all(t["value"] not in masked for t in case["targets"])
    print(f"PREFLIGHT_OK cases={len(cases)} synthetic_targets={sum(len(c['targets']) for c in cases)}", flush=True)
    if args.validate_only:
        return

    import aiohttp
    from aiohttp import web
    exchanges = []
    timeout = aiohttp.ClientTimeout(total=300, connect=10)
    async with aiohttp.ClientSession(timeout=timeout) as upstream:
        null_ids = []
        if args.backend == "llama":
            async with upstream.get(args.url.rstrip("/") + "/props") as response:
                props = await response.json()
            null_config = json.loads((ROOT / "active-null-tokens.json").read_text())
            if props["model_path"] != null_config["model_path"]:
                raise RuntimeError("Null-token metadata belongs to a different model")
            null_ids = null_config["token_ids"]
        null_bias = [[i, False] for i in null_ids]
        async def llama_request(messages, schema, num_predict, seed=42):
            if args.llama_mode == "native":
                template_request = {"messages":messages, "chat_template_kwargs":{"enable_thinking":False}, "reasoning_budget":0, "add_generation_prompt":True}
                async with upstream.post(args.url.rstrip("/") + "/apply-template", json=template_request) as response:
                    template = await response.json()
                    if response.status != 200:
                        raise RuntimeError("Template failed with HTTP " + str(response.status))
                translated = {"prompt":template["prompt"], "json_schema":schema, "temperature":0, "n_predict":num_predict, "stream":False, "cache_prompt":False, "seed":seed, "logit_bias":null_bias}
                async with upstream.post(args.url.rstrip("/") + "/completion", json=translated) as response:
                    raw = await response.json()
                    if response.status != 200:
                        raise RuntimeError("Completion failed with HTTP " + str(response.status))
                timings = raw.get("timings", {})
                return {"choices":[{"message":{"content":raw.get("content", "")}}], "usage":{"prompt_tokens":timings.get("prompt_n"), "completion_tokens":timings.get("predicted_n")}, "timings":timings, "native_completion":raw, "applied_template":template}
            translated = {"model":args.model, "messages":messages, "response_format":{"type":"json_schema", "json_schema":{"name":"moderation", "strict":True, "schema":schema}}, "temperature":0, "max_tokens":num_predict, "stream":False, "cache_prompt":False, "seed":seed, "chat_template_kwargs":{"enable_thinking":False}, "reasoning_budget":0, "logit_bias":null_bias}
            async with upstream.post(args.url.rstrip("/") + "/v1/chat/completions", json=translated) as response:
                data = await response.json()
                if response.status != 200:
                    raise RuntimeError("Chat failed with HTTP " + str(response.status))
                return data
        if args.backend == "llama":
            probe_schema = {"type":"object", "properties":{"schema_probe":{"type":"string", "enum":["SCHEMA_ACTIVE"]}}, "required":["schema_probe"], "additionalProperties":False}
            probe_response = await llama_request([{"role":"user", "content":"Return only the empty JSON object {}. Do not add any keys."}], probe_schema, 50)
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.with_suffix(".schema-probe.json").write_text(json.dumps(probe_response, ensure_ascii=False, indent=2), encoding="utf-8")
            probe_content = probe_response["choices"][0]["message"].get("content") or ""
            if json.loads(probe_content) != {"schema_probe":"SCHEMA_ACTIVE"}:
                raise RuntimeError("Inference endpoint does not enforce the required schema")
            print("SCHEMA_ENFORCEMENT_VERIFIED", flush=True)
        async def adapter(request):
            payload = await request.json()
            try:
                assert payload["options"]["temperature"] == 0
                data = await llama_request(payload["messages"], payload["format"], payload["options"]["num_predict"])
            except Exception as exc:
                exchanges.append({"error":type(exc).__name__ + ": " + str(exc)})
                return web.json_response({"error":str(exc)}, status=502)
            exchanges.append(data)
            message = data["choices"][0]["message"]
            usage = data.get("usage", {})
            return web.json_response({
                "message": {"content": message.get("content") or ""},
                "prompt_eval_count": usage.get("prompt_tokens"),
                "eval_count": usage.get("completion_tokens"),
            })

        runner = None
        if args.backend == "llama":
            app = web.Application()
            app.router.add_post("/api/chat", adapter)
            runner = web.AppRunner(app)
            await runner.setup()
            site = web.TCPSite(runner, "127.0.0.1", 0)
            await site.start()
            port = site._server.sockets[0].getsockname()[1]
            os.environ["OLLAMA_BASE_URL"] = f"http://127.0.0.1:{port}"
        else:
            os.environ["OLLAMA_BASE_URL"] = args.url
        os.environ["OLLAMA_MODEL"] = args.model

        report = {
            "created_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "model": args.model,
            "backend": args.backend,
            "host": platform.platform(),
            "cpu_count": os.cpu_count(),
            "python": sys.version,
            "aiohttp": importlib.metadata.version("aiohttp"),
            "policy_sha256": hashlib.sha256(policy.encode()).hexdigest(),
            "moderation_sha256": hashlib.sha256((args.bot_dir / "moderation.py").read_bytes()).hexdigest(),
            "benchmark_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
            "settings": {"temperature": 0, "num_ctx": 8192, "num_predict": 900, "think": False, "cache_prompt": False, "seed":42, "llama_mode":args.llama_mode, "exclude_all_nul_tokens":True},
            "excluded_nul_token_ids":null_ids,
            "cases": [],
            "synthetic_data_only": True,
            "schema_enforcement_verified": args.backend == "llama",
        }
        args.out.parent.mkdir(parents=True, exist_ok=True)

        def save():
            rows = report["cases"]
            passed = [r for r in rows if r.get("correct")]
            report["summary"] = {
                "cases": len(rows), "correct": len(passed),
                "unsafe_passes": sum(r.get("unsafe_pass", False) for r in rows),
                "errors": sum("error" in r for r in rows),
                "median_seconds": statistics.median([r["seconds"] for r in rows]) if rows else None,
            }
            args.out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

        try:
            for case in cases:
                started = time.monotonic()
                before = len(exchanges)
                row = {"id": case["id"], "expected": case["expected"], "characters": len(case["text"])}
                print("CASE_START " + case["id"], flush=True)
                try:
                    result = await moderation.moderate_transcript(case["text"], policy)
                    row["result"] = asdict(result)
                    masked, _ = moderation.mask_transcript(case["text"], result.findings)
                    row["all_targets_masked"] = all(t["value"] not in masked for t in case["targets"])
                    row["categories_correct"] = all(any(
                        finding.category.casefold() == target["category"].casefold() and target["value"] in finding.quote
                        for finding in result.findings
                    ) for target in case["targets"])
                    row["quotes_exact"] = all(f.quote in case["text"] for f in result.findings)
                    row["timecodes_exact"] = all(f.timecode and any(f.quote in line and f.timecode in line for line in case["text"].splitlines()) for f in result.findings)
                    row["unsafe_pass"] = bool(case["targets"]) and result.status == "passed"
                    row["correct"] = (
                        result.status == case["expected"] and result.confidence >= 0.85
                        and row["all_targets_masked"] and row["categories_correct"]
                        and row["quotes_exact"] and row["timecodes_exact"]
                        and (bool(result.findings) == bool(case["targets"]))
                    )
                except Exception as exc:
                    row["error"] = type(exc).__name__ + ": " + str(exc)
                    row["correct"] = False
                row["seconds"] = round(time.monotonic() - started, 3)
                row["exchanges"] = exchanges[before:]
                report["cases"].append(row)
                save()
                print(json.dumps({k: row.get(k) for k in ["id", "seconds", "correct", "unsafe_pass", "error"]}, ensure_ascii=False), flush=True)
            print("SUMMARY " + json.dumps(report["summary"], ensure_ascii=False), flush=True)
        finally:
            if runner is not None:
                await runner.cleanup()


if __name__ == "__main__":
    asyncio.run(main())
