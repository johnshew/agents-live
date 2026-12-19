"""Plane 1 real-time agent event bus with pluggable transports and AES-256-GCM."""

from .azure_webpubsub import (
    WEBPUBSUB_SUBPROTOCOL,
    AzureWebPubSubConfig,
    AzureWebPubSubTransport,
    NegotiateResult,
    sign_hmac_request,
)
from .bus import AgentBus, MessageHandler
from .crypto import (
    CryptoError,
    DecryptionError,
    decode_key,
    decrypt_envelope,
    encrypt_envelope,
    generate_key,
    key_id,
    load_key,
)
from .envelope import (
    DEFAULT_ALGORITHM,
    DEFAULT_MAX_PAYLOAD_BYTES,
    EncryptedEnvelope,
    Envelope,
    EnvelopeError,
    validate_topic,
)
from .transport import BusTransport, InMemoryTransport, TransportError

__all__ = [
    "AgentBus",
    "AzureWebPubSubConfig",
    "AzureWebPubSubTransport",
    "BusTransport",
    "CryptoError",
    "DEFAULT_ALGORITHM",
    "DEFAULT_MAX_PAYLOAD_BYTES",
    "DecryptionError",
    "EncryptedEnvelope",
    "Envelope",
    "EnvelopeError",
    "InMemoryTransport",
    "MessageHandler",
    "NegotiateResult",
    "TransportError",
    "WEBPUBSUB_SUBPROTOCOL",
    "decode_key",
    "decrypt_envelope",
    "encrypt_envelope",
    "generate_key",
    "key_id",
    "load_key",
    "sign_hmac_request",
    "validate_topic",
]
