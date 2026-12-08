"""Claude SDK subprocess transport with an explicit replacement environment."""

from dataclasses import replace
import logging
import os
import re
from subprocess import PIPE

import anyio
from anyio.streams.text import TextReceiveStream, TextSendStream
from claude_agent_sdk import ClaudeSDKClient, CLIConnectionError
from claude_agent_sdk._internal.session_resume import apply_materialized_options
from claude_agent_sdk._internal.transport.subprocess_cli import (
    MINIMUM_CLAUDE_CODE_VERSION,
    SubprocessCLITransport,
    _ACTIVE_CHILDREN,
    spawn_detached,
)
from claude_agent_sdk._version import __version__ as sdk_version

logger = logging.getLogger(__name__)


class _RelayTransport(SubprocessCLITransport):
    async def _check_relay_version(self, env: dict[str, str]) -> None:
        if os.environ.get("CLAUDE_AGENT_SDK_SKIP_VERSION_CHECK"):
            return
        try:
            with anyio.fail_after(2):
                result = await anyio.run_process(
                    [self._cli_path, "-v"], cwd=self._cwd, env=env, user=self._options.user, check=False,
                )
        except (OSError, TimeoutError):
            return
        version = re.match(rb"([0-9]+)\.([0-9]+)\.([0-9]+)", result.stdout.strip())
        minimum = tuple(map(int, MINIMUM_CLAUDE_CODE_VERSION.split(".")))
        if version and tuple(map(int, version.groups())) < minimum:
            logger.warning("Claude relay CLI version %s is below SDK minimum %s",
                           version[0].decode(), MINIMUM_CLAUDE_CODE_VERSION)

    async def connect(self) -> None:
        if self._process is not None:
            return
        # The pinned SDK's normal transport merges os.environ and also runs an
        # advisory version probe with ambient env. Use the same clean environment for both.
        env = {
            "CLAUDE_CODE_ENTRYPOINT": "sdk-py",
            "CLAUDE_CODE_SDK_READS_SESSION_STATE": "1",
            **self._options.env,
            "CLAUDE_AGENT_SDK_VERSION": sdk_version,
        }
        if self._cwd:
            env["PWD"] = self._cwd
        if self._options.enable_file_checkpointing:
            env["CLAUDE_CODE_ENABLE_SDK_FILE_CHECKPOINTING"] = "true"
        await self._check_relay_version(env)
        try:
            self._process = await anyio.open_process(
                self._build_command(), cwd=self._cwd, env=env, user=self._options.user,
                stdin=PIPE, stdout=PIPE, stderr=PIPE if self._options.stderr else None,
            )
        except OSError as exc:
            raise CLIConnectionError(f"Failed to start Claude relay CLI: {exc}") from exc
        _ACTIVE_CHILDREN.add(self._process)
        self._stdout_stream = TextReceiveStream(self._process.stdout)
        self._stdin_stream = TextSendStream(self._process.stdin)
        if self._process.stderr is not None:
            self._stderr_stream = TextReceiveStream(self._process.stderr)
            self._stderr_task = spawn_detached(self._handle_stderr())
        self._ready = True


class RelayClaudeSDKClient(ClaudeSDKClient):
    async def _connect_inner(self, prompt, actual_prompt) -> None:
        # Install the custom transport after the SDK materializes native history.
        # The SDK still validates permissions and owns the query and teardown.
        options = self.options
        if options.can_use_tool:
            options = replace(options, permission_prompt_tool_name="stdio")
        if self._materialized is not None:
            options = apply_materialized_options(options, self._materialized)
        self._custom_transport = _RelayTransport(prompt=actual_prompt, options=options)
        try:
            await super()._connect_inner(prompt, actual_prompt)
        finally:
            self._custom_transport = None
