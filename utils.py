import json
import os
import threading
import time
from datetime import datetime
from pathlib import Path

import requests

API_URL = "https://api.anthropic.com/v1/messages"
TOKEN_URL = API_URL + "/count_tokens"
MODELS_URL = "https://api.anthropic.com/v1/models/"  # + model id -> max_input_tokens (context window)
LOG_PATH = Path(__file__).resolve().parent / "agent" / "model_log.json"

MODEL = "claude-sonnet-4-6"  # one place to change the model for every module
MAX_TOKENS = 16000
TIMEOUT = 300  # seconds per request, so one stuck call can't hang an eval run
RETRY_STATUS = {429, 500, 502, 503, 529}  # rate limit / server errors worth retrying


LOG_LOCK = threading.Lock()  # the eval runs trials in parallel threads: one writer at a time keeps lines whole


# writes one step to agent/model_log.json (plain function so tools without an API key can log too)
def log_step(run_id, module, step, **data):
    entry = {"time": datetime.now().isoformat(timespec="seconds"), "run_id": run_id,
             "module": module, "step": step, **data}
    line = json.dumps(entry, default=str) + "\n"
    with LOG_LOCK, open(LOG_PATH, "a") as f:
        f.write(line)


# for tools that don't call the model: gives them run_id + log()
class Logged:
    run_id = None

    def log(self, step, **data):
        log_step(self.run_id, type(self).__name__, step, **data)


class Utils:
    def __init__(self, api_key=None):
        # fall back to the environment so modules can be created without passing a key around
        self.key = api_key or os.environ.get("ANTHROPIC_API_KEY")
        if not self.key:
            raise ValueError("No API key: pass api_key or set ANTHROPIC_API_KEY")
        self.run_id = None  # set by the agent so log entries from one run can be grouped

    def log(self, step, **data):
        """
        Append one trajectory step / update to agent/model_log.json.
        One JSON object per line, so entries can be added without rewriting the file.
        """
        log_step(self.run_id, type(self).__name__, step, **data)

    def get_headers(self):
        return {"x-api-key": self.key, "anthropic-version": "2023-06-01", "content-type": "application/json"}

    def post_to_url(self, url, body, retries=5):
        """POST body to url, retrying rate-limit/server errors with backoff. Returns the response json."""
        for attempt in range(retries):
            response = requests.post(url, headers=self.get_headers(), json=body, timeout=TIMEOUT)
            if response.status_code not in RETRY_STATUS or attempt == retries - 1:
                break
            # the API's retry-after (seconds) when given, else 1s, 2s, 4s, ... (parallel eval trials hit 429s)
            wait = response.headers.get("retry-after")
            time.sleep(float(wait) if wait and wait.replace(".", "", 1).isdigit() else 2 ** attempt)
        if not response.ok:
            raise RuntimeError(f"API error {response.status_code}: {response.text}")
        return response.json()

    def call(self, messages, system=None, tools=None, max_tokens=MAX_TOKENS, usage=None):
        """One Messages API call. Adds this call's token counts to `usage` if given (for eval cost)."""
        body = {"model": MODEL, "max_tokens": max_tokens, "messages": messages}
        if system:
            body["system"] = system
        if tools:
            body["tools"] = tools
        ans = self.post_to_url(API_URL, body)
        if usage is not None:
            usage["input_tokens"] = usage.get("input_tokens", 0) + ans["usage"]["input_tokens"]
            usage["output_tokens"] = usage.get("output_tokens", 0) + ans["usage"]["output_tokens"]
        return ans

    def count_tokens(self, messages, system=None):
        """Exact token count, used by Memory to decide when to compact."""
        body = {"model": MODEL, "messages": messages}
        if system:
            body["system"] = system
        return self.post_to_url(TOKEN_URL, body)["input_tokens"]

    def input_limit(self):
        """The model's context window (max_input_tokens) from the Models API, used as Memory's token limit."""
        response = requests.get(MODELS_URL + MODEL, headers=self.get_headers(), timeout=TIMEOUT)
        if not response.ok:
            raise RuntimeError(f"API error {response.status_code}: {response.text}")
        return response.json()["max_input_tokens"]

    @staticmethod
    def text_of(ans):
        """All text blocks in a response, joined (skips tool_use and server-tool blocks)."""
        return "".join(b["text"] for b in ans["content"] if b["type"] == "text").strip()
