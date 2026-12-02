# Copyright (c) 2024-2026, Arm Limited and Contributors. All rights reserved.
#
# SPDX-License-Identifier: Apache-2.0

"""Helper for creating Device Connect devices.

Provides resilient messaging connectivity, automatic device registration with retries,
heartbeat emission, and JSON-RPC command handling. Events are queued while offline
and re-sent once connectivity returns.

Device logic is encapsulated in a DeviceDriver subclass with @rpc
and @emit decorators.

Messaging Backends:
    - Zenoh: D2D mesh with mTLS, multicast scouting, streaming
    - NATS: Enterprise pub/sub with JWT auth, multi-server clustering, native RPC
    - MQTT: IoT-focused with QoS levels, shared subscriptions, TLS

Authentication Modes:
    1. mTLS with client certificates (Zenoh — Recommended for Production):
       - Mutual TLS with per-device client certs signed by a shared CA
       - Generate certs: ./security_infra/generate_tls_certs.sh --client <device>
       - Set MESSAGING_TLS_CA_FILE, MESSAGING_TLS_CERT_FILE, MESSAGING_TLS_KEY_FILE

    2. JWT with NKeys (NATS):
       - Cryptographic device identity using Ed25519 keypairs
       - Auto-discovered by NATS via JWT resolver
       - Use provision_device.py + commissioning flow

    3. Username/Password (MQTT):
       - Standard MQTT authentication
       - Configure via credentials parameter or env vars

    4. Unsecured (Development Only):
       - No authentication required
       - Not suitable for production deployments

Example:
    from device_connect_edge import DeviceRuntime
    from device_connect_edge.drivers import DeviceDriver, rpc

    class CameraDriver(DeviceDriver):
        device_type = "camera"

        @rpc()
        async def capture_image(self, resolution: str = "1080p") -> dict:
            '''Capture an image from the camera.'''
            return {"image_b64": "..."}

    device = DeviceRuntime(
        driver=CameraDriver(),
        device_id="camera-001",
        messaging_urls=["zenoh+tls://localhost:7447"]
    )
    await device.run()
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import json
import logging
import os
import random
import re
import time
import uuid
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, Optional, List, Tuple, Union, TYPE_CHECKING


# Import messaging abstraction layer
from device_connect_edge.messaging import MessagingClient, create_client

# Import type models
from device_connect_edge.types import (
    DeviceCapabilities,
    DeviceIdentity,
    DeviceStatus,
    validate_event_name,
)

# Type checking imports for driver support
if TYPE_CHECKING:
    from device_connect_edge.drivers.base import DeviceDriver

# Import telemetry for OTel context extraction and auto-init
from device_connect_edge.telemetry import DeviceConnectTelemetry, get_tracer
from device_connect_edge.telemetry.propagation import extract_from_meta
from device_connect_edge.telemetry.tracer import SpanKind

logger = logging.getLogger(__name__)


def _env_float(name: str, default: float) -> float:
    """Best-effort float env-var parser; falls back to default on garbage."""
    raw = os.getenv(name)
    if raw is None or raw == "":
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _resolve_credentials_file_env(log: Optional[logging.Logger] = None) -> Optional[str]:
    """Resolve the device credentials-file path from the environment.

    ``MESSAGING_CREDENTIALS_FILE`` is the backend-neutral name. The older
    ``NATS_CREDENTIALS_FILE`` is still honored as a deprecated alias so existing
    NATS deployments keep working; a warning is emitted when only the old name
    is set. Mirrors the MESSAGING_TLS_* / NATS_TLS_* precedence used elsewhere.
    """
    new = os.getenv("MESSAGING_CREDENTIALS_FILE")
    if new:
        return new
    old = os.getenv("NATS_CREDENTIALS_FILE")
    if old:
        (log or logger).warning(
            "NATS_CREDENTIALS_FILE is deprecated; set MESSAGING_CREDENTIALS_FILE "
            "instead (the old name still works for now)."
        )
    return old


# Registration knobs. At fleet scale a 2s request timeout combined with N
# phones starting in lockstep produces congestion collapse on the
# registry: every queued-but-late reply triggers a retry that re-enters
# the queue. A larger timeout lets the registry catch up before any
# retry fires, and an up-front jitter spreads the initial herd so the
# registry never sees a synchronized burst in the first place. Both are
# env-tunable (jitter can be disabled by setting it to 0). The 2s jitter
# default is a compromise: it decorrelates ~1000 devices into ~500/sec
# (much better than lockstep) while staying tolerable for single-device
# development. Operators at fleet scale should bump this via
# DEVICE_CONNECT_REGISTER_JITTER=10 (or higher) to spread the herd
# further.
#
# Lease-TTL interaction: the registry creates the etcd lease at the
# moment _do_register runs, so if a slow registry takes ~timeout
# seconds to reply, the lease can be near-expired before the heartbeat
# loop emits its first beat (`run()` awaits _register before starting
# the heartbeat task). With the 15s timeout default and the 15s `ttl`
# default that race is real; it self-heals — the next heartbeat fires
# `has_lease()=False` on the registry and triggers a requestRegistration
# round-trip — but operators raising DEVICE_CONNECT_REGISTER_TIMEOUT
# (or running a stressed registry where requests routinely take >ttl/3)
# should raise `ttl` in lockstep or shorten `heartbeat_interval` so
# the first beat lands inside the lease window.
_REGISTER_REQUEST_TIMEOUT = _env_float("DEVICE_CONNECT_REGISTER_TIMEOUT", 15.0)
_REGISTER_STARTUP_JITTER = _env_float("DEVICE_CONNECT_REGISTER_JITTER", 2.0)


def build_rpc_response(id_: str, result: Any) -> bytes:
    return json.dumps({"jsonrpc": "2.0", "id": id_, "result": result}).encode()


class _RemoteInvoker:
    """Minimal JSON-RPC invoker for remote device calls.

    Provides the same interface as the device_connect_server orchestration router
    but without telemetry, retries, or the orchestration dependency.
    Devices can call each other using only the SDK.
    """

    def __init__(
        self,
        messaging: MessagingClient,
        tenant: str = "default",
        timeout: float = 30.0,
    ):
        self._messaging = messaging
        self._tenant = tenant
        self._timeout = timeout

    async def invoke(
        self,
        device_id: str,
        function_name: str,
        params: Optional[Dict[str, Any]] = None,
        timeout: Optional[float] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        """Send a JSON-RPC request to a device and return the response."""
        timeout = timeout or self._timeout
        params = params or {}

        req_id = f"d2d-{uuid.uuid4().hex[:12]}"
        subject = f"device-connect.{self._tenant}.{device_id}.cmd"

        rpc_payload = {
            "jsonrpc": "2.0",
            "id": req_id,
            "method": function_name,
            "params": params,
        }

        response_data = await self._messaging.request(
            subject, json.dumps(rpc_payload).encode(), timeout=timeout,
        )
        return json.loads(response_data.decode())

    async def publish_event(
        self, device_id: str, event_name: str, params: Dict[str, Any],
    ) -> None:
        """Publish an event on behalf of a device."""
        clean_name = event_name.split("/", 1)[-1] if "/" in event_name else event_name
        validate_event_name(clean_name)
        subject = f"device-connect.{self._tenant}.{device_id}.event.{clean_name}"
        payload = {"jsonrpc": "2.0", "method": event_name, "params": params}
        await self._messaging.publish(subject, json.dumps(payload).encode())

    async def notify_device(
        self, device_id: str, subject_suffix: str, payload: Dict[str, Any],
    ) -> None:
        """Send a notification to a device-specific subject."""
        subject = f"device-connect.{self._tenant}.{device_id}.{subject_suffix}"
        await self._messaging.publish(subject, json.dumps(payload).encode())


def build_rpc_error(id_: str, code: int, msg: str) -> bytes:
    return json.dumps(
        {"jsonrpc": "2.0", "id": id_, "error": {"code": code, "message": msg}}
    ).encode()


class DeviceRuntime:
    """High-level runtime for Device Connect devices.

    The DeviceRuntime hosts a DeviceDriver and provides all infrastructure:
    messaging connectivity (NATS/MQTT), device registration, heartbeats,
    command handling, and event emission with automatic retry and offline queueing.

    Args:
        driver: DeviceDriver instance that defines device functions and events

        capabilities: DeviceCapabilities model (functions and events the device exposes)
        identity: DeviceIdentity model (immutable: manufacturer, model, serial, arch)
        status: DeviceStatus model (runtime: location, busy_score, availability)

        device_id: Unique device identifier

        messaging_backend: Messaging backend ("nats" or "mqtt", default: auto-detect)
        messaging_urls: List of broker URLs (e.g., ["nats://srv1:4222", "mqtt://broker:1883"])
        messaging_auth: Authentication credentials (backend-specific dict)
        messaging_tls: TLS configuration (dict with ca_file, cert_file, key_file)
        nats_credentials_file: Path to credentials JSON file

        tenant: Tenant namespace (default: "default")
        ttl: Device registration TTL in seconds (default: 15)
        heartbeat_interval: Heartbeat interval in seconds (default: ttl/3)
        factory_identity_file: Path to factory identity JSON (enables commissioning)
        auto_commission: Auto-enter commissioning mode if not commissioned (default: True)
        commissioning_port: TCP port for commissioning server (default: 5540)

    Example (Driver-based):
        from device_connect_edge import DeviceRuntime
        from device_connect_edge.drivers import DeviceDriver, rpc

        class CameraDriver(DeviceDriver):
            device_type = "camera"

            @rpc()
            async def capture_image(self, resolution: str = "1080p") -> dict:
                return {"image_b64": "..."}

        device = DeviceRuntime(
            driver=CameraDriver(),
            device_id="camera-001",
            messaging_urls=["zenoh+tls://localhost:7447"]
        )

    Example (Type models):
        from device_connect_edge import DeviceRuntime
        from device_connect_edge.types import DeviceCapabilities, DeviceIdentity, DeviceStatus

        device = DeviceRuntime(
            capabilities=DeviceCapabilities(
                description="Temperature sensor",
                functions=[...],
                events=[...]
            ),
            identity=DeviceIdentity(
                device_type="sensor",
                manufacturer="Acme Corp",
                model="TempSensor-X1",
                arch="arm64"
            ),
            status=DeviceStatus(
                location="warehouse-A",
                availability="idle"
            ),
            device_id="sensor-001",
            messaging_urls=["zenoh+tls://localhost:7447"]
        )
    """

    _WHERE_EVAL_MAX_WORKERS = 4
    _WHERE_EVAL_TIMEOUT_S = 0.05

    def __init__(
        self,
        *,
        driver: Optional["DeviceDriver"] = None,
        capabilities: Optional[Union[DeviceCapabilities, dict]] = None,
        identity: Optional[Union[DeviceIdentity, dict]] = None,
        status: Optional[Union[DeviceStatus, dict]] = None,
        device_id: Optional[str] = None,

        # Messaging parameters
        messaging_backend: Optional[str] = None,
        messaging_urls: Optional[List[str]] = None,
        messaging_auth: Optional[Dict[str, Any]] = None,
        messaging_tls: Optional[Dict[str, Any]] = None,
        credentials_file: Optional[str] = None,
        nats_credentials_file: Optional[str] = None,  # deprecated alias for credentials_file

        # Common parameters
        tenant: str = "default",
        ttl: int = 15,
        heartbeat_interval: Optional[float] = None,
        factory_identity_file: Optional[str] = None,
        auto_commission: bool = True,
        commissioning_port: int = 5540,
        allow_insecure: Optional[bool] = None,
    ) -> None:
        # Store driver reference and connect driver to this device
        self._driver = driver
        if driver is not None:
            driver.set_device(self)

        # Initialize identity and status payloads
        identity_payload: dict[str, Any] = {}
        status_payload: dict[str, Any] = {}

        # Build capabilities from driver or capabilities parameter
        if driver is not None:
            # Use driver's capabilities
            caps_obj = driver.capabilities

            # Use driver's identity
            driver_identity = driver.identity
            identity_payload = {
                "device_type": driver_identity.device_type,
                "manufacturer": driver_identity.manufacturer,
                "model": driver_identity.model,
                "serial_number": driver_identity.serial_number,
                "firmware_version": driver_identity.firmware_version,
                "arch": driver_identity.arch,
                "description": driver_identity.description,
            }
            # Filter out None values
            identity_payload = {k: v for k, v in identity_payload.items() if v is not None}

            # Use driver's status
            driver_status = driver.status
            status_payload = driver_status.model_dump(exclude_none=True)
            # Convert datetime to ISO string for JSON serialization
            if "ts" in status_payload and hasattr(status_payload["ts"], "isoformat"):
                status_payload["ts"] = status_payload["ts"].isoformat()
        elif capabilities is not None:
            if isinstance(capabilities, DeviceCapabilities):
                caps_obj = capabilities
            elif isinstance(capabilities, dict):
                caps_obj = DeviceCapabilities(**capabilities)
            else:
                raise TypeError("capabilities must be a DeviceCapabilities or dict")
        else:
            caps_obj = DeviceCapabilities(description="", functions=[], events=[])

        # Merge with explicit identity (overrides driver's identity fields)
        if identity is not None:
            if isinstance(identity, DeviceIdentity):
                identity_dict = identity.model_dump(exclude_none=True)
            elif isinstance(identity, dict):
                identity_dict = dict(identity)
            else:
                raise TypeError("identity must be a DeviceIdentity or dict")
            identity_payload.update(identity_dict)

        # Merge with explicit status (overrides driver's status fields)
        if status is not None:
            if isinstance(status, DeviceStatus):
                status_dict = status.model_dump(exclude_none=True)
                # Convert datetime to ISO string for JSON serialization
                if "ts" in status_dict and hasattr(status_dict["ts"], "isoformat"):
                    status_dict["ts"] = status_dict["ts"].isoformat()
            elif isinstance(status, dict):
                status_dict = dict(status)
            else:
                raise TypeError("status must be a DeviceStatus or dict")
            status_payload.update(status_dict)

        self.capabilities = caps_obj
        self.identity = identity_payload
        self.status = status_payload
        self._explicit_device_id = device_id is not None
        self.device_id = device_id or f"device-{uuid.uuid4().hex[:8]}"
        if not re.match(r'^[a-zA-Z0-9][a-zA-Z0-9._-]{0,254}$', self.device_id):
            raise ValueError(
                f"Invalid device_id {self.device_id!r}. Must match "
                f"'^[a-zA-Z0-9][a-zA-Z0-9._-]{{0,254}}$'."
            )
        self.tenant = tenant
        self.ttl = ttl

        # Commissioning support
        self.factory_identity_file = factory_identity_file
        self.auto_commission = auto_commission
        self.commissioning_port = commissioning_port
        # Allow insecure mode (no authentication) - check env var if not explicitly set
        if allow_insecure is None:
            self.allow_insecure = os.getenv("DEVICE_CONNECT_ALLOW_INSECURE", "").lower() in ("1", "true", "yes")
        else:
            self.allow_insecure = allow_insecure
        self._factory_identity: Optional[dict] = None

        # Initialize logger and internal state early (before commissioning checks)
        self.messaging: Optional[MessagingClient] = None  # Will be initialized based on backend
        self._messaging_backend: Optional[str] = messaging_backend or os.getenv("MESSAGING_BACKEND", "").lower() or None
        self._heartbeat_provider: Optional[Callable[[], dict]] = None
        self._event_queue: asyncio.Queue[Tuple[str, bytes]] = asyncio.Queue(maxsize=10000)
        self._connection_callbacks: List[Callable[[bool], Awaitable[None]]] = []
        self._registration_callbacks: List[Callable[[], Awaitable[None]]] = []
        self._setup_logger()

        # Handle factory identity and commissioning
        if factory_identity_file:
            self._factory_identity = self._load_factory_identity(factory_identity_file)

            # Override device_id from factory identity if not explicitly provided
            if not device_id:
                self.device_id = self._factory_identity['device_id']
                self._setup_logger()

            # Determine credentials file path
            inferred_creds_file = self._get_credentials_path_from_identity()

            # If device is commissioned and credentials exist, load them
            if self._is_commissioned() and Path(inferred_creds_file).exists():
                # Override credentials file if not explicitly provided
                if not credentials_file:
                    credentials_file = inferred_creds_file
                self._logger.debug(f"Device commissioned, loading credentials from {credentials_file}")

        # Merge deprecated alias
        credentials_file = credentials_file or nats_credentials_file

        # Auto-read credentials file from env var if not explicitly provided.
        # MESSAGING_CREDENTIALS_FILE is the backend-neutral name; the older
        # NATS_CREDENTIALS_FILE is still honored as a deprecated alias (mirrors
        # the MESSAGING_TLS_* / NATS_TLS_* precedence elsewhere).
        if not credentials_file:
            credentials_file = _resolve_credentials_file_env(self._logger)

        # Load credentials from file if provided
        creds_urls = None
        creds_device_id = None
        creds_jwt = None
        creds_nkey_seed = None
        creds_tls_config: dict = {}
        if credentials_file:
            creds = self._load_credentials(credentials_file, messaging_urls)
            # Try backend-specific key, fall back to "nats" for backward compat
            backend_key = self._messaging_backend or "zenoh"
            backend_creds = creds.get(backend_key, creds.get("nats", {}))
            creds_urls = backend_creds.get("urls")
            creds_device_id = creds.get("device_id")
            creds_jwt = backend_creds.get("jwt")
            creds_nkey_seed = backend_creds.get("nkey_seed")
            creds_tls_config = backend_creds.get("tls", {})

            # Override device_id from credentials file if not explicitly provided
            # and not from factory_identity
            if creds_device_id and not device_id and not factory_identity_file:
                self.device_id = creds_device_id
                self._setup_logger()
                self._logger.info(f"Using device_id from credentials file: {self.device_id}")

            # Override tenant from credentials file if caller used the default
            creds_tenant = creds.get("tenant")
            if creds_tenant and tenant == "default":
                self.tenant = creds_tenant
                self._logger.info(f"Using tenant from credentials file: {self.tenant}")

        # ===== Messaging Configuration =====

        # D2D mode: no infrastructure needed (Zenoh multicast scouting)
        # Auto-detected when no broker URLs are available + backend is zenoh,
        # or forced via DEVICE_CONNECT_DISCOVERY_MODE=d2d
        self._d2d_mode = os.getenv("DEVICE_CONNECT_DISCOVERY_MODE", "").lower() in ("d2d", "p2p")
        self._d2d_collector = None
        self._d2d_announcer = None

        # Determine broker URLs
        if messaging_urls:
            self.messaging_urls = messaging_urls
        elif os.getenv("MESSAGING_URLS"):
            self.messaging_urls = [url.strip() for url in os.getenv("MESSAGING_URLS").split(",")]
        elif os.getenv("NATS_URL"):
            self.messaging_urls = [os.getenv("NATS_URL")]
        elif os.getenv("ZENOH_CONNECT"):
            self.messaging_urls = [url.strip() for url in os.getenv("ZENOH_CONNECT").split(",")]
            self._messaging_backend = "zenoh"
        elif creds_urls:
            self.messaging_urls = creds_urls
        else:
            # Default: D2D mode with Zenoh multicast scouting (no broker needed)
            self.messaging_urls = []
            self._messaging_backend = self._messaging_backend or "zenoh"
            self._d2d_mode = True

        # Auto-detect backend from URLs if not explicitly specified
        if not self._messaging_backend:
            first_url = self.messaging_urls[0].lower()
            if first_url.startswith("nats://") or first_url.startswith("tls://"):
                self._messaging_backend = "nats"
            elif first_url.startswith("mqtt://") or first_url.startswith("mqtts://"):
                self._messaging_backend = "mqtt"
            elif first_url.startswith("zenoh://") or first_url.startswith("tcp/") or first_url.startswith("tls/"):
                self._messaging_backend = "zenoh"
            else:
                self._messaging_backend = "zenoh"
                self._logger.info(
                    f"Could not auto-detect backend from URL {first_url}, defaulting to Zenoh"
                )

        # Build authentication credentials
        if messaging_auth:
            self.messaging_auth = messaging_auth
        else:
            auth_dict = {}
            jwt = creds_jwt or os.getenv("NATS_JWT")
            nkey_seed = creds_nkey_seed or os.getenv("NATS_NKEY_SEED")
            if jwt:
                auth_dict["jwt"] = jwt
            if nkey_seed:
                auth_dict["nkey_seed"] = nkey_seed
                auth_dict["signature_cb"] = self._sign_nonce

            self.messaging_auth = auth_dict if auth_dict else None

        # Build TLS configuration
        # Env vars take precedence over credentials file for easy overrides.
        # Credentials may carry the cert material in one of two shapes:
        #   - file paths: ca_file / cert_file / key_file
        #   - inline PEM: ca_pem / cert_pem / key_pem (self-contained creds, so
        #     a single downloaded *.creds.json works on any host without also
        #     shipping the PEM files). The Zenoh adapter feeds inline PEM to the
        #     router via base64 config fields; nothing touches the local disk.
        if messaging_tls:
            self.messaging_tls = messaging_tls
        else:
            tls_dict = {}
            ca = os.getenv("MESSAGING_TLS_CA_FILE") or os.getenv("NATS_TLS_CA_FILE") or creds_tls_config.get("ca_file")
            cert = os.getenv("MESSAGING_TLS_CERT_FILE") or os.getenv("NATS_TLS_CERT_FILE") or creds_tls_config.get("cert_file")
            key = os.getenv("MESSAGING_TLS_KEY_FILE") or os.getenv("NATS_TLS_KEY_FILE") or creds_tls_config.get("key_file")

            if ca:
                tls_dict["ca_file"] = ca
            if cert:
                tls_dict["cert_file"] = cert
            if key:
                tls_dict["key_file"] = key

            # Inline PEM material — only used when no corresponding file path
            # was supplied (env/file paths win so operators can still override).
            for pem_key, file_key in (
                ("ca_pem", "ca_file"),
                ("cert_pem", "cert_file"),
                ("key_pem", "key_file"),
            ):
                pem = creds_tls_config.get(pem_key)
                if pem and file_key not in tls_dict:
                    tls_dict[pem_key] = pem

            self.messaging_tls = tls_dict if tls_dict else None

        # Store commonly accessed attributes
        self.nats_jwt = self.messaging_auth.get("jwt") if self.messaging_auth else None
        self.nats_nkey_seed = self.messaging_auth.get("nkey_seed") if self.messaging_auth else None
        self.tls_ca_file = self.messaging_tls.get("ca_file") if self.messaging_tls else None

        # Internal state
        self._registration_id: Optional[str] = None
        self._registration_expires_at: float = 0.0
        self._heartbeat_interval: float = heartbeat_interval or max(1.0, self.ttl / 3)
        self._registration_lock: asyncio.Lock = asyncio.Lock()
        self._subscription_lock: asyncio.Lock = asyncio.Lock()

        # Messaging client (initialized in run(); first assignment at line 350)


        # Run state (for stop())
        self._run_future: Optional[asyncio.Future] = None
        self._stopped: Optional[asyncio.Event] = None
        self._background_tasks: List[asyncio.Task] = []
        self._spawned_tasks: set[asyncio.Task] = set()
        self._where_eval_executor: Optional[concurrent.futures.ThreadPoolExecutor] = None
        self._where_eval_semaphore = asyncio.Semaphore(self._WHERE_EVAL_MAX_WORKERS)

    def _validate_device_id_from_creds(self, creds: dict) -> None:
        """
        Validate that device_id matches the credentials file.

        Raises helpful error if mismatch detected.
        """
        creds_device_id = creds.get("device_id")
        if creds_device_id and creds_device_id != self.device_id:
            raise ValueError(
                f"\n{'='*70}\n"
                f"❌ DEVICE_ID MISMATCH ERROR\n"
                f"{'='*70}\n"
                f"The DEVICE_ID environment variable does not match the credentials file!\n\n"
                f"  Expected (from credentials): {creds_device_id}\n"
                f"  Got (from DEVICE_ID):        {self.device_id}\n\n"
                f"This causes 'permissions violation' errors because the JWT is issued\n"
                f"for '{creds_device_id}' but the device is trying to publish/subscribe\n"
                f"as '{self.device_id}'.\n\n"
                f"To fix this, set the correct DEVICE_ID:\n"
                f"  export DEVICE_ID={creds_device_id}\n"
                f"{'='*70}\n"
            )

    def _setup_logger(self) -> None:
        """Configure logger with console output if no handlers are set."""
        self._logger = logging.getLogger(f"{__name__}.{self.device_id}")
        if not self._logger.handlers:
            handler = logging.StreamHandler()
            formatter = logging.Formatter(
                '%(asctime)s - %(name)s - %(levelname)s - %(message)s'
            )
            handler.setFormatter(formatter)
            self._logger.addHandler(handler)
            log_level = os.getenv('DEVICE_CONNECT_LOG_LEVEL', 'INFO').upper()
            self._logger.setLevel(getattr(logging, log_level, logging.INFO))
            self._logger.propagate = False

    def _load_credentials(self, credentials_file: str, messaging_urls: Optional[list[str]] = None) -> dict:
        """
        Load credentials from JSON or .creds file.

        Supports both formats:
        1. Enhanced JSON format (.creds.json) - includes URLs, TLS config, device_id
        2. Standard .creds format (nsc generated) - JWT + NKey only

        Args:
            credentials_file: Path to credentials file
            messaging_urls: List of messaging URLs (fallback for .creds format)
        """
        creds_path = Path(credentials_file)

        # Auto-detect enhanced format (.creds.json)
        if credentials_file.endswith('.creds') and not credentials_file.endswith('.creds.json'):
            json_path = Path(str(creds_path).replace('.creds', '.creds.json'))
            if json_path.exists():
                self._logger.info(f"Found enhanced credentials format: {json_path}")
                creds_path = json_path

        if not creds_path.exists():
            raise FileNotFoundError(
                f"\n{'='*70}\n"
                f"❌ CREDENTIALS FILE NOT FOUND\n"
                f"{'='*70}\n"
                f"Could not find credentials file: {credentials_file}\n\n"
                f"Make sure you have:\n"
                f"  1. Set the credentials file path correctly\n"
                f"  2. Verified the file exists and is readable\n\n"
                f"For NATS JWT auth, commission the device first:\n"
                f"  python -m device_connect_server.devctl commission <device-id> --pin <pin>\n"
                f"For Zenoh mTLS, generate a client cert:\n"
                f"  ./security_infra/generate_tls_certs.sh --client <device-id>\n"
                f"{'='*70}\n"
            )

        with open(creds_path) as f:
            content = f.read()

        # Try to parse as JSON first
        try:
            creds = json.loads(content)
            # Validate device_id matches (skip if allow_insecure or
            # device_id will be auto-detected from this file)
            if not self.allow_insecure and self._explicit_device_id:
                self._validate_device_id_from_creds(creds)
            return creds
        except json.JSONDecodeError:
            pass

        # Parse as .creds format
        lines = content.strip().split('\n')
        in_jwt = False
        in_seed = False
        jwt_lines = []
        seed_lines = []

        for line in lines:
            line = line.strip()
            if '-----BEGIN NATS USER JWT-----' in line:
                in_jwt = True
                continue
            elif '------END NATS USER JWT------' in line:
                in_jwt = False
                continue
            elif '-----BEGIN USER NKEY SEED-----' in line:
                in_seed = True
                continue
            elif '------END USER NKEY SEED------' in line:
                in_seed = False
                continue

            if in_jwt and line and not line.startswith('*'):
                jwt_lines.append(line)
            elif in_seed and line and not line.startswith('*'):
                seed_lines.append(line)

        if not jwt_lines or not seed_lines:
            raise ValueError(f"Invalid .creds file format: {creds_path}")

        jwt = ''.join(jwt_lines)
        seed = ''.join(seed_lines)

        # Determine URLs from env var or parameters
        urls = []
        if os.getenv("MESSAGING_URLS"):
            urls = [url.strip() for url in os.getenv("MESSAGING_URLS").split(",") if url.strip()]
        elif os.getenv("NATS_URL"):
            urls = [os.getenv("NATS_URL")]
        elif messaging_urls:
            urls = messaging_urls
        else:
            urls = ["tcp/localhost:7447"]

        # Build return structure
        result = {
            "nats": {
                "urls": urls,
                "jwt": jwt,
                "nkey_seed": seed
            }
        }

        # If URLs use tls://, add TLS configuration
        if any(url.startswith("tls://") for url in urls):
            ca_file = os.getenv("MESSAGING_TLS_CA_FILE") or os.getenv("NATS_TLS_CA_FILE")
            cert_file = os.getenv("MESSAGING_TLS_CERT_FILE") or os.getenv("NATS_TLS_CERT_FILE")
            key_file = os.getenv("MESSAGING_TLS_KEY_FILE") or os.getenv("NATS_TLS_KEY_FILE")

            if not ca_file:
                logging.getLogger(__name__).warning(
                    "TLS URLs detected but no CA certificate configured. "
                    "Set MESSAGING_TLS_CA_FILE or NATS_TLS_CA_FILE."
                )

            tls_config = {"ca_file": ca_file}
            if cert_file and key_file:
                tls_config["cert_file"] = cert_file
                tls_config["key_file"] = key_file

            result["nats"]["tls"] = tls_config

        return result

    def _load_factory_identity(self, identity_file: str) -> dict:
        """Load factory identity JSON file."""
        identity_path = Path(identity_file)
        if not identity_path.exists():
            raise FileNotFoundError(f"Factory identity file not found: {identity_file}")

        with open(identity_path) as f:
            identity = json.load(f)

        # Validate required fields
        required_fields = ['device_id', 'device_type', 'capabilities', 'provisioning']
        for field in required_fields:
            if field not in identity:
                raise ValueError(f"Factory identity missing required field: {field}")

        return identity

    def _is_commissioned(self) -> bool:
        """Check if device has been commissioned."""
        if not self._factory_identity:
            return False
        return self._factory_identity.get('provisioning', {}).get('commissioned', False)

    def _get_credentials_path_from_identity(self) -> str:
        """Determine credentials file path from factory identity."""
        if not self._factory_identity:
            raise ValueError("No factory identity loaded")

        device_id = self._factory_identity['device_id']
        # Default to security_infra/credentials/{device_id}.creds
        return f"security_infra/credentials/{device_id}.creds"

    def _validate_startup_config(self) -> None:
        """
        Validate startup configuration and provide helpful error messages.

        Checks for common misconfigurations before attempting to connect.
        """
        # Skip validation in insecure mode (for development/testing)
        if self.allow_insecure:
            self._logger.warning(
                "Running in INSECURE mode (DEVICE_CONNECT_ALLOW_INSECURE=true). "
                "Do NOT use this in production!"
            )
            return

        # Only validate NATS-specific config when using NATS backend (or unknown/default)
        if self._messaging_backend not in (None, "nats"):
            return

        issues = []
        warnings = []

        # Check 0: No credentials configured at all (most common error)
        if not self.nats_jwt and not _resolve_credentials_file_env(self._logger):
            issues.append(
                "No authentication credentials configured.\n"
                "  NATS server requires authentication but no credentials were provided.\n\n"
                "  You need to set these environment variables:\n"
                "    - DEVICE_ID (must match your device credentials)\n"
                "    - NATS_URL (must use tls:// for secure connections)\n"
                "    - MESSAGING_TLS_CA_FILE (path to CA certificate)\n"
                "    - MESSAGING_CREDENTIALS_FILE (path to device credentials)\n\n"
                "  Quick fix:\n"
                "    export DEVICE_ID=camera-001\n"
                "    export NATS_URL=tls://localhost:4222\n"
                "    export MESSAGING_TLS_CA_FILE=security_infra/certs/ca-cert.pem\n"
                "    export MESSAGING_CREDENTIALS_FILE=security_infra/credentials/camera-001.creds"
            )

        # Check 1: TLS URL without CA file
        uses_tls = any(url.startswith("tls://") for url in self.messaging_urls)
        if uses_tls and not self.tls_ca_file:
            issues.append(
                "URL uses 'tls://' but MESSAGING_TLS_CA_FILE is not set.\n"
                "  Fix: export MESSAGING_TLS_CA_FILE=security_infra/certs/ca-cert.pem"
            )

        # Check 2: Non-TLS URL with CA file (warning, not error)
        if not uses_tls and self.tls_ca_file:
            warnings.append(
                "MESSAGING_TLS_CA_FILE is set but URL does not use 'tls://'.\n"
                "TLS will not be used. Change URL to 'tls://...' to enable TLS."
            )

        # Check 3: JWT without NKey seed or vice versa
        if bool(self.nats_jwt) != bool(self.nats_nkey_seed):
            issues.append(
                "JWT authentication requires BOTH jwt and nkey_seed.\n"
                f"  Currently: jwt={'present' if self.nats_jwt else 'missing'}, "
                f"nkey_seed={'present' if self.nats_nkey_seed else 'missing'}"
            )

        # Check 4: No authentication configured for TLS connection
        if uses_tls and not self.nats_jwt:
            warnings.append(
                "Using TLS but no JWT authentication configured.\n"
                "This is likely an error unless NATS is configured for anonymous access."
            )

        # Check 5: Validate required environment variables are set for common scenarios
        if _resolve_credentials_file_env(self._logger):
            # User is trying to use credentials file
            if not self.nats_jwt or not self.nats_nkey_seed:
                issues.append(
                    "MESSAGING_CREDENTIALS_FILE is set but credentials were not loaded.\n"
                    "  Make sure the file exists and is valid."
                )

        # Show warnings (non-fatal)
        for warning in warnings:
            self._logger.warning(f"\n⚠️  {warning}")

        # Report all issues
        if issues:
            error_msg = (
                f"\n{'='*70}\n"
                f"❌ CONFIGURATION ERRORS DETECTED\n"
                f"{'='*70}\n"
                f"Please fix the following issues:\n\n"
            )
            for i, issue in enumerate(issues, 1):
                error_msg += f"{i}. {issue}\n\n"

            error_msg += (
                f"Current configuration:\n"
                f"  DEVICE_ID={self.device_id}\n"
                f"  NATS_URL={os.getenv('NATS_URL', 'not set')}\n"
                f"  MESSAGING_CREDENTIALS_FILE={_resolve_credentials_file_env(self._logger) or 'not set'}\n"
                f"  MESSAGING_TLS_CA_FILE={os.getenv('MESSAGING_TLS_CA_FILE') or os.getenv('NATS_TLS_CA_FILE', 'not set')}\n\n"
                f"Example correct configuration:\n"
                f"  export DEVICE_ID=camera-001\n"
                f"  export NATS_URL=tls://localhost:4222\n"
                f"  export MESSAGING_TLS_CA_FILE=security_infra/certs/ca-cert.pem\n"
                f"  export MESSAGING_CREDENTIALS_FILE=security_infra/credentials/camera-001.creds\n"
                f"{'='*70}\n"
            )
            raise ValueError(error_msg)

    async def _run_commissioning(self) -> str:
        """
        Run commissioning mode and return path to commissioned credentials.

        Returns:
            Path to credentials file
        """
        try:
            from device_connect_server.security.commissioning import CommissioningMode
        except ImportError:
            raise ImportError(
                "Commissioning requires device-connect-server[security]. "
                "Install with: pip install 'device-connect-server[security]'"
            )

        if not self._factory_identity:
            raise ValueError("Factory identity required for commissioning")

        device_id = self._factory_identity['device_id']
        device_type = self._factory_identity['device_type']
        capabilities = self._factory_identity['capabilities']
        factory_pin = self._factory_identity['provisioning']['pin']
        nkey_public = self._factory_identity.get('nkey', {}).get('public_key')
        nkey_seed = self._factory_identity.get('nkey', {}).get('seed')

        self._logger.info("Device not commissioned, entering commissioning mode...")

        # Create commissioning mode handler
        commissioning = CommissioningMode(
            device_id=device_id,
            device_type=device_type,
            factory_pin=factory_pin,
            capabilities=capabilities,
            nkey_public=nkey_public,
            nkey_seed=nkey_seed,
            port=self.commissioning_port
        )

        # Start commissioning server and wait for admin
        credentials = await commissioning.start_commissioning_server()

        # Determine credentials file path
        creds_path = self._get_credentials_path_from_identity()

        # Save credentials
        commissioning.save_credentials(credentials, path=creds_path)

        # Update identity file to mark as commissioned
        self._factory_identity['provisioning']['commissioned'] = True
        import datetime
        self._factory_identity['provisioning']['commissioned_at'] = datetime.datetime.now(datetime.UTC).isoformat().replace('+00:00', 'Z')

        with open(self.factory_identity_file, 'w') as f:
            json.dump(self._factory_identity, f, indent=2)

        self._logger.info("✅ Device commissioned! Credentials saved to %s", creds_path)

        return creds_path

    def _sign_nonce(self, nonce: bytes | str) -> bytes:
        """Sign nonce with NKey for JWT authentication."""
        import base64

        try:
            import nkeys
        except ImportError:
            raise ImportError("nkeys library required for JWT auth. Install: pip install nkeys")

        if not self.nats_nkey_seed:
            raise ValueError("NKey seed required for JWT signature")

        # Handle both bytes and str nonce (NATS may send either)
        if isinstance(nonce, str):
            nonce = nonce.encode()

        # Create keypair from seed
        kp = nkeys.from_seed(self.nats_nkey_seed.encode())

        # Sign the nonce and return base64-encoded signature
        signature = kp.sign(nonce)
        return base64.b64encode(signature)


    def set_heartbeat_provider(self, provider: Callable[[], dict]) -> None:
        """A way to supply dynamic info within the heartbeat events."""

        self._heartbeat_provider = provider


    def add_connection_listener(self, callback: Callable[[bool], Awaitable[None]]) -> None:
        """Register a coroutine to be notified when the NATS connection state changes, e.g. on disconnect."""

        self._connection_callbacks.append(callback)

    def add_registration_listener(self, callback: Callable[[], Awaitable[None]]) -> None:
        """Register a coroutine to be notified when the device is successfully registered."""

        self._registration_callbacks.append(callback)


    async def enqueue_event(self, event: str, payload: dict) -> None:
        """Enqueue a JSON-RPC notification for a custom event."""
        # Future: event pre-processing by local recipes before emission is a
        # separate feature and not part of this code path.
        clean_event = event.split("/", 1)[-1] if "/" in event else event
        validate_event_name(clean_event)

        note = {"jsonrpc": "2.0", "method": event, "params": payload}
        subj = f"device-connect.{self.tenant}.{self.device_id}.event.{clean_event}"
        # Concurrency note: no TOCTOU race exists between get_nowait() and
        # put_nowait() below — asyncio is single-threaded and there are no
        # ``await`` points between them, so no other coroutine can interleave.
        # The defensive try/except QueueFull is retained for clarity, not
        # because the condition can actually occur.
        try:
            self._event_queue.put_nowait((subj, json.dumps(note).encode()))
        except asyncio.QueueFull:
            self._logger.warning("Event queue full (maxsize=10000), dropping oldest event")
            try:
                self._event_queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
            try:
                self._event_queue.put_nowait((subj, json.dumps(note).encode()))
            except asyncio.QueueFull:
                self._logger.error("Event queue still full after drop; event lost: %s", event)


    def _build_registration_params(self) -> dict:
        """Build the registration payload shared by _register and requestRegistration."""
        caps = self._driver.capabilities if self._driver else self.capabilities
        params = {
            "device_id": self.device_id,
            "device_ttl": self.ttl,
            "capabilities": caps.model_dump(),
            "identity": self.identity,
            "status": {
                **self.status,
                "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            },
        }
        if hasattr(self, '_attestation_token') and self._attestation_token:
            params["attestation"] = self._attestation_token
        return params

    async def _register(self, force: bool = False) -> None:
        """Register the device with the Device Connect registry, retrying on failure."""

        if not force and self._registration_id and self._registration_expires_at > time.time():
            self._logger.debug(
                "Skipping registration; existing registration %s valid for %.1fs",
                self._registration_id,
                self._registration_expires_at - time.time(),
            )
            return

        async with self._registration_lock:
            # Double-check after acquiring lock (another task may have just registered)
            if not force and self._registration_id and self._registration_expires_at > time.time():
                self._logger.debug("Registration completed by another task, skipping")
                return

            # Spread the herd. With 1000+ phones spinning up in lockstep
            # the registry sees a single synchronized burst that times
            # out most callers and amplifies into a retry storm. A small
            # randomized delay before the first request decorrelates the
            # arrivals; subsequent retries already have exponential
            # backoff so we only jitter once per _register call.
            if _REGISTER_STARTUP_JITTER > 0:
                jitter = random.uniform(0, _REGISTER_STARTUP_JITTER)
                self._logger.debug(
                    "Pre-registration jitter: sleeping %.2fs before first request", jitter,
                )
                await asyncio.sleep(jitter)

            delay = 1 # initial retry delay in seconds
            while True:
                req_id = f"{self.device_id}-{int(time.time()*1000)}"
                params = self._build_registration_params()
                try:
                    self._logger.info("Registering device")
                    response_data = await self.messaging.request(
                        f"device-connect.{self.tenant}.registry",
                        json.dumps({"jsonrpc": "2.0", "id": req_id, "method": "registerDevice", "params": params}).encode(),
                        timeout=_REGISTER_REQUEST_TIMEOUT,
                    )
                    self._handle_registration_reply(response_data)
                    # Note: device/online event is published by the registry service
                    break
                except Exception as e:
                    self._logger.warning("Registration failed: %s; retrying in %ss", e, delay)
                    await asyncio.sleep(delay)
                    delay = min(delay * 2, 30)


    def _live_driver_status(self) -> dict:
        """Return the fields the driver's *current* ``status`` explicitly sets.

        ``self.status`` is a snapshot taken at construction, so without this
        the registry would keep advertising e.g. ``availability="available"``
        after the driver became busy. Only explicitly-set, non-None fields are
        included so unset defaults never clobber explicit ``status=`` overrides.
        ``ts`` is excluded: the heartbeat carries its own timestamp.
        """
        if self._driver is None:
            return {}
        try:
            live = self._driver.status
            data = live.model_dump(mode="json", exclude_unset=True, exclude_none=True)
        except Exception as e:
            self._logger.warning("Driver status read error: %s", e)
            return {}
        data.pop("ts", None)
        return data

    async def _heartbeat_loop(self) -> None:
        """Emit heartbeat events at regular intervals, re-registering if needed."""

        subj = f"device-connect.{self.tenant}.{self.device_id}.heartbeat"
        last_ok = time.time()
        self._logger.debug(f"Heartbeat loop started, subject={subj}, interval={self._heartbeat_interval}")
        while True:
            # Build heartbeat payload
            beat = {"device_id": self.device_id, "ts": time.time()}
            self._logger.debug(f"Heartbeat loop iteration, beat={beat}")
            beat.update(self._live_driver_status())
            if self._heartbeat_provider:
                try:
                    beat.update(self._heartbeat_provider())
                except Exception as e:  # pragma: no cover - provider may fail
                    self._logger.warning("Heartbeat provider error: %s", e)

            # Ensure messaging connectivity
            if not self.messaging.is_connected:
                self._logger.info("Waiting for messaging reconnect")
                try:
                    if self.messaging.is_closed:
                        await self._connect_messaging()
                    reconnect_delay = 1
                    while not self.messaging.is_connected:
                        await asyncio.sleep(reconnect_delay)
                        reconnect_delay = min(reconnect_delay * 2, 30)
                except Exception as e:
                    self._logger.error("Heartbeat reconnect failed: %s, will retry next interval", e)
                    await asyncio.sleep(self._heartbeat_interval)
                    continue
                if not self._d2d_mode:
                    try:
                        await self._register(force=True)
                    except Exception as e:
                        self._logger.error("Re-registration after reconnect failed: %s", e)

            # Send heartbeat
            try:
                self._logger.debug(f"Publishing heartbeat to {subj}")
                await self.messaging.publish(subj, json.dumps(beat).encode())
                self._logger.debug("Heartbeat sent successfully")
                last_ok = time.time()
                self._registration_expires_at = last_ok + self.ttl
            except Exception as e:
                self._logger.warning("Heartbeat send failed: %s", e)
                if time.time() - last_ok > self.ttl and not self._d2d_mode:
                    # Re-register if no successful heartbeat within TTL
                    try:
                        await self._register(force=True)
                        last_ok = time.time()
                    except Exception as e2:
                        self._logger.error("Device re-registration failed after heartbeat error: %s", e2)

            await asyncio.sleep(self._heartbeat_interval)


    async def _cmd_subscription(self) -> None:
        """Subscribe to JSON-RPC commands and dispatch to registered handlers."""

        subj = f"device-connect.{self.tenant}.{self.device_id}.cmd"

        async def on_msg(data: bytes, reply_subject: Optional[str]):
            """Handle incoming JSON-RPC command messages."""
            try:
                payload = json.loads(data)
                method = payload.get("method")
                if "id" not in payload:
                    return

                params_dict = payload.get("params", {})

                # Built-in runtime method: registry pulls registration info
                if method == "requestRegistration":
                    if reply_subject:
                        result = self._build_registration_params()
                        await self.messaging.publish(
                            reply_subject, build_rpc_response(payload["id"], result)
                        )
                    return

                # Extract trace metadata for cross-device RPC correlation
                dc_meta = params_dict.pop("_dc_meta", {})
                source_device = dc_meta.get("source_device")

                # Extract OTel context from _dc_meta (W3C traceparent/tracestate)
                parent_ctx = extract_from_meta(dc_meta)

                # Invoke through driver
                if self._driver is None:
                    if reply_subject:
                        await self.messaging.publish(
                            reply_subject,
                            build_rpc_error(payload["id"], -32601, "No driver configured")
                        )
                    return

                driver_functions = self._driver._get_functions()
                if method not in driver_functions:
                    if reply_subject:
                        await self.messaging.publish(
                            reply_subject,
                            build_rpc_error(payload["id"], -32601, f"Unknown method: {method}")
                        )
                    return

                try:
                    tracer = get_tracer()
                    # Start SERVER span with parent context from caller
                    with tracer.start_as_current_span(
                        f"device.handle_cmd/{method}",
                        context=parent_ctx,
                        kind=SpanKind.SERVER,
                        attributes={
                            "device_connect.device.id": self.device_id,
                            "rpc.method": method,
                            "device_connect.source_device": source_device or "",
                        },
                    ):
                        # Pass source_device to driver for logging (existing pattern)
                        if source_device:
                            params_dict["source_device"] = source_device
                        result = await self._driver.invoke(method, **params_dict)
                    if reply_subject:
                        await self.messaging.publish(
                            reply_subject,
                            build_rpc_response(payload["id"], result)
                        )
                except Exception as e:
                    self._logger.error("Driver function %s failed: %s", method, e)
                    if reply_subject:
                        await self.messaging.publish(
                            reply_subject,
                            build_rpc_error(payload["id"], -32000, str(e))
                        )
            except Exception as e:  # pragma: no cover - best effort logging
                self._logger.exception("Command handler error: %s", e)

        await self.messaging.subscribe(subj, callback=on_msg)
        self._logger.info("Subscribed to commands on %s", subj)


    async def _broadcast_subscription(self) -> None:
        """Subscribe to selector-driven broadcasts and self-elect to handle.

        Broadcast envelope shape (JSON over a fanout subject)::

            {
                "correlation_id": "br-abc123",
                "function": "capture_image",
                "params": {"resolution": "4k"},
                "targets": ["cam-001", "cam-002"],     // pre-resolved
                "where": "status.battery > 50",        // optional CEL
                "bindings": {"mask": [[0,1],[1,0]]},   // optional
                "fire_at": 1234567890.5,               // optional, epoch s
                "on_late": "skip"                      // skip|fire
            }

        On match, the device executes the function and emits a reply on
        ``device-connect.<tenant>.<device_id>.event.async_reply.<correlation_id>``
        with ``{correlation_id, device_id, success, result|error,
        actually_fired_at}``.

        The envelope is processed in a tracked task so the subscription
        loop does not block on ``fire_at`` sleeps or long-running driver
        functions; subsequent broadcasts can continue to land while an
        earlier one is in flight.
        """
        subj = f"device-connect.{self.tenant}.broadcast"

        async def on_msg(data: bytes, reply_subject: Optional[str]):
            try:
                envelope = json.loads(data)
            except Exception as e:
                self._logger.debug("Broadcast: malformed envelope: %s", e)
                return

            correlation_id = envelope.get("correlation_id")
            if not correlation_id:
                return

            # Cheap self-election: target gate (pre-resolved by the dispatcher
            # from the selector). When absent or empty, treat as fleet-wide.
            targets = envelope.get("targets") or []
            if targets and self.device_id not in targets:
                return

            if not envelope.get("function"):
                return

            # Hand off to a tracked task. The task owns the where evaluation,
            # the fire_at sleep, and the driver call, so this callback returns
            # immediately and the messaging subscription stays drained.
            self._track_task(asyncio.create_task(
                self._handle_broadcast_envelope(envelope, correlation_id)
            ))

        await self.messaging.subscribe(subj, callback=on_msg)
        self._logger.info("Subscribed to broadcasts on %s", subj)


    async def _handle_broadcast_envelope(
        self, envelope: Dict[str, Any], correlation_id: str,
    ) -> None:
        """Process one broadcast envelope: evaluate where, honour fire_at, invoke, reply.

        Runs in its own task so a long-held ``fire_at`` or slow driver
        function does not block the subscription callback from accepting
        subsequent broadcasts.
        """
        function_name = envelope.get("function")
        params_dict = envelope.get("params", {}) or {}

        # Step 1: where predicate against {identity, labels, status, bindings}.
        # A failed compile or eval is treated as fail-closed (do not execute);
        # the message is logged at WARNING with the correlation_id so an
        # operator can correlate a silent skip with a misspelled label key.
        where_expr = envelope.get("where")
        if where_expr and not await self._evaluate_where(
            where_expr, envelope.get("bindings"), correlation_id,
        ):
            return

        # Step 2: fire_at hold. The on_late policy decides what to do when
        # the message arrives past the deadline (skip preserves coherence;
        # fire runs anyway).
        fire_at = envelope.get("fire_at")
        on_late = envelope.get("on_late", "skip")
        if fire_at is not None:
            delay = float(fire_at) - time.time()
            if delay < 0 and on_late == "skip":
                self._logger.info(
                    "Broadcast %s arrived %.3fs late, on_late=skip",
                    correlation_id, -delay,
                )
                return
            if delay > 0:
                await asyncio.sleep(delay)

        # Step 3: execute and reply.
        actually_fired_at = time.time()
        reply_subj = (
            f"device-connect.{self.tenant}.{self.device_id}"
            f".event.async_reply.{correlation_id}"
        )
        try:
            if self._driver is None:
                raise RuntimeError("no driver configured")
            driver_functions = self._driver._get_functions()
            if function_name not in driver_functions:
                raise RuntimeError(f"unknown function: {function_name}")
            result = await self._driver.invoke(function_name, **params_dict)
            reply_payload: Dict[str, Any] = {
                "correlation_id": correlation_id,
                "device_id": self.device_id,
                "success": True,
                "result": result,
                "actually_fired_at": actually_fired_at,
            }
        except Exception as e:
            self._logger.warning(
                "Broadcast %s: function %s failed: %s",
                correlation_id, function_name, e,
            )
            reply_payload = {
                "correlation_id": correlation_id,
                "device_id": self.device_id,
                "success": False,
                "error": {"code": "invoke_failed", "message": str(e)},
                "actually_fired_at": actually_fired_at,
            }
        try:
            await self.messaging.publish(
                reply_subj, json.dumps(reply_payload).encode(),
            )
        except Exception as e:  # pragma: no cover
            self._logger.warning(
                "Broadcast %s: reply publish failed: %s", correlation_id, e,
            )


    async def _evaluate_where(
        self,
        where_expr: str,
        bindings: Optional[Dict[str, Any]],
        correlation_id: str,
    ) -> bool:
        """Compile and evaluate a where predicate; return True iff it passes.

        Returns False (do not execute) on compile or eval errors, logging
        a warning so silent self-deselection is operator-visible.
        """
        try:
            from device_connect_edge.predicate import compile_where
            predicate = compile_where(where_expr)
            caps = self._driver.capabilities if self._driver else self.capabilities
            status = self._driver.status if self._driver else None
            labels = (caps.labels if caps and caps.labels else {}) or {}
            status_dict = (
                status.model_dump() if status and hasattr(status, "model_dump") else {}
            )
            # Mirror DeviceStatus.location into labels so ``labels.location``
            # works in predicates without the driver having to declare it
            # explicitly. Matches the dispatcher-side flatten_device contract.
            if "location" not in labels and status_dict.get("location"):
                labels = {**labels, "location": status_dict["location"]}
            # DeviceIdentity is exposed by the driver, not by DeviceCapabilities;
            # they are independent pydantic models. Read identity from the
            # driver so extra fields (seat_row, seat_col, x-mhp metadata, ...)
            # reach the predicate context. Splice in device_id which lives on
            # the runtime so predicates can write
            # ``identity.device_id == "..."`` naturally.
            identity_dict: Dict[str, Any] = {"device_id": self.device_id}
            driver_identity = (
                getattr(self._driver, "identity", None) if self._driver else None
            )
            if driver_identity is not None and hasattr(driver_identity, "model_dump"):
                identity_dict.update(driver_identity.model_dump())
            context = {
                "identity": identity_dict,
                "labels": labels,
                "status": status_dict,
                "bindings": bindings or {},
            }
            return await self._evaluate_where_with_timeout(
                predicate, context, correlation_id,
            )
        except Exception as e:
            self._logger.warning(
                "Broadcast %s: where predicate failed (skipping): %s",
                correlation_id, e,
            )
            return False


    def _get_where_eval_executor(self) -> concurrent.futures.ThreadPoolExecutor:
        """Return the shared executor used for edge-side predicate evaluation."""
        if self._where_eval_executor is None:
            self._where_eval_executor = concurrent.futures.ThreadPoolExecutor(
                max_workers=self._WHERE_EVAL_MAX_WORKERS,
                thread_name_prefix=f"dc-where-{self.device_id}",
            )
        return self._where_eval_executor


    def _shutdown_where_eval_executor(self) -> None:
        """Stop accepting new where evaluations and release executor threads."""
        if self._where_eval_executor is not None:
            self._where_eval_executor.shutdown(wait=False, cancel_futures=True)
            self._where_eval_executor = None


    async def _evaluate_where_with_timeout(
        self,
        predicate: Any,
        context: Dict[str, Any],
        correlation_id: str,
        timeout_s: float = _WHERE_EVAL_TIMEOUT_S,
    ) -> bool:
        """Evaluate a predicate off the event loop with a short wall-clock deadline."""

        def _run() -> bool:
            return bool(predicate.evaluate(context))

        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_s

        try:
            if self._where_eval_semaphore.locked():
                await asyncio.wait_for(self._where_eval_semaphore.acquire(), timeout_s)
            else:
                # acquire() completes immediately when capacity is available.
                # wait_for() would schedule another task and yield even then,
                # letting unrelated device work consume the whole deadline
                # before this predicate is submitted to its idle executor.
                await self._where_eval_semaphore.acquire()
        except asyncio.TimeoutError:
            self._logger.warning(
                "Broadcast %s: where predicate timed out after %.3fs (skipping)",
                correlation_id, timeout_s,
            )
            return False

        remaining_s = deadline - loop.time()
        if remaining_s <= 0:
            self._where_eval_semaphore.release()
            self._logger.warning(
                "Broadcast %s: where predicate timed out after %.3fs (skipping)",
                correlation_id, timeout_s,
            )
            return False

        future = loop.run_in_executor(self._get_where_eval_executor(), _run)

        def _release_slot(done: asyncio.Future) -> None:
            self._where_eval_semaphore.release()
            if done.cancelled():
                return
            try:
                done.exception()
            except Exception:
                pass

        future.add_done_callback(_release_slot)

        try:
            return await asyncio.wait_for(asyncio.shield(future), remaining_s)
        except asyncio.TimeoutError:
            self._logger.warning(
                "Broadcast %s: where predicate timed out after %.3fs (skipping)",
                correlation_id, timeout_s,
            )
            return False


    def _warn_if_predicate_extra_missing(self) -> None:
        """Log once at startup when edge-side CEL predicates are unavailable."""
        try:
            from device_connect_edge.predicate import compile_where
            compile_where("true")
        except Exception as e:
            self._logger.warning(
                "Edge-side where predicates are unavailable on this device: %s. "
                "Install the predicate extra on every edge that should evaluate "
                "broadcast where clauses: pip install 'device-connect-edge[predicate]'",
                e,
            )


    async def _event_dispatch_loop(self) -> None:
        """Send queued events, retrying on failure."""

        while True:
            subj, data = await self._event_queue.get()
            delay = 1
            while True:
                try:
                    await self.messaging.publish(subj, data)
                    delay = 1
                    break
                except Exception as e:  # pragma: no cover - network may be down
                    self._logger.warning(
                        "Event dispatch to %s failed: %s; retrying in %ss",
                        subj,
                        e,
                        delay,
                    )
                    await asyncio.sleep(delay)
                    delay = min(delay * 2, 30)
            self._event_queue.task_done()


    def _track_task(self, task: asyncio.Task) -> asyncio.Task:
        """Register a dynamically-spawned task for lifecycle tracking."""
        self._spawned_tasks.add(task)
        task.add_done_callback(self._spawned_tasks.discard)
        return task

    async def _notify_conn_state(self, state: bool) -> None:
        """Notify registered callbacks of a connection state change."""

        for cb in list(self._connection_callbacks):
            try:
                await cb(state)
            except Exception as e:  # pragma: no cover - callbacks are user code
                self._logger.exception("Connection callback error: %s", e)


    async def _connect_messaging(self) -> None:
        """Establish a resilient connection to the messaging broker."""

        async def on_disconnect():
            self._logger.warning(f"{self._messaging_backend.upper()} disconnected")
            await self._notify_conn_state(False)

        async def on_reconnect():
            self._logger.info(f"{self._messaging_backend.upper()} reconnected")
            if not self._d2d_mode:
                self._track_task(asyncio.create_task(self._register(force=True)))
            self._track_task(asyncio.create_task(self._resubscribe_after_reconnect()))
            await self._notify_conn_state(True)

        # Create messaging client based on backend
        self.messaging = create_client(self._messaging_backend)
        self._logger.info(f"Using {self._messaging_backend.upper()} messaging backend")

        delay = 2
        max_startup_retries = 3
        startup_attempts = 0

        while True:
            try:
                # Connect using messaging abstraction layer
                await self.messaging.connect(
                    servers=self.messaging_urls,
                    credentials=self.messaging_auth,
                    tls_config=self.messaging_tls,
                    reconnect_cb=on_reconnect,
                    disconnect_cb=on_disconnect,
                    reconnect_time_wait=2,
                    max_reconnect_attempts=-1
                )
                await self._notify_conn_state(True)
                self._logger.info(
                    f"Connected to {self._messaging_backend.upper()} broker: {self.messaging_urls}"
                )
                break
            except Exception as e:
                error_str = str(e)
                startup_attempts += 1

                # Provide helpful error messages for common issues
                backend_name = (self._messaging_backend or "zenoh").upper()
                if "Authorization Violation" in error_str or "authorization violation" in error_str.lower():
                    self._logger.error(
                        f"\n{'='*70}\n"
                        f"❌ {backend_name} AUTHORIZATION ERROR\n"
                        f"{'='*70}\n"
                        f"Failed to authenticate with {backend_name} server.\n\n"
                        f"Common causes:\n"
                        f"  1. Missing credentials or TLS certificates\n"
                        f"  2. DEVICE_ID mismatch (see permissions violation errors)\n"
                        f"  3. Device not commissioned yet\n\n"
                        f"Current configuration:\n"
                        f"  DEVICE_ID={self.device_id}\n"
                        f"  MESSAGING_BACKEND={self._messaging_backend}\n"
                        f"  MESSAGING_TLS_CA_FILE={os.getenv('MESSAGING_TLS_CA_FILE', 'not set')}\n\n"
                        f"To fix (Zenoh mTLS):\n"
                        f"  ./security_infra/generate_tls_certs.sh --client <device-id>\n"
                        f"  export MESSAGING_TLS_CA_FILE=security_infra/ca.pem\n"
                        f"  export MESSAGING_TLS_CERT_FILE=security_infra/<device-id>-cert.pem\n"
                        f"  export MESSAGING_TLS_KEY_FILE=security_infra/<device-id>-key.pem\n\n"
                        f"To fix (NATS JWT):\n"
                        f"  export MESSAGING_CREDENTIALS_FILE=~/.device-connect/credentials/<device-id>.creds.json\n"
                        f"{'='*70}\n"
                    )
                    # Don't retry authorization errors indefinitely during startup
                    if startup_attempts >= max_startup_retries:
                        raise RuntimeError(
                            "Failed to connect after multiple authorization errors. "
                            "Please check your credentials configuration."
                        ) from e
                elif "permissions violation" in error_str.lower():
                    self._logger.error(
                        f"\n{'='*70}\n"
                        f"❌ {backend_name} PERMISSIONS ERROR\n"
                        f"{'='*70}\n"
                        f"Connected to {backend_name} but don't have permission to publish/subscribe.\n\n"
                        f"This usually means DEVICE_ID doesn't match your credentials.\n\n"
                        f"Current DEVICE_ID: {self.device_id}\n\n"
                        f"Check your credentials file for the correct device_id and set:\n"
                        f"  export DEVICE_ID=<device-id-from-credentials>\n"
                        f"{'='*70}\n"
                    )
                    if startup_attempts >= max_startup_retries:
                        raise RuntimeError(
                            "Failed to connect after multiple permission errors. "
                            "Please verify DEVICE_ID matches your credentials."
                        ) from e
                else:
                    self._logger.warning("%s connect failed: %s; retrying in %ss", backend_name, e, delay)

                await asyncio.sleep(delay)
                delay = min(delay * 2, 30)


    async def run(self) -> None:
        """
        Run the device.

        If factory_identity_file is provided and device is not commissioned:
            1. Enter commissioning mode
            2. Wait for admin to commission
            3. Save credentials
            4. Transition to operational mode

        If commissioned or no factory identity:
            1. Connect to messaging broker
            2. Register with registry
            3. Start heartbeat, command subscription, event dispatch
        """
        self._stopped = asyncio.Event()

        # Handle commissioning if needed
        entering_commissioning = False
        if self.factory_identity_file and self.auto_commission:
            if not self._is_commissioned():
                # Mark that we're entering commissioning mode
                entering_commissioning = True
                # Enter commissioning mode
                creds_path = await self._run_commissioning()

                # Load the newly commissioned credentials
                creds = self._load_credentials(creds_path)
                creds_nats = creds.get("nats", {})
                self.messaging_urls = creds_nats.get("urls", self.messaging_urls)
                self.nats_jwt = creds_nats.get("jwt")
                self.nats_nkey_seed = creds_nats.get("nkey_seed")
                tls_config = creds_nats.get("tls", {})
                self.tls_ca_file = tls_config.get("ca_file", self.tls_ca_file)

                # Update messaging auth with JWT credentials
                self.messaging_auth = {
                    "jwt": self.nats_jwt,
                    "nkey_seed": self.nats_nkey_seed,
                    "signature_cb": self._sign_nonce
                }

                # Update messaging TLS config (only if CA file is present)
                if self.tls_ca_file:
                    self.messaging_tls = {"ca_file": self.tls_ca_file}
                    cert_file = tls_config.get("cert_file")
                    key_file = tls_config.get("key_file")
                    if cert_file and key_file:
                        self.messaging_tls["cert_file"] = cert_file
                        self.messaging_tls["key_file"] = key_file
                else:
                    self.messaging_tls = None

                self._logger.info("Transitioning to operational mode...")

        # Validate configuration before attempting to connect
        # (Skip validation if we just completed commissioning)
        if not entering_commissioning:
            self._validate_startup_config()

        # Auto-initialize OpenTelemetry (zero-config for device developers)
        # Uses OTEL_EXPORTER_OTLP_ENDPOINT env var if set, otherwise no-op
        device_type = self._driver.device_type if self._driver else "unknown"
        try:
            telemetry = DeviceConnectTelemetry(
                service_name=f"device-connect-device-{self.device_id}",
                device_id=self.device_id,
                device_type=device_type,
                tenant=self.tenant,
            )
            telemetry.setup_otlp_exporter()
            self._logger.debug("OpenTelemetry initialized for device %s", self.device_id)
        except Exception as e:
            self._logger.debug("OpenTelemetry initialization skipped: %s", e)

        # Operational mode
        await self._connect_messaging()
        self._logger.info("Connected to messaging backend: %s", self.messaging_urls)

        # Connect driver if present
        if self._driver is not None:
            await self._driver.connect()
            # Wire up driver's event emitter to our event queue
            self._driver.set_event_callback(self._on_driver_event)
            self._logger.info("Driver connected: %s", self._driver.device_type)

            # Set up DeviceDriver capabilities (router, registry, subscriptions)
            await self._setup_agentic_driver()

            self._warn_if_predicate_extra_missing()

            # Start device routines (@periodic decorated methods)
            await self._driver._start_routines()

        # Subscribe to commands BEFORE registration so the device is invocable
        # even while registration is still in flight. Registration can block
        # for a long time when the registry is briefly unavailable (e.g. a
        # router restart on a tenant-ACL change) and retries forever; awaiting
        # it first would leave the device "up" but not listening on its cmd
        # subject, so every invoke would hit a ghost (-1 / no-responders).
        await self._cmd_subscription()

        # Subscribe to fleet broadcasts (best-effort; broadcast is opt-in for
        # callers, so failure here should not block command handling).
        try:
            await self._broadcast_subscription()
        except Exception as e:  # pragma: no cover - best effort logging
            self._logger.warning("Broadcast subscription failed: %s", e)

        if self._d2d_mode:
            self._logger.info("D2D mode: skipping registry registration, using presence announcements")
        else:
            # Register in the background so an unavailable registry cannot wedge
            # startup. Wait briefly for it to complete so the common
            # (registry-healthy) path preserves the previous "registered before
            # capability events fire" ordering; if it does not complete in time,
            # continue startup -- the device already serves commands and
            # registration keeps retrying in the background.
            reg_task = self._track_task(asyncio.create_task(self._register(force=True)))
            try:
                await asyncio.wait_for(asyncio.shield(reg_task), timeout=_REGISTER_REQUEST_TIMEOUT)
            except asyncio.TimeoutError:
                self._logger.warning(
                    "Registration still pending after %.0fs; continuing startup "
                    "(device is already serving commands; registration will keep retrying)",
                    _REGISTER_REQUEST_TIMEOUT,
                )

        # Start capability routines if driver supports them (CapabilityDriverMixin)
        # This must happen after registration so events don't fire before device is registered
        if hasattr(self._driver, 'start_capability_routines'):
            await self._driver.start_capability_routines()

        # Start D2D presence announcer and collector if in D2D mode.
        # The collector may already exist if _setup_agentic_driver() created
        # one for the D2DRegistry — reuse it instead of creating a duplicate.
        if self._d2d_mode:
            from device_connect_edge.discovery import PresenceAnnouncer, PresenceCollector
            caps = self._driver.capabilities if self._driver else self.capabilities
            # Ordering contract: create announcer FIRST so the collector's
            # on_new_peer lambda can safely reference self._d2d_announcer
            # (late-binding).  The lambda won't fire until collector.start()
            # is called below, by which point the announcer is fully initialized.
            self._d2d_announcer = PresenceAnnouncer(
                self.messaging,
                device_id=self.device_id,
                tenant=self.tenant,
                capabilities=caps.model_dump() if hasattr(caps, 'model_dump') else caps,
                identity=self.identity,
                status=self.status,
            )
            if self._d2d_collector is None:
                self._d2d_collector = PresenceCollector(
                    self.messaging,
                    tenant=self.tenant,
                    on_new_peer=lambda _pid: self._d2d_announcer.trigger_burst(),
                    device_id=self.device_id,
                )
            else:
                # Collector already exists (from _setup_agentic_driver) —
                # update the callback via the constructor parameter.
                self._d2d_collector._on_new_peer = lambda _pid: self._d2d_announcer.trigger_burst()
            if not self._d2d_collector._started:
                await self._d2d_collector.start()
            await self._d2d_announcer.start()

            # Configure D2D retry in messaging adapter
            if hasattr(self.messaging, 'configure_d2d_retry'):
                self.messaging.configure_d2d_retry(retries=3, delay=0.3)

        # Gate startup on depends_on device types if the driver declares them.
        # Runs after the presence collector is started so announcements are
        # already being received.  Works in both D2D and registry modes.
        if self._driver and getattr(self._driver, 'depends_on', ()):
            depends_timeout = float(os.getenv("DEVICE_CONNECT_DEPENDS_TIMEOUT", "30"))
            for dtype in self._driver.depends_on:
                self._logger.info("Waiting for dependency: device_type=%s (timeout=%.0fs)", dtype, depends_timeout)
                await self._driver.wait_for_device(device_type=dtype, timeout=depends_timeout)
                self._logger.info("Dependency satisfied: device_type=%s", dtype)

        # Track background tasks so we can cancel them on shutdown
        self._background_tasks = [
            asyncio.create_task(self._heartbeat_loop()),
            asyncio.create_task(self._event_dispatch_loop()),
        ]

        try:
            # Store future so stop() can cancel it
            self._run_future = asyncio.get_event_loop().create_future()
            await self._run_future  # Run forever until stop() is called
        except asyncio.CancelledError:
            self._logger.debug("Device run cancelled, cleaning up...")
            raise
        finally:
            # Cancel all background tasks
            for task in self._background_tasks:
                if not task.done():
                    task.cancel()

            # Cancel dynamically-spawned tasks (reconnect registrations, callbacks)
            for task in list(self._spawned_tasks):
                if not task.done():
                    task.cancel()

            # Wait for all tracked tasks to complete cancellation
            all_tasks = list(self._background_tasks) + list(self._spawned_tasks)
            if all_tasks:
                await asyncio.gather(*all_tasks, return_exceptions=True)

            # Announce departure before tearing down D2D presence
            if self._d2d_announcer and self.messaging and not self.messaging.is_closed:
                try:
                    departure_subject = f"device-connect.{self.tenant}.{self.device_id}.presence"
                    departure_payload = json.dumps({
                        "device_id": self.device_id,
                        "tenant": self.tenant,
                        "departing": True,
                        "ts": time.time(),
                    }).encode()
                    await self.messaging.publish(departure_subject, departure_payload)
                except Exception:
                    self._logger.debug("Failed to publish departure announcement", exc_info=True)

            # Stop D2D presence components
            if self._d2d_announcer:
                await self._d2d_announcer.stop()
            if self._d2d_collector:
                await self._d2d_collector.stop()

            # Cleanup driver on shutdown
            if self._driver is not None:
                # Stop device routines (@periodic decorated methods)
                await self._driver._stop_routines()

                # Teardown DeviceDriver subscriptions if applicable
                await self._teardown_agentic_driver()
                await self._driver.disconnect()
                self._logger.info("Driver disconnected")

            # Close messaging connection
            if self.messaging is not None and not self.messaging.is_closed:
                await self.messaging.close()
                self._logger.debug("Messaging connection closed")

            self._shutdown_where_eval_executor()

            if self._stopped is not None:
                self._stopped.set()

    async def stop(self) -> None:
        """Stop the device gracefully.

        Cancels the run() loop and waits for cleanup to complete.
        """
        if self._run_future is not None and not self._run_future.done():
            self._run_future.cancel()
            if self._stopped is not None:
                try:
                    await asyncio.wait_for(self._stopped.wait(), timeout=10.0)
                except asyncio.TimeoutError:
                    self._logger.warning("Device cleanup did not complete within 10s")
                except asyncio.CancelledError:
                    pass

    async def invoke(
        self,
        device_id: str,
        function: str,
        timeout: Optional[float] = None,
        **params: Any
    ) -> Dict[str, Any]:
        """Invoke a function on another device (D2D call).

        Delegates to the driver's invoke_remote() if available (DeviceDriver).

        Args:
            device_id: Target device identifier
            function: Function name to invoke
            timeout: Optional timeout in seconds
            **params: Function parameters

        Returns:
            Response dict with 'result' or 'error'

        Raises:
            RuntimeError: If driver doesn't support remote invocation
        """
        if hasattr(self._driver, 'invoke_remote'):
            return await self._driver.invoke_remote(
                device_id=device_id,
                function_name=function,
                timeout=timeout,
                **params
            )
        raise RuntimeError(
            f"Driver {type(self._driver).__name__} doesn't support D2D invocation. "
            "Use DeviceDriver for D2D capabilities."
        )

    async def _on_driver_event(self, event_name: str, payload: dict) -> None:
        """Callback for events emitted by the driver."""
        await self.enqueue_event(event_name, payload)

    async def _setup_agentic_driver(self) -> None:
        """Set up DeviceDriver with router and registry for D2D capabilities.

        This method configures the driver with the necessary dependencies
        for remote invocation and event subscription capabilities.
        D2D is now built into the base DeviceDriver.
        """
        if self._driver is None:
            return

        # Import DeviceDriver at runtime to avoid circular imports
        try:
            from device_connect_edge.drivers.base import DeviceDriver
        except ImportError:
            return

        if not isinstance(self._driver, DeviceDriver):
            return

        self._logger.info(
            "Setting up DeviceDriver inter-device messaging "
            "(router, registry, @on subscriptions)"
        )

        # Create and set D2D router (inline — no orchestration dependency).
        router = _RemoteInvoker(
            self.messaging,
            tenant=self.tenant,
        )
        self._driver.router = router
        self._logger.debug("D2D router configured for DeviceDriver")

        # Pass device context to driver for capability runtime
        self._driver._device_id = self.device_id
        # Create and set registry (RegistryClient or D2DRegistry)
        if self._d2d_mode:
            from device_connect_edge.discovery import D2DRegistry, PresenceCollector
            # Reuse the collector from run() if available, otherwise create one.
            # Start it early so @on handlers can resolve device types from the
            # peer cache.  run() will skip the redundant start via _started guard.
            collector = getattr(self, '_d2d_collector', None)
            if collector is None:
                collector = PresenceCollector(self.messaging, self.tenant, device_id=self.device_id)
                self._d2d_collector = collector
            self._driver.registry = D2DRegistry(collector)
            if not collector._started:
                await collector.start()
            self._logger.debug("D2DRegistry configured for DeviceDriver (no infrastructure)")
        else:
            from device_connect_edge.registry_client import RegistryClient
            registry = RegistryClient(self.messaging, tenant=self.tenant)
            self._driver.registry = registry
            self._logger.debug("RegistryClient configured for DeviceDriver")

        # Set up event subscriptions
        await self._driver.setup_subscriptions()
        registry_kind = "D2DRegistry" if self._d2d_mode else "RegistryClient"
        self._logger.info(
            "DeviceDriver inter-device messaging ready (registry=%s)",
            registry_kind,
        )

    async def _teardown_agentic_driver(self) -> None:
        """Teardown DeviceDriver subscriptions if applicable."""
        if self._driver is None:
            return

        # Import DeviceDriver at runtime to avoid circular imports
        try:
            from device_connect_edge.drivers.base import DeviceDriver
        except ImportError:
            return

        if not isinstance(self._driver, DeviceDriver):
            return

        self._logger.debug("Tearing down DeviceDriver subscriptions")
        await self._driver.teardown_subscriptions()

    async def _resubscribe_after_reconnect(self) -> None:
        """Re-establish event subscriptions after a messaging reconnect.

        After extended disconnections (e.g. laptop sleep), auto-resubscribe
        may not restore all subscriptions.  This explicitly tears down and
        recreates ``@on`` event subscriptions with exponential backoff.

        Uses ``_subscription_lock`` to prevent concurrent invocations
        from rapid reconnects.
        """
        # Review notes (do not re-litigate without reading these):
        #
        # 1. ``asyncio.Lock`` does NOT have ``acquire_nowait()``. That
        #    was a latent bug in the original implementation — the
        #    method only exists on ``threading.Lock``. At fleet scale
        #    during a reconnect storm it raised ``AttributeError`` on
        #    every reconnect and silently killed @on resubscription.
        #    See commit 1716f8d.
        #
        # 2. The ``locked() then await acquire()`` pattern below looks
        #    like a TOCTOU race but is safe under single-loop asyncio:
        #    ``Lock.locked()`` is synchronous and ``Lock.acquire()``
        #    has a fast path that returns without yielding when the
        #    lock is free. Two concurrent callers cannot both observe
        #    ``locked() is False`` between the check and the take
        #    because there is no event-loop yield in that window.
        #    If you switch to a multi-loop primitive (anyio, trio,
        #    threading) this assumption breaks — use ``wait_for(...,
        #    timeout=0)`` over ``acquire()`` instead.
        if self._subscription_lock.locked():
            self._logger.debug("Subscription re-establishment already in progress, skipping")
            return

        await self._subscription_lock.acquire()
        try:
            delay = 1
            while True:
                try:
                    if not self.messaging.is_connected:
                        await asyncio.sleep(1)
                        continue

                    if self._driver is not None:
                        try:
                            from device_connect_edge.drivers.base import DeviceDriver
                            if isinstance(self._driver, DeviceDriver):
                                self._logger.info("Re-establishing event subscriptions after reconnect")
                                await self._driver.teardown_subscriptions()
                                await self._driver.setup_subscriptions()
                                self._logger.info("Event subscriptions re-established")
                        except ImportError:
                            pass
                    break
                except Exception as e:
                    self._logger.warning(
                        "Subscription re-establishment failed: %s; retrying in %ss", e, delay
                    )
                    await asyncio.sleep(delay)
                    delay = min(delay * 2, 30)
        finally:
            self._subscription_lock.release()

    def _handle_registration_reply(self, data: bytes) -> None:
        """Parse registry response and update local registration metadata."""

        try:
            payload = json.loads(data)
        except json.JSONDecodeError as exc:
            raise RuntimeError("Malformed registration response") from exc

        if "error" in payload:
            error = payload["error"] or {}
            raise RuntimeError(error.get("message", "registration failed"))

        result = payload.get("result")
        if not isinstance(result, dict):
            raise RuntimeError("Missing registration result in response")

        registration_id = result.get("device_registration_id")
        if not registration_id:
            raise RuntimeError("Registry did not return device_registration_id")
        try:
            registration_uuid = uuid.UUID(str(registration_id))
        except ValueError as exc:
            raise RuntimeError("Invalid device_registration_id received") from exc

        self._registration_id = str(registration_uuid)
        self._registration_expires_at = time.time() + self.ttl
        self._logger.info(
            "Device registered: registration_id=%s",
            self._registration_id,
        )

        # Notify registration callbacks
        for cb in list(self._registration_callbacks):
            try:
                self._track_task(asyncio.create_task(cb()))
            except Exception as e:
                self._logger.exception("Registration callback error: %s", e)
