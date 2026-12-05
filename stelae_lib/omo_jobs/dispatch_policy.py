"""Owner-local admission policy for unattended OmO advisory jobs."""

from __future__ import annotations

import os
import stat
from argparse import Namespace
from pathlib import Path
from typing import Annotated

from pydantic import BaseModel, ConfigDict, StringConstraints, ValidationError, model_validator

from stelae_lib.config_overlays import config_home

from .mailbox import Refusal

_NAME = Annotated[str, StringConstraints(min_length=1, max_length=80, pattern=r"^[A-Za-z0-9][A-Za-z0-9 _.-]*$")]
_SELECTION = Annotated[str, StringConstraints(min_length=1, max_length=4096)]


class DispatchPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)

    herdr_session: _NAME
    herdr_workspace: _NAME = "OmO"
    profile_workspace: _SELECTION
    reopen_closed_tabs: bool = False
    allow_local_ticket_controls: bool = False
    slack_token_file: _SELECTION | None = None
    slack_channel: Annotated[str, StringConstraints(pattern=r"^[CG][A-Z0-9]{8,}$")] | None = None

    @model_validator(mode="after")
    def requires_slack_pair(self) -> DispatchPolicy:
        if (self.slack_token_file is None) != (self.slack_channel is None):
            raise ValueError("Slack needs a token file and channel")
        if self.slack_token_file is not None and not Path(self.slack_token_file).is_absolute():
            raise ValueError("Slack token file must be absolute")
        return self

    def launch_args(self, selection: str, request_id: str) -> Namespace:
        return Namespace(
            operation="approve", workspace=selection, request_id=request_id,
            profile_workspace=self.profile_workspace,
            herdr_workspace=self.herdr_workspace, herdr_session=self.herdr_session,
            retain_session=self.reopen_closed_tabs,
            slack_token_file=Path(self.slack_token_file) if self.slack_token_file else None,
            slack_channel=self.slack_channel, no_tools=False,
        )


def load_dispatch_policy() -> DispatchPolicy | None:
    """Only an owner-controlled file explicitly enables direct launch."""
    path = config_home() / "omo-dispatch.json"
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    except OSError:
        raise Refusal("unsafe_direct_dispatch_policy") from None
    with os.fdopen(fd, "rb") as source:
        info = os.fstat(source.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1):
            raise Refusal("unsafe_direct_dispatch_policy")
        contents = source.read(32_769)
    if len(contents) > 32_768:
        raise Refusal("invalid_direct_dispatch_policy")
    try:
        return DispatchPolicy.model_validate_json(contents)
    except ValidationError:
        raise Refusal("invalid_direct_dispatch_policy") from None
