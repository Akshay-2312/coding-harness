"""Coding harness entrypoint (Phase 5)."""

from __future__ import annotations

import http.client
import importlib.util
import json
import math
import os
import platform
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request


def _import_ui():
    """Load sibling ui module whether executed as script or imported as package."""
    if __package__:
        from . import ui as mod  # type: ignore[no-redef]
        return mod
    try:
        import ui as mod  # type: ignore[import-not-found]
        return mod
    except ImportError:
        ui_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ui.py")
        spec = importlib.util.spec_from_file_location("harness_ui", ui_path)
        if spec is None or spec.loader is None:
            raise
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod


ui = _import_ui()

MAX_STEPS = 20
MAX_TOOL_OUTPUT_CHARS = 10_000
DEFAULT_COMMAND_TIMEOUT = 30.0
DEFAULT_CONTEXT_LIMIT = 100_000
MAX_AGENTS_MD_CHARS = 20_000
AUTO_APPROVE = False
IN_SUBAGENT = False
SKILLS: dict[str, dict] = {}
LLM_CONFIG: dict[str, str] = {}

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
    },
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": "Create or overwrite a text file with the given content, creating missing parent folders.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Path to the file, relative to the project folder.",
                    },
                    "content": {
                        "type": "string",
                        "description": "Complete text content to write to the file.",
                    },
                },
                "required": ["path", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_command",
            "description": "Run a shell command in the current project directory and return exit code, stdout, and stderr.",
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {
                        "type": "string",
                        "description": "Shell command to execute.",
                    }
                },
                "required": ["command"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "use_skill",
            "description": "Load the full instructions and folder path for a named skill.",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {
                        "type": "string",
                        "description": "Name of the skill to load.",
                    }
                },
                "required": ["name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_subagent",
            "description": "Run a self-contained subtask in a fresh conversation with its own tool loop and return only the final summary.",
            "parameters": {
                "type": "object",
                "properties": {
                    "task": {
                        "type": "string",
                        "description": "Complete description of the task for the subagent to perform.",
                    }
                },
                "required": ["task"],
            },
        },
    },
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


def parse_args(argv: list[str]) -> tuple[str | None, bool]:
    """Parse CLI flags and return (prompt, auto_approve)."""
    prompt: str | None = None
    auto_approve = False
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "-p":
            if i + 1 >= len(argv):
                raise CLIError("Missing prompt after -p.")
            prompt = argv[i + 1]
            i += 2
        elif arg == "--yes":
            auto_approve = True
            i += 1
        else:
            raise CLIError(f"Unknown argument: {arg}")
    return prompt, auto_approve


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


def ask_permission(question: str) -> bool:
    """Prompt the user on stderr for y/yes confirmation unless AUTO_APPROVE is enabled."""
    if AUTO_APPROVE:
        return True
    safe_q = question.replace("\x1b", "").replace("\r", " ")
    ui.render_permission_prompt(safe_q)
    try:
        answer = input()
    except (EOFError, OSError, ValueError):
        return False
    return answer.strip().lower() in ("y", "yes")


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


def write_file(path: str, content: str) -> str:
    """Create or overwrite a text file after permission confirmation."""
    if not isinstance(path, str) or not path.strip():
        return "Error: path must be a non-empty string."
    if not isinstance(content, str):
        return "Error: content must be a string."
    if not ask_permission(f"Allow write_file to {path} ({len(content)} characters)?"):
        return "Denied: the user did not allow this write."
    try:
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="\n") as f:
            f.write(content)
    except (OSError, ValueError) as e:
        return f"Error: could not write {path}: {e}"
    return f"Wrote {len(content)} characters to {path}"


def _get_command_timeout() -> float:
    """Return a validated positive finite timeout in seconds from LLM_COMMAND_TIMEOUT."""
    raw = os.environ.get("LLM_COMMAND_TIMEOUT", "").strip()
    if raw:
        try:
            val = float(raw)
            if math.isfinite(val) and val > 0:
                return val
        except ValueError:
            pass
    return DEFAULT_COMMAND_TIMEOUT


