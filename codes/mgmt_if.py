import socket
import select
import json
import time
from micropython import const
from web_ui import (
    ACL_DENY_ALL,
    ACL_FILTER,
    ACL_ALLOW_ALL,
    ACL_MODE_NAMES,
    compile_acl,
    match_acl_cidr,
    _close_quiet,
    _unregister_quiet,
    _is_would_block,
)

VERSION = "1.6.0"

_MGMT_MAX_CLIENTS = const(2)
_MGMT_RX_CHUNK = const(512)
_MGMT_MAX_LINE_LEN = const(1024)
_MGMT_TX_CHUNK = const(1024)
_MGMT_MAX_TX_QUEUE = const(24)
_MGMT_MAX_TX_BYTES = const(6144)
_MGMT_MAX_CMDS_PER_TICK = const(4)

_MGMT_AUTH_TIMEOUT_MS = const(5000)
_MGMT_PING_INTERVAL_MS = const(30000)
_MGMT_IDLE_TIMEOUT_MS = const(70000)
_MGMT_CLOSE_TIMEOUT_MS = const(4000)

_PING_RAW = b'{"event": "ping"}\n'

_log = print


class _MgmtClient:
    """管理I/Fの1クライアント接続状態"""

    def __init__(self, sock, ip, authed, now_ms):
        self.sock = sock
        self.sock.setblocking(False)
        self.ip = ip
        self.authed = authed
        self.subscribed = None  # None = 全イベント受信 / set = 指定イベントのみ
        self.rx_buf = bytearray()
        self.tx_queue = []
        self.tx_cur = b""
        self.tx_pos = 0
        self.tx_bytes = 0
        self.dropped_events = 0
        self.connected_ms = now_ms
        self.last_rx_ms = now_ms
        self.last_ping_ms = now_ms
        self.close_after_send = False
        self.close_deadline_ms = 0
        self.closed = False

    def close(self):
        self.closed = True
        _close_quiet(self.sock)
        self.sock = None
        self.rx_buf = None
        self.tx_queue.clear()
        self.tx_cur = b""
        self.tx_bytes = 0


