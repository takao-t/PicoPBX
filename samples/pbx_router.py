#!/usr/bin/env python3
"""
Pico 2W Analog PBX ネットワーク連動ルータ (pbx_router.py)
TCID (Talking CID: 音声読み上げ発信者番号通知) 対応版

動作環境: Linux 上の標準 CPython 3.8+ (追加パッケージ不要 / 標準ライブラリのみ)
"""

import json
import queue
import select
import signal
import socket
import sys
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Set, Tuple


# =============================================================================
# 設定セクション (環境に合わせて編集してください)
# =============================================================================

# 接続対象 PBX リスト (2台以上・3台以上にも対応)
#   name     : ログ表示用の識別名 (ユニーク)
#   host     : PBX の IP アドレス
#   port     : 管理 I/F TCP ポート
#   token    : 管理 I/F 認証トークン (未設定の場合は "")
#   local_ip : このルータが PBX に通知する自身の IP (None または "" で自動検出)
PBX_CONFIGS: List[Dict[str, Any]] = [
    {
        "name": "PBX1",
        "host": "192.168.1.101",
        "port": 5050,
        "token": "secret_token_pbx1",
        "local_ip": None,
    },
    {
        "name": "PBX2",
        "host": "192.168.1.102",
        "port": 5050,
        "token": "secret_token_pbx2",
        "local_ip": None,
    },
    # 3台目以降を追加する場合は以下のように追記:
    # {
    #     "name": "PBX3",
    #     "host": "192.168.1.103",
    #     "port": 5050,
    #     "token": "secret_token_pbx3",
    #     "local_ip": None,
    # },
]

# TCID (Talking CID: 音声読み上げ発信者番号通知) 設定
TCID = True
TCIDDELAY = 1.0  # 着信側が受話器を上げてから TCID 再生開始までの遅延時間 (秒)

# UDP リレー用ポート自動採番範囲 (1024..65535 の範囲内で指定)
# 1通話につき 2 ポート (発信側 PBX 用 + 着信側 PBX 用) を消費します
UDP_PORT_MIN = 20000
UDP_PORT_MAX = 20099

# 着信側内線の呼出タイムアウト (秒, 1..120)
RING_TIMEOUT_SEC = 20

# PBX 切断時の再接続試行間隔 (秒)
RECONNECT_INTERVAL_SEC = 5.0

# 定期的な stat 同期の実行間隔 (秒, 0 で無効 / 内線設定変更の追従用)
STAT_REFRESH_INTERVAL_SEC = 60.0

# デバッグ用: 全 NDJSON 送受信ログを表示する場合は True
VERBOSE = False


# =============================================================================
# ユーティリティ
# =============================================================================

def ts() -> str:
    return time.strftime("%H:%M:%S")


def log(msg: str) -> None:
    print(f"[{ts()}] {msg}", flush=True)


def detect_local_ip(target_host: str) -> str:
    """対象 PBX への経路に使われるローカル IPv4 アドレスを自動推定する"""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect((target_host, 9))
        return s.getsockname()[0]
    finally:
        s.close()


def format_duplex_spec(rx_port: int, tx_host: str, tx_port: Optional[int] = None) -> str:
    if tx_port is None or tx_port == rx_port:
        return f"DUPLEX:{rx_port}:{tx_host}"
    return f"DUPLEX:{rx_port}:{tx_host}:{tx_port}"


def parse_vext_port(file_spec: Any) -> Optional[int]:
    """VEXT 設定文字列から STREAM / DUPLEX の予約 UDP ポート番号を抽出する"""
    if not isinstance(file_spec, str):
        return None
    s = file_spec.strip()
    u = s.upper()
    if u == "STREAM":
        return 5000
    if u.startswith("STREAM:"):
        try:
            return int(s[7:].strip())
        except ValueError:
            return None
    if u.startswith("DUPLEX:"):
        parts = s[7:].strip().split(":")
        if len(parts) in (2, 3):
            try:
                return int(parts[0].strip())
            except ValueError:
                return None
    return None


# =============================================================================
# UDP ポート自動採番マネージャ
# =============================================================================

class PortAllocator:
    """指定範囲から未使用かつ bind 可能な UDP ポートを自動採番する"""

    def __init__(self, port_min: int, port_max: int):
        if port_min < 1024 or port_max > 65535 or port_min >= port_max:
            raise ValueError(f"Invalid UDP port range: {port_min}..{port_max}")
        self.port_min = port_min
        self.port_max = port_max
        self._cursor = port_min
        self._in_use: Set[int] = set()
        self._lock = threading.Lock()

    def allocate(self, avoid_ports: Optional[Set[int]] = None) -> Tuple[int, socket.socket]:
        avoid = avoid_ports or set()
        span = self.port_max - self.port_min + 1
        with self._lock:
            for _ in range(span):
                port = self._cursor
                self._cursor += 1
                if self._cursor > self.port_max:
                    self._cursor = self.port_min
                if port in self._in_use or port in avoid:
                    continue
                sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                try:
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                    sock.bind(("0.0.0.0", port))
                    sock.setblocking(False)
                    self._in_use.add(port)
                    return port, sock
                except OSError:
                    try:
                        sock.close()
                    except OSError:
                        pass
        raise RuntimeError(f"No free UDP port available in range {self.port_min}..{self.port_max}")

    def release(self, port: int, sock: Optional[socket.socket] = None) -> None:
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
        with self._lock:
            self._in_use.discard(port)


