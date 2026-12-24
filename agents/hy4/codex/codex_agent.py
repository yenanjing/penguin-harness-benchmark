"""Hy4Codex: Harbor Codex adapter for the hy4 comparison.

Local subclass of Harbor 0.23.0's installed Codex agent:

- ``install()`` keeps the original nvm-based codex install but shrinks the apt
  dependency set to curl/bash/ripgrep. On sec-b/sec-d images that ship their own
  node v24, the check fails only because ripgrep is missing, and the resulting
  apt install of nodejs/npm hits Debian bookworm dependency hell (exit 100).
- ``run_timeout`` (e.g. ``40m``) wraps the ``codex exec`` invocation in
  ``timeout -k 30 <seconds>s``. This gives Codex the same agent-side answer
  window as the official benchmark ``run_timeout`` (as PenguinHarness and
  DeepSeek Harness already use), while Harbor's ``override_timeout_sec`` stays
  the outer cap that includes the 5-minute wrap-up reserve (run_timeout + 300 s).
  The timeout terminates only the agent process group; the ``| tee`` pipeline
  still exits 0 so Harbor records the partial run and grades its artifacts.
"""
import re
from typing import Any

from pydantic import Field

from harbor.agents.installed.codex import Codex, CodexOptions

_DURATION_RE = re.compile(r"^([1-9][0-9]*)([smh]?)$")
_DURATION_UNITS = {"": 1, "s": 1, "m": 60, "h": 3600}


def _duration_seconds(duration: str) -> int:
    match = _DURATION_RE.match(duration)
    if match is None:
        raise ValueError(f"invalid duration {duration!r} (use forms like 90s, 15m, 2h)")
    return int(match.group(1)) * _DURATION_UNITS[match.group(2)]


class Hy4CodexOptions(CodexOptions):
    run_timeout: str | None = Field(
        default=None,
        description="Agent-side wall-clock cap for codex exec, e.g. 40m.",
    )


class Hy4Codex(Codex):
    options_model = Hy4CodexOptions
    options: Hy4CodexOptions

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        if self.options.run_timeout is not None:
            _duration_seconds(self.options.run_timeout)

    async def install(self, environment) -> None:
        if await self._installed_codex_satisfies_version(environment):
            self.logger.debug("Codex is already available at the requested version")
            return
        await self.ensure_system_dependencies(environment, ("curl", "bash", "ripgrep"))
        version_spec = f"@{self._version}" if self._version else "@latest"
        await self.exec_as_agent(
            environment,
            command=(
                "set -euo pipefail; "
                "if ldd --version 2>&1 | grep -qi musl || [ -f /etc/alpine-release ]; then"
                f"  npm install -g @openai/codex{version_spec};"
                " else"
                "  curl -o- https://raw.githubusercontent.com/nvm-sh/nvm/v0.40.2/install.sh | bash &&"
                "  export NVM_DIR=\"$HOME/.nvm\" &&"
                "  \\. \"$NVM_DIR/nvm.sh\" || true &&"
                "  command -v nvm &>/dev/null || { echo Error: NVM failed to load >&2; exit 1; } &&"
                "  nvm install 22 && nvm alias default 22 && npm -v &&"
                f"  npm install -g @openai/codex{version_spec};"
                " fi && "
                "codex --version"
            ),
            env={"NVM_NODEJS_ORG_MIRROR": "https://nodejs.org/dist"},
        )

    async def exec_as_agent(
        self,
        environment,
        command,
        env=None,
        cwd=None,
        timeout_sec=None,
    ):
        if (
            self.options.run_timeout
            and "codex exec " in command
            and "| tee " in command
        ):
            seconds = _duration_seconds(self.options.run_timeout)
            command = command.replace(
                "fi; codex exec ",
                "fi; { timeout -k 30 %ds codex exec " % seconds,
                1,
            )
            command = command.replace(
                " 2>&1 </dev/null | tee ",
                ' 2>&1 </dev/null; rc=$?; '
                'if [ "$rc" -eq 124 ] || [ "$rc" -eq 137 ]; then exit 0; fi; '
                'exit "$rc"; } | tee ',
                1,
            )
        return await super().exec_as_agent(
            environment, command, env=env, cwd=cwd, timeout_sec=timeout_sec
        )
