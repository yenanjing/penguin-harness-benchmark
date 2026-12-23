"""DeepSeek Harness (dsh) as a Harbor installed agent.

Installs `@deepseek-ai/dsh` into the task container, configures a headless
profile routed at an OpenAI-compatible endpoint (hy4), and
answers each task with one `dsh --profile headless "<instruction>"` shot.

Adapter options (Harbor `--ak KEY=VALUE`):
    version        dsh npm version to install (default 0.2.1-rc.2)
    node_version   Node.js version installed in the container (default 22.17.0)
    effort         reasoning effort written into the profile (default high)
    run_timeout    soft wall-clock cap for the shot, e.g. 15m (optional)
    max_tokens     per-step output cap in the model route (default 65536)
    api            provider api style in settings.yaml (default openai-completions)

Model routing follows Harbor's resolved model connection, passthrough style
(the same mechanism the built-in Pi agent uses): run with
`-m openai/hy4` and `OPENAI_API_KEY` / `OPENAI_BASE_URL` in the controller
environment, or any other provider whose `<PROVIDER>_API_KEY` /
`<PROVIDER>_BASE_URL` variables are set.
"""

from __future__ import annotations

import os
import re
import shlex
import tempfile
from pathlib import Path, PurePosixPath
from typing import Annotated, Any, Literal, override

from pydantic import Field

from harbor.agents.capabilities import AgentCapabilities
from harbor.agents.installed.base import BaseInstalledAgent, with_prompt_template
from harbor.agents.model_connection import ModelConnectionSpec
from harbor.agents.options import InstalledAgentOptions
from harbor.environments.base import BaseEnvironment
from harbor.models.agent.context import AgentContext

ASSETS = Path(__file__).resolve().parent
PREFIX = PurePosixPath("/opt/dsh-bench")
NODE_DIR = PREFIX / "node"
DSH_HOME = PurePosixPath("/opt/dsh-home")
INSTRUCTION_PATH = PREFIX / "instruction.md"

_DSH_PACKAGE = "@deepseek-ai/dsh"
DEFAULT_DSH_VERSION = "0.2.1-rc.2"
DEFAULT_NODE_VERSION = "24.13.0"

_EFFORTS = ("off", "minimal", "low", "medium", "high", "xhigh", "max")
_DURATION = re.compile(r"^([1-9][0-9]*)([smh]?)$")
_UNITS = {"": 1, "s": 1, "m": 60, "h": 3600}


def duration_seconds(duration: str) -> int:
    match = _DURATION.match(duration)
    if match is None:
        raise ValueError(f"invalid duration {duration!r} (use forms like 90s, 15m, 2h)")
    return int(match.group(1)) * _UNITS[match.group(2)]


class DshOptions(InstalledAgentOptions):
    version: str | None = Field(
        default=DEFAULT_DSH_VERSION,
        description="dsh npm version. Omit for the adapter default (0.2.1-rc.2).",
    )
    node_version: str | None = Field(
        default=DEFAULT_NODE_VERSION, description="Node.js version."
    )
    effort: Annotated[
        Literal["off", "minimal", "low", "medium", "high", "xhigh", "max"] | None,
        Field(description="Reasoning effort written into the profile."),
    ] = "high"
    run_timeout: str | None = Field(default=None, description="Soft wall-clock cap, e.g. 15m.")
    max_tokens: int = Field(default=65536, description="Per-step output cap.")
    api: str = Field(default="openai-completions", description="Provider api style.")


