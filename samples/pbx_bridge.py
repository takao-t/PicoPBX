#!/usr/bin/env python3
"""
2台のPico PBXを管理IF (TCP/NDJSON) + UDPリレーで相互接続するブリッジ
- PBX側 tone コマンドによる RBT / BT 制御対応
- subscribe によるイベント絞り込み（送信キュー圧迫防止）
標準ライブラリのみ使用 (Python 3.9+)
"""

import asyncio
import json
import logging
import signal
from dataclasses import dataclass
from typing import Any, Callable, Coroutine, Dict, Optional, Tuple

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("pbx_bridge")

# ==============================================================================
# 環境設定
# ==============================================================================

PBX_CONFIGS = {
    1: {
        "host": "192.168.1.10",
        "mgmt_port": 5050,
        "token": "my-secret-token",     # PBX1の管理IFトークン
    },
    2: {
        "host": "192.168.1.20",
        "mgmt_port": 5050,
        "token": "my-secret-token",     # PBX2の管理IFトークン
    },
}

# 内線とUDPポート・他PBX向け仮想内線番号のマッピング
EXT_TABLE: Dict[Tuple[int, str], Dict[str, Any]] = {
    (1, "201"): {"port": 5011, "remote_vext": "1201"},
    (1, "202"): {"port": 5012, "remote_vext": "1202"},
    (2, "201"): {"port": 5021, "remote_vext": "2201"},
    (2, "202"): {"port": 5022, "remote_vext": "2202"},
}

ORIGINATE_TIMEOUT = 30  # 着信側鳴動タイムアウト(秒)
CMD_TIMEOUT = 5.0       # 管理IFコマンド応答タイムアウト(秒)

# トーン制御オプション
# ※ PBX側で hangup 後に自動で話中音(BUSY)になる場合は False にしてください
PLAY_BT_ON_FAIL = True            # 相手話中・無応答・エラー時に発信側へBTを鳴らす
PLAY_BT_ON_REMOTE_HANGUP = True   # 通話中に相手が切った際、残った側へBTを鳴らす
BT_DURATION_MS = 5000             # BTの再生時間(ms)。0=オンフックまで継続、50..60000=自動終了後にhangup

# 購読するイベント（line_state/dial を省きPBX送信キューの溢れを防ぐ）
SUBSCRIBE_EVENTS = ["stream_open", "stream_close", "call_result", "tone_end"]


# ==============================================================================
# UDP リレー
# ==============================================================================

class RelayProtocol(asyncio.DatagramProtocol):
    def __init__(self, local_port: int, relay: "UDPRelay") -> None:
        self.local_port = local_port
        self.relay = relay

    def datagram_received(self, data: bytes, addr: Tuple[str, int]) -> None:
        self.relay.forward(self.local_port, data, addr)

    def error_received(self, exc: Exception) -> None:
        logger.warning("UDP error on port %d: %s", self.local_port, exc)