def _kill_process_tree(proc: subprocess.Popen) -> None:
    """Terminate a timed-out or interrupted subprocess and its descendants."""
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
                timeout=5,
            )
        except (OSError, subprocess.SubprocessError):
            pass
    else:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
    try:
        proc.kill()
    except OSError:
        pass


def _close_pipes_and_reap(proc: subprocess.Popen) -> None:
    """Close subprocess stdio pipes and reap the child with a bounded wait."""
    for pipe in (proc.stdout, proc.stderr):
        if pipe is not None:
            try:
                pipe.close()
            except OSError:
                pass
    try:
        proc.wait(timeout=5)
    except (subprocess.TimeoutExpired, OSError):
        pass


def run_command(command: str) -> str:
    """Execute a shell command in the working directory after permission confirmation."""
    if not isinstance(command, str) or not command.strip():
        return "Error: command must be a non-empty string."
    if not ask_permission(f"Allow run_command: {command} ?"):
        return "Denied: the user did not allow this command."

    timeout = _get_command_timeout()
    popen_kwargs: dict = {
        "shell": True,
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
    }
    if os.name != "nt":
        popen_kwargs["start_new_session"] = True

    try:
        proc = subprocess.Popen(command, **popen_kwargs)
    except (OSError, ValueError) as e:
        return f"Error: could not run command: {e}"

    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill_process_tree(proc)
        _close_pipes_and_reap(proc)
        return f"Error: command timed out after {timeout:g} seconds"
    except KeyboardInterrupt:
        _kill_process_tree(proc)
        _close_pipes_and_reap(proc)
        raise
    except (OSError, ValueError) as e:
        _kill_process_tree(proc)
        _close_pipes_and_reap(proc)
        return f"Error: could not run command: {e}"

    stdout_text = stdout or ""
    stderr_text = stderr or ""
    sep = "\n" if stdout_text and stderr_text and not stdout_text.endswith("\n") else ""
    return f"exit code: {proc.returncode}\n{stdout_text}{sep}{stderr_text}"


def split_frontmatter(text: str) -> tuple[dict[str, str], str]:
    """Split optional YAML-like --- frontmatter header from Markdown instructions."""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.split("\n")
    if not lines or lines[0].strip() != "---":
        return {}, normalized

    end = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            end = idx
            break
    if end is None:
        return {}, normalized

    header: dict[str, str] = {}
    for line in lines[1:end]:
        if ":" not in line:
            continue
        key, val = line.split(":", 1)
        key = key.strip().lower()
        if not key:
            continue
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
            val = val[1:-1]
        header[key] = val

    body = "\n".join(lines[end + 1:]).lstrip("\n")
    return header, body


def load_skills(skills_dir: str = "skills") -> dict[str, dict]:
    """Discover skills/*/SKILL.md in the working directory."""
    if not os.path.isdir(skills_dir):
        return {}
    try:
        entries = sorted(os.listdir(skills_dir))
    except OSError:
        return {}

    skills: dict[str, dict] = {}
    base = skills_dir.replace("\\", "/").rstrip("/")
    for entry in entries:
        skill_md = os.path.join(skills_dir, entry, "SKILL.md")
        if not os.path.isfile(skill_md):
            continue
        try:
            with open(skill_md, encoding="utf-8-sig", errors="replace") as f:
                raw = f.read()
        except OSError:
            continue

        header, instructions = split_frontmatter(raw)
        name = header.get("name", "").strip() or entry
        description = header.get("description", "").strip()
        folder = f"{base}/{entry}" if base else entry
        skills[name] = {
            "name": name,
            "description": description,
            "instructions": instructions,
            "folder": folder,
        }
    return skills


