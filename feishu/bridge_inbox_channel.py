"""Small lark-channel adapter: disk commit before WS ACK, deterministic cold-boot identity."""
from __future__ import annotations

import asyncio
from concurrent.futures import TimeoutError as FutureTimeoutError
import inspect
import json
import os
from pathlib import Path
import re
import socket
import ssl
import threading
import time
from types import SimpleNamespace
from urllib.parse import urlparse

from bridge_injection import atomic_write_json
from lark_channel import FeishuChannel
from lark_channel.channel.bot_identity import BotIdentity, fetch_bot_identity
from lark_channel.channel.normalize.mentions import extract_mentions, parse_at_tags, text_has_mention_all
from lark_channel.channel.normalize.registry import parse_message_content
from lark_channel.channel.safety.policy_gate import PolicyGate
from lark_channel.channel.types import PostContent
from lark_channel.core.json import JSON
from lark_channel.core.log import logger

IDENTITY_CACHE_SCHEMA = "bridge-bot-identity-v1"
OPEN_ID_RE = re.compile(r"^ou_[A-Za-z0-9_-]+$")
COLD_BOOT_RETRY_DELAYS = (0.5, 1.0, 2.0, 3.0, 5.0)
IDENTITY_FETCH_TIMEOUT_SEC = 10.0
WARM_REFRESH_DELAY_SEC = 5.0
ENDPOINT_PROBE_TIMEOUT_SEC = 3.0
INITIAL_WS_RECONNECT_NONCE_SEC = 2
INITIAL_WS_RECONNECT_INTERVAL_SEC = 5

_SSL_CAFILE_LOCK = threading.Lock()
_SSL_CAFILE_CACHE: dict[tuple[str, int, int], str] = {}
_SSL_ORIGINAL_LOAD = ssl.SSLContext.load_verify_locations


def install_fast_ssl_cafile_loader() -> bool:
    current = ssl.SSLContext.load_verify_locations
    if getattr(current, "_link16_fast_cafile", False):
        return False

    def _fast_load_verify_locations(self, cafile=None, capath=None, cadata=None):
        if cafile is not None and capath is None and cadata is None:
            try:
                raw_path = os.fspath(cafile)
                st = os.stat(raw_path)
                key = (raw_path, st.st_mtime_ns, st.st_size)
                with _SSL_CAFILE_LOCK:
                    pem = _SSL_CAFILE_CACHE.get(key)
                if pem is None:
                    text = Path(raw_path).read_text(encoding="ascii")
                    if "-----BEGIN CERTIFICATE-----" not in text:
                        raise ValueError("not a PEM certificate bundle")
                    with _SSL_CAFILE_LOCK:
                        if len(_SSL_CAFILE_CACHE) >= 32:
                            _SSL_CAFILE_CACHE.clear()
                        _SSL_CAFILE_CACHE[key] = text
                    pem = text
                return _SSL_ORIGINAL_LOAD(self, cadata=pem)
            except (OSError, UnicodeDecodeError, ValueError, TypeError, ssl.SSLError):
                pass
        return _SSL_ORIGINAL_LOAD(self, cafile=cafile, capath=capath, cadata=cadata)

    _fast_load_verify_locations._link16_fast_cafile = True
    ssl.SSLContext.load_verify_locations = _fast_load_verify_locations
    return True


def identity_cache_path(state_dir, bot_name: str) -> Path:
    return Path(state_dir) / f"bridge-bot-identity-{bot_name}.json"


def _valid_open_id(value) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    return text if OPEN_ID_RE.fullmatch(text) else None


def load_cached_bot_identity(path, app_id: str) -> BotIdentity | None:
    if not path or not app_id:
        return None
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    if not isinstance(raw, dict):
        return None
    if raw.get("schema") != IDENTITY_CACHE_SCHEMA:
        return None
    if str(raw.get("app_id") or "").strip() != str(app_id).strip():
        return None
    open_id = _valid_open_id(raw.get("open_id"))
    if not open_id:
        return None
    user_id = raw.get("user_id")
    if user_id is not None and not isinstance(user_id, str):
        user_id = None
    name = raw.get("name")
    if not isinstance(name, str):
        name = ""
    return BotIdentity(open_id=open_id, user_id=user_id, name=name, app_id=str(app_id).strip())