class DshAgent(BaseInstalledAgent):
    """One dsh headless shot per task; session logs copied into the trial logs."""

    capabilities = AgentCapabilities()

    MODEL_CONNECTION = ModelConnectionSpec(passthrough=True)
    _OUTPUT_FILENAME = "dsh.txt"

    options_model = DshOptions
    options: DshOptions

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        if self.options.effort is not None and self.options.effort not in _EFFORTS:
            raise ValueError(f"invalid effort {self.options.effort!r}, expected one of {_EFFORTS}")
        if self.options.run_timeout is not None:
            duration_seconds(self.options.run_timeout)

    @staticmethod
    @override
    def name() -> str:
        return "dsh"

    @override
    def get_version_command(self) -> str | None:
        return f"export PATH={NODE_DIR / 'bin'}:$PATH; dsh --version"

    @override
    def parse_version(self, stdout: str) -> str:
        match = re.search(r"[0-9]+\.[0-9]+\.[0-9]+[^ ]*", stdout or "")
        return match.group(0) if match else ""

    # -- install ---------------------------------------------------------------------

    async def install(self, environment: BaseEnvironment) -> None:
        connection = self.model_connection
        if connection.api_key is None:
            raise ValueError(
                "no model credential found: set OPENAI_API_KEY (or <PROVIDER>_API_KEY) "
                "and OPENAI_BASE_URL (or <PROVIDER>_BASE_URL) in the controller environment"
            )
        base_url = connection.base_url or "https://api.openai.com/v1"
        model_id = (self.model_name or "hy4").split("/", 1)[-1]

        await self.ensure_system_dependencies(
            environment, ("curl", "xz", "tar", "ca_certificates")
        )
        for name in ("dsh-install.sh", "dsh-run.sh", "dsh-settings.yaml"):
            await environment.upload_file(ASSETS / name, f"{PREFIX}/{name}")
        dsh_version = self.options.version or DEFAULT_DSH_VERSION
        await self.exec_as_root(
            environment,
            command=(
                f"mkdir -p {PREFIX} && chmod 755 {PREFIX} && "
                f"chmod 755 {PREFIX}/dsh-install.sh {PREFIX}/dsh-run.sh && "
                f"chmod 644 {PREFIX}/dsh-settings.yaml && "
                f"bash {PREFIX}/dsh-install.sh "
                f"{shlex.quote(dsh_version)} "
                f"{shlex.quote(self.options.node_version or DEFAULT_NODE_VERSION)} {shlex.quote(str(NODE_DIR))}"
            ),
        )

        # Route + credential: written from private temp files, mode 0600, and
        # $DSH_HOME sits outside /logs so the secret never reaches the trial.
        settings = (ASSETS / "dsh-settings.yaml").read_text(encoding="utf-8")
        settings = settings.replace("{{ base_url }}", base_url.rstrip("/"))
        settings = settings.replace("{{ api }}", self.options.api)
        settings = settings.replace("{{ model }}", model_id)
        settings = settings.replace("{{ effort }}", self.options.effort or "high")
        settings = settings.replace("{{ max_tokens }}", str(self.options.max_tokens))
        with tempfile.NamedTemporaryFile("w", prefix="dsh-settings-", delete=False) as handle:
            handle.write(settings)
            local = handle.name
        os.chmod(local, 0o600)
        try:
            await environment.upload_file(local, f"{DSH_HOME}/settings.yaml")
        finally:
            os.unlink(local)

        key_name = connection.env and next(iter(connection.env), None)
        env_line = f"{key_name}={connection.api_key}\n" if key_name else f"OPENAI_API_KEY={connection.api_key}\n"
        with tempfile.NamedTemporaryFile("w", prefix="dsh-env-", delete=False) as handle:
            handle.write(env_line)
            local = handle.name
        os.chmod(local, 0o600)
        try:
            await environment.upload_file(local, f"{DSH_HOME}/.env")
        finally:
            os.unlink(local)
        await self.exec_as_root(
            environment,
            command=(
                f"chmod 600 {DSH_HOME}/.env && chmod 644 {DSH_HOME}/settings.yaml && "
                f"mkdir -p {DSH_HOME}/profiles"
            ),
        )

        # Readiness probe: compose the headless profile; a broken install fails here.
        await self.exec_as_root(
            environment,
            command=(
                f"export PATH={NODE_DIR / 'bin'}:$PATH; "
                f"export DSH_HOME={DSH_HOME}; dsh --profile headless --help >/dev/null"
            ),
        )

        # hy4 fix: the headless profile defaults to provider deepseek-official
        # (MISSING_CREDENTIAL). Patch the profile user layer to route agents at
        # the custom endpoint configured above. settings.yaml alone is NOT read
        # into the profile tree (verified via --dump-config).
        provider_id = "custom-endpoint"
        patch_yaml = (
            "- id: agent-default-model\n"
            "  config:\n"
            f"    provider: {provider_id}\n"
            f"    model: {model_id}\n"
        )
        with tempfile.NamedTemporaryFile("w", prefix="dsh-patch-", delete=False) as handle:
            handle.write(patch_yaml)
            local = handle.name
        os.chmod(local, 0o644)
        try:
            await environment.upload_file(
                local, f"{DSH_HOME}/profiles/headless/cordis.patch.yml"
            )
        finally:
            os.unlink(local)
        await self.exec_as_root(
            environment,
            command=f"chmod 644 {DSH_HOME}/profiles/headless/cordis.patch.yml",
        )
        # hy4_dsh_patch_agentuser: tasks may declare an unprivileged agent
        # user (e.g. [agent] user = "agent" in sec-c automation-bench
        # tasks). The dsh CLI runs as that user and must read
        # /opt/dsh-home/.env and rewrite profiles/headless/*.yml at startup,
        # so hand the whole DSH home (and bench dir) to the agent user.
        # install() runs inside with_default_user(task agent user), so
        # environment.default_user reflects the task's declared user here.
        du = getattr(environment, "default_user", None)
        if du is not None and str(du) not in ("root", "0"):
            await self.exec_as_root(
                environment,
                command=(
                    f"chown -R {du}:{du} {DSH_HOME} {PREFIX} 2>/dev/null; "
                    f"chmod 600 {DSH_HOME}/.env; "
                    f"chmod -R u+rwX {DSH_HOME}"
                ),
            )
        await self.exec_as_agent(
            environment,
            command=(
                f"mkdir -p {self.environment_logs_dir} && "
                f"export PATH={NODE_DIR / 'bin'}:$PATH; export DSH_HOME={DSH_HOME}; "
                f"dsh --version > {self.environment_logs_dir}/dsh-version.txt 2>&1 || true"
            ),
        )

    # -- run -------------------------------------------------------------------------

    @with_prompt_template
    async def run(
        self,
        instruction: str,
        environment: BaseEnvironment,
        context: AgentContext,
    ) -> None:
        with tempfile.NamedTemporaryFile("w", prefix="dsh-instruction-", delete=False) as handle:
            handle.write(instruction)
            local = handle.name
        try:
            await environment.upload_file(local, str(INSTRUCTION_PATH))
        finally:
            os.unlink(local)
        await self.exec_as_root(environment, command=f"chmod 644 {INSTRUCTION_PATH}")
        run_timeout = (
            duration_seconds(self.options.run_timeout) if self.options.run_timeout else ""
        )
        await self.exec_as_agent(
            environment,
            command=(
                f"export PATH={NODE_DIR / 'bin'}:$PATH; export DSH_HOME={DSH_HOME}; "
                f"bash {PREFIX}/dsh-run.sh {shlex.quote(str(INSTRUCTION_PATH))} "
                f"{run_timeout} {shlex.quote(str(self.environment_logs_dir))}"
            ),
            env={"DSH_HOME": str(DSH_HOME)},
        )

    # -- results ---------------------------------------------------------------------

    def populate_context_post_run(self, context: AgentContext) -> None:
        usage = _usage_from_session_logs(self.logs_dir)
        if usage is not None:
            input_tokens, cache_tokens, output_tokens = usage
            context.n_input_tokens = input_tokens
            context.n_cache_tokens = cache_tokens
            context.n_output_tokens = output_tokens
        metadata: dict[str, Any] = {
            "dsh_version": self.version() or self.options.version,
            "effort": self.options.effort,
            "model_id": self.model_name,
            "max_tokens": self.options.max_tokens,
            "run_timeout_sec": (
                duration_seconds(self.options.run_timeout) if self.options.run_timeout else None
            ),
            "usage_source": "dsh session logs" if usage is not None else "unavailable",
        }
        context.metadata = {**(context.metadata or {}), **metadata}