class MgmtInterface:
    """TCP (NDJSON) リアルタイム管理インタフェース"""

    def __init__(self, pbx, stream_mgr, port, token="", allow=None):
        self.pbx = pbx
        self.stream_mgr = stream_mgr
        self.port = int(port)
        self.token = str(token or "")

        mode, exact, cidrs, rules = compile_acl(allow, strict=False, log_prefix="[MGMT]")
        self.acl_mode = mode
        self._acl_exact = exact
        self._acl_cidrs = cidrs
        self.acl_rules = rules

        self.server_sock = None
        self.poller = select.poll()
        self.clients = []
        self._rx_tmp = bytearray(_MGMT_RX_CHUNK)
        self._rx_mv = memoryview(self._rx_tmp)
        self._call_seq = 0
        self.running = False
        self.act_flag = False

        self.bind_ip = None
        self.last_error = None

        # hello応答用のバージョン文字列を起動時に1回だけ取得してキャッシュ（接続ごとのget_status呼び出しを防止）
        ver = getattr(pbx, "version", None)
        if ver is None:
            try:
                ver = pbx.get_status().get("version", "")
            except Exception:
                ver = ""
        self._pbx_version = str(ver)

    def _is_ip_allowed(self, ip):
        if self.acl_mode == ACL_ALLOW_ALL:
            return True
        if self.acl_mode == ACL_DENY_ALL:
            return False
        if ip in self._acl_exact:
            return True
        return match_acl_cidr(ip, self._acl_cidrs)

    def start(self, ip=None):
        if ip:
            self.bind_ip = ip
        self.stop()
        self.last_error = None
        if self.port <= 0:
            return False
        if self.acl_mode == ACL_DENY_ALL:
            _log("[MGMT] Not started: mgmt_allow is empty (all denied).")
            return False

        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind(("0.0.0.0", self.port))
            s.listen(_MGMT_MAX_CLIENTS)
            s.setblocking(False)
        except Exception as e:
            _close_quiet(s)
            self.last_error = str(e)
            _log(f"[MGMT] Failed to bind TCP:{self.port}: {e}")
            return False

        self.server_sock = s
        self.poller.register(s, select.POLLIN)
        self.running = True
        host = self.bind_ip if self.bind_ip else "0.0.0.0"
        auth_str = "token" if self.token else "none"
        _log(f"[MGMT] Listening on {host}:{self.port} (auth={auth_str}, acl={len(self.acl_rules)})")
        return True

    def get_acl_mode_name(self):
        return ACL_MODE_NAMES[self.acl_mode]

    def set_acl(self, raw_list, active_wifi=False):
        """Web UI等から mgmt_allow を動的更新する（不正エントリはValueError）"""
        mode, exact, cidrs, rules = compile_acl(raw_list, strict=True, log_prefix="[MGMT]")
        self.acl_mode = mode
        self._acl_exact = exact
        self._acl_cidrs = cidrs
        self.acl_rules = rules

        if mode == ACL_DENY_ALL:
            _log("[MGMT] ACL: empty (all connections denied)")
            if self.running:
                self.stop()
            return

        if mode == ACL_ALLOW_ALL:
            _log("[MGMT] ACL: allow all (*)")
        else:
            _log(f"[MGMT] ACL: {len(rules)} rule(s) active -> {', '.join(rules)}")

        if self.running:
            # 新しいACLで不許可になった接続中クライアントを切断
            for c in list(self.clients):
                if not self._is_ip_allowed(c.ip):
                    _log(f"[MGMT] Disconnecting {c.ip} due to ACL update.")
                    self._remove_client(c)
        elif active_wifi and self.port > 0:
            self.start(self.bind_ip)

    def set_config(self, port=None, token=None, clear_token=False, active_wifi=False, http_port=80):
        """Web UI等からポート・認証トークンを動的更新する"""
        port_changed = False
        token_changed = False

        if port is not None:
            try:
                p = int(port)
            except (TypeError, ValueError):
                raise ValueError("Management port must be an integer (0 or 1024..65535).")
            if p != 0 and (p < 1024 or p > 65535):
                raise ValueError("Management port must be 0 (disabled) or 1024..65535.")
            if p > 0 and p == int(http_port):
                raise ValueError(f"Port {p} conflicts with Web UI HTTP port.")
            if p != self.port:
                self.port = p
                port_changed = True

        if clear_token:
            if self.token != "":
                self.token = ""
                token_changed = True
        elif token is not None:
            t = str(token)
            if len(t.encode("utf-8")) > 128:
                raise ValueError("Token must be 128 bytes or less.")
            if "\n" in t or "\r" in t:
                raise ValueError("Token cannot contain newline characters.")
            if t != self.token:
                self.token = t
                token_changed = True

        if self.port <= 0:
            if self.running:
                self.stop()
        elif port_changed:
            if active_wifi and self.acl_mode != ACL_DENY_ALL:
                if not self.start(self.bind_ip):
                    raise OSError(f"Failed to bind TCP:{self.port} ({self.last_error})")
            elif self.running:
                self.stop()
        elif token_changed and self.running:
            # トークン変更時は既存クライアントを切断して再認証を強制
            if self.clients:
                _log("[MGMT] Token updated. Disconnecting active clients for re-auth.")
                for c in list(self.clients):
                    self._remove_client(c)
        elif not self.running and active_wifi and self.acl_mode != ACL_DENY_ALL:
            self.start(self.bind_ip)

        return port_changed, token_changed

    def get_status_text(self):
        if self.port <= 0:
            return "Disabled (port=0)"
        if self.acl_mode == ACL_DENY_ALL:
            return f"Disabled (TCP:{self.port}, mgmt_allow empty)"
        if not self.running:
            return f"Waiting Wi-Fi (TCP:{self.port})"
        authed = 0
        for c in self.clients:
            if c.authed:
                authed += 1
        return f"TCP:{self.port} ({authed}/{len(self.clients)} clients, max={_MGMT_MAX_CLIENTS})"

    def get_web_status(self):
        now = time.ticks_ms()
        cli_list = []
        for c in self.clients:
            if c.closed:
                continue
            cli_list.append({
                "ip": c.ip,
                "authed": c.authed,
                "uptime_sec": time.ticks_diff(now, c.connected_ms) // 1000,
                "dropped": c.dropped_events,
            })
        return {
            "ok": True,
            "available": True,
            "running": self.running,
            "port": self.port,
            "token_set": bool(self.token),
            "token_len": len(self.token),
            "acl_mode": self.get_acl_mode_name(),
            "acl": list(self.acl_rules),
            "max_clients": _MGMT_MAX_CLIENTS,
            "clients": cli_list,
        }

    def stop(self):
        self.running = False
        for c in list(self.clients):
            self._remove_client(c)
        self.clients.clear()

        if self.server_sock:
            _unregister_quiet(self.poller, self.server_sock)
            _close_quiet(self.server_sock)
            self.server_sock = None

    def has_dial_client(self):
        """認証済みかつ 'dial' イベントを受信可能なクライアントが1件以上接続中ならTrue"""
        if not self.running or not self.clients:
            return False
        for c in self.clients:
            if not c.authed or c.closed or c.close_after_send:
                continue
            if c.subscribed is None or "dial" in c.subscribed:
                return True
        return False

    # --- PBX / StreamManager からのイベント受信口 ---
    def on_event(self, event_name, data):
        if not self.running or not self.clients:
            return

        payload = {"event": event_name}
        if isinstance(data, dict):
            payload.update(data)

        try:
            raw = (json.dumps(payload) + "\n").encode("utf-8")
        except Exception:
            return

        for c in self.clients:
            if not c.authed or c.closed or c.close_after_send:
                continue
            if c.subscribed is not None and event_name not in c.subscribed:
                continue
            self._enqueue_raw(c, raw)

    def _enqueue_json(self, client, obj):
        try:
            raw = (json.dumps(obj) + "\n").encode("utf-8")
        except Exception:
            return
        self._enqueue_raw(client, raw)

    def _enqueue_raw(self, client, raw):
        rlen = len(raw)
        if rlen > _MGMT_MAX_TX_BYTES:
            return

        while (
            client.tx_queue
            and (len(client.tx_queue) >= _MGMT_MAX_TX_QUEUE or client.tx_bytes + rlen > _MGMT_MAX_TX_BYTES)
        ):
            dropped = client.tx_queue.pop(0)
            client.tx_bytes -= len(dropped)
            client.dropped_events += 1

        client.tx_queue.append(raw)
        client.tx_bytes += rlen

    def _mark_close_after_send(self, client, now=None):
        """エラー応答送信後のクローズを予約し、以降の受信を停止してrx_bufを解放する"""
        if not client.close_after_send:
            client.close_after_send = True
            t = time.ticks_ms() if now is None else now
            client.close_deadline_ms = time.ticks_add(t, _MGMT_CLOSE_TIMEOUT_MS)
            _unregister_quiet(self.poller, client.sock)
            client.rx_buf = None

    # --- メインループ更新 (Core 0 / ノンブロッキング) ---
    def update(self):
        if not self.running or not self.server_sock:
            return

        now = time.ticks_ms()

        # 受信・新規接続イベント
        for sock_obj, ev in self.poller.ipoll(0):
            if sock_obj is self.server_sock:
                self._accept_client(now)
                break
            client = self._find_client(sock_obj)
            if not client:
                continue
            if ev & (select.POLLERR | select.POLLHUP):
                self._remove_client(client)
                break
            if ev & select.POLLIN:
                self._handle_recv(client, now)
                if client.closed or client.close_after_send:
                    break

        # 残バッファ処理・送信フラッシュ・タイムアウト・Keepalive
        for i in range(len(self.clients) - 1, -1, -1):
            c = self.clients[i]
            if c.closed:
                continue

            if not c.close_after_send:
                # 前ティックで処理上限に達して残った行があれば継続処理
                if c.rx_buf and c.rx_buf.find(b"\n") >= 0:
                    self._process_rx_buf(c)
                    if c.closed:
                        continue

                # 未認証タイムアウト
                if not c.authed and not c.close_after_send:
                    if time.ticks_diff(now, c.connected_ms) >= _MGMT_AUTH_TIMEOUT_MS:
                        self._enqueue_json(c, {"ok": False, "error": "auth_timeout"})
                        self._mark_close_after_send(c, now)

                # アイドル時のKeepalive ping & 幽霊接続回収
                if c.authed and not c.close_after_send:
                    idle_ms = time.ticks_diff(now, c.last_rx_ms)
                    if idle_ms >= _MGMT_IDLE_TIMEOUT_MS:
                        _log(f"[MGMT] Client {c.ip} idle timeout. Closing.")
                        self._remove_client(c)
                        continue
                    if (
                        idle_ms >= _MGMT_PING_INTERVAL_MS
                        and time.ticks_diff(now, c.last_ping_ms) >= _MGMT_PING_INTERVAL_MS
                    ):
                        c.last_ping_ms = now
                        self._enqueue_raw(c, _PING_RAW)

            # 送信キュー吐き出し & クローズ待機タイムアウト監視
            if c.tx_cur or c.tx_queue:
                self._handle_send(c)
            if not c.closed and c.close_after_send:
                if (not c.tx_cur and not c.tx_queue) or time.ticks_diff(now, c.close_deadline_ms) >= 0:
                    self._remove_client(c)

    def _accept_client(self, now):
        try:
            conn, addr = self.server_sock.accept()
        except OSError:
            return

        src_ip = addr[0] if addr else ""
        if not self._is_ip_allowed(src_ip):
            _log(f"[MGMT] Denied connection from {src_ip}")
            _close_quiet(conn)
            return

        if len(self.clients) >= _MGMT_MAX_CLIENTS:
            _log(f"[MGMT] Rejected {src_ip}: max clients ({_MGMT_MAX_CLIENTS}) reached")
            _close_quiet(conn)
            return

        auth_req = bool(self.token)
        client = _MgmtClient(conn, src_ip, authed=(not auth_req), now_ms=now)
        self.clients.append(client)
        self.poller.register(conn, select.POLLIN)
        _log(f"[MGMT] Client connected: {src_ip} (auth_required={auth_req})")

        self._enqueue_json(client, {
            "event": "hello",
            "version": self._pbx_version,
            "auth_required": auth_req,
        })

    def _find_client(self, sock_obj):
        for c in self.clients:
            if c.sock is sock_obj:
                return c
        return None

    def _remove_client(self, client):
        ip = client.ip
        _unregister_quiet(self.poller, client.sock)
        client.close()
        if client in self.clients:
            self.clients.remove(client)
            _log(f"[MGMT] Client disconnected: {ip}")

    def _handle_recv(self, client, now):
        if client.closed or client.close_after_send:
            return

        try:
            n = client.sock.readinto(self._rx_tmp)
        except OSError as e:
            if _is_would_block(e):
                return
            self._remove_client(client)
            return

        if n is None:
            return
        if n == 0:
            self._remove_client(client)
            return

        client.last_rx_ms = now
        self.act_flag = True
        client.rx_buf.extend(self._rx_mv[:n])
        self._process_rx_buf(client)

    def _process_rx_buf(self, client):
        processed = 0
        while processed < _MGMT_MAX_CMDS_PER_TICK and not client.closed and not client.close_after_send:
            nl = client.rx_buf.find(b"\n")
            if nl < 0:
                if len(client.rx_buf) > _MGMT_MAX_LINE_LEN:
                    self._enqueue_json(client, {"ok": False, "error": "line_too_long"})
                    self._mark_close_after_send(client)
                break

            try:
                line_str = str(memoryview(client.rx_buf)[:nl], "utf-8").strip()
            except UnicodeError:
                line_str = None

            # MicroPythonは del bytearray[:n] 非対応のためスライス再代入で消費する
            if nl + 1 < len(client.rx_buf):
                client.rx_buf = client.rx_buf[nl + 1:]
            else:
                client.rx_buf = bytearray()
            processed += 1

            if line_str is None:
                self._reply(client, None, False, msg="Invalid JSON")
                continue
            if not line_str:
                continue
            self._dispatch_line(client, line_str)

    def _handle_send(self, client):
        if not client.tx_cur:
            if not client.tx_queue:
                if client.close_after_send:
                    self._remove_client(client)
                return
            client.tx_cur = client.tx_queue.pop(0)
            client.tx_bytes -= len(client.tx_cur)
            client.tx_pos = 0

        end = client.tx_pos + _MGMT_TX_CHUNK
        if end > len(client.tx_cur):
            end = len(client.tx_cur)

        try:
            sent = client.sock.send(memoryview(client.tx_cur)[client.tx_pos:end])
        except OSError as e:
            if _is_would_block(e):
                return
            self._remove_client(client)
            return

        if not sent:
            return

        client.tx_pos += sent
        self.act_flag = True
        if client.tx_pos >= len(client.tx_cur):
            client.tx_cur = b""
            client.tx_pos = 0
            if client.close_after_send and not client.tx_queue:
                self._remove_client(client)

    def _reply(self, client, req_id, ok, cmd=None, msg=None, extra=None):
        resp = {"ok": bool(ok)}
        if req_id is not None:
            resp["id"] = req_id
        if cmd is not None:
            resp["cmd"] = cmd
        if msg is not None:
            resp["msg"] = msg
        if extra:
            resp.update(extra)
        self._enqueue_json(client, resp)

    def _next_call_id(self):
        self._call_seq += 1
        return f"c{self._call_seq}"

    def _cmd_auth(self, client, req_id, req):
        if not self.token:
            client.authed = True
            self._reply(client, req_id, True, cmd="auth", msg="Auth not required")
            return
        if str(req.get("token", "")) == self.token:
            client.authed = True
            _log(f"[MGMT] Client {client.ip} authenticated.")
            self._reply(client, req_id, True, cmd="auth", msg="Authenticated")
        else:
            _log(f"[MGMT] Auth failed from {client.ip}")
            self._reply(client, req_id, False, cmd="auth", msg="Invalid token")
            self._mark_close_after_send(client)

    def _cmd_subscribe(self, client, req_id, req):
        evs = req.get("events")
        if evs is None or evs == "*" or (isinstance(evs, list) and "*" in evs):
            client.subscribed = None
            self._reply(client, req_id, True, cmd="subscribe", extra={"events": ["*"]})
            return
        if not isinstance(evs, list):
            self._reply(client, req_id, False, cmd="subscribe", msg="events must be a list or '*'")
            return
        s = set(str(e) for e in evs if isinstance(e, str))
        client.subscribed = s
        self._reply(client, req_id, True, cmd="subscribe", extra={"events": sorted(s)})

    def _cmd_ring_play(self, client, req_id, req):
        ext = req.get("ext")
        source = req.get("source")
        if ext is None or not source:
            self._reply(client, req_id, False, cmd="ring_play", msg="'ext' and 'source' are required")
            return
        call_id = req.get("call_id") or self._next_call_id()
        ok, msg = self.pbx.originate_play(
            ext, source, timeout=req.get("timeout", 30), loop=bool(req.get("loop", False)), call_id=call_id
        )
        self._reply(client, req_id, ok, cmd="ring_play", msg=msg, extra={
            "call_id": call_id,
            "ext": str(ext),
        })

    def _cmd_originate(self, client, req_id, req):
        from_ext = req.get("from")
        to_ext = req.get("to")
        if from_ext is None or to_ext is None:
            self._reply(client, req_id, False, cmd="originate", msg="'from' and 'to' are required")
            return
        call_id = req.get("call_id") or self._next_call_id()
        ok, msg = self.pbx.originate_call(from_ext, to_ext, timeout=req.get("timeout", 20), call_id=call_id)
        self._reply(client, req_id, ok, cmd="originate", msg=msg, extra={
            "call_id": call_id,
            "from": str(from_ext),
            "to": str(to_ext),
        })

    def _cmd_dial_route(self, client, req_id, req):
        line_id = req.get("line_id")
        ext = req.get("ext")
        if line_id is None and ext is None:
            self._reply(client, req_id, False, cmd="dial_route", msg="'line_id' or 'ext' is required")
            return
        route_id = req.get("route_id")
        if route_id is None:
            self._reply(client, req_id, False, cmd="dial_route", msg="'route_id' is required")
            return
        action = req.get("action")
        if not action:
            self._reply(client, req_id, False, cmd="dial_route", msg="'action' is required")
            return
        ok, msg = self.pbx.route_dial(
            line_id=line_id,
            ext=ext,
            route_id=route_id,
            action=action,
            to=req.get("to"),
        )
        extra = {
            "route_id": route_id,
            "action": str(action).strip().lower(),
        }
        if line_id is not None:
            extra["line_id"] = line_id
        if ext is not None:
            extra["ext"] = str(ext)
        if req.get("to") is not None:
            extra["to"] = str(req.get("to"))
        self._reply(client, req_id, ok, cmd="dial_route", msg=msg, extra=extra)

    def _dispatch_line(self, client, line_str):
        try:
            req = json.loads(line_str)
        except Exception:
            self._reply(client, None, False, msg="Invalid JSON")
            return

        if not isinstance(req, dict):
            self._reply(client, None, False, msg="Command must be a JSON object")
            return

        req_id = req.get("id")
        cmd = str(req.get("cmd", "")).strip().lower()

        if cmd == "auth":
            self._cmd_auth(client, req_id, req)
            return

        if not client.authed:
            self._reply(client, req_id, False, cmd=cmd or None, msg="Unauthorized")
            return

        if cmd == "pong":
            return
        if cmd == "ping":
            self._reply(client, req_id, True, cmd="ping", extra={"pong": True})
            return
        if cmd == "subscribe":
            self._cmd_subscribe(client, req_id, req)
            return
        if cmd == "stat":
            self._reply(client, req_id, True, cmd="stat", extra={
                "status": self.pbx.get_status(),
                "streams": self.stream_mgr.get_status(),
            })
            return
        if cmd == "stream_eof":
            try:
                port = int(req.get("port"))
            except (TypeError, ValueError):
                self._reply(client, req_id, False, cmd="stream_eof", msg="Invalid port")
                return
            ok, msg = self.stream_mgr.mark_eof(port)
            self._reply(client, req_id, ok, cmd="stream_eof", msg=msg, extra={"port": port})
            return
        if cmd == "ring_play":
            self._cmd_ring_play(client, req_id, req)
            return
        if cmd == "originate":
            self._cmd_originate(client, req_id, req)
            return
        if cmd == "dial_route":
            self._cmd_dial_route(client, req_id, req)
            return
        if cmd == "hangup":
            ext = req.get("ext")
            line_id = req.get("line_id")
            if ext is None and line_id is None:
                self._reply(client, req_id, False, cmd="hangup", msg="'ext' or 'line_id' is required")
                return
            ok, msg = self.pbx.force_hangup(ext=ext, line_id=line_id)
            self._reply(client, req_id, ok, cmd="hangup", msg=msg)
            return
        if cmd == "tone":
            ext = req.get("ext")
            line_id = req.get("line_id")
            if ext is None and line_id is None:
                self._reply(client, req_id, False, cmd="tone", msg="'ext' or 'line_id' is required")
                return
            ok, msg = self.pbx.control_tone(
                line_id=line_id,
                ext=ext,
                tone=req.get("tone", "dt"),
                duration_ms=req.get("duration_ms", 0),
            )
            self._reply(client, req_id, ok, cmd="tone", msg=msg)
            return
        if cmd == "tcid":
            ext = req.get("ext")
            line_id = req.get("line_id")
            if ext is None and line_id is None:
                self._reply(client, req_id, False, cmd="tcid", msg="'ext' or 'line_id' is required")
                return
            if "digits" not in req:
                self._reply(client, req_id, False, cmd="tcid", msg="'digits' is required")
                return
            ok, msg = self.pbx.control_tcid(
                line_id=line_id,
                ext=ext,
                digits=req.get("digits", ""),
            )
            self._reply(client, req_id, ok, cmd="tcid", msg=msg)
            return

        self._reply(client, req_id, False, cmd=cmd or None, msg=f"Unknown command: '{cmd}'")


def create(pbx, stream_mgr, cfg, log_fn=None):
    """web_ui.py から呼ばれるプラグインファクトリ。port=0 でもインスタンスを返しWeb UIから有効化可能にする。"""
    global _log
    if log_fn is not None:
        _log = log_fn

    try:
        http_port = int(cfg.get("port", 80) or 80)
    except (TypeError, ValueError):
        http_port = 80

    try:
        port = int(cfg.get("mgmt_port", 0) or 0)
    except (TypeError, ValueError):
        port = 0
    if port != 0 and (port < 1024 or port > 65535 or port == http_port):
        _log(f"[MGMT] WARN: Invalid or conflicting mgmt_port ({port}). Disabled.")
        port = 0

    token = str(cfg.get("mgmt_token") or "")
    allow = cfg.get("mgmt_allow")
    return MgmtInterface(pbx, stream_mgr, port=port, token=token, allow=allow)