def save_cached_bot_identity(path, bot_name: str | None, app_id: str, identity: BotIdentity) -> bool:
    if not path or not app_id or identity is None:
        return False
    open_id = _valid_open_id(getattr(identity, "open_id", None))
    if not open_id:
        return False
    expected_app = str(app_id).strip()
    ident_app = str(getattr(identity, "app_id", None) or "").strip()
    if ident_app and ident_app != expected_app:
        return False
    record = {
        "schema": IDENTITY_CACHE_SCHEMA,
        "bot": str(bot_name or ""),
        "app_id": expected_app,
        "open_id": open_id,
        "user_id": getattr(identity, "user_id", None),
        "name": str(getattr(identity, "name", None) or ""),
        "updated_at": time.time(),
    }
    try:
        atomic_write_json(Path(path), record)
        return True
    except OSError as exc:
        logger.warning("DurableFeishuChannel: failed to persist bot identity cache %s: %s", path, exc)
        return False


def probe_feishu_endpoint(domain: str = "https://open.feishu.cn", *, timeout: float = ENDPOINT_PROBE_TIMEOUT_SEC) -> bool:
    parsed = urlparse(domain or "https://open.feishu.cn")
    scheme = (parsed.scheme or "https").lower()
    host = parsed.hostname or "open.feishu.cn"
    port = parsed.port or (443 if scheme == "https" else 80)
    try:
        with socket.create_connection((host, port), timeout=timeout) as sock:
            if scheme == "https":
                ctx = ssl.create_default_context()
                with ctx.wrap_socket(sock, server_hostname=host) as tls_sock:
                    tls_sock.settimeout(timeout)
            return True
    except (OSError, ssl.SSLError, ValueError):
        return False