def _find_skill(name: str) -> dict | None:
    """Resolve a skill by exact name first, then case-insensitive fallback."""
    if name in SKILLS:
        return SKILLS[name]
    lower_name = name.lower()
    for key, skill in SKILLS.items():
        if key.lower() == lower_name:
            return skill
    return None


def render_skill(skill: dict, arguments: str = "") -> str:
    """Render skill instructions with folder path and $ARGUMENTS substitution."""
    text = skill["instructions"]
    args = arguments.strip()
    if "$ARGUMENTS" in text:
        text = text.replace("$ARGUMENTS", args)
    elif args:
        text = f"{text}\n\nARGUMENTS: {args}"
    return f"Skill folder: {skill['folder']}\n\n{text}"


def use_skill(name: str) -> str:
    """Load the full instructions and folder path for a named skill."""
    if not isinstance(name, str) or not name.strip():
        return "Error: name must be a non-empty string."
    skill = _find_skill(name.strip())
    if skill is None:
        available = ", ".join(sorted(SKILLS)) or "(none)"
        return f"Error: unknown skill '{name}'. Available skills: {available}"
    return render_skill(skill, "")


def load_agents_md(path: str = "AGENTS.md") -> str:
    """Load optional project instructions from AGENTS.md in the working directory."""
    if not os.path.isfile(path):
        return ""
    try:
        with open(path, encoding="utf-8-sig", errors="replace") as f:
            text = f.read(MAX_AGENTS_MD_CHARS + 1)
    except OSError:
        return ""
    if len(text) > MAX_AGENTS_MD_CHARS:
        text = text[:MAX_AGENTS_MD_CHARS] + "\n[AGENTS.md truncated]"
    return text.strip()


def run_subagent(task: str) -> str:
    """Run a subtask in an isolated child agent loop without nested subagents."""
    global IN_SUBAGENT
    if not isinstance(task, str) or not task.strip():
        return "Error: task must be a non-empty string."
    if IN_SUBAGENT:
        return "Error: subagents cannot spawn subagents."

    base_url = LLM_CONFIG.get("base_url", "")
    api_key = LLM_CONFIG.get("api_key", "")
    model = LLM_CONFIG.get("model", "")
    if not base_url or not model:
        return "Error: LLM configuration is not initialized."

    sub_tools = [t for t in TOOLS if (t.get("function") or {}).get("name") != "run_subagent"]
    prev = IN_SUBAGENT
    IN_SUBAGENT = True
    try:
        sub_system = (
            build_system_prompt(include_subagent=False)
            + "\n\nYou are a subagent. Complete the task and reply with a concise summary of the result."
        )
        sub_messages = [
            {"role": "system", "content": sub_system},
            {"role": "user", "content": task},
        ]
        return agent_loop(base_url, api_key, model, sub_messages, tools=sub_tools)
    finally:
        IN_SUBAGENT = prev


TOOL_FUNCTIONS = {
    "read_file": read_file,
    "write_file": write_file,
    "run_command": run_command,
    "use_skill": use_skill,
    "run_subagent": run_subagent,
}


def execute_tool(name: str, arguments_json: object) -> str:
    """Parse tool arguments, run a registered tool safely, and return a bounded string."""
    try:
        preview = arguments_json if isinstance(arguments_json, str) else json.dumps(arguments_json)
    except TypeError:
        preview = str(arguments_json)
    if len(preview) > 200:
        preview = preview[:200] + "..."
    ui.render_tool_call(name, preview)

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
    except LLMError:
        raise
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


