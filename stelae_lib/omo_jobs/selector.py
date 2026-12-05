"""Resolve public tool selectors before entering the exact-ticket workflow."""

from typing import Annotated

from pydantic import ConfigDict, StringConstraints

from . import mailbox as jobs


class Lookup(jobs.Empty):
    model_config = ConfigDict(extra="allow")

    workspace: Annotated[str, StringConstraints(min_length=1, max_length=4096)]
    request_id: jobs.RequestId | None = None
    title: jobs.Title | None = None

    def resolve(self) -> str:
        if self.request_id is not None:
            return self.request_id
        if self.title is None or "request_id" in self.model_fields_set:
            raise jobs.Refusal("invalid_arguments")
        try:
            with jobs.mailbox(jobs.workspace(self.workspace), read_only=True) as conn:
                if conn.execute("SELECT 1 FROM jobs WHERE request_id=?", (self.title,)).fetchone():
                    return self.title
                matches = jobs.requests_for_title(conn, self.title)
        except FileNotFoundError:
            raise jobs.Refusal("unknown_request") from None
        if not matches:
            raise jobs.Refusal("unknown_request")
        if len(matches) != 1:
            raise jobs.Refusal("ambiguous_title")
        return matches[0]


def exact_payload(raw: bytes) -> dict:
    """Drop the display selector; downstream code only sees the canonical ID."""
    lookup = Lookup.model_validate_json(raw)
    if "title" in lookup.model_fields_set and lookup.title is None:
        raise jobs.Refusal("invalid_arguments")
    return lookup.model_dump(exclude={"title"}, exclude_unset=True) | {"request_id": lookup.resolve()}
