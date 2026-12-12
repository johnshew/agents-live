"""Host Settings controls shared by the local dashboard API and page."""
from __future__ import annotations

import asyncio
import json
import secrets
from urllib.parse import urlsplit

from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.types import ASGIApp, Receive, Scope, Send

from ...agent import providers
from ...state import user_config
from .. import component_updates

_CSRF_TOKEN = secrets.token_urlsafe(32)
_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}
_MAX_JSON_BYTES = 64 * 1024


def loopback_origins(port: int) -> list[str]:
    return [f"http://{host}:{port}" for host in ("localhost", "127.0.0.1", "[::1]")]


class LoopbackGuard:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] in {"http", "websocket"}:
            headers = scope.get("headers", [])
            hosts = [value.decode("latin-1") for key, value in headers if key == b"host"]
            origins = [value.decode("latin-1") for key, value in headers if key == b"origin"]
            server = scope.get("server")
            allowed = loopback_origins(server[1]) if server is not None else []
            authorities = {origin.removeprefix("http://") for origin in allowed}
            if (len(hosts) != 1 or hosts[0].lower() not in authorities
                    or (origins and (len(origins) != 1 or origins[0] not in allowed))):
                if scope["type"] == "websocket":
                    await send({"type": "websocket.close", "code": 1008})
                else:
                    await JSONResponse(
                        {"ok": False, "error": "Dashboard requires a loopback Host and Origin "
                         "on its listening port"}, status_code=403)(scope, receive, send)
                return
        await self.app(scope, receive, send)


def _require_local(request: Request, *, mutation: bool = False) -> None:
    if request.client is None or request.client.host not in _LOCAL_HOSTS:
        raise HTTPException(403, "Host Settings require a local connection")
    host = request.headers.get("host", "")
    target = urlsplit(f"//{host}")
    if target.hostname not in _LOCAL_HOSTS:
        raise HTTPException(403, "Host Settings require a localhost Host header")
    origin = request.headers.get("origin")
    if origin is not None and origin != f"{request.url.scheme}://{host}":
        raise HTTPException(403, "Host Settings require a same-origin request")
    if request.headers.get("sec-fetch-site") == "cross-site":
        raise HTTPException(403, "Cross-site Host Settings requests are not allowed")
    if mutation and not secrets.compare_digest(
            request.headers.get("x-agents-live-csrf", ""), _CSRF_TOKEN):
        raise HTTPException(403, "Missing or invalid Host Settings CSRF token")


def snapshot() -> dict:
    warnings: list[str] = []
    try:
        settings = user_config.load_host_settings(warnings=warnings)
    except (OSError, ValueError) as exc:
        return {"ok": False, "error": str(exc), "warnings": warnings}
    try:
        components = component_updates.snapshot()
    except (OSError, ValueError) as exc:
        components = {}
        warnings.append(str(exc))
    names = {"copilot", "claude", "codex", *settings.updates.providers}
    for name in providers.names():
        cli = providers.get(name).cli
        if cli.executable:
            names.add(cli.executable)
    return {
        "ok": True, "host_settings": settings.to_dict(),
        "providers": sorted(names), "components": components, "warnings": warnings,
        "notice": "Preferences only. No host services or scheduled tasks are installed. "
                  "Dashboard launch preferences apply on the next launch.",
    }


def change(payload: dict) -> dict:
    try:
        action, key = payload.get("action"), payload.get("key")
        if action not in {"set", "reset"} or not isinstance(key, str):
            raise ValueError("Expected action set/reset and a Host Settings key")
        value = payload.get("value")
        if action == "set" and not isinstance(value, str):
            raise ValueError("Host Settings values must be strings")
        user_config.change_host_setting(
            key, value if action == "set" else None, warnings=[])
    except (OSError, ValueError) as exc:
        return {"ok": False, "error": str(exc)}
    return snapshot()


def update(payload: dict) -> dict:
    action = payload.get("action")
    if action not in {"check", "apply"}:
        return {"ok": False, "status": "failed", "error": "Expected action check/apply"}
    try:
        return component_updates.maintain(apply=action == "apply", force=True)
    except (OSError, ValueError, RuntimeError) as exc:
        return {"ok": False, "status": "failed", "error": str(exc)}


