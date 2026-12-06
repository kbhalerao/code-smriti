"""Name this process to the LLM meter with an X-LLM-Client header.

Every Docker and host caller reaches llm-meter (:11434) as 127.0.0.1, because
Colima's port forwarding hides the source, so the meter cannot tell callers
apart. It records X-LLM-Client as the client when present and falls back to
the IP otherwise.

install() hooks httpx.Client.send and httpx.AsyncClient.send once per process,
so every request to an LLM port carries the header, including those from
clients made later or in other modules. A header that is already set wins, so
a caller that needs its own name (commit sizing) sets it on its client.
Requests to other ports (Couchbase, cos, GitHub) are left untouched.

The ingestion worker keeps a copy at services/ingestion-worker/llm_identity.py; the services share no code.
"""

import os

import httpx

HEADER = "X-LLM-Client"
LLM_PORTS = frozenset({11434})

_installed = False


def _tag(request: httpx.Request, name: str) -> None:
    if request.url.port in LLM_PORTS and HEADER not in request.headers:
        request.headers[HEADER] = name


def install(default_name: str) -> str:
    """Tag LLM requests from this process; LLM_CLIENT_NAME overrides the name."""
    global _installed
    name = os.getenv("LLM_CLIENT_NAME") or default_name
    if _installed:
        return name
    sync_send, async_send = httpx.Client.send, httpx.AsyncClient.send

    def send(self, request, *args, **kwargs):
        _tag(request, name)
        return sync_send(self, request, *args, **kwargs)

    async def asend(self, request, *args, **kwargs):
        _tag(request, name)
        return await async_send(self, request, *args, **kwargs)

    httpx.Client.send, httpx.AsyncClient.send = send, asend
    _installed = True
    return name
