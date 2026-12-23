"""Hy4Codex: avoid apt nodejs/npm conflict on images with preinstalled node.

Harbor 0.23.0 Codex.install() calls ensure_system_dependencies with
("curl","bash","nodejs","npm","ripgrep"). On sec-b/sec-d images that ship
their own node v24, the check fails only because ripgrep is missing, and the
resulting apt install of nodejs/npm hits Debian bookworm dependency hell
(exit 100). We shrink the apt set to curl/bash/ripgrep only and keep the
original nvm-based codex install.
"""
from harbor.agents.installed.codex import Codex


class Hy4Codex(Codex):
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
