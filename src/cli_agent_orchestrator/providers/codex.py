"""Codex CLI provider implementation."""

import logging
import re
import shlex
import time
from typing import Any, Dict, Optional

from cli_agent_orchestrator.clients.tmux import tmux_client
from cli_agent_orchestrator.models.terminal import TerminalStatus
from cli_agent_orchestrator.providers.base import BaseProvider
from cli_agent_orchestrator.utils.agent_profiles import load_agent_profile
from cli_agent_orchestrator.utils.terminal import wait_for_shell

logger = logging.getLogger(__name__)

# Regex patterns for Codex output analysis
ANSI_CODE_PATTERN = r"\x1b\[[0-9;]*m"
IDLE_PROMPT_PATTERN = r"(?:❯|›|codex>)"
IDLE_PROMPT_AT_END_PATTERN = rf"(?:^\s*{IDLE_PROMPT_PATTERN}\s*)\s*\Z"
IDLE_PROMPT_IN_TAIL_PATTERN = rf"(?m)^\s*{IDLE_PROMPT_PATTERN}(?:\s|$).*$"
IDLE_PROMPT_PATTERN_LOG = r"❯"
ASSISTANT_PREFIX_PATTERN = r"^(?:assistant|codex|agent)\s*:"
USER_PREFIX_PATTERN = r"^You\b"
BULLET_RESPONSE_PATTERN = r"^\s*[•●]\s+.+$"
NON_RESPONSE_BULLET_PATTERN = r"(?:Booting MCP server|esc to interrupt)"

PROCESSING_PATTERN = r"\b(thinking|working|running|executing|processing|analyzing)\b"
WAITING_PROMPT_PATTERN = r"^(?:Approve|Allow)\b.*\b(?:y/n|yes/no|yes|no)\b"
ERROR_PATTERN = r"^(?:Error:|ERROR:|Traceback \(most recent call last\):|panic:)"

# Newer Codex UI (v0.98+) often renders a status line below the input prompt,
# so the prompt is not necessarily the final line in tmux history.
CODEX_STARTUP_BANNER_PATTERN = r"OpenAI Codex"
CODEX_STATUS_LINE_PATTERN = r"\?\s+for shortcuts"
WORKSPACE_TRUST_OPTION_PATTERN = (
    r"allow Codex to work in this folder without asking for approval"
)
PRESS_ENTER_CONTINUE_PATTERN = r"Press enter to continue"