class UDPRelay:
    def __init__(self) -> None:
        self.transports: Dict[int, asyncio.DatagramTransport] = {}
        self.routes: Dict[int, Tuple[int, str, int]] = {}
        self._first_packet_logged: set[int] = set()

    async def start(self, ports: list[int], bind_host: str = "0.0.0.0") -> None:
        loop = asyncio.get_running_loop()
        for port in ports:
            transport, _ = await loop.create_datagram_endpoint(
                lambda p=port: RelayProtocol(p, self),
                local_addr=(bind_host, port),
            )
            self.transports[port] = transport
            logger.info("UDP listen started on %s:%d", bind_host, port)

    def add_bridge(self, port_a: int, ip_a: str, port_b: int, ip_b: str) -> None:
        self.routes[port_a] = (port_b, ip_b, port_b)
        self.routes[port_b] = (port_a, ip_a, port_a)
        self._first_packet_logged.discard(port_a)
        self._first_packet_logged.discard(port_b)
        logger.info("UDP bridge OPEN: %s:%d <-> %s:%d", ip_a, port_a, ip_b, port_b)

    def remove_bridge(self, port_a: int, port_b: int) -> None:
        removed_a = self.routes.pop(port_a, None)
        removed_b = self.routes.pop(port_b, None)
        if removed_a or removed_b:
            logger.info("UDP bridge CLOSED: port %d <-> port %d", port_a, port_b)

    def forward(self, rx_port: int, data: bytes, src_addr: Tuple[str, int]) -> None:
        route = self.routes.get(rx_port)
        if not route:
            return
        tx_local_port, dst_ip, dst_port = route
        transport = self.transports.get(tx_local_port)
        if transport:
            if rx_port not in self._first_packet_logged:
                self._first_packet_logged.add(rx_port)
                logger.info(
                    "First UDP packet forwarded: %s:%d -> (port %d) -> %s:%d (%d bytes)",
                    src_addr[0], src_addr[1], tx_local_port, dst_ip, dst_port, len(data),
                )
            transport.sendto(data, (dst_ip, dst_port))

    def close(self) -> None:
        self.routes.clear()
        for transport in self.transports.values():
            transport.close()
        self.transports.clear()


# ==============================================================================
# PBX 管理インタフェース クライアント (TCP / NDJSON)
# ==============================================================================

EventHandler = Callable[[int, Dict[str, Any]], Coroutine[Any, Any, None]]
DisconnectHandler = Callable[[int], Coroutine[Any, Any, None]]


class PBXClient:
    def __init__(
        self,
        pbx_id: int,
        host: str,
        port: int,
        token: str,
        on_event: EventHandler,
        on_disconnect: DisconnectHandler,
    ) -> None:
        self.pbx_id = pbx_id
        self.host = host
        self.port = port
        self.token = token
        self.on_event = on_event
        self.on_disconnect = on_disconnect

        self._reader: Optional[asyncio.StreamReader] = None
        self._writer: Optional[asyncio.StreamWriter] = None
        self._connected = asyncio.Event()
        self._cmd_seq = 0
        self._pending: Dict[int, asyncio.Future] = {}
        self._stop = False
        self._log = logging.getLogger(f"pbx{pbx_id}")

    @property
    def is_ready(self) -> bool:
        return self._connected.is_set()

    async def run_forever(self) -> None:
        while not self._stop:
            was_connected = False
            try:
                await self._connect_and_loop()
                was_connected = True
            except asyncio.CancelledError:
                break
            except Exception as e:
                self._log.error("Connection error: %s", e)
            finally:
                was_ready = self._connected.is_set()
                self._cleanup_connection()
                if was_ready or was_connected:
                    asyncio.create_task(self.on_disconnect(self.pbx_id))

            if not self._stop:
                self._log.info("Reconnecting in 3 seconds...")
                await asyncio.sleep(3.0)

    async def _connect_and_loop(self) -> None:
        self._log.info("Connecting to %s:%d ...", self.host, self.port)
        self._reader, self._writer = await asyncio.open_connection(self.host, self.port)
        self._log.info("TCP connected")

        while not self._stop:
            raw = await self._reader.readline()
            if not raw:
                self._log.warning("EOF received from PBX")
                break

            line = raw.decode("utf-8", errors="replace").strip()
            if not line:
                continue

            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                self._log.warning("Invalid JSON received: %s", line)
                continue

            await self._dispatch(msg)

    async def _dispatch(self, msg: Dict[str, Any]) -> None:
        if "event" in msg:
            ev = msg["event"]
            if ev == "hello":
                self._log.info(
                    "Hello received (version=%s, auth_required=%s)",
                    msg.get("version"), msg.get("auth_required"),
                )
                asyncio.create_task(self._post_hello_setup(bool(msg.get("auth_required"))))
                return

            if ev == "ping":
                await self._send_raw({"cmd": "pong"})
                return

            asyncio.create_task(self.on_event(self.pbx_id, msg))
            return

        req_id = msg.get("id")
        if req_id is not None and req_id in self._pending:
            fut = self._pending.pop(req_id)
            if not fut.done():
                fut.set_result(msg)
        else:
            self._log.debug("Unmatched response: %s", msg)

    async def _post_hello_setup(self, auth_required: bool) -> None:
        try:
            if auth_required:
                res = await self.send_command("auth", token=self.token)
                if not res.get("ok"):
                    self._log.error("Authentication failed: %s", res)
                    return
                self._log.info("Authenticated successfully")

            # 必要イベントのみ購読して送信キュー溢れを防ぐ
            sub = await self.send_command("subscribe", events=SUBSCRIBE_EVENTS)
            if sub.get("ok"):
                self._log.info("Subscribed events: %s", SUBSCRIBE_EVENTS)
            else:
                self._log.warning("Subscribe failed (continuing with all events): %s", sub)

            self._connected.set()
        except Exception as e:
            self._log.error("Post-hello setup error: %s", e)

    async def _send_raw(self, payload: Dict[str, Any]) -> None:
        if not self._writer:
            raise ConnectionError(f"PBX{self.pbx_id} is not connected")
        data = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
        if len(data) > 1024:
            raise ValueError(f"Line too long ({len(data)} bytes)")
        self._writer.write(data)
        await self._writer.drain()

    async def send_command(self, cmd: str, **params: Any) -> Dict[str, Any]:
        self._cmd_seq += 1
        req_id = self._cmd_seq
        payload = {"id": req_id, "cmd": cmd, **params}

        fut = asyncio.get_running_loop().create_future()
        self._pending[req_id] = fut
        try:
            await self._send_raw(payload)
            return await asyncio.wait_for(fut, timeout=CMD_TIMEOUT)
        except Exception:
            self._pending.pop(req_id, None)
            raise

    def _cleanup_connection(self) -> None:
        self._connected.clear()
        for fut in self._pending.values():
            if not fut.done():
                fut.set_exception(ConnectionError("Disconnected"))
        self._pending.clear()
        if self._writer:
            self._writer.close()
            self._writer = None
        self._reader = None

    def stop(self) -> None:
        self._stop = True
        if self._writer:
            self._writer.close()


