"""The holding pen: pending tool calls and the decisions that release them.

Deliberately knows nothing about MCP, HTTP or websockets. A pending request is
an id and a future, owned by this object — not by the connection that displayed
it and not by the socket that will answer it. That is what makes a client
dropping mid-prompt a non-event: the call is still held, and the next client to
connect is handed it in the snapshot.
"""

import asyncio
import itertools
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

import protocol

from .config import AuditLog, DecisionStore, PolicyFile


@dataclass(frozen=True)
class Verdict:
    """What the gate decided about one call, and what decided it.

    Not a Decision — "once" and "always" differ only in what gets written
    down. A refusal carries its cause, because that reaches the agent, and
    "the user said no" is not "the user was not there".
    """

    allowed: bool
    refused_by: protocol.Source | None = None


ALLOWED = Verdict(allowed=True)


class Pending(BaseModel):
    """A held call. Dumped as is into `request` frames, minus the future."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    id: str
    sandbox: str
    server: str
    tool: str
    arguments: Any
    created_at: float
    expires_at: float
    offer_always: bool
    future: asyncio.Future[protocol.Decision] = Field(exclude=True, repr=False)


class Gate:
    def __init__(
        self,
        policy_file: PolicyFile,
        store: DecisionStore,
        audit: AuditLog,
        publish: Callable[[dict[str, Any]], None],
    ) -> None:
        self._policy_file = policy_file
        self._store = store
        self._audit = audit
        self._publish = publish
        self._pending: dict[str, Pending] = {}
        self._ids = itertools.count(1)

    def list_pending(self) -> list[dict[str, Any]]:
        """Everything currently held, for a client that just connected."""
        return [item.model_dump() for item in self._pending.values()]

    def decide(
        self,
        request_id: str,
        decision: protocol.Decision,
        source: protocol.Source = protocol.Source.CLIENT,
    ) -> bool:
        """Resolve a pending request. Returns False if it was already resolved.

        First answer wins: with several clients attached, whoever replies first
        settles it, and the rest are told so by the broadcast below rather than
        by an error.
        """
        item = self._pending.get(request_id)
        # A done future with the item still here: the timeout or the agent's
        # cancel has already fired in this loop tick, and ask() has yet to
        # resume and clear it. That outcome stands; this answer came too late.
        if item is None or item.future.done():
            return False
        del self._pending[request_id]
        if decision == protocol.Decision.ALWAYS and not item.offer_always:
            decision = protocol.Decision.ONCE
        if decision == protocol.Decision.ALWAYS:
            self._store.remember(item.sandbox, item.server, item.tool)
        item.future.set_result(decision)
        self._audit.record(
            "decision",
            request=item.id,
            sandbox=item.sandbox,
            server=item.server,
            tool=item.tool,
            decision=decision,
            source=source,
        )
        self._publish(protocol.resolved(item.id, decision, source))
        if decision == protocol.Decision.ALWAYS:
            self._release_covered_by(item)
        return True

    def _release_covered_by(self, decided: Pending) -> None:
        """Let an "always" cover the calls already waiting beside it.

        An agent fires a batch of tool calls at once, so all of them are held
        before the first one is answered — each checked the store back when
        nothing was stored yet. Without this the operator says "always" and is
        then asked the very same question about the rest of the batch, which
        reads as the answer not having worked.

        Matching the store's key exactly, tool included: this releases the calls
        the new rule already covers, and nothing else.
        """
        covered = [
            item
            for item in self._pending.values()
            if item.offer_always
            and not item.future.done()
            and (item.sandbox, item.server, item.tool)
            == (decided.sandbox, decided.server, decided.tool)
        ]
        for item in covered:
            del self._pending[item.id]
            # ONCE, not ALWAYS: the rule is already written down, and storing
            # it again from here would log a decision nobody made.
            item.future.set_result(protocol.Decision.ONCE)
            self._audit.record(
                "decision",
                request=item.id,
                sandbox=item.sandbox,
                server=item.server,
                tool=item.tool,
                decision=protocol.Decision.ONCE,
                source=protocol.Source.REMEMBERED,
            )
            self._publish(
                protocol.resolved(
                    item.id, protocol.Decision.ONCE, protocol.Source.REMEMBERED
                )
            )

    async def ask(
        self,
        sandbox: str,
        server: str,
        tool: str,
        arguments: Any,
    ) -> Verdict:
        """Hold one tool call until it is answered, or until it times out.

        A stored "always" short-circuits without bothering anyone. Everything
        else waits: no client attached is not an error, it just means nobody has
        answered yet, and the timeout is what eventually ends it.
        """
        policy = self._policy_file.read()
        offer_always = not policy.is_always_asked(tool)
        if offer_always and self._store.is_allowed(sandbox, server, tool):
            # No decision field: nobody decided anything here. The answer that
            # allowed this was given — and logged — when it was stored.
            self._audit.record("auto", sandbox=sandbox, server=server, tool=tool)
            self._publish(
                protocol.event(
                    protocol.Event.AUTO_ALLOWED, sandbox=sandbox, server=server, tool=tool
                )
            )
            return ALLOWED

        now = time.monotonic()
        wall = time.time()
        item = Pending(
            id=f"r{next(self._ids)}",
            sandbox=sandbox,
            server=server,
            tool=tool,
            arguments=arguments,
            created_at=wall,
            expires_at=wall + policy.timeout,
            offer_always=offer_always,
            future=asyncio.get_running_loop().create_future(),
        )
        self._pending[item.id] = item
        self._audit.record(
            "held", request=item.id, sandbox=sandbox, server=server, tool=tool
        )
        self._publish(protocol.request(item.model_dump()))

        remaining = policy.timeout - (time.monotonic() - now)
        try:
            answer = await asyncio.wait_for(item.future, remaining)
            # Only a client can put a Decision in that future; timeout and
            # cancellation come out as the exceptions below.
            if answer == protocol.Decision.DENY:
                return Verdict(allowed=False, refused_by=protocol.Source.CLIENT)
            return ALLOWED
        except TimeoutError:
            # wait_for cancelled the future; resolve the request ourselves so
            # every attached client learns why the prompt vanished.
            self._pending.pop(item.id, None)
            self._audit.record(
                "decision",
                request=item.id,
                sandbox=sandbox,
                server=server,
                tool=tool,
                decision=protocol.Decision.DENY,
                source=protocol.Source.TIMEOUT,
            )
            self._publish(
                protocol.resolved(item.id, protocol.Decision.DENY, protocol.Source.TIMEOUT)
            )
            return Verdict(allowed=False, refused_by=protocol.Source.TIMEOUT)
        except asyncio.CancelledError:
            # The agent's request went away — the agent already gave up
            # waiting. Forwarding now would run the tool for real while the
            # agent believes it failed, so drop it and clear the prompt.
            self._pending.pop(item.id, None)
            self._audit.record(
                "decision",
                request=item.id,
                sandbox=sandbox,
                server=server,
                tool=tool,
                decision=protocol.Decision.DENY,
                source=protocol.Source.CANCELLED,
            )
            self._publish(
                protocol.resolved(item.id, protocol.Decision.DENY, protocol.Source.CANCELLED)
            )
            raise