class CodexProvider(BaseProvider):
    """Provider for Codex CLI tool integration."""

    def __init__(
        self,
        terminal_id: str,
        session_name: str,
        window_name: str,
        agent_profile: Optional[str] = None,
    ):
        super().__init__(terminal_id, session_name, window_name)
        self._initialized = False
        self._agent_profile = agent_profile

    def _build_mcp_bootstrap_command(self) -> Optional[str]:
        """Build shell command that registers profile-defined MCP servers for Codex."""
        if self._agent_profile is None:
            return None

        try:
            profile = load_agent_profile(self._agent_profile)
        except Exception as e:
            logger.warning(
                "Failed to load agent profile '%s' for Codex MCP bootstrap: %s",
                self._agent_profile,
                e,
            )
            return None

        mcp_servers = profile.mcpServers
        if not mcp_servers:
            return None

        commands = []
        for server_name, server_config in mcp_servers.items():
            if not isinstance(server_config, dict):
                logger.warning(
                    "Skipping MCP server '%s' with invalid config type: %s",
                    server_name,
                    type(server_config).__name__,
                )
                continue

            command = server_config.get("command")
            if not command:
                logger.warning("Skipping MCP server '%s' because command is missing", server_name)
                continue

            args = server_config.get("args") or []
            if not isinstance(args, list):
                logger.warning("Skipping MCP server '%s' because args is not a list", server_name)
                continue

            env_vars: Dict[str, Any] = dict(server_config.get("env") or {})
            if server_name == "cao-mcp-server":
                # Ensure MCP calls carry sender identity for CAO routing.
                env_vars["CAO_TERMINAL_ID"] = self.terminal_id

            remove_cmd = shlex.join(["codex", "mcp", "remove", server_name])
            commands.append(f"{remove_cmd} >/dev/null 2>&1 || true")

            add_cmd_parts = ["codex", "mcp", "add", server_name]
            for key, value in env_vars.items():
                add_cmd_parts.extend(["--env", f"{key}={value}"])

            stdio_cmd = shlex.join([str(command), *[str(arg) for arg in args]])
            commands.append(f"{shlex.join(add_cmd_parts)} -- {stdio_cmd}")

        if not commands:
            return None

        return "; ".join(commands)

    def _build_launch_command(self) -> str:
        """Build Codex launch command with optional MCP bootstrap."""
        bootstrap_cmd = self._build_mcp_bootstrap_command()
        if bootstrap_cmd:
            return f"{bootstrap_cmd}; codex"
        return "codex"

    def _is_workspace_trust_prompt(self, clean_output: str) -> bool:
        """Return True if Codex workspace trust onboarding prompt is visible."""
        return bool(
            re.search(WORKSPACE_TRUST_OPTION_PATTERN, clean_output, re.IGNORECASE)
            and re.search(PRESS_ENTER_CONTINUE_PATTERN, clean_output, re.IGNORECASE)
        )

    def _has_response_after_user(self, output: str) -> bool:
        return bool(
            re.search(ASSISTANT_PREFIX_PATTERN, output, re.IGNORECASE | re.MULTILINE)
            or re.search(BULLET_RESPONSE_PATTERN, output, re.IGNORECASE | re.MULTILINE)
        )

    def _extract_last_bullet_response(self, output: str) -> Optional[str]:
        bullet_matches = list(
            re.finditer(BULLET_RESPONSE_PATTERN, output, re.IGNORECASE | re.MULTILINE)
        )
        if not bullet_matches:
            return None

        for match in reversed(bullet_matches):
            bullet_text = re.sub(r"^\s*[•●]\s*", "", match.group(0)).strip()
            if bullet_text and not re.search(
                NON_RESPONSE_BULLET_PATTERN, bullet_text, re.IGNORECASE
            ):
                return bullet_text

        return None

    def initialize(self) -> bool:
        """Initialize Codex provider by starting codex command."""
        if not wait_for_shell(tmux_client, self.session_name, self.window_name, timeout=10.0):
            raise TimeoutError("Shell initialization timed out after 10 seconds")

        tmux_client.send_keys(self.session_name, self.window_name, self._build_launch_command())

        start_time = time.time()
        trust_prompt_handled = False
        while time.time() - start_time < 60.0:
            output = tmux_client.get_history(self.session_name, self.window_name, tail_lines=80)
            clean_output = re.sub(ANSI_CODE_PATTERN, "", output or "")

            if self._is_workspace_trust_prompt(clean_output):
                if not trust_prompt_handled:
                    logger.info("Detected Codex workspace trust prompt. Selecting option 1.")
                    tmux_client.send_keys(self.session_name, self.window_name, "1")
                    trust_prompt_handled = True
                time.sleep(1.0)
                continue

            status = self.get_status()
            logger.info(f"Waiting for {TerminalStatus.IDLE}, current status: {status}")
            if status == TerminalStatus.IDLE:
                self._initialized = True
                return True

            time.sleep(1.0)

        raise TimeoutError("Codex initialization timed out after 60 seconds")

    def _has_idle_signal(self, clean_output: str, tail_output: str) -> bool:
        """Return True when output indicates Codex is waiting for input."""
        has_prompt_at_end = bool(
            re.search(IDLE_PROMPT_AT_END_PATTERN, clean_output, re.IGNORECASE | re.MULTILINE)
        )
        if has_prompt_at_end:
            return True

        has_prompt_in_tail = bool(
            re.search(IDLE_PROMPT_IN_TAIL_PATTERN, tail_output, re.IGNORECASE | re.MULTILINE)
        )
        has_processing_in_tail = bool(
            re.search(PROCESSING_PATTERN, tail_output, re.IGNORECASE | re.MULTILINE)
        )

        # If processing markers appear after an earlier prompt in the captured tail,
        # treat as still processing.
        if has_prompt_in_tail and not has_processing_in_tail:
            return True

        has_startup_banner = bool(
            re.search(CODEX_STARTUP_BANNER_PATTERN, tail_output, re.IGNORECASE | re.MULTILINE)
        )
        has_status_line = bool(
            re.search(CODEX_STATUS_LINE_PATTERN, tail_output, re.IGNORECASE | re.MULTILINE)
        )

        # During startup, Codex may render a full-screen UI where the input prompt
        # is not the final captured line in tmux history.
        if has_startup_banner and has_status_line:
            return True

        return False

    def get_status(self, tail_lines: Optional[int] = None) -> TerminalStatus:
        """Get Codex status by analyzing terminal output."""
        output = tmux_client.get_history(self.session_name, self.window_name, tail_lines=tail_lines)

        if not output:
            return TerminalStatus.ERROR

        clean_output = re.sub(ANSI_CODE_PATTERN, "", output)
        tail_output = "\n".join(clean_output.splitlines()[-50:])

        last_user = None
        for match in re.finditer(USER_PREFIX_PATTERN, clean_output, re.IGNORECASE | re.MULTILINE):
            last_user = match

        output_after_last_user = clean_output[last_user.start() :] if last_user else clean_output
        assistant_after_last_user = bool(
            last_user and self._has_response_after_user(output_after_last_user)
        )

        has_idle_signal = self._has_idle_signal(clean_output, tail_output)

        # Only treat ERROR/WAITING prompts as actionable if they appear after the last user message
        # and are not part of an assistant response.
        if last_user is not None:
            if not assistant_after_last_user:
                if re.search(
                    WAITING_PROMPT_PATTERN,
                    output_after_last_user,
                    re.IGNORECASE | re.MULTILINE,
                ):
                    return TerminalStatus.WAITING_USER_ANSWER
                if re.search(
                    ERROR_PATTERN,
                    output_after_last_user,
                    re.IGNORECASE | re.MULTILINE,
                ):
                    return TerminalStatus.ERROR
        else:
            if re.search(WAITING_PROMPT_PATTERN, tail_output, re.IGNORECASE | re.MULTILINE):
                return TerminalStatus.WAITING_USER_ANSWER
            if re.search(ERROR_PATTERN, tail_output, re.IGNORECASE | re.MULTILINE):
                return TerminalStatus.ERROR

        if has_idle_signal:
            # Consider COMPLETED only if we see an assistant marker after the last user message.
            if last_user is not None:
                if self._has_response_after_user(clean_output[last_user.start() :]):
                    return TerminalStatus.COMPLETED

                return TerminalStatus.IDLE

            return TerminalStatus.IDLE

        # If we're not at an idle prompt and we don't see explicit errors/permission prompts,
        # assume the CLI is still producing output.
        return TerminalStatus.PROCESSING

    def get_idle_pattern_for_log(self) -> str:
        """Return Codex IDLE prompt pattern for log files."""
        return IDLE_PROMPT_PATTERN_LOG

    def extract_last_message_from_script(self, script_output: str) -> str:
        """Extract Codex's final response message using assistant label markers."""
        clean_output = re.sub(ANSI_CODE_PATTERN, "", script_output)

        matches = list(
            re.finditer(ASSISTANT_PREFIX_PATTERN, clean_output, re.IGNORECASE | re.MULTILINE)
        )

        if not matches:
            last_user = None
            for match in re.finditer(USER_PREFIX_PATTERN, clean_output, re.IGNORECASE | re.MULTILINE):
                last_user = match

            output_scope = clean_output[last_user.end() :] if last_user else clean_output
            bullet_text = self._extract_last_bullet_response(output_scope)
            if not bullet_text:
                raise ValueError("No Codex response found - no assistant marker detected")

            return bullet_text

        last_match = matches[-1]
        start_pos = last_match.end()

        idle_after = re.search(
            IDLE_PROMPT_AT_END_PATTERN,
            clean_output[start_pos:],
            re.IGNORECASE | re.MULTILINE,
        )
        end_pos = start_pos + idle_after.start() if idle_after else len(clean_output)

        final_answer = clean_output[start_pos:end_pos].strip()

        if not final_answer:
            raise ValueError("Empty Codex response - no content found")

        return final_answer

    def exit_cli(self) -> str:
        """Get the command to exit Codex CLI."""
        return "/exit"

    def cleanup(self) -> None:
        """Clean up Codex CLI provider."""
        self._initialized = False
