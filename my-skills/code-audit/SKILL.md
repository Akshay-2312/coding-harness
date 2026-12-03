---
name: code-audit
description: Scan a project or folder for TODO/FIXME/HACK markers, large files or long functions, and common Python/JavaScript footguns using a bundled script, then produce a prioritized read-only report.
---
# Code Audit

Audit target: $ARGUMENTS

1. Run the bundled scanner script with `run_command` using the skill folder shown at the top of this skill:
   - If an audit target was provided above, run: `python <skill-folder>/scripts/scan.py <target>`
   - Otherwise, run: `python <skill-folder>/scripts/scan.py`
   - On Windows, use `py` instead of `python` if `python` is not found. Do not guess or count findings manually without running the script.
2. Inspect the top 1–3 flagged hotspot or footgun files using `read_file` to confirm whether each finding is a real issue or a false positive.
3. Present a concise, prioritized report grouped into **High**, **Medium**, and **Low** priority with exact `file:line` references and concrete recommended fixes.
4. **Read-only rule:** Do NOT modify or write any files unless the user explicitly asks you to apply fixes.
