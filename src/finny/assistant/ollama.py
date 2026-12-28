"""Talk to the local models."""

from __future__ import annotations

import json
import os
import urllib.request

URL = os.environ.get("FINNY_OLLAMA", "http://127.0.0.1:11434")
CHAT_MODEL = os.environ.get("FINNY_CHAT_MODEL", "qwen2.5-coder:1.5b")
EMBEDDING_MODEL = "all-minilm"
# Temperature 0 and a fixed seed, so the same question nearly always gets the same answer. A GPU
# still rounds a little differently from run to run.
OPTIONS = {
    "temperature": 0,
    "seed": 7,
    "num_ctx": 4096,
    "num_predict": 400,
    # Put the whole model on the GPU. Ollama's own guess leaves half of a 2 GB GPU unused, and
    # answers take ten times as long. Without a GPU this has no effect.
    "num_gpu": int(os.environ.get("FINNY_GPU_LAYERS", "99")),
}


def _post(path: str, body: dict, timeout: int = 180) -> dict:
    request = urllib.request.Request(
        URL + path, json.dumps(body).encode(), {"Content-Type": "application/json"}
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.load(response)


def chat(messages: list[dict], schema: dict | None = None) -> str:
    """`schema` forces the reply to be JSON of that shape."""
    body = {"model": CHAT_MODEL, "messages": messages, "stream": False, "options": OPTIONS}
    if schema:
        body["format"] = schema
    return _post("/api/chat", body)["message"]["content"].strip()


def warm_up() -> None:
    """Load the question model now, so that the first question doesn't have to wait for it."""
    messages = [{"role": "user", "content": "Reply with OK."}]
    body = {"model": CHAT_MODEL, "messages": messages, "stream": False, "options": OPTIONS}
    _post("/api/chat", body, timeout=900)


def embed(texts: list[str]) -> list[list[float]]:
    # This model is tiny. Keeping it off the GPU lets the other one fit in 2 GB.
    body = {"model": EMBEDDING_MODEL, "input": texts, "options": {"num_gpu": 0}}
    return _post("/api/embed", body)["embeddings"]
