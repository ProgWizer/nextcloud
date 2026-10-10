"""Diagnose schema enforcement and reasoning settings with synthetic tiny requests."""
import json
from pathlib import Path
import time
import urllib.request

ROOT = Path(__file__).resolve().parent
schema = {"type":"object", "properties":{"schema_probe":{"type":"string", "enum":["SCHEMA_ACTIVE"]}}, "required":["schema_probe"], "additionalProperties":False}
rows = []
for mode in ["no_parser", "native_completion", "exclude_null_token_infinite"]:
    body = {"messages":[{"role":"user", "content":"Return only the empty JSON object {}. Do not add any keys."}], "temperature":0, "max_tokens":100, "stream":False, "cache_prompt":False}
    if mode == "native":
        body["json_schema"] = schema
    else:
        body["response_format"] = {"type":"json_schema", "json_schema":{"name":"schema_probe", "strict":True, "schema":schema}}
    if mode == "no_reasoning":
        body["reasoning_effort"] = "none"
    else:
        body["chat_template_kwargs"] = {"enable_thinking":False}
        body["reasoning_budget"] = 0
    if mode == "exclude_null_token":
        body["logit_bias"] = {"190": -100}
    if mode == "exclude_null_token_infinite":
        body["logit_bias"] = [[190, False]]
    if mode == "no_parser":
        body["reasoning_format"] = "none"
        body["parse_tool_calls"] = False
    endpoint = "/v1/chat/completions"
    if mode == "native_completion":
        endpoint = "/completion"
        body = {"prompt":"Return only the empty JSON object {}. Do not add any keys.","json_schema":schema,"temperature":0,"n_predict":100,"stream":False,"cache_prompt":False}
    started = time.monotonic()
    request = urllib.request.Request("http://127.0.0.1:18080" + endpoint, data=json.dumps(body).encode(), headers={"Content-Type":"application/json"})
    with urllib.request.urlopen(request, timeout=90) as response:
        data = json.loads(response.read())
    content = (data.get("content") if endpoint == "/completion" else data["choices"][0]["message"].get("content")) or ""
    row = {"mode":mode, "seconds":round(time.monotonic()-started,3), "response":data}
    try:
        row["schema_active"] = json.loads(content) == {"schema_probe":"SCHEMA_ACTIVE"}
    except Exception as exc:
        row["schema_active"] = False
        row["parse_error"] = str(exc)
    rows.append(row)
    print(json.dumps({"mode":mode, "schema_active":row["schema_active"], "content":content}, ensure_ascii=False), flush=True)
    (ROOT / "results/k2-probe-diagnostics.json").write_text(json.dumps(rows,ensure_ascii=False,indent=2))