# ==============================================================================
# 通話ルーティング・トーン制御・セッション管理
# ==============================================================================

@dataclass
class CallSession:
    caller_pbx: int
    caller_ext: str
    caller_port: int
    callee_pbx: int
    callee_ext: str
    callee_vext: str
    callee_port: int
    call_id: Optional[str] = None
    state: str = "RINGING"          # "RINGING" | "CONNECTED" | "BUSY_TONE"
    bt_pbx: Optional[int] = None    # BUSY_TONE 再生中のPBX
    bt_ext: Optional[str] = None    # BUSY_TONE 再生中の内線


class CallBridge:
    def __init__(self, clients: Dict[int, PBXClient], relay: UDPRelay) -> None:
        self.clients = clients
        self.relay = relay
        self.sessions: list[CallSession] = []
        self.port_to_ext: Dict[int, Tuple[int, str]] = {
            info["port"]: key for key, info in EXT_TABLE.items()
        }

    # --- セッション検索ヘルパー ---

    def _find_pending_session(
        self, pbx_id: int, ext: str, vext: Optional[str]
    ) -> Optional[CallSession]:
        for s in self.sessions:
            if (
                s.state == "RINGING"
                and s.callee_pbx == pbx_id
                and s.callee_ext == ext
                and (vext is None or s.callee_vext == vext)
            ):
                return s
        return None

    def _is_ext_in_session(self, pbx_id: int, ext: str) -> bool:
        return any(
            (s.caller_pbx == pbx_id and s.caller_ext == ext)
            or (s.callee_pbx == pbx_id and s.callee_ext == ext)
            for s in self.sessions
        )

    def _find_session_by_port(self, pbx_id: int, port: int) -> Optional[CallSession]:
        for s in self.sessions:
            if (s.caller_pbx == pbx_id and s.caller_port == port) or (
                s.callee_pbx == pbx_id and s.callee_port == port
            ):
                return s
        return None

    def _find_session_by_call_id(self, pbx_id: int, call_id: str) -> Optional[CallSession]:
        for s in self.sessions:
            if s.callee_pbx == pbx_id and s.call_id == call_id:
                return s
        return None

    def _find_bt_session(self, pbx_id: int, ext: str) -> Optional[CallSession]:
        for s in self.sessions:
            if s.state == "BUSY_TONE" and s.bt_pbx == pbx_id and s.bt_ext == ext:
                return s
        return None

    # --- イベントディスパッチ ---

    async def on_event(self, pbx_id: int, msg: Dict[str, Any]) -> None:
        ev = msg.get("event")

        if ev == "stream_open" and msg.get("first"):
            await self._handle_stream_open(pbx_id, msg)
        elif ev == "stream_close" and msg.get("last"):
            await self._handle_stream_close(pbx_id, msg)
        elif ev == "call_result":
            await self._handle_call_result(pbx_id, msg)
        elif ev == "tone_end":
            await self._handle_tone_end(pbx_id, msg)

    async def on_disconnect(self, pbx_id: int) -> None:
        """PBXとのTCP接続が切れた際、関連セッションを清掃する"""
        affected = [
            s for s in list(self.sessions)
            if s.caller_pbx == pbx_id or s.callee_pbx == pbx_id
        ]
        for s in affected:
            logger.warning("Cleaning up session due to PBX%d disconnect", pbx_id)
            self.relay.remove_bridge(s.caller_port, s.callee_port)
            other_pbx = s.callee_pbx if s.caller_pbx == pbx_id else s.caller_pbx
            other_ext = s.callee_ext if s.caller_pbx == pbx_id else s.caller_ext
            if s.state == "CONNECTED" and PLAY_BT_ON_REMOTE_HANGUP:
                await self._enter_busy_tone(s, other_pbx, other_ext)
            else:
                self._remove_session(s)
                await self._safe_hangup(other_pbx, other_ext)

    # --- 各イベントハンドラ ---

    async def _handle_stream_open(self, pbx_id: int, msg: Dict[str, Any]) -> None:
        port = msg.get("port")
        ext = str(msg.get("ext", ""))
        vext = str(msg.get("vext")) if msg.get("vext") is not None else None

        logger.info("PBX%d stream_open: ext=%s vext=%s port=%s", pbx_id, ext, vext, port)

        # 1. 着信側(originate先)が応答してストリームを開いたケース
        pending = self._find_pending_session(pbx_id, ext, vext)
        if pending:
            if port != pending.callee_port:
                logger.warning(
                    "Port mismatch on PBX%d vext=%s: expected=%d, actual=%s "
                    "(check PBX VEXT config)",
                    pbx_id, vext, pending.callee_port, port,
                )
                pending.callee_port = port

            # 発信側のRBTを停止して双方向UDPリレーを開始
            await self._safe_tone(pending.caller_pbx, pending.caller_ext, "stop")

            pending.state = "CONNECTED"
            ip_caller = PBX_CONFIGS[pending.caller_pbx]["host"]
            ip_callee = PBX_CONFIGS[pending.callee_pbx]["host"]
            self.relay.add_bridge(
                pending.caller_port, ip_caller,
                pending.callee_port, ip_callee,
            )
            logger.info(
                "Call CONNECTED: PBX%d:%s <-> PBX%d:%s",
                pending.caller_pbx, pending.caller_ext,
                pending.callee_pbx, pending.callee_ext,
            )
            return

        # 2. すでにセッション参加中の内線からのイベントは無視（折り返し発信防止）
        if self._is_ext_in_session(pbx_id, ext):
            logger.warning(
                "Ignoring stream_open for active ext: PBX%d:%s (vext=%s port=%s)",
                pbx_id, ext, vext, port,
            )
            return

        # 3. 新規発信ケース
        target = self.port_to_ext.get(port)
        caller_info = EXT_TABLE.get((pbx_id, ext))
        if not target or not caller_info:
            logger.warning("No routing entry for PBX%d ext=%s port=%s", pbx_id, ext, port)
            return

        callee_pbx, callee_ext = target
        if callee_pbx == pbx_id:
            logger.warning("Target PBX is same as caller PBX (%d), ignoring", pbx_id)
            return

        callee_target_vext = caller_info["remote_vext"]
        callee_port = caller_info["port"]

        session = CallSession(
            caller_pbx=pbx_id,
            caller_ext=ext,
            caller_port=port,
            callee_pbx=callee_pbx,
            callee_ext=callee_ext,
            callee_vext=callee_target_vext,
            callee_port=callee_port,
        )
        self.sessions.append(session)

        logger.info(
            "New call: PBX%d:%s -> PBX%d:%s (originate from=%s to=%s)",
            pbx_id, ext, callee_pbx, callee_ext, callee_ext, callee_target_vext,
        )

        # 相手側PBXが未接続なら即失敗扱い
        if not self.clients[callee_pbx].is_ready:
            logger.warning("PBX%d is not connected; cannot originate", callee_pbx)
            await self._finish_or_play_bt(session, pbx_id, ext, PLAY_BT_ON_FAIL)
            return

        # 相手側PBXへ代理発信 (originate)
        try:
            res = await self.clients[callee_pbx].send_command(
                "originate",
                **{
                    "from": callee_ext,
                    "to": callee_target_vext,
                    "timeout": ORIGINATE_TIMEOUT,
                },
            )
            if res.get("ok"):
                session.call_id = res.get("call_id")
                logger.info("Originate accepted on PBX%d (call_id=%s)", callee_pbx, session.call_id)
                # 着信側の鳴動が始まったので、発信側へ呼出音(RBT)を送出
                if session in self.sessions and session.state == "RINGING":
                    await self._safe_tone(pbx_id, ext, "rbt", duration_ms=0)
            else:
                logger.warning("Originate rejected on PBX%d: %s", callee_pbx, res)
                await self._finish_or_play_bt(session, pbx_id, ext, PLAY_BT_ON_FAIL)
        except Exception as e:
            logger.error("Originate failed on PBX%d: %s", callee_pbx, e)
            await self._finish_or_play_bt(session, pbx_id, ext, PLAY_BT_ON_FAIL)

    async def _handle_call_result(self, pbx_id: int, msg: Dict[str, Any]) -> None:
        call_id = msg.get("call_id")
        result = msg.get("result")
        logger.info("PBX%d call_result: call_id=%s result=%s", pbx_id, call_id, result)

        if not call_id or result == "answered":
            return

        # no_answer / cancelled の場合は発信側をBTまたは切断へ遷移
        session = self._find_session_by_call_id(pbx_id, call_id)
        if session and session.state == "RINGING":
            await self._finish_or_play_bt(
                session, session.caller_pbx, session.caller_ext, PLAY_BT_ON_FAIL
            )

    async def _handle_stream_close(self, pbx_id: int, msg: Dict[str, Any]) -> None:
        port = msg.get("port")
        logger.info("PBX%d stream_close: port=%s", pbx_id, port)

        session = self._find_session_by_port(pbx_id, port)
        if not session:
            return

        # BT再生中にオンフックされた場合はセッション削除のみ
        if session.state == "BUSY_TONE":
            if session.bt_pbx == pbx_id:
                self._remove_session(session)
            return

        self.relay.remove_bridge(session.caller_port, session.callee_port)
        is_caller_closed = (session.caller_pbx == pbx_id and session.caller_port == port)

        if session.state == "RINGING":
            # 呼出中に発信側が切った → 着信側の鳴動をキャンセル
            self._remove_session(session)
            if is_caller_closed:
                await self._safe_hangup(session.callee_pbx, session.callee_ext)
            return

        # CONNECTED 中に片側が切断 → 残った側へBTまたは即hangup
        other_pbx = session.callee_pbx if is_caller_closed else session.caller_pbx
        other_ext = session.callee_ext if is_caller_closed else session.caller_ext
        await self._finish_or_play_bt(session, other_pbx, other_ext, PLAY_BT_ON_REMOTE_HANGUP)

    async def _handle_tone_end(self, pbx_id: int, msg: Dict[str, Any]) -> None:
        ext = str(msg.get("ext", ""))
        tone = msg.get("tone")
        reason = msg.get("reason")
        logger.info("PBX%d tone_end: ext=%s tone=%s reason=%s", pbx_id, ext, tone, reason)

        # 時間指定BTが完了したら回線を強制切断してセッション終了
        if tone == "bt" and reason == "completed":
            session = self._find_bt_session(pbx_id, ext)
            if session:
                self._remove_session(session)
                await self._safe_hangup(pbx_id, ext)

    # --- 終了・トーン・コマンド送信ヘルパー ---

    async def _finish_or_play_bt(
        self, session: CallSession, target_pbx: int, target_ext: str, play_bt: bool
    ) -> None:
        if play_bt:
            await self._enter_busy_tone(session, target_pbx, target_ext)
        else:
            self._remove_session(session)
            await self._safe_hangup(target_pbx, target_ext)

    async def _enter_busy_tone(
        self, session: CallSession, target_pbx: int, target_ext: str
    ) -> None:
        session.state = "BUSY_TONE"
        session.bt_pbx = target_pbx
        session.bt_ext = target_ext
        ok = await self._safe_tone(target_pbx, target_ext, "bt", duration_ms=BT_DURATION_MS)
        if not ok:
            # すでにオンフック等でトーン送出失敗した場合はそのまま解放
            self._remove_session(session)
            await self._safe_hangup(target_pbx, target_ext)

    def _remove_session(self, session: CallSession) -> None:
        if session in self.sessions:
            self.sessions.remove(session)
        self.relay.remove_bridge(session.caller_port, session.callee_port)

    async def _safe_tone(
        self, pbx_id: int, ext: str, tone: str, duration_ms: int = 0
    ) -> bool:
        if not self.clients[pbx_id].is_ready:
            return False
        try:
            params: Dict[str, Any] = {"ext": ext, "tone": tone}
            if tone not in ("stop", "off", "none", ""):
                params["duration_ms"] = duration_ms
            res = await self.clients[pbx_id].send_command("tone", **params)
            ok = bool(res.get("ok"))
            logger.info("Tone '%s' sent to PBX%d ext=%s -> %s", tone, pbx_id, ext, ok)
            return ok
        except Exception as e:
            logger.warning("Tone '%s' failed for PBX%d ext=%s: %s", tone, pbx_id, ext, e)
            return False

    async def _safe_hangup(self, pbx_id: int, ext: str) -> None:
        if not self.clients[pbx_id].is_ready:
            return
        try:
            res = await self.clients[pbx_id].send_command("hangup", ext=ext)
            logger.info("Hangup sent to PBX%d ext=%s -> %s", pbx_id, ext, res.get("ok"))
        except Exception as e:
            logger.warning("Hangup failed for PBX%d ext=%s: %s", pbx_id, ext, e)


# ==============================================================================
# エントリポイント
# ==============================================================================

async def main() -> None:
    relay = UDPRelay()
    ports = sorted({info["port"] for info in EXT_TABLE.values()})
    await relay.start(ports)

    clients: Dict[int, PBXClient] = {}
    bridge = CallBridge(clients, relay)

    for pbx_id, cfg in PBX_CONFIGS.items():
        clients[pbx_id] = PBXClient(
            pbx_id=pbx_id,
            host=cfg["host"],
            port=cfg["mgmt_port"],
            token=cfg["token"],
            on_event=bridge.on_event,
            on_disconnect=bridge.on_disconnect,
        )

    tasks = [asyncio.create_task(c.run_forever()) for c in clients.values()]

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop_event.set)

    await stop_event.wait()
    logger.info("Shutting down...")
    for c in clients.values():
        c.stop()
    for t in tasks:
        t.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    relay.close()


if __name__ == "__main__":
    asyncio.run(main())