class DurableFeishuChannel(FeishuChannel):
    def __init__(
        self,
        *,
        inbox,
        allow_dm,
        bot_name: str | None = None,
        identity_cache_path=None,
        endpoint_probe=None,
        retry_delays: tuple[float, ...] = COLD_BOOT_RETRY_DELAYS,
        identity_fetch_timeout: float = IDENTITY_FETCH_TIMEOUT_SEC,
        warm_refresh_delay: float = WARM_REFRESH_DELAY_SEC,
        on_status=None,
        **kwargs,
    ):
        self.inbox, self.allow_dm = inbox, allow_dm
        self.inbox_loop = self.inbox_wake = None
        self._bot_name = bot_name
        self._identity_cache_path = Path(identity_cache_path) if identity_cache_path else None
        self._endpoint_probe = endpoint_probe
        self._retry_delays = tuple(retry_delays) if retry_delays else COLD_BOOT_RETRY_DELAYS
        self._identity_fetch_timeout = float(identity_fetch_timeout)
        self._warm_refresh_delay = float(warm_refresh_delay)
        self._on_status = on_status
        self._persisted_identity_sig = None
        self._identity_seeded_from_cache = False
        super().__init__(**kwargs)
        if not callable(getattr(self._pipeline, "normalize", None)):
            raise RuntimeError("lark-channel lacks the required normalize API")
        if "data" not in inspect.signature(FeishuChannel._on_p2_im_message_receive_v1).parameters:
            raise RuntimeError("lark-channel receive callback contract changed")
        self._seed_cached_identity()

    def _emit_status(self, message: str) -> None:
        if callable(self._on_status):
            try:
                self._on_status(message)
            except Exception:  # noqa: BLE001
                pass

    @staticmethod
    def _identity_sig(identity: BotIdentity | None, app_id: str) -> tuple | None:
        if identity is None:
            return None
        return (
            str(app_id or "").strip(),
            str(getattr(identity, "open_id", "") or "").strip(),
            getattr(identity, "user_id", None),
            str(getattr(identity, "name", "") or ""),
        )

    def _seed_cached_identity(self) -> None:
        if not self._identity_cache_path:
            return
        cached = load_cached_bot_identity(self._identity_cache_path, self._config.app_id)
        if cached is None:
            return
        self._persisted_identity_sig = self._identity_sig(cached, self._config.app_id)
        self._identity_seeded_from_cache = True
        super()._store_bot_identity(cached)

    def _store_bot_identity(self, identity: BotIdentity | None) -> None:
        if identity is None and self.bot_identity is not None:
            return
        if identity is not None and not _valid_open_id(getattr(identity, "open_id", None)):
            return
        super()._store_bot_identity(identity)
        if identity is not None and self._identity_cache_path:
            sig = self._identity_sig(identity, self._config.app_id)
            if sig != self._persisted_identity_sig:
                if save_cached_bot_identity(
                    self._identity_cache_path, self._bot_name, self._config.app_id, identity
                ):
                    self._persisted_identity_sig = sig

    def _stopping(self) -> bool:
        return bool(self._shutdown.is_set() or self._stop_requested)

    def _wait_interruptible(self, seconds: float) -> bool:
        if self._stopping():
            return False
        if seconds <= 0:
            return not self._stopping()
        self._shutdown.wait(seconds)
        return not self._stopping()

    def _probe_endpoint(self) -> bool:
        if callable(self._endpoint_probe):
            try:
                return bool(self._endpoint_probe())
            except Exception:  # noqa: BLE001
                return False
        return probe_feishu_endpoint(self._config.domain)

    def _wait_endpoint_ready(self) -> bool:
        attempt = 0
        warned = False
        while not self._stopping():
            if self._probe_endpoint():
                if warned:
                    self._emit_status("✅ 飞书端点已可达，立即建立长连接")
                return True
            if not warned:
                self._emit_status("⏳ 启动预检：飞书端点暂不可达，快速等待网络就绪…")
                warned = True
            delay = self._retry_delays[min(attempt, len(self._retry_delays) - 1)]
            attempt += 1
            if not self._wait_interruptible(delay):
                return False
        return False

    async def _refresh_cached_bot_identity(self) -> None:
        if self._warm_refresh_delay > 0:
            await asyncio.sleep(self._warm_refresh_delay)
        if self._stopping():
            return
        try:
            identity = await fetch_bot_identity(self._client.config)
        except Exception as exc:  # noqa: BLE001
            logger.debug("DurableFeishuChannel: background identity refresh failed: %s", exc)
            return
        if identity is not None and _valid_open_id(getattr(identity, "open_id", None)):
            self._store_bot_identity(identity)
            logger.info(
                "DurableFeishuChannel: cached bot identity verified — open_id=%s name=%s",
                identity.open_id,
                identity.name,
            )

    def _fetch_bot_identity_sync(self) -> None:
        if self._bg_loop is None:
            raise RuntimeError("FeishuChannel: background loop is not running")
        if self.bot_identity is not None:
            logger.info(
                "DurableFeishuChannel: warm-started bot identity from cache — open_id=%s",
                self.bot_identity.open_id,
            )
            if not self._wait_endpoint_ready():
                return
            self.schedule(self._refresh_cached_bot_identity())
            return
        attempt = 0
        warned = False
        inflight = None
        while not self._stopping():
            if not self._wait_endpoint_ready():
                return
            if inflight is None:
                inflight = self.schedule(fetch_bot_identity(self._client.config))
            identity = None
            err = None
            deadline = time.monotonic() + self._identity_fetch_timeout
            while not self._stopping():
                remaining = deadline - time.monotonic()
                if remaining <= 0 and not inflight.done():
                    err = TimeoutError("bot identity fetch timed out")
                    break
                try:
                    wait_sec = 0.0 if inflight.done() else min(0.25, max(0.0, remaining))
                    identity = inflight.result(timeout=wait_sec)
                    break
                except FutureTimeoutError as exc:
                    if not inflight.done():
                        continue
                    err = exc
                    break
                except Exception as exc:  # noqa: BLE001
                    err = exc
                    break
            if self._stopping():
                if inflight is not None and not inflight.done():
                    try:
                        inflight.cancel()
                    except Exception:  # noqa: BLE001
                        pass
                return
            if inflight is not None and inflight.done():
                if identity is None and (err is None or isinstance(err, TimeoutError)):
                    try:
                        identity = inflight.result(timeout=0.0)
                        err = None
                    except Exception as exc:  # noqa: BLE001
                        err = exc
                inflight = None
            if identity is not None and _valid_open_id(getattr(identity, "open_id", None)):
                self._store_bot_identity(identity)
                logger.info(
                    "FeishuChannel: bot identity resolved — open_id=%s name=%s",
                    identity.open_id,
                    identity.name,
                )
                return
            if not warned:
                detail = f"{type(err).__name__}: {err}" if err else "empty response"
                logger.warning(
                    "DurableFeishuChannel: waiting for bot identity before opening WS (%s)",
                    detail,
                )
                self._emit_status(f"⏳ 等待获取机器人身份后再建立长连接（{detail[:100]}）")
                warned = True
            delay = self._retry_delays[min(attempt, len(self._retry_delays) - 1)]
            attempt += 1
            if not self._wait_interruptible(delay):
                if inflight is not None and not inflight.done():
                    try:
                        inflight.cancel()
                    except Exception:  # noqa: BLE001
                        pass
                return

    def _start_keepalive_watchdog(self) -> None:
        super()._start_keepalive_watchdog()
        ws = self._ws_client
        if ws is not None and getattr(ws, "_conn", None) is None:
            cur_nonce = getattr(ws, "_reconnect_nonce", None)
            if isinstance(cur_nonce, (int, float)) and cur_nonce > INITIAL_WS_RECONNECT_NONCE_SEC:
                ws._reconnect_nonce = INITIAL_WS_RECONNECT_NONCE_SEC
            cur_interval = getattr(ws, "_reconnect_interval", None)
            if isinstance(cur_interval, (int, float)) and cur_interval > INITIAL_WS_RECONNECT_INTERVAL_SEC:
                ws._reconnect_interval = INITIAL_WS_RECONNECT_INTERVAL_SEC

    def bind_inbox(self, wake):
        self.inbox_loop, self.inbox_wake = asyncio.get_running_loop(), wake

    def _on_p2_im_message_receive_v1(self, data):
        raw = data if isinstance(data, dict) else json.loads(JSON.marshal(data))
        event = raw.get("event") or {}
        message, sender = event.get("message"), event.get("sender") or {}
        if not isinstance(message, dict):
            raise ValueError("Feishu receive event is missing message")
        if not self.admit(message, sender):
            return
        self.inbox.receive(dict(event_id=(raw.get("header") or {}).get("event_id"),
                                message=message, sender=sender))
        if self.inbox_loop and not self.inbox_loop.is_closed():
            self.inbox_loop.call_soon_threadsafe(self.inbox_wake.set)

    def admit(self, message, sender):
        identity = self.bot_identity
        if identity is None:
            raise RuntimeError("bot identity is not ready; inbound event was not acknowledged")
        sender_ids = sender.get("sender_id") or {}
        sender_id = sender_ids.get("open_id") or ""
        if not sender_id or sender_id == identity.open_id:
            return False
        chat_type = message.get("chat_type")
        if chat_type in ("public", "group", "topic"):
            chat_type = "group"
        elif chat_type in ("private", "p2p"):
            chat_type = "p2p"
        else:
            raise ValueError(f"unsupported inbound chat_type: {chat_type}")
        extraction = extract_mentions(message.get("mentions") or [])
        mentions = list(extraction.mention_list)
        content = parse_message_content(message.get("message_type"), message.get("content"))
        body = getattr(content, "text", "") or ""
        all_mentioned = extraction.mentioned_all or text_has_mention_all(body)
        if isinstance(content, PostContent):
            extra, at_all, _ = parse_at_tags(body)
            mentions.extend(extra)
            all_mentioned = all_mentioned or at_all
        if chat_type == "group" and not any(m.open_id == identity.open_id for m in mentions):
            return False
        policy = PolicyGate(self._config.policy)
        policy.set_bot_open_id(identity.open_id)
        msg = SimpleNamespace(sender=SimpleNamespace(**{
            k: sender_ids.get(k) for k in ("open_id", "user_id", "union_id")}),
            conversation=SimpleNamespace(chat_type=chat_type, chat_id=message.get("chat_id")),
            mentions=mentions, mentioned_all=all_mentioned)
        if not policy.evaluate(msg).allowed:
            return False
        return chat_type == "group" or self.allow_dm(sender_id)

    async def dispatch_saved(self, payload, received, handler):
        if self.bot_identity is None:
            if await self.resolve_bot_identity() is None:
                raise RuntimeError("bot identity not ready; saved input remains queued")
        msg = await self._pipeline.normalize(message_event=payload["message"],
                                             sender=payload["sender"], event_id=payload.get("event_id"))
        if msg is None:
            raise RuntimeError("saved message could not be normalized; pending record retained")
        msg.link16_received = received
        msg.link16_sender_type = payload["sender"].get("sender_type")
        await handler(msg)