def install(app) -> None:
    if not any(item.cls is LoopbackGuard for item in app.user_middleware):
        app.add_middleware(LoopbackGuard)

    async def get_settings(request: Request) -> JSONResponse:
        _require_local(request)
        return JSONResponse({**await asyncio.to_thread(snapshot), "csrf_token": _CSRF_TOKEN})

    async def mutate(request: Request) -> JSONResponse:
        _require_local(request, mutation=True)
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > _MAX_JSON_BYTES:
                raise HTTPException(413, "Host Settings JSON body exceeds 64 KiB")
            body.extend(chunk)
        try:
            payload = json.loads(body)
        except ValueError:
            return JSONResponse({"ok": False, "error": "Expected a JSON object"}, status_code=400)
        if not isinstance(payload, dict):
            return JSONResponse({"ok": False, "error": "Expected a JSON object"}, status_code=400)
        operation = update if request.url.path.endswith("/updates") else change
        return JSONResponse(await asyncio.to_thread(operation, payload))

    app.routes.extend([
        Route("/api/host-settings", get_settings, methods=["GET"]),
        Route("/api/host-settings", mutate, methods=["POST"]),
        Route("/api/host-settings/updates", mutate, methods=["POST"]),
    ])


def panel(ui) -> None:
    @ui.refreshable
    def content() -> None:
        data = snapshot()
        ui.label("Host Settings").classes("text-lg font-semibold")
        ui.label(data.get("notice", "")).classes("text-sm")
        for warning in data.get("warnings", []):
            ui.label(warning).classes("text-warning")
        if not data["ok"]:
            ui.label(data["error"]).classes("text-negative")
            return

        async def save(key: str, control, *, reset: bool = False) -> None:
            value = str(control.value).lower() if isinstance(control.value, bool) else str(control.value)
            reset = reset or value == "inherit"
            result = await asyncio.to_thread(change, {
                "action": "reset" if reset else "set", "key": key, "value": value})
            ui.notify("Host preference saved" if result["ok"] else result["error"],
                      type="positive" if result["ok"] else "negative")
            content.refresh()

        def field(key: str, value, options: list[str] | None = None) -> None:
            with ui.row().classes("w-full items-center"):
                if options is not None:
                    control = ui.select(options, value=value, label=key)
                elif isinstance(value, bool):
                    control = ui.checkbox(key, value=value)
                else:
                    control = ui.input(key, value=str(value))
                ui.button("Save", on_click=lambda: save(key, control)).props("flat")
                ui.button("Reset", on_click=lambda: save(key, control, reset=True)).props("flat")

        settings = data["host_settings"]
        modes = ["auto", "check", "off"]
        field("updates.agents_live", settings["updates"]["agents_live"], modes)
        field("updates.provider_default", settings["updates"]["provider_default"], modes)
        for name in data["providers"]:
            field(f"updates.providers.{name}",
                  settings["updates"]["providers"].get(name, "inherit"), ["inherit", *modes])
        for section in ("wsl", "dashboard"):
            for key, value in settings[section].items():
                field(f"{section}.{key}", value)
        ui.label("Cached component updates").classes("font-semibold")
        ui.label("Update now checks and applies eligible updates only when idle. "
                 "Off policies remain off. Check for updates never installs anything.")
        if not data["components"]:
            ui.label("No cached update checks yet.")
        for name, record in data["components"].items():
            ui.label(component_updates.describe(name, record))
            if record["failed_version"]:
                ui.label(f"Failed/blocked version: {record['failed_version']}")

        async def run(action: str) -> None:
            check_button.disable()
            apply_button.disable()
            try:
                result = await asyncio.to_thread(update, {"action": action})
                result_label.set_text(json_result(result))
            finally:
                check_button.enable()
                apply_button.enable()

        with ui.row():
            check_button = ui.button("Check for updates", on_click=lambda: run("check"))
            apply_button = ui.button("Update now", on_click=lambda: run("apply"))
        result_label = ui.label("").classes("whitespace-pre-wrap")

    content()


def json_result(result: dict) -> str:
    return json.dumps(result, indent=2)
