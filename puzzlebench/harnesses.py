from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path

from . import agy
from .sandbox import BenchmarkError, Docker


PROVIDERS = {
    "openai": (["api.openai.com", "chatgpt.com", "auth.openai.com"], ["OPENAI_API_KEY"]),
    "anthropic": (["api.anthropic.com"], ["ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN"]),
    "google": (["generativelanguage.googleapis.com", "oauth2.googleapis.com"],
               ["GOOGLE_GENERATIVE_AI_API_KEY", "GEMINI_API_KEY"]),
    "openrouter": (["openrouter.ai"], ["OPENROUTER_API_KEY"]),
    "xai": (["api.x.ai"], ["XAI_API_KEY"]),
    "deepseek": (["api.deepseek.com"], ["DEEPSEEK_API_KEY"]),
    "mistral": (["api.mistral.ai"], ["MISTRAL_API_KEY"]),
}

CLAUDE_MODEL_MINIMUMS = {"claude-opus-5-5": (2, 1, 280)}
HARNESSES = ("codex", "claude", "opencode", "agy")


def claude_settings() -> dict:
    # The approved Docker boundary provides the outer process isolation.
    return {
        "disableAllHooks": True,
        "sandbox": {
            "enabled": True, "failIfUnavailable": True,
            "allowUnsandboxedCommands": False, "autoAllowBashIfSandboxed": True,
            "enableWeakerNestedSandbox": True, "enableWeakerNetworkIsolation": False,
            "bwrapPath": "/opt/puzzlebench/claude-bwrap",
            "filesystem": {"allowWrite": ["/workspace", "/tmp", "/home/bench"]},
            "network": {"allowedDomains": [], "deniedDomains": ["*"], "strictAllowlist": True,
                        "allowUnixSockets": [], "allowAllUnixSockets": False, "allowLocalBinding": False},
        },
    }


def auth_secrets(path: Path | None) -> tuple[str, ...]:
    if not path or not path.is_file():
        return ()
    payload = json.loads(path.read_text())
    found = []

    def visit(value):
        if isinstance(value, dict):
            for key, item in value.items():
                if key.lower().replace("_", "") in {"accesstoken", "refreshtoken", "idtoken", "apikey", "openaiapikey", "token"} and isinstance(item, str):
                    found.append(item)
                elif isinstance(item, (dict, list)):
                    visit(item)
        elif isinstance(value, list):
            for item in value:
                visit(item)

    visit(payload)
    return tuple(found)


