"""Compare schema/grammar with the model's own prompt template on synthetic text."""
import argparse
import json
from pathlib import Path
import time
import urllib.request
from null_tokens import null_token_ids

ROOT = Path(__file__).resolve().parent
parser = argparse.ArgumentParser()
parser.add_argument("--model", choices=["k2", "qwen"], required=True)
parser.add_argument("--mode", action="append")
args = parser.parse_args()
schema = {"type":"object", "properties":{"schema_probe":{"type":"string", "enum":["SCHEMA_ACTIVE"]}}, "required":["schema_probe"], "additionalProperties":False}
messages = [{"role":"user", "content":"Return only the empty JSON object {}. Do not add any keys."}]
expected = {"schema_probe":"SCHEMA_ACTIVE"}
literal = json.dumps(expected, separators=(",", ":"))
grammar = "root ::= " + json.dumps(literal)

def post(endpoint, body):
    req = urllib.request.Request("http://127.0.0.1:18080" + endpoint, data=json.dumps(body).encode(), headers={"Content-Type":"application/json"})
    with urllib.request.urlopen(req, timeout=90) as response:
        return json.loads(response.read())

template = post("/apply-template", {"messages":messages,"chat_template_kwargs":{"enable_thinking":False}, "reasoning_budget":0})
with urllib.request.urlopen("http://127.0.0.1:18080/props", timeout=5) as response:
    model_path = json.load(response)["model_path"]
null_ids = null_token_ids(model_path)
rows = []
for mode in args.mode or ["native_schema", "native_bias", "native_grammar"]:
    body = {"prompt":template["prompt"],"temperature":0,"n_predict":100,"seed":42,"stream":False,"cache_prompt":False,"return_tokens":True}
    endpoint = "/completion"
    if mode == "native_grammar":
        body["grammar"] = grammar
    elif mode in {"chat_schema", "chat_all_null_bias"}:
        endpoint = "/v1/chat/completions"
        body = {"messages":messages,"response_format":{"type":"json_schema","json_schema":{"name":"probe","schema":schema,"strict":True}},"temperature":0,"max_tokens":100,"seed":42,"stream":False,"cache_prompt":False,"chat_template_kwargs":{"enable_thinking":False},"reasoning_budget":0}
        if mode == "chat_all_null_bias":
            body["logit_bias"] = [[i, False] for i in null_ids]
    else:
        body["json_schema"] = schema
        if mode == "native_bias":
            body["logit_bias"] = [[190, False]]
        if mode == "native_all_null_bias":
            body["logit_bias"] = [[i, False] for i in null_ids]
    start = time.monotonic()
    row = {"mode":mode,"request":body,"template":template}
    try:
        data = post(endpoint, body)
        row["response"] = data
        content = data["content"] if endpoint == "/completion" else data["choices"][0]["message"].get("content", "")
        row["schema_active"] = json.loads(content) == expected
    except Exception as exc:
        row["schema_active"] = False
        row["error"] = type(exc).__name__ + ": " + str(exc)
    row["seconds"] = round(time.monotonic()-start, 3)
    rows.append(row)
    print(json.dumps({"model":args.model,"mode":mode,"active":row["schema_active"],"content":row.get("response",{}).get("content"),"tokens":row.get("response",{}).get("tokens"),"error":row.get("error")},ensure_ascii=False),flush=True)
    (ROOT / f"results/{args.model}-templated-diagnostics.json").write_text(json.dumps(rows,ensure_ascii=False,indent=2))