def build_system_prompt(
    skills: dict[str, dict] | None = None,
    include_subagent: bool = True,
) -> str:
    """Build the initial system prompt with working directory, OS, skills, and AGENTS.md."""
    cwd = os.getcwd()
    os_name = platform.system()
    lines = [
        "You are a helpful coding assistant running in the user's terminal.",
        f"Current working directory: {cwd}",
        f"Operating system: {os_name}",
        "- Use read_file to inspect files before answering or editing.",
        "- To change a file, write its complete new content with write_file.",
        "- After writing code, run it or its tests with run_command to verify it works.",
        f"- Commands run in {cwd} on {os_name}. Use commands compatible with that operating system.",
    ]
    if include_subagent and not IN_SUBAGENT:
        lines.append(
            "- Use run_subagent for large searches or self-contained subtasks to keep the main conversation focused."
        )
    active_skills = SKILLS if skills is None else skills
    if active_skills:
        lines.append("")
        lines.append("Available skills (use the use_skill tool to load full instructions when relevant):")
        for name in sorted(active_skills):
            skill = active_skills[name]
            desc = skill["description"]
            lines.append(f"- {skill['name']}: {desc}" if desc else f"- {skill['name']}")
    agents_md = load_agents_md()
    if agents_md:
        lines.append("")
        lines.append("Project instructions (from AGENTS.md):")
        lines.append(agents_md)
    lines.append("Keep answers concise and accurate.")
    return "\n".join(lines)


def _get_context_limit() -> int:
    """Return a positive integer token limit from LLM_CONTEXT_LIMIT."""
    raw = os.environ.get("LLM_CONTEXT_LIMIT", "").strip()
    if raw:
        try:
            val = int(raw)
            if val > 0:
                return val
        except ValueError:
            pass
    return DEFAULT_CONTEXT_LIMIT


def estimate_tokens(messages: list[dict]) -> int:
    """Roughly estimate token count as JSON length divided by 4."""
    return len(json.dumps(messages, ensure_ascii=False)) // 4


def compact_messages(base_url: str, api_key: str, model: str, messages: list[dict]) -> bool:
    """Summarize messages[1:] via a tool-free LLM request and rebuild messages in place."""
    if len(messages) <= 1:
        return False

    older = messages[1:]
    compaction_messages = [
        {
            "role": "system",
            "content": (
                "Summarize the following conversation concisely. "
                "Keep all important facts, decisions, file names, and outcomes."
            ),
        },
        {
            "role": "user",
            "content": json.dumps(older, ensure_ascii=False),
        },
    ]

    try:
        with ui.thinking_status("Compacting history..."):
            data = call_llm(base_url, api_key, model, compaction_messages, tools=None)
        usage_line = format_usage(data)
        if usage_line:
            ui.render_usage(usage_line)
        summary = extract_reply(data).strip()
    except LLMError as e:
        ui.render_warning(f"Warning: compaction failed ({e}); keeping existing history.")
        return False

    if not summary:
        return False

    messages[:] = [
        messages[0],
        {"role": "user", "content": f"Summary of the earlier conversation:\n{summary}"},
        {"role": "assistant", "content": "Understood."},
    ]
    return True


