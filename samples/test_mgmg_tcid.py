#!/usr/bin/env python3
"""
Pico PBX 管理インタフェース サンプルクライアント
注意:このコードは管理インタフェースを使うクライアント用。cPythonでLinuxマシン等で動作させる用。
  指定した回線で任意の数字列(最大12桁)をTCID音声で割り込み読み上げするテスト用。
  オフフック中であれば通話中や再生中でも「横入り」で数字読み上げを流せる。
  ただし、アナログ通話中は回路(インピーダンス)の関係上、音声はかなり小さい(この使用はあまり想定していない)。
  管理インタフェースを使用し、数字読み上げ(TCID)を交換機に生成させたい場合の参考に。
"""

import json
import socket
import sys
import threading

# ==========================================
# 接続先設定（環境に合わせて変更してください）
# ==========================================
PBX_HOST = "192.168.1.100"
PBX_PORT = 5050
PBX_TOKEN = "my-secret-token"  # トークン未設定の場合は空文字 ""

CMD_TIMEOUT_SEC = 5.0
MAX_DIGITS = 12


class MgmtClient:
    def __init__(self, host: str, port: int, token: str = ""):
        self.host = host
        self.port = port
        self.token = token
        self.sock: socket.socket | None = None
        self.running = False
        self.show_events = True

        self._send_lock = threading.Lock()
        self._pending_lock = threading.Lock()
        self._pending: dict[int, tuple[threading.Event, dict]] = {}
        self._req_seq = 0

        self._hello_ev = threading.Event()
        self._hello_info: dict = {}
        self._rx_thread: threading.Thread | None = None

    def connect(self):
        self.sock = socket.create_connection((self.host, self.port), timeout=5.0)
        self.sock.settimeout(1.0)
        self.running = True
        self._rx_thread = threading.Thread(target=self._rx_loop, daemon=True)
        self._rx_thread.start()

        if not self._hello_ev.wait(timeout=5.0):
            raise TimeoutError("サーバから hello イベントを受信できませんでした。")

        ver = self._hello_info.get("version", "?")
        auth_req = bool(self._hello_info.get("auth_required", False))
        print(f"[INFO] 接続成功: {self.host}:{self.port} (PBX Ver.{ver}, auth={auth_req})")

        if auth_req:
            if not self.token:
                raise RuntimeError("サーバは認証トークンを要求していますが、PBX_TOKEN が空です。")
            resp = self.request("auth", token=self.token)
            if not resp.get("ok"):
                raise RuntimeError(f"認証失敗: {resp.get('msg') or resp.get('error')}")
            print("[INFO] トークン認証成功")

    def close(self):
        self.running = False
        if self.sock:
            try:
                self.sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                self.sock.close()
            except OSError:
                pass
            self.sock = None

    def _send_json(self, obj: dict):
        if not self.sock:
            raise ConnectionError("未接続です。")
        raw = (json.dumps(obj) + "\n").encode("utf-8")
        with self._send_lock:
            self.sock.sendall(raw)

    def request(self, cmd: str, **kwargs) -> dict:
        with self._pending_lock:
            self._req_seq += 1
            req_id = self._req_seq
            ev = threading.Event()
            holder: dict = {}
            self._pending[req_id] = (ev, holder)

        payload = {"id": req_id, "cmd": cmd}
        payload.update(kwargs)
        try:
            self._send_json(payload)
            if not ev.wait(timeout=CMD_TIMEOUT_SEC):
                raise TimeoutError(f"コマンド '{cmd}' がタイムアウトしました。")
            return holder["resp"]
        finally:
            with self._pending_lock:
                self._pending.pop(req_id, None)

    def _rx_loop(self):
        buf = bytearray()
        while self.running and self.sock:
            try:
                chunk = self.sock.recv(1024)
            except socket.timeout:
                continue
            except OSError:
                break

            if not chunk:
                print("\n[WARN] サーバから切断されました。")
                self.running = False
                break

            buf.extend(chunk)
            while True:
                nl = buf.find(b"\n")
                if nl < 0:
                    break
                line = bytes(buf[:nl]).decode("utf-8", errors="replace").strip()
                del buf[: nl + 1]
                if line:
                    self._handle_line(line)

        # 待機中のリクエストを解放
        with self._pending_lock:
            for ev, holder in self._pending.values():
                holder.setdefault("resp", {"ok": False, "msg": "Disconnected"})
                ev.set()

    def _handle_line(self, line: str):
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            print(f"\n[RAW] {line}")
            return

        # 応答メッセージ (id 一致)
        req_id = msg.get("id")
        if req_id is not None:
            with self._pending_lock:
                entry = self._pending.get(req_id)
            if entry:
                ev, holder = entry
                holder["resp"] = msg
                ev.set()
                return

        # イベントメッセージ
        event = msg.get("event")
        if event == "hello":
            self._hello_info = msg
            self._hello_ev.set()
            return
        if event == "ping":
            try:
                self._send_json({"cmd": "pong"})
            except OSError:
                pass
            return

        if self.show_events:
            print(f"\n[EVENT] {json.dumps(msg, ensure_ascii=False)}")


