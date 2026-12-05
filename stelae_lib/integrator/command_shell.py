"""Select the owner's shell for scripts forwarded to the commands server."""

import os
import shlex
from pathlib import Path

from .tool_aggregations import ToolAggregationError


def command_for_shell(command: str) -> str:
    """Pass the entire script as one argument through the backend's POSIX shell."""
    shell = os.environ.get("STELAE_COMMAND_SHELL", "/bin/bash")
    if "\0" in shell or not Path(shell).is_absolute():
        raise ToolAggregationError("STELAE_COMMAND_SHELL must be an absolute executable path")
    return shlex.join(("exec", "/usr/bin/env", "-u", "BASH_ENV", "-u", "ENV", "--", shell, "-c", command))