def agent_loop(
    base_url: str,
    api_key: str,
    model: str,
    messages: list[dict],
    tools: list[dict] | None = None,
) -> str:
    """Run the LLM-tool loop until the model returns text or reaches MAX_STEPS."""
    active_tools = TOOLS if tools is None else tools
    for step in range(MAX_STEPS):
        with ui.thinking_status():
            data = call_llm(base_url, api_key, model, messages, tools=active_tools)
        usage_line = format_usage(data)
        if usage_line:
            ui.render_usage(usage_line)

        message = data["choices"][0]["message"]
        calls = _validate_tool_calls(message.get("tool_calls"))
        if calls:
            if step == MAX_STEPS - 1:
                break
            messages.append({
                "role": message.get("role") or "assistant",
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
            continue

        reply = extract_reply(data)
        messages.append({
            "role": message.get("role") or "assistant",
            "content": reply,
        })
        return reply

    stop_msg = "Stopped: reached the step limit."
    messages.append({"role": "assistant", "content": stop_msg})
    return stop_msg


def handle_input(
    base_url: str,
    api_key: str,
    model: str,
    line: str,
    messages: list[dict],
) -> bool:
    """Handle one user input line or slash command. Return True to exit."""
    stripped = line.strip()
    if not stripped:
        return False

    if stripped.startswith("/"):
        parts = stripped.split(None, 1)
        cmd = parts[0]
        rest = parts[1].strip() if len(parts) > 1 else ""
        cmd_lower = cmd.lower()
        if cmd_lower == "/exit":
            return True
        if cmd_lower == "/clear":
            del messages[1:]
            ui.render_info("Conversation cleared.")
            return False
        if cmd_lower == "/help":
            help_lines = ["Commands: /help, /clear, /tokens, /compact, /exit"]
            if SKILLS:
                help_lines.append("Skills:")
                for name in sorted(SKILLS):
                    desc = SKILLS[name]["description"]
                    help_lines.append(f"  /{name} - {desc}" if desc else f"  /{name}")
            ui.render_info("\n".join(help_lines))
            return False
        if cmd_lower == "/tokens":
            ui.render_info(f"Estimated tokens: ~{estimate_tokens(messages)} / {_get_context_limit()}")
            return False
        if cmd_lower == "/compact":
            if compact_messages(base_url, api_key, model, messages):
                ui.render_info("Conversation compacted.")
            else:
                ui.render_info("Nothing to compact.")
            return False
        skill = _find_skill(cmd[1:])
        if skill is not None:
            line = render_skill(skill, rest)
        else:
            ui.render_info(f"Unknown command: {cmd}")
            return False

    new_user_msg = {"role": "user", "content": line}
    if len(messages) > 1 and estimate_tokens(messages + [new_user_msg]) > _get_context_limit():
        compact_messages(base_url, api_key, model, messages)
    messages.append(new_user_msg)
    reply = agent_loop(base_url, api_key, model, messages)
    ui.render_reply(reply)
    return False


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for one-shot (-p) and interactive chat modes."""
    global AUTO_APPROVE, IN_SUBAGENT
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass

    AUTO_APPROVE = False
    IN_SUBAGENT = False
    SKILLS.clear()
    LLM_CONFIG.clear()
    ui.set_rich_mode(False)
    try:
        args = sys.argv[1:] if argv is None else argv
        prompt, auto_approve = parse_args(args)
        AUTO_APPROVE = auto_approve

        load_dotenv(".env")
        load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".env"))

        ui.set_rich_mode(prompt is None)

        base_url = os.environ.get("LLM_BASE_URL", "").strip()
        api_key = os.environ.get("LLM_API_KEY", "").strip()
        model = os.environ.get("LLM_MODEL", "").strip()

        if not base_url or not model:
            raise CLIError("please set LLM_BASE_URL and LLM_MODEL (see .env.example).")

        LLM_CONFIG.update({"base_url": base_url, "api_key": api_key, "model": model})
        SKILLS.update(load_skills())
        messages = [{"role": "system", "content": build_system_prompt()}]

        if prompt is not None:
            if not prompt.strip():
                raise CLIError("Prompt cannot be empty.")
            handle_input(base_url, api_key, model, prompt, messages)
            return 0

        ui.render_welcome_banner(
            model=model,
            base_url=base_url,
            cwd=os.getcwd(),
            skills=SKILLS,
            has_agents_md=bool(load_agents_md()),
            auto_approve=AUTO_APPROVE,
        )
        while True:
            try:
                line = ui.prompt_user_input(
                    estimate_tokens(messages),
                    _get_context_limit(),
                    AUTO_APPROVE,
                )
            except EOFError:
                break
            if handle_input(base_url, api_key, model, line, messages):
                break
        return 0
    except (CLIError, LLMError) as e:
        ui.render_error(str(e))
        return 1
    except KeyboardInterrupt:
        ui.render_error("interrupted.")
        return 130
    except Exception as e:
        ui.render_error(str(e))
        return 1
    finally:
        AUTO_APPROVE = False
        IN_SUBAGENT = False
        SKILLS.clear()
        LLM_CONFIG.clear()
        ui.set_rich_mode(False)


if __name__ == "__main__":
    sys.exit(main())
