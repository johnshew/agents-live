"""Azure Functions Python v2 HTTP entry point for the Plane 1 agent bus glue API."""

from __future__ import annotations

import json
import os
import urllib.parse
from typing import Any

import azure.functions as func

try:
    from .auth import BusAuthenticator
    from .handlers import DEFAULT_TTL_SECONDS, BusApiHandlers
    from .pubsub import AzureWebPubSubFanout
    from .store import CosmosSequenceStore
except ImportError:
    from auth import BusAuthenticator
    from handlers import DEFAULT_TTL_SECONDS, BusApiHandlers
    from pubsub import AzureWebPubSubFanout
    from store import CosmosSequenceStore

app = func.FunctionApp(http_auth_level=func.AuthLevel.ANONYMOUS)

_handlers: BusApiHandlers | None = None


def _get_handlers() -> BusApiHandlers:
    global _handlers
    if _handlers is None:
        default_ttl = int(os.environ.get("BUS_DEFAULT_TTL_SECONDS", str(DEFAULT_TTL_SECONDS)))
        token_ttl = int(os.environ.get("BUS_TOKEN_TTL_MINUTES", "60"))
        _handlers = BusApiHandlers(
            store=CosmosSequenceStore.from_env(),
            fanout=AzureWebPubSubFanout.from_env(),
            auth=BusAuthenticator.from_env(),
            default_ttl_seconds=default_ttl,
            token_ttl_minutes=token_ttl,
        )
    return _handlers


def _json_response(status_code: int, payload: dict[str, Any]) -> func.HttpResponse:
    return func.HttpResponse(
        body=json.dumps(payload, separators=(",", ":"), sort_keys=True),
        status_code=status_code,
        mimetype="application/json",
    )


def _path_and_query(req: func.HttpRequest) -> str:
    parsed = urllib.parse.urlsplit(req.url)
    return parsed.path + (f"?{parsed.query}" if parsed.query else "")


@app.route(route="health", methods=["GET"])
def health(req: func.HttpRequest) -> func.HttpResponse:
    _ = req
    return _json_response(200, {"status": "ok", "service": "agent-bus"})


def _webhook(source: str, req: func.HttpRequest) -> func.HttpResponse:
    status, result = _get_handlers().handle_webhook(
        source, req.headers, req.get_body(), req.params
    )
    return _json_response(status, result)


@app.route(route="webhooks/voipms", methods=["POST"])
def voipms(req: func.HttpRequest) -> func.HttpResponse:
    return _webhook("voipms", req)


@app.route(route="webhooks/graph", methods=["POST"])
def graph(req: func.HttpRequest) -> func.HttpResponse:
    # Validation has a short deadline and must not initialize Cosmos or Web PubSub.
    if "validationToken" in req.params:
        return func.HttpResponse(req.params["validationToken"], status_code=200, mimetype="text/plain")
    return _webhook("graph", req)


@app.route(route="webhooks/github", methods=["POST"])
def github(req: func.HttpRequest) -> func.HttpResponse:
    return _webhook("github", req)


@app.route(route="negotiate", methods=["POST"])
def negotiate(req: func.HttpRequest) -> func.HttpResponse:
    status, payload = _get_handlers().handle_negotiate(
        headers=req.headers,
        raw_body=req.get_body(),
        path_and_query=_path_and_query(req),
    )
    return _json_response(status, payload)


@app.route(route="publish", methods=["POST"])
def publish(req: func.HttpRequest) -> func.HttpResponse:
    status, payload = _get_handlers().handle_publish(
        headers=req.headers,
        raw_body=req.get_body(),
        path_and_query=_path_and_query(req),
    )
    return _json_response(status, payload)


@app.route(route="replay", methods=["GET"])
def replay(req: func.HttpRequest) -> func.HttpResponse:
    status, payload = _get_handlers().handle_replay(
        headers=req.headers,
        query_params=req.params,
        path_and_query=_path_and_query(req),
    )
    return _json_response(status, payload)