def print_reply(resp: dict):
    status = "OK" if resp.get("ok") else "ERR"
    msg = resp.get("msg") or resp.get("error") or ""
    print(f"  -> [{status}] {msg}")


def show_status(client: MgmtClient):
    resp = client.request("stat")
    if not resp.get("ok"):
        print_reply(resp)
        return

    st = resp.get("status", {})
    print(f"\n--- PBX Status (Ver.{st.get('version', '?')}, Free RAM: {st.get('free_ram', '?')} B) ---")
    for l in st.get("lines", []):
        hook = "OFF" if l.get("offhook") else "ON "
        extra = ""
        if l.get("connected_line_id") is not None:
            extra = f" -> L{l['connected_line_id']}(Ext:{l.get('connected_ext')})"
        elif l.get("playing_file"):
            extra = f" -> {l['playing_file']}"
        print(f"  L{l['line_id']} [Ext:{l['ext']}] : {l['state']:<9} | Hook:{hook}{extra}")
    print("--------------------------------------------------")


def select_line(current_line: int) -> int:
    val = input(f"対象回線番号を入力 (1-4) [現在: L{current_line}]: ").strip()
    if not val:
        return current_line
    try:
        n = int(val)
        if 1 <= n <= 4:
            return n
    except ValueError:
        pass
    print("  -> 1〜4 の数値を指定してください。")
    return current_line


def send_tcid(client: MgmtClient, line_id: int, digits: str):
    resp = client.request("tcid", line_id=line_id, digits=digits)
    print_reply(resp)


def send_tone(client: MgmtClient, line_id: int, tone: str, duration_ms: int = 0):
    resp = client.request("tone", line_id=line_id, tone=tone, duration_ms=duration_ms)
    print_reply(resp)


def main():
    client = MgmtClient(PBX_HOST, PBX_PORT, PBX_TOKEN)
    try:
        client.connect()
    except Exception as e:
        print(f"[ERR] 接続エラー: {e}")
        sys.exit(1)

    target_line = 1

    try:
        show_status(client)
        while client.running:
            ev_str = "ON" if client.show_events else "OFF"
            print(f"\n=== TCID Test Menu (対象: Line {target_line} / イベント表示: {ev_str}) ===")
            print("  1) 短桁テスト    ('12')")
            print("  2) 4桁テスト     ('1234')")
            print("  3) 全数字テスト  ('0123456789')")
            print("  4) 最大12桁テスト ('090123456789')")
            print("  5) 任意の数字列を読み上げ (1〜12桁 / stop)")
            print("  6) 読み上げ停止  (stop)")
            print("  7) 排他テスト: DT 1秒送出 (TCID再生中に押すと replaced 確認)")
            print("  8) 境界エラーテスト (13桁 '1234567890123' を送信)")
            print("  l) 対象回線を変更 (L1〜L4)")
            print("  s) 回線ステータス確認 (stat)")
            print("  e) 非同期イベント表示 ON/OFF 切替")
            print("  q) 終了")

            choice = input("選択 > ").strip().lower()
            if not client.running:
                break

            if choice == "1":
                send_tcid(client, target_line, "12")
            elif choice == "2":
                send_tcid(client, target_line, "1234")
            elif choice == "3":
                send_tcid(client, target_line, "0123456789")
            elif choice == "4":
                send_tcid(client, target_line, "090123456789")
            elif choice == "5":
                d = input(f"読み上げる数字列 (1〜{MAX_DIGITS}桁, または stop): ").strip()
                if not d:
                    print("  -> 入力が空です。停止する場合は 'stop' を指定するか 6) を使ってください。")
                    continue
                send_tcid(client, target_line, d)
            elif choice == "6":
                send_tcid(client, target_line, "stop")
            elif choice == "7":
                send_tone(client, target_line, "dt", 1000)
            elif choice == "8":
                send_tcid(client, target_line, "1234567890123")
            elif choice == "l":
                target_line = select_line(target_line)
            elif choice == "s":
                show_status(client)
            elif choice == "e":
                client.show_events = not client.show_events
                print(f"  -> イベント表示を {'ON' if client.show_events else 'OFF'} にしました。")
            elif choice == "q":
                break
            elif choice == "":
                continue
            else:
                print("  -> 無効な選択です。")

    except (KeyboardInterrupt, EOFError):
        print("\n終了します。")
    finally:
        client.close()


if __name__ == "__main__":
    main()