"""Coding harness entrypoint (Phase 1)."""

from __future__ import annotations

import http.client
import json
import os
import sys
import time
import urllib.error
import urllib.request

DEFAULT_PROMPT = "Say hello in one short sentence."
MAX_TOOL_OUTPUT_CHARS = 10_000

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "Read a text file from the project and return its contents.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Path to the file, relative to the project folder.",
                    }
                },
                "required": ["path"],
            },
        },
    }
]


class CLIError(Exception):
    """Invalid command-line usage or missing configuration."""


class LLMError(Exception):
    """Transport, HTTP status, timeout, or response-format error from the LLM API."""


def load_dotenv(path: str) -> None:
    """Load KEY=VALUE pairs from path into os.environ without overwriting existing keys."""
    if not os.path.isfile(path):
        return
    try:
        with open(path, encoding="utf-8-sig") as f:
            lines = f.readlines()
    except (OSError, UnicodeDecodeError):
        return

    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if not key:
            continue
        value = value.strip().strip('"').strip("'")
        os.environ.setdefault(key, value)


def parse_args(argv: list[str]) -> str | None:
    """Parse CLI flags and return the -p prompt string, or None when -p is omitted."""
    prompt: str | None = None
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "-p":
            if i + 1 >= len(argv):
                raise CLIError("Missing prompt after -p.")
            prompt = argv[i + 1]
            i += 2
        elif arg == "--yes":
            i += 1
        else:
            raise CLIError(f"Unknown argument: {arg}")
    return prompt


def _extract_error_detail(err: urllib.error.HTTPError) -> str:
    """Safely read and format an HTTP error response body."""
    try:
        with err:
            raw = err.read()
    except (OSError, http.client.HTTPException):
        raw = b""

    text = raw.decode("utf-8", errors="replace").strip()
    if text:
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            parsed = None

        if isinstance(parsed, dict):
            err_obj = parsed.get("error")
            if isinstance(err_obj, dict) and err_obj.get("message"):
                return str(err_obj["message"]).strip()
            if isinstance(err_obj, str) and err_obj.strip():
                return err_obj.strip()
            for key in ("message", "detail"):
                val = parsed.get(key)
                if isinstance(val, str) and val.strip():
                    return val.strip()

        return text[:500] + ("..." if len(text) > 500 else "")

    return str(getattr(err, "reason", "") or "HTTP error")


def read_file(path: str) -> str:
    """Read a text file from the working directory, truncating long output."""
    if not isinstance(path, str) or not path.strip():
        return "Error: path must be a non-empty string."
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            content = f.read(MAX_TOOL_OUTPUT_CHARS + 1)
    except (OSError, ValueError) as e:
        return f"Error: could not read {path}: {e}"
    if len(content) > MAX_TOOL_OUTPUT_CHARS:
        return content[:MAX_TOOL_OUTPUT_CHARS] + "\n[output truncated]"
    return content


TOOL_FUNCTIONS = {
    "read_file": read_file,
}


def execute_tool(name: str, arguments_json: object) -> str:
    """Parse tool arguments, run a registered tool safely, and return a bounded string."""
    try:
        preview = arguments_json if isinstance(arguments_json, str) else json.dumps(arguments_json)
    except TypeError:
        preview = str(arguments_json)
    if len(preview) > 200:
        preview = preview[:200] + "..."
    print(f"  -> {name}({preview})", file=sys.stderr)

    if name not in TOOL_FUNCTIONS:
        return f"Error: unknown tool: {name}"

    if isinstance(arguments_json, dict):
        args = arguments_json
    elif isinstance(arguments_json, str):
        try:
            args = json.loads(arguments_json) if arguments_json.strip() else {}
        except json.JSONDecodeError as e:
            return f"Error: invalid JSON arguments for {name}: {e}"
    else:
        return f"Error: invalid JSON arguments for {name}: expected string."

    if not isinstance(args, dict):
        return f"Error: tool arguments for {name} must be a JSON object."

    try:
        result = TOOL_FUNCTIONS[name](**args)
    except TypeError as e:
        return f"Error: invalid arguments for {name}: {e}"
    except Exception as e:
        return f"Error: tool {name} failed: {e}"

    result_str = str(result)
    if len(result_str) > MAX_TOOL_OUTPUT_CHARS and not result_str.endswith("\n[output truncated]"):
        result_str = result_str[:MAX_TOOL_OUTPUT_CHARS] + "\n[output truncated]"
    return result_str


