"""Read GGUF tokenizer metadata only; identify byte-level BPE tokens with NUL."""
import argparse
import json
from pathlib import Path
import struct

def null_token_ids(path):
    with open(path, "rb") as f:
        def unpack(fmt):
            return struct.unpack("<"+fmt, f.read(struct.calcsize("<"+fmt)))[0]
        def string():
            return f.read(unpack("Q")).decode("utf-8")
        sizes = {0:1,1:1,2:2,3:2,4:4,5:4,6:4,7:1,10:8,11:8,12:8}
        def skip(kind):
            if kind == 8:
                f.seek(unpack("Q"),1)
            elif kind == 9:
                element, count = unpack("I"), unpack("Q")
                if element in sizes:
                    f.seek(sizes[element]*count,1)
                else:
                    for _ in range(count):
                        skip(element)
            else:
                f.seek(sizes[kind],1)
        if f.read(4) != b"GGUF" or unpack("I") != 3:
            raise ValueError("Expected GGUF version 3")
        tensor_count, metadata_count = unpack("Q"), unpack("Q")
        tokenizer = None
        ids = None
        for _ in range(metadata_count):
            key, kind = string(), unpack("I")
            if key == "tokenizer.ggml.model":
                if kind != 8:
                    raise ValueError("Invalid tokenizer metadata")
                tokenizer = string()
            elif key == "tokenizer.ggml.tokens":
                if kind != 9 or unpack("I") != 8:
                    raise ValueError("Invalid tokens array")
                ids = []
                for token_id in range(unpack("Q")):
                    token = string()
                    # GPT-2's byte-to-unicode encoding maps byte 0 to U+0100.
                    if "\x00" in token or "\u0100" in token:
                        ids.append(token_id)
            else:
                skip(kind)
        if tokenizer != "gpt2" or ids is None:
            raise ValueError("Only verified byte-level GPT-2 tokenizers are supported")
        return ids

if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("model", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    ids = null_token_ids(args.model)
    args.out.write_text(json.dumps(ids))
    print(json.dumps({"null_token_count":len(ids),"null_token_ids":ids}))
