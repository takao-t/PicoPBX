#!/usr/bin/env python3
"""
Pico 2W Analog PBX 管理インタフェース (mgmt_if) 拡張機能テストツール
対象機能:
  1. originate + DUPLEX (外部からの着信 -> 内線鳴動 -> 応答後UDP双方向通話)
  2. dial イベント拡張 + dial_route (未設定番号ダイヤル -> 外部発信 / 拒否 / タイムアウト)
  3. ポート競合チェック (VEXT予約ポート / Line 4 DUPLEX拒否 / 書式エラー等の自動検証)

動作環境: Debian (trixie) 等の標準 Python 3 (追加パッケージ不要 / 標準ライブラリのみ)
"""

import argparse
import collections
import json
import math
import queue
import select
import signal
import socket
import sys
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple


# --- ユーティリティ ---

def ts() -> str:
    return time.strftime("%H:%M:%S")


def log(msg: str) -> None:
    print(f"[{ts()}] {msg}", flush=True)


def detect_local_ip(target_host: str) -> str:
    """PBX への通信経路に使われるローカル IPv4 アドレスを自動推定する"""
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


def parse_vext_port(file_spec: str) -> Optional[int]:
    """VEXT 設定文字列から STREAM / DUPLEX の受信ポート番号を抽出する"""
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


# --- UDP DUPLEX 音声ワーカー (8kHz / Unsigned 8-bit / Mono PCM) ---

class DuplexAudioSession:
    """
    Pico 2W との DUPLEX 通話用 UDP 音声テストワーカー。
      - echo : Pico から受信した上り音声を指定遅延後にそのまま折り返し送信
      - tone : 正弦波(既定440Hz)を8kHz/u8 PCMで連続送信しつつ上り音声レベルを表示
      - none : UDP送受信を行わない (シグナリング検証のみ)
    """

    SAMPLE_RATE = 8000
    PKT_SAMPLES = 256  # 32ms
    PKT_INTERVAL = PKT_SAMPLES / SAMPLE_RATE  # 0.032s

    def __init__(
        self,
        pico_host: str,
        pico_rx_port: int,
        local_port: int,
        mode: str = "echo",
        tone_hz: float = 440.0,
        tone_amp: int = 50,
        echo_delay_ms: int = 200,
        label: str = "",
    ):
        self.pico_addr = (pico_host, pico_rx_port)
        self.local_port = local_port
        self.mode = mode
        self.tone_hz = tone_hz
        self.tone_amp = max(1, min(120, tone_amp))
        self.echo_delay_pkts = max(0, round(echo_delay_ms / 32.0))
        self.label = label or f"UDP:{local_port}<->{pico_host}:{pico_rx_port}"

        self._stop_ev = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._sock: Optional[socket.socket] = None
        self.rx_pkts = 0
        self.tx_pkts = 0

    def start(self) -> None:
        if self.mode == "none":
            log(f"[AUDIO {self.label}] mode=none (UDP音声送受信なし)")
            return
        if self._thread and self._thread.is_alive():
            return
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("0.0.0.0", self.local_port))
        sock.setblocking(False)
        self._sock = sock
        self._stop_ev.clear()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        log(
            f"[AUDIO {self.label}] Started (mode={self.mode}, "
            f"local_udp={self.local_port} -> pico={self.pico_addr[0]}:{self.pico_addr[1]})"
        )

    def stop(self) -> None:
        self._stop_ev.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=1.5)
        self._thread = None
        if self._sock:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
        if self.mode != "none":
            log(f"[AUDIO {self.label}] Stopped (rx_pkts={self.rx_pkts}, tx_pkts={self.tx_pkts})")

    def _make_tone_pkt(self, phase: float) -> Tuple[bytes, float]:
        buf = bytearray(self.PKT_SAMPLES)
        step = 2.0 * math.pi * self.tone_hz / self.SAMPLE_RATE
        amp = self.tone_amp
        for i in range(self.PKT_SAMPLES):
            val = int(round(128.0 + amp * math.sin(phase)))
            buf[i] = 0 if val < 0 else (255 if val > 255 else val)
            phase += step
        phase %= 2.0 * math.pi
        return bytes(buf), phase

    @staticmethod
    def _calc_mad(data: bytes) -> float:
        if not data:
            return 0.0
        avg = sum(data) / len(data)
        return sum(abs(b - avg) for b in data) / len(data)

    def _run(self) -> None:
        assert self._sock is not None
        sock = self._sock
        silence = bytes([128] * self.PKT_SAMPLES)
        delay_q: collections.deque = collections.deque()
        phase = 0.0
        next_tx = time.monotonic()
        last_stat = next_tx
        last_mad = 0.0

        # プリロールを速やかに満たすため初期無音を数パケット先行送出 (echoモード)
        if self.mode == "echo":
            for _ in range(4):
                try:
                    sock.sendto(silence, self.pico_addr)
                    self.tx_pkts += 1
                except OSError:
                    break

        while not self._stop_ev.is_set():
            now = time.monotonic()
            timeout = 0.01
            if self.mode == "tone":
                rem = next_tx - now
                timeout = max(0.001, min(0.015, rem))

            try:
                rlist, _, _ = select.select([sock], [], [], timeout)
            except OSError:
                break

            if rlist:
                while True:
                    try:
                        data, _addr = sock.recvfrom(2048)
                    except BlockingIOError:
                        break
                    except OSError:
                        return
                    if not data:
                        break
                    self.rx_pkts += 1
                    last_mad = self._calc_mad(data)
                    if self.mode == "echo":
                        delay_q.append(data)
                        if len(delay_q) > self.echo_delay_pkts:
                            out = delay_q.popleft()
                        else:
                            out = silence
                        try:
                            sock.sendto(out, self.pico_addr)
                            self.tx_pkts += 1
                        except OSError:
                            pass

            if self.mode == "tone":
                now = time.monotonic()
                while now >= next_tx and not self._stop_ev.is_set():
                    pkt, phase = self._make_tone_pkt(phase)
                    try:
                        sock.sendto(pkt, self.pico_addr)
                        self.tx_pkts += 1
                    except OSError:
                        pass
                    next_tx += self.PKT_INTERVAL
                    if now - next_tx > 0.2:
                        next_tx = now

            now = time.monotonic()
            if now - last_stat >= 2.0:
                last_stat = now
                log(
                    f"[AUDIO {self.label}] rx={self.rx_pkts} pkts, "
                    f"tx={self.tx_pkts} pkts, rx_mad={last_mad:.1f}"
                )