def call_llm(
    base_url: str,
    api_key: str,
    model: str,
    messages: list[dict],
    tools: list[dict] | None = None,
) -> dict:
    """Send a Chat Completions POST request and return the parsed JSON dict."""
    url = base_url.rstrip("/") + "/chat/completions"
    body: dict = {
        "model": model,
        "messages": messages,
    }
    if tools:
        body["tools"] = tools
    payload = json.dumps(body).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "Authorization": "Bearer " + api_key,
        "User-Agent": "my-coding-harness/0.1",
    }

    try:
        request = urllib.request.Request(url, data=payload, headers=headers, method="POST")
    except ValueError as e:
        raise LLMError(f"Invalid request configuration: {e}") from None

    retry_delays = (1, 2)
    raw = b""
    for attempt in range(len(retry_delays) + 1):
        try:
            with urllib.request.urlopen(request, timeout=120) as response:
                raw = response.read()
            break
        except urllib.error.HTTPError as e:
            detail = _extract_error_detail(e)
            if e.code == 429 and attempt < len(retry_delays):
                time.sleep(retry_delays[attempt])
                continue
            raise LLMError(f"API error {e.code}: {detail}") from None
        except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException) as e:
            reason = getattr(e, "reason", None) or str(e)
            raise LLMError(f"Could not reach the server: {reason}") from None
        except ValueError as e:
            raise LLMError(f"Invalid request URL or headers: {e}") from None

    text = raw.decode("utf-8", errors="replace")
    try:
        data = json.loads(text)
    except json.JSONDecodeError as e:
        raise LLMError(f"Invalid JSON response from server: {e}") from None

    if not isinstance(data, dict):
        raise LLMError("Malformed API response: missing choices[0].message.")
    choices = data.get("choices")
    if not isinstance(choices, list) or not choices:
        raise LLMError("Malformed API response: missing choices[0].message.")
    if not isinstance(choices[0], dict) or not isinstance(choices[0].get("message"), dict):
        raise LLMError("Malformed API response: missing choices[0].message.")

    return data


def _validate_tool_calls(raw_tool_calls: object) -> list[dict]:
    """Validate tool_calls entries while preserving provider metadata such as extra_content."""
    if raw_tool_calls is None:
        return []
    if not isinstance(raw_tool_calls, list):
        raise LLMError("Malformed API response: tool_calls must be a list.")

    validated: list[dict] = []
    for call in raw_tool_calls:
        if not isinstance(call, dict):
            raise LLMError("Malformed API response: invalid tool_calls entry.")
        call_id = call.get("id")
        fn = call.get("function")
        if not isinstance(call_id, str) or not call_id or not isinstance(fn, dict):
            raise LLMError("Malformed API response: invalid tool_calls entry.")
        fn_name = fn.get("name")
        if not isinstance(fn_name, str) or not fn_name:
            raise LLMError("Malformed API response: invalid tool_calls entry.")
        if not isinstance(fn.get("arguments"), str):
            fn_copy = dict(fn)
            fn_copy["arguments"] = json.dumps(fn.get("arguments", {}))
            call = {**call, "function": fn_copy}
        validated.append(call)
    return validated


def extract_reply(data: dict) -> str:
    """Extract the assistant text content from a validated Chat Completions response."""
    content = data["choices"][0]["message"].get("content")
    if not isinstance(content, str):
        raise LLMError("Malformed API response: choices[0].message.content is not a string.")
    return content


def format_usage(data: dict) -> str | None:
    """Format token usage from a Chat Completions response for stderr."""
    usage = data.get("usage")
    if not isinstance(usage, dict):
        return None
    prompt_tokens = usage.get("prompt_tokens")
    completion_tokens = usage.get("completion_tokens")
    if prompt_tokens is None and completion_tokens is None:
        return None
    in_str = str(prompt_tokens) if prompt_tokens is not None else "?"
    out_str = str(completion_tokens) if completion_tokens is not None else "?"
    return f"[tokens: {in_str} in, {out_str} out]"


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for single-turn prompt execution."""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except OSError:
                pass

    try:
        args = sys.argv[1:] if argv is None else argv
        prompt = parse_args(args)

        load_dotenv(".env")
        load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".env"))

        base_url = os.environ.get("LLM_BASE_URL", "").strip()
        api_key = os.environ.get("LLM_API_KEY", "").strip()
        model = os.environ.get("LLM_MODEL", "").strip()

        if not base_url or not model:
            raise CLIError("please set LLM_BASE_URL and LLM_MODEL (see .env.example).")

        user_prompt = DEFAULT_PROMPT if prompt is None else prompt
        messages = [{"role": "user", "content": user_prompt}]

        data = call_llm(base_url, api_key, model, messages, tools=TOOLS)
        usage_line = format_usage(data)
        if usage_line:
            print(usage_line, file=sys.stderr)

        message = data["choices"][0]["message"]
        calls = _validate_tool_calls(message.get("tool_calls"))
        if calls:
            messages.append({
                "role": message.get("role", "assistant"),
                "content": message.get("content"),
                "tool_calls": calls,
            })
            for call in calls:
                fn = call["function"]
                result = execute_tool(fn["name"], fn.get("arguments", "{}"))
                messages.append({
                    "role": "tool",
                    "tool_call_id": call["id"],
                    "content": result,
                })
            data = call_llm(base_url, api_key, model, messages, tools=TOOLS)
            usage_line = format_usage(data)
            if usage_line:
                print(usage_line, file=sys.stderr)
            msg2 = data["choices"][0]["message"]
            if msg2.get("content") is None and msg2.get("tool_calls"):
                raise LLMError("Model requested another tool call, which exceeds Phase 1's single tool round trip.")

        reply = extract_reply(data)
        print(reply)
        return 0
    except (CLIError, LLMError) as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Error: interrupted.", file=sys.stderr)
        return 130
    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