def _usage_from_session_logs(logs_dir: Path) -> tuple[int, int, int] | None:
    """Sum token usage across ALL dsh session logs (main + subagent).

    hy4_usage_v2 fixes:
      - decompress .zst/.zstd via /usr/bin/zstd (python zstandard not installed)
      - accept camelCase usage keys (inputTokens/outputTokens/cacheReadTokens)
        in addition to snake_case
      - count only message-level usage events (event["data"]["usage"]); the
        data.stream chunk items carry no usage, so no double counting
      - accumulate every session file instead of stopping at the first hit
    """
    import glob
    import json as _json
    import subprocess

    def _num(value: Any) -> int:
        try:
            return int(value or 0)
        except (TypeError, ValueError):
            return 0

    def _sum_usage(usage: dict) -> tuple[int, int, int] | None:
        input_tokens = _num(
            usage.get("inputTokens")
            if usage.get("inputTokens") is not None
            else usage.get("input_tokens")
        )
        if not input_tokens:
            input_tokens = _num(usage.get("prompt_tokens"))
        output_tokens = _num(
            usage.get("outputTokens")
            if usage.get("outputTokens") is not None
            else usage.get("output_tokens")
        )
        if not output_tokens:
            output_tokens = _num(usage.get("completion_tokens"))
        cache_tokens = _num(
            usage.get("cacheReadTokens")
            if usage.get("cacheReadTokens") is not None
            else usage.get("cache_read_tokens")
        )
        if not cache_tokens:
            cache_tokens = _num(usage.get("cacheRead"))
        if not cache_tokens:
            cache_tokens = _num(usage.get("cached_tokens"))
        if not input_tokens and not output_tokens:
            return None
        return input_tokens, cache_tokens, output_tokens

    total_in = total_cache = total_out = 0
    seen = False
    patterns = (
        str(logs_dir / "sessions" / "**" / "session*"),
        str(logs_dir / "**" / "session*"),
    )
    checked: set[str] = set()
    for pattern in patterns:
        for path in sorted(glob.glob(pattern, recursive=True)):
            if path in checked or not os.path.isfile(path):
                continue
            checked.add(path)
            try:
                text: str | None = None
                if path.endswith((".zst", ".zstd")):
                    proc = subprocess.run(
                        ["/usr/bin/zstd", "-dc", path],
                        capture_output=True,
                        timeout=120,
                    )
                    if proc.returncode == 0:
                        text = proc.stdout.decode("utf-8", errors="replace")
                else:
                    text = Path(path).read_text(encoding="utf-8", errors="replace")
                if not text:
                    continue
                for line in text.splitlines():
                    if '"usage"' not in line:
                        continue
                    try:
                        event = _json.loads(line)
                    except _json.JSONDecodeError:
                        continue
                    if not isinstance(event, dict):
                        continue
                    # message-level usage only: data.usage on
                    # assistant/message events (data.stream items are plain
                    # chunks without usage, so no double counting)
                    data = event.get("data")
                    if not isinstance(data, dict):
                        continue
                    usage = data.get("usage")
                    if not isinstance(usage, dict):
                        continue
                    counted = _sum_usage(usage)
                    if counted is None:
                        continue
                    seen = True
                    total_in += counted[0]
                    total_cache += counted[1]
                    total_out += counted[2]
            except Exception:
                continue
        break
    if not seen:
        return None
    return total_in, total_cache, total_out
