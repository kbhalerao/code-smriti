"""Every request to the LLM port carries X-LLM-Client; nothing else does."""

import asyncio

import httpx

import llm_identity


def _seen(client_cls, url, **client_kwargs):
    got = {}

    def handler(request):
        got["header"] = request.headers.get(llm_identity.HEADER)
        return httpx.Response(200)

    if client_cls is httpx.Client:
        with httpx.Client(transport=httpx.MockTransport(handler), **client_kwargs) as c:
            c.get(url)
    else:
        async def run():
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler), **client_kwargs) as c:
                await c.get(url)
        asyncio.run(run())
    return got["header"]


def test_installed_by_config_import():
    import config  # noqa: F401
    assert _seen(httpx.Client, "http://localhost:11434/api/tags") == "smriti-ingest"


def test_async_clients_are_tagged():
    llm_identity.install("smriti-ingest")
    assert _seen(httpx.AsyncClient, "http://host.docker.internal:11434/v1/responses") == "smriti-ingest"


def test_other_ports_untouched():
    llm_identity.install("smriti-ingest")
    assert _seen(httpx.Client, "http://localhost:8094/api/index") is None


def test_explicit_header_wins():
    llm_identity.install("smriti-ingest")
    got = _seen(httpx.Client, "http://macstudio.home.arpa:11434/v1/systemone",
                headers={llm_identity.HEADER: "smriti-commit-sizing"})
    assert got == "smriti-commit-sizing"
