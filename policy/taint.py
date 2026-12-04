"""
policy/taint.py
---------------
Tracks where values came from, so policy can block a write that uses data
from an untrusted (external) source, e.g. an email address planted in a web
page by a prompt injection.

How it works:
  * After every tool call the gateway records the raw result under the
    caller's id, labelled "external" or "internal" (from the tool's tags).
  * Before a call, `arg_sources(caller, args)` looks for identifiers in the
    arguments (email addresses, URLs, domains). An identifier that appeared
    in external data, and never in internal data, marks that argument
    "external". Plain words (subjects, message text) are not tracked, so they
    don't cause false alarms.
  * The agent may also declare sources itself; a declaration can only make
    an argument less trusted, never more.
"""

from __future__ import annotations

import re
from collections import OrderedDict
from typing import Any, Iterable

TRUST_ORDER = {"user": 0, "internal": 1, "unknown": 2, "external": 3}

_IDENTIFIER_RE = re.compile(
    r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"      # email
    r"|https?://[^\s\"'<>]+"                                # URL
    r"|\b(?:[A-Za-z0-9-]+\.)+(?:com|net|org|io|ai|dev|example|xyz|info|co)\b",  # domain
    re.IGNORECASE,
)

MAX_CALLERS = 1_000
MAX_IDS_PER_CALLER = 200_000


def identifiers(value: Any) -> set[str]:
    """All emails/URLs/domains found anywhere in a (nested) value, lower-cased."""
    found: set[str] = set()
    for text in _strings(value):
        for match in _IDENTIFIER_RE.findall(text):
            ident = match.lower().rstrip(".,;:)")
            found.add(ident)
            if "@" in ident:
                found.add(ident.split("@", 1)[1])        # the email's domain
    return found


def _strings(value: Any) -> Iterable[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _strings(item)


class TaintTracker:
    def __init__(self) -> None:
        # caller -> {"external": set, "internal": set}
        self._seen: OrderedDict[str, dict[str, set[str]]] = OrderedDict()

    def record(self, caller: str, result: Any, source: str) -> None:
        label = "external" if source == "external" else "internal"
        bucket = self._bucket(caller)
        ids = identifiers(result)
        if len(bucket[label]) + len(ids) <= MAX_IDS_PER_CALLER:
            bucket[label].update(ids)

    def arg_sources(
        self,
        caller: str,
        args: dict[str, Any],
        declared: dict[str, str] | None = None,
    ) -> dict[str, str]:
        """Return {arg_name: "external" | "internal" | "user"} for each argument."""
        bucket = self._seen.get(caller, {"external": set(), "internal": set()})
        result: dict[str, str] = {}
        for name, value in (args or {}).items():
            ids = identifiers(value)
            # Compare whole identifiers (not their domains) so a trusted
            # customer address on a shared domain is not tainted.
            full_ids = {i for i in ids if "@" in i or "/" in i or i in bucket["external"]}
            external = {i for i in full_ids if i in bucket["external"] and i not in bucket["internal"]}
            if external:
                source = "external"
            elif ids & bucket["internal"]:
                source = "internal"
            else:
                source = "user"
            claimed = (declared or {}).get(name)
            if claimed in TRUST_ORDER and TRUST_ORDER[claimed] > TRUST_ORDER[source]:
                source = claimed
            result[name] = source
        return result

    def _bucket(self, caller: str) -> dict[str, set[str]]:
        if caller in self._seen:
            self._seen.move_to_end(caller)
        else:
            self._seen[caller] = {"external": set(), "internal": set()}
            while len(self._seen) > MAX_CALLERS:
                self._seen.popitem(last=False)
        return self._seen[caller]


def worst_source(sources: dict[str, str]) -> str:
    """The least-trusted label among the arguments ("user" if none)."""
    if not sources:
        return "user"
    return max(sources.values(), key=lambda s: TRUST_ORDER.get(s, 2))