# =============================================================================
# UDP 音声リレーマネージャ (select.select ベース単一スレッド)
# =============================================================================

@dataclass
class UdpRelayPair:
    session_id: str
    sock_a: socket.socket
    addr_a: Tuple[str, int]  # 発信側 PBX の (host, rx_port)
    sock_b: socket.socket
    addr_b: Tuple[str, int]  # 着信側 PBX の (host, rx_port)
    active: bool = False     # False の間 (呼出中 / TCID 再生中) は受信パケットを読み捨てる
    a_to_b_pkts: int = 0
    b_to_a_pkts: int = 0


class UdpRelayManager:
    """全アクティブ通話の UDP 双方向リレーを単一スレッドで処理する"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._pairs: Dict[str, UdpRelayPair] = {}
        self._stop_ev = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_ev.clear()
        self._thread = threading.Thread(target=self._loop, name="udp-relay", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_ev.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        self._thread = None

    def add_pair(self, pair: UdpRelayPair) -> None:
        with self._lock:
            self._pairs[pair.session_id] = pair

    def set_active(self, session_id: str, active: bool) -> None:
        with self._lock:
            pair = self._pairs.get(session_id)
            if pair is not None:
                pair.active = active

    def remove_pair(self, session_id: str) -> Optional[UdpRelayPair]:
        with self._lock:
            return self._pairs.pop(session_id, None)

    def _loop(self) -> None:
        while not self._stop_ev.is_set():
            with self._lock:
                pairs = list(self._pairs.values())

            if not pairs:
                time.sleep(0.01)
                continue

            sock_map: Dict[socket.socket, Tuple[UdpRelayPair, bool]] = {}
            rlist_in: List[socket.socket] = []
            for p in pairs:
                if p.sock_a.fileno() >= 0:
                    sock_map[p.sock_a] = (p, True)   # True: A -> B
                    rlist_in.append(p.sock_a)
                if p.sock_b.fileno() >= 0:
                    sock_map[p.sock_b] = (p, False)  # False: B -> A
                    rlist_in.append(p.sock_b)

            if not rlist_in:
                time.sleep(0.01)
                continue

            try:
                readable, _, _ = select.select(rlist_in, [], [], 0.02)
            except (OSError, ValueError):
                continue

            for sock in readable:
                entry = sock_map.get(sock)
                if entry is None:
                    continue
                pair, is_from_a = entry
                while True:
                    try:
                        data, _src = sock.recvfrom(2048)
                    except BlockingIOError:
                        break
                    except OSError:
                        break
                    if not data:
                        break
                    if not pair.active:
                        # 呼出中・TCID 再生中はソケットバッファを溜めないよう読み捨てる
                        continue
                    try:
                        if is_from_a:
                            pair.sock_b.sendto(data, pair.addr_b)
                            pair.a_to_b_pkts += 1
                        else:
                            pair.sock_a.sendto(data, pair.addr_a)
                            pair.b_to_a_pkts += 1
                    except OSError:
                        pass


# =============================================================================
# PBX 管理 I/F クライアント (自動再接続・Keepalive 対応)
# =============================================================================

class PbxClient:
    """1台の Pico 2W PBX に対する管理 I/F (TCP NDJSON) クライアント"""

    def __init__(
        self,
        name: str,
        host: str,
        port: int,
        token: str,
        local_ip: Optional[str],
        on_event: Callable[[str, Dict[str, Any]], None],
        on_connected: Callable[[str], None],
        on_disconnected: Callable[[str], None],
        verbose: bool = False,
    ):
        self.name = name
        self.host = host
        self.port = port
        self.token = token
        self._configured_local_ip = local_ip or ""
        self.local_ip: str = local_ip or ""
        self._on_event = on_event
        self._on_connected = on_connected
        self._on_disconnected = on_disconnected
        self.verbose = verbose

        self._sock: Optional[socket.socket] = None
        self._stop_ev = threading.Event()
        self._connected_ev = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._tx_lock = threading.Lock()
        self._req_lock = threading.Lock()
        self._req_seq = 0
        self._pending: Dict[int, queue.Queue] = {}

        # stat から取得した最新情報
        self.physical_lines: Dict[str, Dict[str, Any]] = {}  # ext -> line dict
        self.vext_reserved_ports: Set[int] = set()

    @property
    def is_connected(self) -> bool:
        return self._connected_ev.is_set()

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_ev.clear()
        self._thread = threading.Thread(
            target=self._connection_loop, name=f"pbx-{self.name}", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop_ev.set()
        self._close_socket()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        self._thread = None

    def _close_socket(self) -> None:
        sock = self._sock
        self._sock = None
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass

    def _fail_all_pending(self) -> None:
        with self._req_lock:
            for q in self._pending.values():
                try:
                    q.put_nowait({"ok": False, "msg": "Disconnected"})
                except queue.Full:
                    pass
            self._pending.clear()

    def _send_raw(self, obj: Dict[str, Any]) -> None:
        sock = self._sock
        if sock is None:
            raise ConnectionError(f"[{self.name}] Not connected")
        line = (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")
        if self.verbose:
            log(f"[TX {self.name}] {line.decode('utf-8').strip()}")
        with self._tx_lock:
            sock.sendall(line)

    def send_cmd(self, cmd: str, wait_timeout: float = 5.0, **kwargs: Any) -> Dict[str, Any]:
        with self._req_lock:
            self._req_seq += 1
            req_id = self._req_seq
            q: queue.Queue = queue.Queue(maxsize=1)
            self._pending[req_id] = q

        payload: Dict[str, Any] = {"id": req_id, "cmd": cmd}
        for k, v in kwargs.items():
            if v is not None:
                payload[k] = v

        try:
            self._send_raw(payload)
            return q.get(timeout=wait_timeout)
        except queue.Empty:
            raise TimeoutError(f"[{self.name}] Command '{cmd}' (id={req_id}) timed out")
        finally:
            with self._req_lock:
                self._pending.pop(req_id, None)

    def _connection_loop(self) -> None:
        while not self._stop_ev.is_set():
            try:
                self._connect_and_serve()
            except Exception as e:
                if not self._stop_ev.is_set():
                    log(f"[{self.name}] 接続エラー: {e}")
            finally:
                was_connected = self._connected_ev.is_set()
                self._connected_ev.clear()
                self._close_socket()
                self._fail_all_pending()
                if was_connected:
                    log(f"[{self.name}] 切断されました")
                    self._on_disconnected(self.name)

            if not self._stop_ev.is_set():
                log(f"[{self.name}] {RECONNECT_INTERVAL_SEC:.0f}秒後に再接続を試行します...")
                self._stop_ev.wait(RECONNECT_INTERVAL_SEC)

    def _connect_and_serve(self) -> None:
        log(f"[{self.name}] {self.host}:{self.port} へ接続中...")
        sock = socket.create_connection((self.host, self.port), timeout=5.0)
        sock.settimeout(0.5)
        self._sock = sock

        if not self._configured_local_ip:
            self.local_ip = detect_local_ip(self.host)
        else:
            self.local_ip = self._configured_local_ip

        buf = bytearray()
        hello = self._read_until_hello(sock, buf, timeout=5.0)
        if hello is None:
            raise TimeoutError("Timed out waiting for 'hello' event")

        log(
            f"[{self.name}] 接続完了 (version={hello.get('version')}, "
            f"auth_required={hello.get('auth_required')}, local_ip={self.local_ip})"
        )

        if hello.get("auth_required") or self.token:
            if hello.get("auth_required") and not self.token:
                raise RuntimeError("PBX requires auth token, but token is empty")
            auth_resp = self._sync_auth(sock, buf, self.token, timeout=5.0)
            if not auth_resp or not auth_resp.get("ok"):
                raise RuntimeError(f"Authentication failed: {auth_resp}")
            log(f"[{self.name}] 認証成功")

        self._connected_ev.set()
        self._on_connected(self.name)

        while not self._stop_ev.is_set():
            try:
                chunk = sock.recv(4096)
            except socket.timeout:
                continue
            except OSError:
                break
            if not chunk:
                break
            buf.extend(chunk)
            self._drain_lines(buf)

    def _read_next_json(self, sock: socket.socket, buf: bytearray, deadline: float) -> Optional[Dict[str, Any]]:
        while not self._stop_ev.is_set():
            nl = buf.find(b"\n")
            if nl >= 0:
                line = bytes(buf[:nl]).decode("utf-8", errors="replace").strip()
                del buf[: nl + 1]
                if not line:
                    continue
                if self.verbose:
                    log(f"[RX {self.name}] {line}")
                try:
                    msg = json.loads(line)
                    if isinstance(msg, dict):
                        return msg
                except json.JSONDecodeError:
                    log(f"[{self.name}] Invalid JSON: {line}")
                continue
            rem = deadline - time.monotonic()
            if rem <= 0:
                return None
            sock.settimeout(min(0.5, rem))
            try:
                chunk = sock.recv(4096)
            except socket.timeout:
                continue
            except OSError:
                return None
            if not chunk:
                return None
            buf.extend(chunk)
        return None

    def _read_until_hello(self, sock: socket.socket, buf: bytearray, timeout: float) -> Optional[Dict[str, Any]]:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            msg = self._read_next_json(sock, buf, deadline)
            if msg is None:
                return None
            if msg.get("event") == "hello":
                return msg
        return None

    def _sync_auth(self, sock: socket.socket, buf: bytearray, token: str, timeout: float) -> Optional[Dict[str, Any]]:
        self._send_raw({"id": 0, "cmd": "auth", "token": token})
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            msg = self._read_next_json(sock, buf, deadline)
            if msg is None:
                return None
            if msg.get("cmd") == "auth" or msg.get("id") == 0:
                return msg
        return None

    def _drain_lines(self, buf: bytearray) -> None:
        while True:
            nl = buf.find(b"\n")
            if nl < 0:
                break
            line = bytes(buf[:nl]).decode("utf-8", errors="replace").strip()
            del buf[: nl + 1]
            if not line:
                continue
            if self.verbose:
                log(f"[RX {self.name}] {line}")
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                log(f"[{self.name}] Invalid JSON: {line}")
                continue
            if not isinstance(msg, dict):
                continue
            self._handle_msg(msg)

    def _handle_msg(self, msg: Dict[str, Any]) -> None:
        ev_name = msg.get("event")
        if ev_name is not None:
            if ev_name == "ping":
                try:
                    self._send_raw({"cmd": "pong"})
                except OSError:
                    pass
                return
            self._on_event(self.name, msg)
            return

        req_id = msg.get("id")
        if req_id is not None:
            with self._req_lock:
                q = self._pending.get(req_id)
            if q is not None:
                try:
                    q.put_nowait(msg)
                except queue.Full:
                    pass
                return


# =============================================================================
# 通話セッション管理
# =============================================================================

@dataclass
class CallSession:
    session_id: str
    # 発信側 (A)
    caller_pbx: str
    caller_line_id: int
    caller_ext: str
    route_id: int
    port_a: int
    sock_a: socket.socket
    # 着信側 (B)
    callee_pbx: str
    callee_line_id: int
    callee_ext: str
    call_id: str
    port_b: int
    sock_b: socket.socket
    # 状態: "RINGING" | "TCID_DELAY" | "TCID_PLAYING" | "CONNECTED" | "CLOSED"
    state: str = "RINGING"
    rbt_playing: bool = False
    tcid_timer: Optional[threading.Timer] = None
    created_at: float = field(default_factory=time.monotonic)


# =============================================================================
# PBX ルータ本体
# =============================================================================

class PbxRouter:
    def __init__(self, pbx_configs: List[Dict[str, Any]], port_min: int, port_max: int):
        self._stop_ev = threading.Event()
        self._event_q: queue.Queue = queue.Queue()
        self._ports = PortAllocator(port_min, port_max)
        self._relay = UdpRelayManager()

        self._clients: Dict[str, PbxClient] = {}
        for cfg in pbx_configs:
            name = cfg["name"]
            if name in self._clients:
                raise ValueError(f"Duplicate PBX name in config: {name}")
            self._clients[name] = PbxClient(
                name=name,
                host=cfg["host"],
                port=int(cfg["port"]),
                token=str(cfg.get("token", "")),
                local_ip=cfg.get("local_ip"),
                on_event=self._enqueue_event,
                on_connected=self._enqueue_connected,
                on_disconnected=self._enqueue_disconnected,
                verbose=VERBOSE,
            )

        # ルーティングテーブル: 物理内線番号 -> [(pbx_name, line_id), ...]
        self._ext_map: Dict[str, List[Tuple[str, int]]] = {}
        self._last_conflict_signature: Tuple[Any, ...] = ()

        # アクティブ通話セッション管理
        self._call_seq = 0
        self._sessions: Dict[str, CallSession] = {}

    # --- コールバック (受信スレッド / タイマーから非ブロッキングでキューへ積む) ---

    def _enqueue_event(self, pbx_name: str, ev: Dict[str, Any]) -> None:
        self._event_q.put(("event", pbx_name, ev))

    def _enqueue_connected(self, pbx_name: str) -> None:
        self._event_q.put(("connected", pbx_name, None))

    def _enqueue_disconnected(self, pbx_name: str) -> None:
        self._event_q.put(("disconnected", pbx_name, None))

    def _enqueue_tcid_delay_done(self, session_id: str) -> None:
        self._event_q.put(("tcid_delay_done", "", session_id))

    # --- 起動・終了 ---

    def run(self) -> None:
        log("=== PBX Router 起動 ===")
        log(
            f"対象 PBX: {', '.join(self._clients.keys())} / "
            f"UDP ポート範囲: {UDP_PORT_MIN}..{UDP_PORT_MAX} / "
            f"TCID: {'ON' if TCID else 'OFF'} (delay={TCIDDELAY}s)"
        )

        self._relay.start()
        for client in self._clients.values():
            client.start()

        last_refresh = time.monotonic()

        try:
            while not self._stop_ev.is_set():
                try:
                    kind, pbx_name, payload = self._event_q.get(timeout=0.5)
                except queue.Empty:
                    if (
                        STAT_REFRESH_INTERVAL_SEC > 0
                        and time.monotonic() - last_refresh >= STAT_REFRESH_INTERVAL_SEC
                    ):
                        last_refresh = time.monotonic()
                        self._refresh_all_stats(silent=True)
                    continue

                if kind == "connected":
                    self._handle_pbx_connected(pbx_name)
                elif kind == "disconnected":
                    self._handle_pbx_disconnected(pbx_name)
                elif kind == "tcid_delay_done":
                    self._on_tcid_delay_done(payload)
                elif kind == "event":
                    self._handle_pbx_event(pbx_name, payload)
        finally:
            self.shutdown()

    def request_stop(self) -> None:
        self._stop_ev.set()

    def shutdown(self) -> None:
        log("=== PBX Router 終了処理 ===")
        for sess in list(self._sessions.values()):
            self._teardown_session(sess, hangup_caller=True, hangup_callee=True, reason="router_shutdown")
        self._relay.stop()
        for client in self._clients.values():
            client.stop()
        log("=== PBX Router 停止完了 ===")

    # --- PBX 接続状態・ルーティングテーブル管理 ---

    def _handle_pbx_connected(self, pbx_name: str) -> None:
        self._sync_pbx_stat(pbx_name, silent=False)
        self._rebuild_routing_table()

    def _handle_pbx_disconnected(self, pbx_name: str) -> None:
        client = self._clients[pbx_name]
        client.physical_lines.clear()
        client.vext_reserved_ports.clear()

        for sess in list(self._sessions.values()):
            if sess.caller_pbx == pbx_name:
                log(f"[CALL {sess.session_id}] 発信側 {pbx_name} 切断 -> 着信側を解放します")
                self._teardown_session(sess, hangup_caller=False, hangup_callee=True, reason="caller_pbx_disconnected")
            elif sess.callee_pbx == pbx_name:
                log(f"[CALL {sess.session_id}] 着信側 {pbx_name} 切断 -> 発信側を解放します")
                self._teardown_session(sess, hangup_caller=True, hangup_callee=False, reason="callee_pbx_disconnected")

        self._rebuild_routing_table()

    def _refresh_all_stats(self, silent: bool = True) -> None:
        changed = False
        for name, client in self._clients.items():
            if client.is_connected:
                if self._sync_pbx_stat(name, silent=silent):
                    changed = True
        if changed:
            self._rebuild_routing_table()

    def _sync_pbx_stat(self, pbx_name: str, silent: bool = False) -> bool:
        client = self._clients[pbx_name]
        try:
            resp = client.send_cmd("stat", wait_timeout=5.0)
        except Exception as e:
            if not silent:
                log(f"[{pbx_name}] stat 取得失敗: {e}")
            return False

        if not resp.get("ok"):
            if not silent:
                log(f"[{pbx_name}] stat エラー: {resp.get('msg')}")
            return False

        status = resp.get("status", {})
        lines = status.get("lines", [])
        vexts = status.get("virtual_exts", {})

        new_phys: Dict[str, Dict[str, Any]] = {}
        for l in lines:
            ext = str(l.get("ext", "")).strip()
            if ext:
                new_phys[ext] = l

        new_vports: Set[int] = set()
        for _vext, vcfg in vexts.items():
            vp = parse_vext_port(vcfg.get("file"))
            if vp is not None:
                new_vports.add(vp)

        old_keys = sorted((k, v.get("line_id")) for k, v in client.physical_lines.items())
        new_keys = sorted((k, v.get("line_id")) for k, v in new_phys.items())
        changed = (old_keys != new_keys) or (client.vext_reserved_ports != new_vports)

        client.physical_lines = new_phys
        client.vext_reserved_ports = new_vports

        if not silent or changed:
            ext_summary = ", ".join(
                f"{ext}(L{info.get('line_id')})"
                for ext, info in sorted(new_phys.items(), key=lambda x: x[1].get("line_id", 0))
            )
            vp_str = str(sorted(new_vports)) if new_vports else "なし"
            log(f"[{pbx_name}] 物理内線: [{ext_summary}] / VEXT予約ポート: {vp_str}")

        return changed

    def _rebuild_routing_table(self) -> None:
        ext_map: Dict[str, List[Tuple[str, int]]] = {}
        for name, client in self._clients.items():
            if not client.is_connected:
                continue
            for ext, info in client.physical_lines.items():
                ext_map.setdefault(ext, []).append((name, int(info.get("line_id", 0))))

        self._ext_map = ext_map

        conflicts: List[Tuple[str, Tuple[Tuple[str, int], ...]]] = []
        for ext, owners in sorted(ext_map.items()):
            if len(owners) > 1:
                conflicts.append((ext, tuple(owners)))

        sig = tuple(conflicts)
        if conflicts and sig != self._last_conflict_signature:
            for ext, owners in conflicts:
                owner_str = ", ".join(f"{n}(Line-{lid})" for n, lid in owners)
                log(f"[WARN] 内線番号の衝突を検出: '{ext}' が複数PBXに存在します -> {owner_str}")
        self._last_conflict_signature = sig

    def _find_remote_target(self, caller_pbx: str, number: str) -> Optional[Tuple[str, int]]:
        owners = self._ext_map.get(number)
        if not owners:
            return None
        for pbx_name, line_id in owners:
            if pbx_name != caller_pbx:
                return pbx_name, line_id
        return None

    # --- イベントディスパッチ ---

    def _handle_pbx_event(self, pbx_name: str, ev: Dict[str, Any]) -> None:
        ename = ev.get("event")
        if ename == "dial":
            self._on_dial(pbx_name, ev)
        elif ename == "call_result":
            self._on_call_result(pbx_name, ev)
        elif ename == "tcid_end":
            self._on_tcid_end(pbx_name, ev)
        elif ename == "stream_open":
            self._on_stream_open(pbx_name, ev)
        elif ename == "stream_close":
            self._on_stream_close(pbx_name, ev)
        elif ename == "line_state":
            self._on_line_state(pbx_name, ev)
        elif ename == "dial_route_result":
            log(
                f"[EVENT {pbx_name}] dial_route_result Line-{ev.get('line_id')}(Ext:{ev.get('ext')}) "
                f"number='{ev.get('number')}' result={ev.get('result')}"
            )

    # --- 1. 発信ルーティング ---

    def _on_dial(self, caller_pbx: str, ev: Dict[str, Any]) -> None:
        target_type = ev.get("target_type")
        routing_wait = bool(ev.get("routing_wait"))
        route_id = ev.get("route_id")
        caller_lid = ev.get("line_id")
        caller_ext = str(ev.get("ext", ""))
        number = str(ev.get("number", "")).strip()

        if target_type != "invalid" or not routing_wait or route_id is None:
            return

        log(
            f"[ROUTE] {caller_pbx} Line-{caller_lid}(Ext:{caller_ext}) -> "
            f"未設定番号 '{number}' (route_id={route_id})"
        )

        caller_client = self._clients[caller_pbx]

        target = self._find_remote_target(caller_pbx, number)
        if target is None:
            log(f"[ROUTE] 宛先 '{number}' は他PBXの物理内線に存在しません -> reject (NO_ROUTE)")
            self._safe_send_cmd(
                caller_client, "dial_route", line_id=caller_lid, route_id=route_id, action="reject"
            )
            return

        callee_pbx, callee_lid = target
        callee_client = self._clients[callee_pbx]

        if not callee_client.is_connected:
            log(f"[ROUTE] 宛先 {callee_pbx} は未接続です -> reject")
            self._safe_send_cmd(
                caller_client, "dial_route", line_id=caller_lid, route_id=route_id, action="reject"
            )
            return

        if callee_lid not in (1, 2, 3):
            log(f"[ROUTE] 宛先 {callee_pbx} Line-{callee_lid}(Ext:{number}) は DUPLEX 非対応 (Line 1..3 のみ) -> BUSY")
            self._safe_send_cmd(caller_client, "hangup", line_id=caller_lid)
            return

        port_a: Optional[int] = None
        sock_a: Optional[socket.socket] = None
        port_b: Optional[int] = None
        sock_b: Optional[socket.socket] = None
        try:
            port_a, sock_a = self._ports.allocate(avoid_ports=caller_client.vext_reserved_ports)
            port_b, sock_b = self._ports.allocate(avoid_ports=callee_client.vext_reserved_ports)
        except Exception as e:
            log(f"[ROUTE] UDP ポート確保失敗: {e}")
            if port_a is not None:
                self._ports.release(port_a, sock_a)
            if port_b is not None:
                self._ports.release(port_b, sock_b)
            self._safe_send_cmd(caller_client, "hangup", line_id=caller_lid)
            return

        duplex_a = format_duplex_spec(port_a, caller_client.local_ip, port_a)
        duplex_b = format_duplex_spec(port_b, callee_client.local_ip, port_b)

        log(f"[ROUTE] 着信側 {callee_pbx} Ext:{number} へ originate ({duplex_b})")
        orig_resp = self._safe_send_cmd(
            callee_client,
            "originate",
            **{"from": number, "to": duplex_b, "timeout": RING_TIMEOUT_SEC},
        )
        if not orig_resp or not orig_resp.get("ok"):
            msg = orig_resp.get("msg") if orig_resp else "command failed"
            log(f"[ROUTE] 着信側 {callee_pbx} Ext:{number} 呼出失敗 ({msg}) -> 発信側を BUSY へ")
            self._ports.release(port_a, sock_a)
            self._ports.release(port_b, sock_b)
            self._safe_send_cmd(caller_client, "hangup", line_id=caller_lid)
            return

        call_id = str(orig_resp.get("call_id", ""))

        log(f"[ROUTE] 発信側 {caller_pbx} Line-{caller_lid}(Ext:{caller_ext}) へ dial_route ({duplex_a})")
        route_resp = self._safe_send_cmd(
            caller_client,
            "dial_route",
            line_id=caller_lid,
            route_id=route_id,
            action="duplex",
            to=duplex_a,
        )
        if not route_resp or not route_resp.get("ok"):
            msg = route_resp.get("msg") if route_resp else "command failed"
            log(f"[ROUTE] 発信側 dial_route 失敗 ({msg}) -> 着信側鳴動をキャンセル")
            self._safe_send_cmd(callee_client, "hangup", ext=number)
            self._ports.release(port_a, sock_a)
            self._ports.release(port_b, sock_b)
            return

        self._call_seq += 1
        sess_id = f"C{self._call_seq:04d}"
        sess = CallSession(
            session_id=sess_id,
            caller_pbx=caller_pbx,
            caller_line_id=int(caller_lid),
            caller_ext=caller_ext,
            route_id=int(route_id),
            port_a=port_a,
            sock_a=sock_a,
            callee_pbx=callee_pbx,
            callee_line_id=callee_lid,
            callee_ext=number,
            call_id=call_id,
            port_b=port_b,
            sock_b=sock_b,
            state="RINGING",
        )
        self._sessions[sess_id] = sess

        self._relay.add_pair(
            UdpRelayPair(
                session_id=sess_id,
                sock_a=sock_a,
                addr_a=(caller_client.host, port_a),
                sock_b=sock_b,
                addr_b=(callee_client.host, port_b),
                active=False,
            )
        )

        # DUPLEX 発信中は PBX 側で RBT が鳴らないためルータから RBT 鳴動指示
        tresp = self._safe_send_cmd(
            caller_client, "tone", line_id=caller_lid, tone="rbt", duration_ms=0
        )
        if tresp and tresp.get("ok"):
            sess.rbt_playing = True
        log(
            f"[CALL {sess_id}] 呼出開始: {caller_pbx}:{caller_ext}(UDP:{port_a}) -> "
            f"{callee_pbx}:{number}(UDP:{port_b}) [call_id={call_id}]"
        )

    # --- 2. 着信結果処理 & TCID 制御 ---

    def _on_call_result(self, pbx_name: str, ev: Dict[str, Any]) -> None:
        call_id = str(ev.get("call_id", ""))
        result = ev.get("result")

        sess = self._find_session_by_call_id(pbx_name, call_id)
        if sess is None:
            return

        log(f"[CALL {sess.session_id}] 着信結果 ({pbx_name}, call_id={call_id}): {result}")

        if result == "answered":
            if TCID:
                if sess.caller_ext.isdigit() and 1 <= len(sess.caller_ext) <= 12:
                    delay = max(0.0, float(TCIDDELAY))
                    if delay > 0.0:
                        sess.state = "TCID_DELAY"
                        log(f"[CALL {sess.session_id}] TCID 待機開始 ({delay}s後に '{sess.caller_ext}' を読み上げ)")
                        timer = threading.Timer(delay, self._enqueue_tcid_delay_done, args=(sess.session_id,))
                        timer.daemon = True
                        sess.tcid_timer = timer
                        timer.start()
                        return
                    else:
                        self._start_tcid_playback(sess)
                        return
                else:
                    log(
                        f"[CALL {sess.session_id}] WARN: 発信者番号 '{sess.caller_ext}' は "
                        "TCID 対象外 (数字1〜12桁以外) -> スキップして通話開始"
                    )
            self._connect_call(sess)
        else:
            self._teardown_session(
                sess,
                hangup_caller=True,
                hangup_callee=False,
                reason=f"callee_{result}",
            )

    def _on_tcid_delay_done(self, session_id: str) -> None:
        sess = self._sessions.get(session_id)
        if sess is None or sess.state != "TCID_DELAY":
            return
        sess.tcid_timer = None
        self._start_tcid_playback(sess)

    def _start_tcid_playback(self, sess: CallSession) -> None:
        callee_client = self._clients[sess.callee_pbx]
        if not callee_client.is_connected:
            self._teardown_session(sess, hangup_caller=True, hangup_callee=False, reason="callee_pbx_disconnected")
            return

        log(f"[CALL {sess.session_id}] TCID 再生指示: {sess.callee_pbx} Line-{sess.callee_line_id} digits='{sess.caller_ext}'")
        resp = self._safe_send_cmd(
            callee_client, "tcid", line_id=sess.callee_line_id, digits=sess.caller_ext
        )
        if not resp or not resp.get("ok"):
            msg = resp.get("msg") if resp else "command failed"
            log(f"[CALL {sess.session_id}] WARN: TCID 開始失敗 ({msg}) -> 通話開始へフォールバック")
            self._connect_call(sess)
            return

        sess.state = "TCID_PLAYING"

    def _on_tcid_end(self, pbx_name: str, ev: Dict[str, Any]) -> None:
        lid = ev.get("line_id")
        reason = ev.get("reason")
        if lid is None:
            return

        sess = self._find_session_by_callee_line(pbx_name, int(lid))
        if sess is None or sess.state != "TCID_PLAYING":
            return

        log(f"[CALL {sess.session_id}] TCID 終了 ({pbx_name} Line-{lid}): reason={reason}")
        if reason == "completed":
            self._connect_call(sess)
        else:
            # cancelled / stopped / replaced 等
            # オンフックによる中断なら stream_close / line_state 側でも teardown される
            log(f"[CALL {sess.session_id}] TCID が通常完了以外 ({reason}) で終了したため通話開始へ移行します")
            self._connect_call(sess)

    def _connect_call(self, sess: CallSession) -> None:
        """発信側の RBT を停止し、UDP リレーを有効化して通話を開始する"""
        if sess.session_id not in self._sessions or sess.state == "CONNECTED":
            return
        sess.state = "CONNECTED"
        if sess.rbt_playing:
            caller_client = self._clients[sess.caller_pbx]
            self._safe_send_cmd(
                caller_client, "tone", line_id=sess.caller_line_id, tone="stop"
            )
            sess.rbt_playing = False
        self._relay.set_active(sess.session_id, True)
        log(
            f"[CALL {sess.session_id}] 通話開始: "
            f"{sess.caller_pbx}:{sess.caller_ext} <-> {sess.callee_pbx}:{sess.callee_ext}"
        )

    # --- 3. ストリーム・回線状態イベントによる切断検知 ---

    def _on_stream_open(self, pbx_name: str, ev: Dict[str, Any]) -> None:
        sess = self._find_session_by_stream(pbx_name, ev)
        if sess is None:
            return
        log(
            f"[CALL {sess.session_id}] stream_open {pbx_name} "
            f"Line-{ev.get('line_id')} UDP:{ev.get('port')} -> {ev.get('tx_host')}:{ev.get('tx_port')}"
        )

    def _on_stream_close(self, pbx_name: str, ev: Dict[str, Any]) -> None:
        sess = self._find_session_by_stream(pbx_name, ev)
        if sess is None:
            return
        if pbx_name == sess.caller_pbx and ev.get("line_id") == sess.caller_line_id:
            log(f"[CALL {sess.session_id}] 発信側 {pbx_name}:{sess.caller_ext} 切断 (stream_close)")
            self._teardown_session(sess, hangup_caller=False, hangup_callee=True, reason="caller_stream_close")
        elif pbx_name == sess.callee_pbx and ev.get("line_id") == sess.callee_line_id:
            log(f"[CALL {sess.session_id}] 着信側 {pbx_name}:{sess.callee_ext} 切断 (stream_close)")
            self._teardown_session(sess, hangup_caller=True, hangup_callee=False, reason="callee_stream_close")

    def _on_line_state(self, pbx_name: str, ev: Dict[str, Any]) -> None:
        lid = ev.get("line_id")
        state = ev.get("state")
        if lid is None:
            return

        for sess in list(self._sessions.values()):
            if pbx_name == sess.caller_pbx and lid == sess.caller_line_id:
                if state in ("IDLE", "BUSY"):
                    log(f"[CALL {sess.session_id}] 発信側 {pbx_name}:{sess.caller_ext} 状態遷移 -> {state}")
                    self._teardown_session(sess, hangup_caller=False, hangup_callee=True, reason=f"caller_{state}")
                    return
            elif pbx_name == sess.callee_pbx and lid == sess.callee_line_id:
                if sess.state in ("TCID_DELAY", "TCID_PLAYING", "CONNECTED") and state != "PLAYING":
                    log(f"[CALL {sess.session_id}] 着信側 {pbx_name}:{sess.callee_ext} 状態遷移 -> {state}")
                    self._teardown_session(sess, hangup_caller=True, hangup_callee=False, reason=f"callee_{state}")
                    return

    # --- セッション検索・解放 ---

    def _find_session_by_call_id(self, pbx_name: str, call_id: str) -> Optional[CallSession]:
        if not call_id:
            return None
        for sess in self._sessions.values():
            if sess.callee_pbx == pbx_name and sess.call_id == call_id:
                return sess
        return None

    def _find_session_by_callee_line(self, pbx_name: str, line_id: int) -> Optional[CallSession]:
        for sess in self._sessions.values():
            if sess.callee_pbx == pbx_name and sess.callee_line_id == line_id:
                return sess
        return None

    def _find_session_by_stream(self, pbx_name: str, ev: Dict[str, Any]) -> Optional[CallSession]:
        port = ev.get("port")
        lid = ev.get("line_id")
        for sess in self._sessions.values():
            if pbx_name == sess.caller_pbx and lid == sess.caller_line_id and port == sess.port_a:
                return sess
            if pbx_name == sess.callee_pbx and lid == sess.callee_line_id and port == sess.port_b:
                return sess
        return None

    def _teardown_session(
        self,
        sess: CallSession,
        hangup_caller: bool,
        hangup_callee: bool,
        reason: str,
    ) -> None:
        if sess.session_id not in self._sessions:
            return
        self._sessions.pop(sess.session_id, None)
        sess.state = "CLOSED"

        if sess.tcid_timer is not None:
            sess.tcid_timer.cancel()
            sess.tcid_timer = None

        pair = self._relay.remove_pair(sess.session_id)
        stats_str = ""
        if pair is not None:
            stats_str = f" (relay pkts A->B:{pair.a_to_b_pkts}, B->A:{pair.b_to_a_pkts})"

        if hangup_caller:
            caller_client = self._clients[sess.caller_pbx]
            if caller_client.is_connected:
                self._safe_send_cmd(caller_client, "hangup", line_id=sess.caller_line_id)

        if hangup_callee:
            callee_client = self._clients[sess.callee_pbx]
            if callee_client.is_connected:
                self._safe_send_cmd(callee_client, "hangup", line_id=sess.callee_line_id)

        self._ports.release(sess.port_a, sess.sock_a)
        self._ports.release(sess.port_b, sess.sock_b)

        log(
            f"[CALL {sess.session_id}] 終了 ({reason}): "
            f"{sess.caller_pbx}:{sess.caller_ext} <-> {sess.callee_pbx}:{sess.callee_ext}{stats_str}"
        )

    def _safe_send_cmd(self, client: PbxClient, cmd: str, **kwargs: Any) -> Optional[Dict[str, Any]]:
        if not client.is_connected:
            return None
        try:
            return client.send_cmd(cmd, wait_timeout=4.0, **kwargs)
        except Exception as e:
            log(f"[{client.name}] コマンド '{cmd}' 送信エラー: {e}")
            return None


# =============================================================================
# エントリポイント
# =============================================================================

def main() -> int:
    router = PbxRouter(PBX_CONFIGS, UDP_PORT_MIN, UDP_PORT_MAX)

    def _handle_sig(_signum: int, _frame: Any) -> None:
        router.request_stop()

    signal.signal(signal.SIGINT, _handle_sig)
    signal.signal(signal.SIGTERM, _handle_sig)

    router.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())