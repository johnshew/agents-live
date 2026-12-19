"""CLI entry point for the Plane 1 agent event bus."""

from __future__ import annotations

import argparse
import json
import signal
import sys
import threading
from pathlib import Path
from typing import Sequence

from .azure_webpubsub import AzureWebPubSubConfig, AzureWebPubSubTransport
from .bus import AgentBus
from .crypto import generate_key, key_id, load_key
from .envelope import Envelope


def _build_bus(args: argparse.Namespace) -> AgentBus:
    key = load_key(
        key_b64=getattr(args, "key", None),
        key_file=getattr(args, "key_file", None),
    )
    cfg = AzureWebPubSubConfig(
        api_base_url=args.api_url or AzureWebPubSubConfig.from_env().api_base_url,
        auth_token=args.token or AzureWebPubSubConfig.from_env().auth_token,
        auth_mode=args.auth_mode,
    )
    transport = AzureWebPubSubTransport(cfg)
    return AgentBus(
        transport,
        key,
        sender=getattr(args, "sender", None),
        state_path=getattr(args, "state", None),
    )


def _cmd_keygen(_args: argparse.Namespace) -> int:
    key_b64 = generate_key()
    raw = load_key(key_b64)
    print(json.dumps({"key": key_b64, "kid": key_id(raw)}))
    return 0


def _cmd_publish(args: argparse.Namespace) -> int:
    payload = json.loads(args.payload) if args.payload else {}
    bus = _build_bus(args)
    try:
        env = bus.publish(
            args.topic,
            payload,
            kind=args.kind,
            ttl=args.ttl,
        )
        print(json.dumps(env.to_dict()))
        return 0
    finally:
        bus.close()


def _cmd_replay(args: argparse.Namespace) -> int:
    bus = _build_bus(args)
    try:
        items = bus.replay(args.topic, since_seq=args.since_seq, limit=args.limit)
        for env in items:
            print(json.dumps(env.to_dict()))
        return 0
    finally:
        bus.close()


def _cmd_subscribe(args: argparse.Namespace) -> int:
    bus = _build_bus(args)
    stop_event = threading.Event()

    def _stop(_signum: int, _frame: object) -> None:
        stop_event.set()
        bus.close()

    signal.signal(signal.SIGINT, _stop)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _stop)

    def _on_msg(env: Envelope) -> None:
        print(json.dumps(env.to_dict()), flush=True)

    since_seqs = {t: args.since_seq for t in args.topic} if args.since_seq is not None else None
    try:
        bus.subscribe(
            args.topic,
            _on_msg,
            catch_up=not args.no_catch_up,
            since_seqs=since_seqs,
            stop_event=stop_event,
        )
        return 0
    finally:
        bus.close()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m tools.bus", description="Plane 1 agent bus CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    p_key = sub.add_parser("keygen", help="Generate a new 256-bit AES-GCM bus key")
    p_key.set_defaults(func=_cmd_keygen)

    def _add_common(p: argparse.ArgumentParser) -> None:
        p.add_argument("--api-url", default=None, help="Glue API base URL (env: AGENT_BUS_API_URL)")
        p.add_argument("--token", default=None, help="Auth token/secret (env: AGENT_BUS_TOKEN)")
        p.add_argument("--auth-mode", choices=("bearer", "hmac"), default="bearer")
        p.add_argument("--key", default=None, help="Base64url AES-256 key (env: AGENT_BUS_KEY)")
        p.add_argument("--key-file", type=Path, default=None, help="Path to file containing key")
        p.add_argument("--sender", default=None, help="Sender identifier")
        p.add_argument("--state", type=Path, default=None, help="JSON watermark state file")

    p_pub = sub.add_parser("publish", help="Encrypt and publish a message to a topic")
    _add_common(p_pub)
    p_pub.add_argument("--topic", required=True)
    p_pub.add_argument("--kind", default="wake", choices=("wake", "coord", "heartbeat", "event"))
    p_pub.add_argument("--payload", default="{}", help="JSON object payload (content-free by default)")
    p_pub.add_argument("--ttl", type=int, default=None, help="Per-message TTL in seconds")
    p_pub.set_defaults(func=_cmd_publish)

    p_rep = sub.add_parser("replay", help="Fetch and decrypt missed envelopes")
    _add_common(p_rep)
    p_rep.add_argument("--topic", required=True)
    p_rep.add_argument("--since-seq", type=int, default=0)
    p_rep.add_argument("--limit", type=int, default=100)
    p_rep.set_defaults(func=_cmd_replay)

    p_sub = sub.add_parser("subscribe", help="Subscribe to one or more topics over WebSocket")
    _add_common(p_sub)
    p_sub.add_argument("--topic", action="append", required=True, help="Topic (repeatable)")
    p_sub.add_argument("--since-seq", type=int, default=None)
    p_sub.add_argument("--no-catch-up", action="store_true")
    p_sub.set_defaults(func=_cmd_subscribe)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