# --- 管理IF TCP (NDJSON) クライアント ---

class MgmtClient:
    """Pico 2W mgmt_if.py 用 TCP NDJSON クライアント (自動pong・コマンド応答待ち対応)"""

    def __init__(
        self,
        host: str,
        port: int,
        token: str = "",
        timeout: float = 5.0,
        verbose: bool = False,
    ):
        self.host = host
        self.port = port
        self.token = token
        self.timeout = timeout
        self.verbose = verbose

        self._sock: Optional[socket.socket] = None
        self._stop_ev = threading.Event()
        self._rx_thread: Optional[threading.Thread] = None
        self._tx_lock = threading.Lock()
        self._req_lock = threading.Lock()
        self._req_seq = 0
        self._pending: Dict[Any, queue.Queue] = {}
        self._event_cb: Optional[Callable[[Dict[str, Any]], None]] = None
        self.events: queue.Queue = queue.Queue()
        self.hello_info: Optional[Dict[str, Any]] = None
        self.disconnected_ev = threading.Event()

    def set_event_callback(self, cb: Optional[Callable[[Dict[str, Any]], None]]) -> None:
        self._event_cb = cb

    def connect(self) -> Dict[str, Any]:
        sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
        sock.settimeout(0.5)
        self._sock = sock
        self._stop_ev.clear()
        self.disconnected_ev.clear()

        self._rx_thread = threading.Thread(target=self._rx_loop, daemon=True)
        self._rx_thread.start()

        # hello イベント待機
        hello = self.wait_event("hello", timeout=self.timeout)
        if hello is None:
            self.close()
            raise TimeoutError("Timed out waiting for 'hello' event from PBX.")
        self.hello_info = hello
        log(
            f"[MGMT] Connected to {self.host}:{self.port} "
            f"(version={hello.get('version')}, auth_required={hello.get('auth_required')})"
        )

        if hello.get("auth_required"):
            if not self.token:
                self.close()
                raise RuntimeError("PBX requires authentication token (--token).")
            resp = self.send_cmd("auth", token=self.token)
            if not resp.get("ok"):
                self.close()
                raise RuntimeError(f"Authentication failed: {resp.get('msg')}")
            log("[MGMT] Authenticated.")
        elif self.token:
            resp = self.send_cmd("auth", token=self.token)
            if not resp.get("ok"):
                log(f"[MGMT] WARN: auth returned error: {resp}")

        return hello

    def close(self) -> None:
        self._stop_ev.set()
        if self._sock:
            try:
                self._sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
        if self._rx_thread and self._rx_thread.is_alive():
            if threading.current_thread() is not self._rx_thread:
                self._rx_thread.join(timeout=1.5)
        self._rx_thread = None

    def _send_raw(self, obj: Dict[str, Any]) -> None:
        if not self._sock:
            raise ConnectionError("Not connected")
        line = (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")
        if self.verbose:
            log(f"[TX] {line.decode('utf-8').strip()}")
        with self._tx_lock:
            self._sock.sendall(line)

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
            raise TimeoutError(f"Command '{cmd}' (id={req_id}) timed out.")
        finally:
            with self._req_lock:
                self._pending.pop(req_id, None)

    def wait_event(
        self,
        event_names: Any,
        timeout: float = 5.0,
        predicate: Optional[Callable[[Dict[str, Any]], bool]] = None,
    ) -> Optional[Dict[str, Any]]:
        if isinstance(event_names, str):
            names = {event_names}
        else:
            names = set(event_names)
        deadline = time.monotonic() + timeout
        while True:
            rem = deadline - time.monotonic()
            if rem <= 0:
                return None
            try:
                ev = self.events.get(timeout=min(0.2, rem))
            except queue.Empty:
                if self.disconnected_ev.is_set():
                    return None
                continue
            if ev.get("event") in names:
                if predicate is None or predicate(ev):
                    return ev

    def _rx_loop(self) -> None:
        buf = bytearray()
        while not self._stop_ev.is_set():
            sock = self._sock
            if sock is None:
                break
            try:
                chunk = sock.recv(4096)
            except socket.timeout:
                continue
            except OSError:
                break
            if not chunk:
                break
            buf.extend(chunk)
            while True:
                nl = buf.find(b"\n")
                if nl < 0:
                    break
                line = bytes(buf[:nl]).decode("utf-8", errors="replace").strip()
                del buf[: nl + 1]
                if not line:
                    continue
                if self.verbose:
                    log(f"[RX] {line}")
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    log(f"[MGMT] Invalid JSON received: {line}")
                    continue
                if not isinstance(msg, dict):
                    continue
                self._handle_msg(msg)

        self.disconnected_ev.set()
        if not self._stop_ev.is_set():
            log("[MGMT] Disconnected by peer.")

    def _handle_msg(self, msg: Dict[str, Any]) -> None:
        ev_name = msg.get("event")
        if ev_name is not None:
            # Keepalive ping には自動応答
            if ev_name == "ping":
                try:
                    self._send_raw({"cmd": "pong"})
                except OSError:
                    pass
                return
            self.events.put(msg)
            if self._event_cb:
                try:
                    self._event_cb(msg)
                except Exception as e:
                    log(f"[MGMT] Event callback error: {e}")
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

        log(f"[MGMT] Unmatched response: {msg}")


# --- サブコマンド実装 ---

def cmd_inbound(args: argparse.Namespace) -> int:
    """
    テスト1: 外部からの着信 (originate -> DUPLEX)
    指定内線を鳴動させ、受話器を上げたら UDP DUPLEX 通話へ移行する。
    """
    local_ip = args.local_ip or detect_local_ip(args.host)
    local_port = args.local_port if args.local_port is not None else args.rx_port
    duplex_spec = format_duplex_spec(args.rx_port, local_ip, local_port)

    client = MgmtClient(args.host, args.port, args.token, verbose=args.verbose)
    audio: Optional[DuplexAudioSession] = None
    active_ext = args.ext
    stop_flag = threading.Event()

    def _sigint(_signum: int, _frame: Any) -> None:
        stop_flag.set()

    signal.signal(signal.SIGINT, _sigint)

    try:
        client.connect()
        log(f"[INBOUND] originate from={active_ext} -> to={duplex_spec} (timeout={args.timeout}s)")
        resp = client.send_cmd(
            "originate",
            **{"from": active_ext, "to": duplex_spec, "timeout": args.timeout},
        )
        log(f"[INBOUND] Reply: ok={resp.get('ok')} call_id={resp.get('call_id')} msg={resp.get('msg')}")
        if not resp.get("ok"):
            return 1

        call_id = resp.get("call_id")
        log(f"[INBOUND] 内線 {active_ext} を鳴動中... 受話器を上げてください (Ctrl+C でキャンセル)")

        answered = False
        while not stop_flag.is_set() and not client.disconnected_ev.is_set():
            ev = client.wait_event(
                ("call_result", "stream_open", "stream_close", "line_state"),
                timeout=0.5,
            )
            if ev is None:
                continue
            ename = ev.get("event")
            if ename == "line_state":
                if str(ev.get("ext")) == str(active_ext):
                    log(f"[EVENT] line_state Ext:{ev.get('ext')} {ev.get('prev_state')} -> {ev.get('state')}")
            elif ename == "call_result" and ev.get("call_id") == call_id:
                res = ev.get("result")
                log(f"[EVENT] call_result call_id={call_id} result={res} target={ev.get('target')} msg={ev.get('msg')}")
                if res == "answered":
                    answered = True
                else:
                    log(f"[INBOUND] 着信終了 (result={res})")
                    return 0 if res in ("no_answer", "cancelled") else 1
            elif ename == "stream_open" and ev.get("call_id") == call_id:
                log(
                    f"[EVENT] stream_open UDP:{ev.get('port')} -> "
                    f"{ev.get('tx_host')}:{ev.get('tx_port')} (duplex={ev.get('duplex')})"
                )
                audio = DuplexAudioSession(
                    pico_host=args.host,
                    pico_rx_port=int(ev["port"]),
                    local_port=local_port,
                    mode=args.audio,
                    tone_hz=args.tone_hz,
                    echo_delay_ms=args.echo_delay_ms,
                    label=f"INBOUND:{active_ext}",
                )
                audio.start()
                log("[INBOUND] DUPLEX通話中 (電話機オンフックまたは Ctrl+C で終了)")
            elif ename == "stream_close" and ev.get("call_id") == call_id:
                log(f"[EVENT] stream_close UDP:{ev.get('port')} (last={ev.get('last')})")
                if audio:
                    audio.stop()
                    audio = None
                log("[INBOUND] 通話が終了しました。")
                return 0

        # Ctrl+C で中断された場合は hangup を送ってクリーンに終了
        if stop_flag.is_set() and not client.disconnected_ev.is_set():
            log(f"[INBOUND] Ctrl+C 検出 -> hangup ext={active_ext} を送信します")
            try:
                hresp = client.send_cmd("hangup", ext=active_ext, wait_timeout=3.0)
                log(f"[INBOUND] hangup reply: ok={hresp.get('ok')} msg={hresp.get('msg')}")
            except Exception as e:
                log(f"[INBOUND] hangup error: {e}")
        return 0 if answered else 0
    finally:
        if audio:
            audio.stop()
        client.close()


def cmd_outbound(args: argparse.Namespace) -> int:
    """
    テスト2: 内線からの外部発信待ち受け (dial イベント -> dial_route)
    未設定番号のダイヤルを待ち受け、指定モードに応じて DUPLEX 接続 / reject / timeout を検証する。
    """
    local_ip = args.local_ip or detect_local_ip(args.host)
    client = MgmtClient(args.host, args.port, args.token, verbose=args.verbose)
    stop_flag = threading.Event()

    # line_id -> (DuplexAudioSession, port)
    active_sessions: Dict[int, Tuple[DuplexAudioSession, int]] = {}
    used_ports: set = set()
    next_port = args.base_port

    def _alloc_port(vext_ports: set) -> int:
        nonlocal next_port
        for _ in range(100):
            p = next_port
            next_port += 1
            if next_port > 65000:
                next_port = args.base_port
            if p not in used_ports and p not in vext_ports:
                return p
        raise RuntimeError("No free UDP port available")

    def _sigint(_signum: int, _frame: Any) -> None:
        stop_flag.set()

    signal.signal(signal.SIGINT, _sigint)

    try:
        client.connect()

        # 起動時に stat で VEXT 予約ポートを把握しておく
        vext_ports: set = set()
        st = client.send_cmd("stat")
        if st.get("ok"):
            vexts = st.get("status", {}).get("virtual_exts", {})
            for vext, vcfg in vexts.items():
                vp = parse_vext_port(vcfg.get("file", ""))
                if vp is not None:
                    vext_ports.add(vp)
            log(f"[OUTBOUND] PBX VEXT reserved ports: {sorted(vext_ports) if vext_ports else 'none'}")

        log(
            f"[OUTBOUND] 待ち受け開始: action={args.action}, base_port={args.base_port}, "
            f"local_ip={local_ip}, audio={args.audio}"
        )
        if args.action == "duplex":
            log("[OUTBOUND] 内線(Line 1..3)から未設定番号をダイヤルすると DUPLEX 発信へルーティングします (Ctrl+C で終了)")
        elif args.action == "reject":
            log("[OUTBOUND] 未設定番号ダイヤルを受信したら即座に action='reject' を返します (Ctrl+C で終了)")
        elif args.action == "timeout":
            log("[OUTBOUND] 未設定番号ダイヤルを受信しても応答せず、3秒タイムアウト -> NO_ROUTE を確認します (Ctrl+C で終了)")
        elif args.action == "conflict":
            log("[OUTBOUND] 未設定番号ダイヤルに対して意図的に競合ポートを指定し、エラー -> NO_ROUTE を確認します (Ctrl+C で終了)")

        while not stop_flag.is_set() and not client.disconnected_ev.is_set():
            ev = client.wait_event(
                ("dial", "dial_route_result", "stream_open", "stream_close", "line_state"),
                timeout=0.5,
            )
            if ev is None:
                continue

            ename = ev.get("event")
            if ename == "line_state":
                log(
                    f"[EVENT] line_state Line-{ev.get('line_id')}(Ext:{ev.get('ext')}) "
                    f"{ev.get('prev_state')} -> {ev.get('state')}"
                )
            elif ename == "dial":
                lid = ev.get("line_id")
                ext = ev.get("ext")
                num = ev.get("number")
                ttype = ev.get("target_type")
                rwait = ev.get("routing_wait")
                rid = ev.get("route_id")
                log(
                    f"[EVENT] dial Line-{lid}(Ext:{ext}) number='{num}' "
                    f"target_type={ttype} routing_wait={rwait} route_id={rid}"
                )
                if not rwait or rid is None:
                    continue

                if args.action == "timeout":
                    log(f"[OUTBOUND] mode=timeout: route_id={rid} に対して応答をスキップします (3秒待機)...")
                    continue

                if args.action == "reject" or (args.reject_prefix and str(num).startswith(args.reject_prefix)):
                    resp = client.send_cmd("dial_route", line_id=lid, route_id=rid, action="reject")
                    log(f"[OUTBOUND] dial_route(reject) reply: ok={resp.get('ok')} msg={resp.get('msg')}")
                    continue

                if args.action == "conflict":
                    bad_port = args.conflict_port
                    if bad_port is None:
                        bad_port = next(iter(vext_ports), None)
                    if bad_port is None:
                        log("[OUTBOUND] WARN: VEXT予約ポートが無いため --conflict-port を指定してください (5000で代用)")
                        bad_port = 5000
                    to_spec = format_duplex_spec(bad_port, local_ip, bad_port)
                    resp = client.send_cmd(
                        "dial_route", line_id=lid, route_id=rid, action="duplex", to=to_spec
                    )
                    log(f"[OUTBOUND] dial_route(conflict {to_spec}) reply: ok={resp.get('ok')} msg={resp.get('msg')}")
                    continue

                # 通常 DUPLEX ルーティング
                port = _alloc_port(vext_ports)
                local_udp = port if args.local_port_offset == 0 else (port + args.local_port_offset)
                to_spec = format_duplex_spec(port, local_ip, local_udp)
                if args.delay_ms > 0:
                    time.sleep(args.delay_ms / 1000.0)
                resp = client.send_cmd(
                    "dial_route", line_id=lid, route_id=rid, action="duplex", to=to_spec
                )
                log(f"[OUTBOUND] dial_route(duplex) reply: ok={resp.get('ok')} msg={resp.get('msg')}")
                if resp.get("ok"):
                    used_ports.add(port)
                    # オプション: 擬似呼出音 (RBT) テスト
                    if args.rbt_ms > 0:
                        log(f"[OUTBOUND] 擬似呼出音 (tone rbt {args.rbt_ms}ms) を送出します")
                        tresp = client.send_cmd("tone", line_id=lid, tone="rbt", duration_ms=args.rbt_ms)
                        log(f"[OUTBOUND] tone reply: ok={tresp.get('ok')} msg={tresp.get('msg')}")

            elif ename == "dial_route_result":
                log(
                    f"[EVENT] dial_route_result Line-{ev.get('line_id')}(Ext:{ev.get('ext')}) "
                    f"route_id={ev.get('route_id')} number='{ev.get('number')}' result={ev.get('result')}"
                )
            elif ename == "stream_open":
                lid = ev.get("line_id")
                port = int(ev.get("port", 0))
                tx_port = int(ev.get("tx_port", port))
                log(
                    f"[EVENT] stream_open Line-{lid} UDP:{port} -> "
                    f"{ev.get('tx_host')}:{tx_port} (route_id={ev.get('route_id')})"
                )
                if lid is not None and ev.get("duplex"):
                    if lid in active_sessions:
                        old_sess, old_p = active_sessions.pop(lid)
                        old_sess.stop()
                        used_ports.discard(old_p)
                    sess = DuplexAudioSession(
                        pico_host=args.host,
                        pico_rx_port=port,
                        local_port=tx_port,
                        mode=args.audio,
                        tone_hz=args.tone_hz,
                        echo_delay_ms=args.echo_delay_ms,
                        label=f"OUT-L{lid}",
                    )
                    sess.start()
                    active_sessions[lid] = (sess, port)
            elif ename == "stream_close":
                lid = ev.get("line_id")
                port = int(ev.get("port", 0))
                log(f"[EVENT] stream_close Line-{lid} UDP:{port} (last={ev.get('last')})")
                if lid in active_sessions:
                    sess, old_p = active_sessions.pop(lid)
                    sess.stop()
                    used_ports.discard(old_p)
                else:
                    used_ports.discard(port)

        return 0
    finally:
        for lid, (sess, _p) in list(active_sessions.items()):
            sess.stop()
            if not client.disconnected_ev.is_set():
                try:
                    client.send_cmd("hangup", line_id=lid, wait_timeout=2.0)
                except Exception:
                    pass
        client.close()


def cmd_check(args: argparse.Namespace) -> int:
    """
    テスト3: エラー系・競合チェックの自動検証 (受話器操作不要)
      - stat 取得
      - VEXT 予約ポート (STREAM / DUPLEX) に対する originate 拒否確認
      - 不正 DUPLEX 書式の拒否確認
      - Line 4 (ADC非対応) に対する originate DUPLEX 拒否確認
      - 未待機状態での dial_route 拒否確認
      - (オプション --ring-conflict) 鳴動中ポート予約競合の確認 (即キャンセル)
    """
    local_ip = args.local_ip or detect_local_ip(args.host)
    client = MgmtClient(args.host, args.port, args.token, verbose=args.verbose)
    passed = 0
    failed = 0
    skipped = 0

    def report(name: str, ok: Optional[bool], detail: str) -> None:
        nonlocal passed, failed, skipped
        if ok is None:
            skipped += 1
            log(f"[SKIP] {name}: {detail}")
        elif ok:
            passed += 1
            log(f"[PASS] {name}: {detail}")
        else:
            failed += 1
            log(f"[FAIL] {name}: {detail}")

    try:
        client.connect()
        st = client.send_cmd("stat")
        if not st.get("ok"):
            report("stat", False, f"stat failed: {st}")
            return 1

        status = st.get("status", {})
        lines = status.get("lines", [])
        vexts = status.get("virtual_exts", {})
        report("stat", True, f"ver={status.get('version')} lines={len(lines)} vexts={len(vexts)} free_ram={status.get('free_ram')}")

        # IDLE な Line 1..3 と Line 4 を探索
        idle_123 = [l for l in lines if l["line_id"] in (1, 2, 3) and l["state"] == "IDLE"]
        idle_l4 = [l for l in lines if l["line_id"] == 4 and l["state"] == "IDLE"]

        if not idle_123:
            report("idle_line_1_3", None, "IDLE な Line 1..3 がないため一部テストをスキップ")
        else:
            ext1 = idle_123[0]["ext"]

            # 1. 不正 DUPLEX 書式
            r = client.send_cmd("originate", **{"from": ext1, "to": "DUPLEX:bad_port:192.168.1.1"})
            report("originate_invalid_duplex_syntax", (r.get("ok") is False), f"msg={r.get('msg')}")

            # 2. VEXT 予約ポート競合チェック
            vext_stream_items = []
            for vext, vcfg in sorted(vexts.items()):
                vp = parse_vext_port(vcfg.get("file", ""))
                if vp is not None:
                    vext_stream_items.append((vext, vp, vcfg.get("file")))

            if not vext_stream_items:
                report("originate_vext_port_conflict", None, "STREAM/DUPLEX 設定済みの仮想内線(VEXT)がありません")
            else:
                for vext, vp, vfile in vext_stream_items:
                    spec = format_duplex_spec(vp, local_ip, vp)
                    r = client.send_cmd("originate", **{"from": ext1, "to": spec})
                    ok = (r.get("ok") is False) and (str(vp) in str(r.get("msg", "")))
                    report(
                        f"originate_vext_conflict(VEXT:{vext} {vfile})",
                        ok,
                        f"ok={r.get('ok')} msg={r.get('msg')}",
                    )

            # 3. 未待機状態での dial_route 拒否確認
            r = client.send_cmd(
                "dial_route",
                line_id=idle_123[0]["line_id"],
                route_id=9999,
                action="duplex",
                to=format_duplex_spec(6123, local_ip, 6123),
            )
            report("dial_route_when_not_routing", (r.get("ok") is False), f"msg={r.get('msg')}")

            # 4. 鳴動予約中ポート競合チェック (--ring-conflict 指定時のみ、一瞬だけ鳴動させて即 hangup)
            if args.ring_conflict:
                if len(idle_123) < 2:
                    report("originate_ringing_port_conflict", None, "IDLE な Line 1..3 が2回線以上必要です")
                else:
                    ext_a = idle_123[0]["ext"]
                    ext_b = idle_123[1]["ext"]
                    vports = {vp for _, vp, _ in vext_stream_items}
                    test_port = args.test_port
                    while test_port in vports:
                        test_port += 1
                    spec = format_duplex_spec(test_port, local_ip, test_port)
                    r1 = client.send_cmd("originate", **{"from": ext_a, "to": spec, "timeout": 10})
                    try:
                        if not r1.get("ok"):
                            report("originate_ringing_port_conflict", False, f"1本目 originate 失敗: {r1.get('msg')}")
                        else:
                            r2 = client.send_cmd("originate", **{"from": ext_b, "to": spec, "timeout": 10})
                            ok = (r2.get("ok") is False) and (str(test_port) in str(r2.get("msg", "")))
                            report("originate_ringing_port_conflict", ok, f"2本目 ok={r2.get('ok')} msg={r2.get('msg')}")
                    finally:
                        client.send_cmd("hangup", ext=ext_a)

        # 5. Line 4 DUPLEX 拒否確認
        if not idle_l4:
            report("originate_line4_duplex_denied", None, "Line 4 が IDLE ではないためスキップ")
        else:
            ext4 = idle_l4[0]["ext"]
            spec = format_duplex_spec(args.test_port, local_ip, args.test_port)
            r = client.send_cmd("originate", **{"from": ext4, "to": spec})
            ok = (r.get("ok") is False) and ("1..3" in str(r.get("msg", "")))
            report("originate_line4_duplex_denied", ok, f"ok={r.get('ok')} msg={r.get('msg')}")

        log(f"=== Check Summary: PASS={passed}, FAIL={failed}, SKIP={skipped} ===")
        return 0 if failed == 0 else 1
    finally:
        client.close()


def cmd_monitor(args: argparse.Namespace) -> int:
    """
    テスト4: リアルタイムイベント監視 + 簡易対話シェル
    """
    client = MgmtClient(args.host, args.port, args.token, verbose=args.verbose)

    def _on_ev(ev: Dict[str, Any]) -> None:
        log(f"[EVENT] {json.dumps(ev, ensure_ascii=False)}")

    client.set_event_callback(_on_ev)

    try:
        client.connect()
        log("[MONITOR] イベント監視中。コマンド入力可 (例: stat / originate 11 DUPLEX:6000:IP / dial_route 1 1 duplex DUPLEX:... / dial_route 1 1 reject / hangup 11 / quit)")
        while not client.disconnected_ev.is_set():
            try:
                line = input()
            except (EOFError, KeyboardInterrupt):
                break
            parts = line.strip().split()
            if not parts:
                continue
            cmd = parts[0].lower()
            if cmd in ("quit", "exit"):
                break
            try:
                if cmd == "stat":
                    r = client.send_cmd("stat")
                elif cmd == "originate" and len(parts) >= 3:
                    to_timeout = int(parts[3]) if len(parts) >= 4 else 20
                    r = client.send_cmd("originate", **{"from": parts[1], "to": parts[2], "timeout": to_timeout})
                elif cmd == "dial_route" and len(parts) >= 4:
                    kw: Dict[str, Any] = {
                        "line_id": int(parts[1]),
                        "route_id": int(parts[2]),
                        "action": parts[3],
                    }
                    if len(parts) >= 5:
                        kw["to"] = parts[4]
                    r = client.send_cmd("dial_route", **kw)
                elif cmd == "hangup" and len(parts) >= 2:
                    r = client.send_cmd("hangup", ext=parts[1])
                elif cmd == "tone" and len(parts) >= 3:
                    dur = int(parts[3]) if len(parts) >= 4 else 0
                    r = client.send_cmd("tone", ext=parts[1], tone=parts[2], duration_ms=dur)
                elif cmd == "raw":
                    raw_obj = json.loads(line.strip()[3:].strip())
                    r = client.send_cmd(raw_obj.pop("cmd"), **raw_obj)
                else:
                    log("[HELP] stat | originate <from> <to> [timeout] | dial_route <line_id> <route_id> <duplex|reject> [to] | hangup <ext> | tone <ext> <dt|bt|rbt|stop> [ms] | raw <json> | quit")
                    continue
                log(f"[REPLY] {json.dumps(r, ensure_ascii=False)}")
            except Exception as e:
                log(f"[ERR] {e}")
        return 0
    finally:
        client.close()


# --- CLI エントリポイント ---

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Pico 2W Analog PBX 管理I/F (originate DUPLEX / dial_route) テストツール"
    )
    p.add_argument("--host", required=True, help="Pico 2W PBX の IP アドレス")
    p.add_argument("--port", type=int, default=5050, help="管理I/F TCP ポート (既定: 5050)")
    p.add_argument("--token", default="", help="管理I/F 認証トークン (未設定時は空)")
    p.add_argument("--local-ip", default="", help="PC側IPアドレス (省略時は経路から自動検出)")
    p.add_argument("-v", "--verbose", action="store_true", help="送受信した全 NDJSON を表示")

    sub = p.add_subparsers(dest="subcmd", required=True)

    # 1. inbound (originate -> DUPLEX)
    p_in = sub.add_parser("inbound", help="外部着信テスト: originate で内線を鳴動させ DUPLEX 通話へ移行")
    p_in.add_argument("--ext", required=True, help="呼び出す内線番号 (Line 1..3)")
    p_in.add_argument("--rx-port", type=int, default=6000, help="Pico 側 UDP 待ち受けポート (既定: 6000)")
    p_in.add_argument("--local-port", type=int, default=None, help="PC 側 UDP 待ち受けポート (省略時は --rx-port と同値)")
    p_in.add_argument("--timeout", type=int, default=20, help="呼出タイムアウト秒 (既定: 20)")
    p_in.add_argument("--audio", choices=("echo", "tone", "none"), default="echo", help="通話中のUDP音声モード (既定: echo)")
    p_in.add_argument("--tone-hz", type=float, default=440.0, help="tone モード時の周波数 Hz (既定: 440)")
    p_in.add_argument("--echo-delay-ms", type=int, default=200, help="echo モード時の折り返し遅延 ms (既定: 200)")
    p_in.set_defaults(func=cmd_inbound)

    # 2. outbound (dial -> dial_route)
    p_out = sub.add_parser("outbound", help="外部発信テスト: 未設定番号の dial を待ち受けて dial_route で応答")
    p_out.add_argument(
        "--action",
        choices=("duplex", "reject", "timeout", "conflict"),
        default="duplex",
        help="dial 受信時の応答動作 (既定: duplex)",
    )
    p_out.add_argument("--base-port", type=int, default=6100, help="割り当て開始 UDP ポート (既定: 6100)")
    p_out.add_argument("--local-port-offset", type=int, default=0, help="PC側UDPポートのオフセット (0=Picoと同ポート)")
    p_out.add_argument("--reject-prefix", default="", help="このプレフィックスの番号だけ reject を返す (例: 099)")
    p_out.add_argument("--conflict-port", type=int, default=None, help="action=conflict 時に指定する競合ポート (省略時はVEXTから自動選択)")
    p_out.add_argument("--delay-ms", type=int, default=0, help="dial 受信から dial_route 送信までの意図的遅延 ms")
    p_out.add_argument("--rbt-ms", type=int, default=0, help="DUPLEX 確立後に tone rbt を鳴らす時間 ms (0=無効)")
    p_out.add_argument("--audio", choices=("echo", "tone", "none"), default="echo", help="通話中のUDP音声モード (既定: echo)")
    p_out.add_argument("--tone-hz", type=float, default=440.0, help="tone モード時の周波数 Hz (既定: 440)")
    p_out.add_argument("--echo-delay-ms", type=int, default=200, help="echo モード時の折り返し遅延 ms (既定: 200)")
    p_out.set_defaults(func=cmd_outbound)

    # 3. check (自動エラー・競合検証)
    p_chk = sub.add_parser("check", help="ポート競合・Line 4拒否・書式エラー等の自動チェック")
    p_chk.add_argument("--test-port", type=int, default=6200, help="テスト用空きポート候補 (既定: 6200)")
    p_chk.add_argument(
        "--ring-conflict",
        action="store_true",
        help="鳴動中ポート予約競合テストも実行する (Line 1..3 の1回線が一瞬だけ鳴動します)",
    )
    p_chk.set_defaults(func=cmd_check)

    # 4. monitor (イベント監視 + 対話シェル)
    p_mon = sub.add_parser("monitor", help="リアルタイムイベント監視 & 対話コマンド実行")
    p_mon.set_defaults(func=cmd_monitor)

    return p


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except (OSError, RuntimeError, TimeoutError) as e:
        log(f"[ERROR] {e}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