@dataclass(frozen=True)
class Harness:
    name: str
    model: str
    effort: str | None = None

    def preflight(self, docker: Docker, container: str) -> None:
        if self.name == "agy":
            agy.preflight(docker, container)
            return
        if self.name != "claude":
            return
        try:
            docker.call("exec", container, "test", "-x", "/opt/puzzlebench/claude-bwrap")
            docker.call("exec", container, "bwrap", "--version")
        except BenchmarkError:
            raise BenchmarkError("Claude requires the rebuilt bubblewrap runtime; run python3 benchmark.py build") from None
        try:
            docker.call("exec", container, "/opt/puzzlebench/claude-bwrap", "--unshare-user", "--unshare-pid",
                        "--ro-bind", "/", "/", "--proc", "/proc",
                        "--dev", "/dev", "--", "/bin/true")
        except BenchmarkError:
            raise BenchmarkError(
                "Claude's nested subprocess sandbox cannot start under this Docker policy/kernel. "
                "Check the scoped Claude seccomp profile; credential scrubbing remains enabled."
            ) from None

    @property
    def provider(self) -> str:
        if self.name == "codex":
            return "openai"
        if self.name == "claude":
            return "anthropic"
        if self.name == "agy":
            return "antigravity"
        if self.name == "opencode" and "/" in self.model:
            return self.model.split("/", 1)[0]
        raise BenchmarkError("OpenCode requires an exact provider/model identifier")

    def credentials(self) -> dict[str, str]:
        if self.name == "agy":
            return {}  # Dedicated account login only; never switch billing to a Gemini API key.
        if self.provider not in PROVIDERS:
            raise BenchmarkError(f"No inference allowlist for provider {self.provider!r}; add one explicitly")
        return {name: os.environ[name] for name in PROVIDERS[self.provider][1] if os.environ.get(name)}

    def environment(self) -> dict[str, str]:
        env = self.credentials()
        if self.name == "agy":
            return dict(agy.ENV)
        if self.name == "claude":
            env.update(CLAUDE_CODE_SUBPROCESS_ENV_SCRUB="1", CLAUDE_CODE_MAX_OUTPUT_TOKENS="128000",
                       CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1")
        if self.name == "opencode":
            env.update(
                OPENCODE_CONFIG_CONTENT=json.dumps({
                    "$schema": "https://opencode.ai/config.json", "share": "disabled",
                    "autoupdate": False, "plugin": [], "mcp": {}, "instructions": [],
                    "permission": {"*": "deny", "read": "allow", "edit": "allow",
                                   "bash": "allow", "glob": "allow", "grep": "allow",
                                   "list": "allow", "external_directory": "deny"},
                }),
                OPENCODE_DISABLE_AUTOUPDATE="true", OPENCODE_AUTO_SHARE="false",
                OPENCODE_DISABLE_MODELS_FETCH="true", OPENCODE_EXPERIMENTAL_OUTPUT_TOKEN_MAX="65536",
            )
        return env

    def command(self, prompt: str, *, version: str | None = None) -> tuple[list[str], str | None]:
        if self.name == "agy":
            return agy.command(self.model, self.effort, prompt, version)
        # Permission bypass flags are used ONLY inside our hardened containers.
        # They are never executed directly on the host or used as isolation.
        if self.name == "codex":
            args = ["codex", "exec", "--json", "--ephemeral", "--ignore-user-config",
                    "--ignore-rules", "--skip-git-repo-check",
                    "--dangerously-bypass-approvals-and-sandbox", "--model", self.model,
                    "--cd", "/workspace", "-c", 'web_search="disabled"',
                    "-c", 'shell_environment_policy.exclude=["*KEY*","*TOKEN*","*SECRET*"]']
            if self.effort:
                args += ["-c", f"model_reasoning_effort={json.dumps(self.effort)}"]
            return args + ["-"], prompt
        if self.name == "claude":
            minimum = CLAUDE_MODEL_MINIMUMS.get(self.model)
            if minimum and version is not None:
                installed = re.match(r"(\d+)\.(\d+)\.(\d+)(?:\s|$)", version.strip())
                if not installed or tuple(map(int, installed.groups())) < minimum:
                    required = ".".join(map(str, minimum))
                    raise BenchmarkError(
                        f"{self.model} requires Claude Code {required} or newer, but the benchmark "
                        f"container reports {version!r}. Run python3 benchmark.py build and start a "
                        "fresh run; updating host Claude does not update the Docker image."
                    )
            tools = "Read,Write,Edit,Glob,Grep,Bash"
            args = ["claude", "--safe-mode", "--print", "--verbose", "--output-format", "stream-json",
                    "--no-session-persistence", "--no-chrome", "--strict-mcp-config",
                    "--mcp-config", '{"mcpServers":{}}', "--settings", json.dumps(claude_settings()),
                    "--permission-mode", "dontAsk", "--tools", tools, "--allowedTools", tools,
                    "--disallowedTools", "WebFetch,WebSearch,mcp__*", "--model", self.model]
            if self.effort:
                args += ["--effort", self.effort]
            return args, prompt
        match = re.search(r"(?:^|\s)v?(\d+)\.", version or "")
        v2 = bool(match and int(match.group(1)) >= 2)
        model = self.model
        if v2 and self.effort:
            if "#" in model and model.rsplit("#", 1)[1] != self.effort:
                raise BenchmarkError("OpenCode model variant suffix conflicts with --effort")
            if "#" not in model:
                model += "#" + self.effort
        args = ["opencode", "run", "--pure", "--format", "json", "--model", model,
                "--agent", "build", "--dir", "/workspace",
                "--auto" if v2 else "--dangerously-skip-permissions"]
        if self.effort and not v2:
            args += ["--variant", self.effort]
        # OpenCode headless prompts are positional, unlike Codex/Claude stdin.
        return args + [prompt], None

    def authenticate(self, docker: Docker, container: str, auth_file: Path | None) -> None:
        if self.name == "agy":
            agy.authenticate(docker, container, auth_file, self.model)
            return
        if self.name != "codex":
            return
        if self.credentials().get("OPENAI_API_KEY"):
            docker.call("exec", "-i", container, "codex", "login", "--with-api-key",
                        input_text=os.environ["OPENAI_API_KEY"], timeout=30)
        elif auth_file and auth_file.is_file():
            docker.call("exec", container, "mkdir", "-p", "/home/bench/.codex")
            # Pass only auth.json, never the user's config, hooks, history, or home.
            docker.call("exec", "-i", container, "sh", "-c",
                        "umask 077; cat > /home/bench/.codex/auth.json",
                        input_text=auth_file.read_text(), timeout=15)
        else:
            raise BenchmarkError("Codex needs OPENAI_API_KEY or --auth-file pointing to a Codex auth.json")


PERMANENT_ERRORS = (
    "invalid api key", "incorrect api key", "authentication failed", "unauthorized",
    "model not found", "modelnotfounderror", "model_not_found", "unknown model",
    "does not support this model",
    "not supported", "unsupported", "not available", "insufficient_quota", "permission denied",
)
TRANSIENT_ERRORS = (
    "rate limit", "rate_limit", "too many requests", "429", "502", "503", "504",
    "overloaded", "connection reset", "connection refused", "temporarily unavailable",
    "failed to fetch", "transport error", "connection error", "request timeout",
)


def _error_event(event: dict) -> bool:
    return (event.get("type") in {"error", "turn.failed"} or event.get("is_error")
            or (event.get("type") == "result" and str(event.get("subtype", "")).startswith("error")))


_RECONNECT = re.compile(r"Reconnecting\.\.\. [1-9]\d*/[1-9]\d*(?: \(stream disconnected before completion: .+\))?")
_CODEX_TOOL_DENIAL = re.compile(
    r'\d{4}-\d{2}-\d{2}T[\d:.]+Z ERROR codex_core::tools::router: '
    r'error=exec_command failed: CreateProcess \{ message: "Rejected\(\\"`.+` rejected: .+\\"\)" \}'
)


def codex_disconnect(stdout: str, stderr: str, returncode: int) -> str | None:
    """Recognize Codex transport events, never messages quoted inside a tool result."""
    if not ("Reconnecting..." in stdout or "stream disconnected before completion:" in stdout):
        return None
    # A single tool call can be denied without ending the turn. Do not discard other diagnostics.
    if any(line.strip() and not _CODEX_TOOL_DENIAL.fullmatch(line) for line in stderr.splitlines()):
        return None
    thread_seen = started = False
    disconnected = False
    explicit_failure = False
    terminal = None
    for line in stdout.splitlines():
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except ValueError:
            return None
        if not isinstance(event, dict) or terminal:
            return None
        kind = event.get("type")
        if not isinstance(kind, str):
            return None
        if _error_event(event):
            message = event.get("error") if kind == "turn.failed" else event.get("message")
            if isinstance(message, dict):
                message = message.get("message")
            if (not isinstance(message, str)
                    or any(word in message.lower() for word in PERMANENT_ERRORS)):
                return None
            if kind == "error" and _RECONNECT.fullmatch(message):
                disconnected = True
            elif kind in {"error", "turn.failed"} and message.startswith("stream disconnected before completion:"):
                disconnected = True
                explicit_failure = True
                if kind == "turn.failed":
                    terminal = kind
            else:
                return None
        elif kind == "thread.started":
            if thread_seen or started or disconnected:
                return None
            thread_seen = True
        elif kind == "turn.started":
            if started or disconnected:
                return None
            started = True
        elif kind == "turn.completed":
            if not started:
                return None
            terminal = kind
        elif kind not in {"item.started", "item.updated", "item.completed"} or not started:
            return None
    if disconnected:
        if not explicit_failure and returncode == 0 and terminal == "turn.completed":
            return "recovered"
        return "transient_error"
    return None


def failure_kind(stdout: str, stderr: str, returncode: int, *, harness: str | None = None) -> str | None:
    """Event errors matter even when a CLI exits zero; parse structured messages."""
    if harness == "codex":
        outcome = codex_disconnect(stdout, stderr, returncode)
        if outcome:
            return None if outcome == "recovered" else outcome
    errors = []
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except (ValueError, TypeError):
            continue
        if not isinstance(event, dict):
            continue
        if _error_event(event):
            errors.append(json.dumps(event))
    text = "\n".join(errors + ([stderr, stdout] if returncode else [stderr])).lower()
    if any(word in text for word in ("max_tokens_truncation", "error_max_turns", "error_max_output_tokens")):
        return "continuation"
    if any(word in text for word in PERMANENT_ERRORS):
        return "configuration_error"
    if any(word in text for word in TRANSIENT_ERRORS):
        return "transient_error"
    return "harness_error" if returncode or errors else None


def failure_detail(stdout: str, stderr: str) -> str:
    """Extract a short diagnostic from logs already redacted by the caller."""
    for line in reversed(stderr.splitlines()):
        stripped = line.strip()
        if re.match(r"^(error|fatal):", stripped, re.IGNORECASE):
            return stripped[:1000]
    for line in reversed(stdout.splitlines()):
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        if event.get("type") in {"error", "turn.failed"} or event.get("is_error"):
            detail = event.get("error") or event.get("result") or event.get("message")
            if isinstance(detail, dict):
                detail = detail.get("message") or detail.get("name")
            if detail:
                return str(detail)[:1000]
    lines = [line.strip() for line in stderr.splitlines() if line.strip()]
    return lines[-1][:1000] if lines else "The harness exited without a diagnostic; inspect the attempt logs."


def usage_from_events(text: str) -> dict:
    # Keep each reported usage record rather than inventing a cross-provider
    # token total (some harnesses report cumulative totals, others per-turn).
    records = []
    for line in text.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        usage = event.get("usage")
        if isinstance(usage, dict):
            records.append(usage)
        if isinstance(event.get("message"), dict) and isinstance(event["message"].get("usage"), dict):
            records.append(event["message"]["usage"])
    return {"reported_records": records}
