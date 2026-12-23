#!/usr/bin/env python3
"""
Pico PBX 管理インタフェース サンプルクライアント3 (Click-to-Call)
注意: このコードは管理インタフェースを使うクライアント用。cPythonでLinuxマシン等で動作させる用。
- 起動すると originate コマンドで発信元内線(201)を鳴動させる
- 発信元内線(201)が応答すると、PBXが自動的に接続先内線(203)へダイヤルする
- WAIT_FOR_CONNECTED=True の場合、203との通話確立(CONNECTED)または中断まで見届けて終了する
- 指定時間(20秒)内に201が応答しなければPBX側で自動切断(no_answer)され、クライアントも終了する
"""

import json
import os
import socket
import sys
import threading
import time

# ============================================================
# 設定セクション（環境に合わせて変更してください）
# ============================================================
PICO_IP = "192.168.1.50"        # Pico PBX のIPアドレス
MGMT_PORT = 5050                # 管理インタフェースのTCPポート (wifi_config.json の mgmt_port)
MGMT_TOKEN = "my-secret-token"  # 認証トークン (不要な場合は "")

FROM_EXT = "201"                # 最初に呼び出す物理内線番号 (IDLE であること)
TO_EXT = "203"                  # 接続先の物理内線番号または仮想内線番号
RING_TIMEOUT_SEC = 20           # FROM_EXT 側の無応答タイムアウト秒数 (1..120, 既定20)

WAIT_FOR_CONNECTED = True       # True: 203との通話確立(CONNECTED)まで待機 / False: 201応答時点で終了

DEBUG_JSON = True               # True で送受信JSONを標準出力へダンプ
MASK_AUTH_TOKEN = True          # True で auth コマンドのトークンを伏せ字にする
# ============================================================


class ClickToCallClient:
    def __init__(self):
        self.sock: socket.socket | None = None
        self.send_lock = threading.Lock()
        self.req_id = 0

        # この実行で発行する一意な call_id
        self.call_id = f"c2c_{os.getpid()}_{int(time.time())}"
        self.state = "INIT"  # INIT -> AUTHING -> RINGING -> CALLING_TO -> DONE
        self.ring_started_at = 0.0
        self.exit_code = 0

    def next_id(self) -> int:
        self.req_id += 1
        return self.req_id

    def _dump_json(self, direction: str, obj: dict):
        if not DEBUG_JSON:
            return
        view = obj
        if MASK_AUTH_TOKEN and direction == ">>" and obj.get("cmd") == "auth" and "token" in obj:
            view = dict(obj)
            view["token"] = "***"
        print(f"[JSON {direction}] {json.dumps(view, ensure_ascii=False)}")

    def send_json(self, obj: dict) -> bool:
        """NDJSON形式で1行送信（スレッドセーフ）"""
        raw = (json.dumps(obj) + "\n").encode("utf-8")
        with self.send_lock:
            if self.sock is None:
                return False
            self._dump_json(">>", obj)
            try:
                self.sock.sendall(raw)
                return True
            except OSError as e:
                print(f"[TX ERR] {e}")
                return False

    def _start_originate(self):
        """必要なイベントを購読し、originate で代理発信を開始する"""
        events = ["call_result", "line_state"] if WAIT_FOR_CONNECTED else ["call_result"]
        self.send_json({
            "id": self.next_id(),
            "cmd": "subscribe",
            "events": events,
        })
        print(
            f"[CALL] 内線 {FROM_EXT} を呼び出し、応答後に内線 {TO_EXT} へ接続します "
            f"(timeout={RING_TIMEOUT_SEC}s)..."
        )
        self.state = "RINGING"
        self.ring_started_at = time.monotonic()
        self.send_json({
            "id": self.next_id(),
            "cmd": "originate",
            "from": str(FROM_EXT),
            "to": str(TO_EXT),
            "timeout": int(RING_TIMEOUT_SEC),
            "call_id": self.call_id,
        })

    def handle_message(self, msg: dict):
        self._dump_json("<<", msg)
        etype = msg.get("event")

        # --- コマンドレスポンス処理 ---
        if etype is None:
            cmd = msg.get("cmd")
            if cmd == "auth":
                if msg.get("ok"):
                    print("[MGMT] 認証成功。")
                    self._start_originate()
                else:
                    print(f"[MGMT ERR] 認証失敗: {msg.get('msg')}")
                    self.exit_code = 1
                    self.state = "DONE"
                return

            if cmd == "originate":
                if msg.get("ok"):
                    print(f"[CALL] 鳴動開始: {msg.get('msg')}")
                else:
                    print(f"[CALL ERR] 代理発信失敗: {msg.get('msg')}")
                    self.exit_code = 1
                    self.state = "DONE"
                return

            if not msg.get("ok"):
                print(f"[MGMT WARN] コマンドエラー ({cmd}): {msg}")
            return

        # --- イベント処理 ---
        if etype == "hello":
            print(
                f"[MGMT] 接続完了 (PBX Ver.{msg.get('version')}, "
                f"auth_required={msg.get('auth_required')})"
            )
            if msg.get("auth_required"):
                self.state = "AUTHING"
                self.send_json({"id": self.next_id(), "cmd": "auth", "token": MGMT_TOKEN})
            else:
                self._start_originate()
            return

        if etype == "ping":
            self.send_json({"cmd": "pong"})
            return

        if etype == "call_result":
            if msg.get("call_id") != self.call_id:
                return
            result = msg.get("result")
            if result == "answered":
                if WAIT_FOR_CONNECTED:
                    print(f"[CALL] 内線 {FROM_EXT} が応答しました。内線 {TO_EXT} への接続を待機中...")
                    self.state = "CALLING_TO"
                else:
                    print(f"[CALL] 内線 {FROM_EXT} が応答し、内線 {TO_EXT} への発信を開始しました。")
                    self.exit_code = 0
                    self.state = "DONE"
            elif result == "no_answer":
                print(f"[CALL] 内線 {FROM_EXT} が {RING_TIMEOUT_SEC}秒応答しなかったため切断されました。")
                self.exit_code = 2
                self.state = "DONE"
            elif result == "cancelled":
                print("[CALL] 呼び出しがキャンセルされました。")
                self.exit_code = 2
                self.state = "DONE"
            return

        if etype == "line_state" and self.state == "CALLING_TO":
            ext = str(msg.get("ext", ""))
            lstate = msg.get("state")

            if ext == str(TO_EXT) and lstate == "RINGING":
                print(f"[CALL] 接続先 内線 {TO_EXT} が鳴動中です...")
                return

            if ext == str(FROM_EXT):
                if lstate == "CONNECTED":
                    print(f"[CALL] 内線 {FROM_EXT} と内線 {TO_EXT} の通話が確立しました。")
                    self.exit_code = 0
                    self.state = "DONE"
                elif lstate == "BUSY":
                    print(f"[CALL] 接続先 内線 {TO_EXT} が話中、または接続できませんでした。")
                    self.exit_code = 2
                    self.state = "DONE"
                elif lstate == "IDLE":
                    print(f"[CALL] 通話確立前に内線 {FROM_EXT} が切断されました。")
                    self.exit_code = 2
                    self.state = "DONE"
            return

    def run(self) -> int:
        sock = None
        try:
            print(f"[MGMT] {PICO_IP}:{MGMT_PORT} へ接続中...")
            sock = socket.create_connection((PICO_IP, MGMT_PORT), timeout=5.0)
            sock.settimeout(0.5)
            with self.send_lock:
                self.sock = sock

            rx_buf = bytearray()
            while self.state != "DONE":
                # フォールバック監視: 万が一PBX側のタイムアウト通知が届かなかった場合の安全装置
                if (
                    self.state == "RINGING"
                    and self.ring_started_at > 0
                    and (time.monotonic() - self.ring_started_at) > (RING_TIMEOUT_SEC + 5.0)
                ):
                    print("[CALL WARN] クライアント側タイムアウト超過。hangup を送信して終了します。")
                    self.send_json({"id": self.next_id(), "cmd": "hangup", "ext": str(FROM_EXT)})
                    self.exit_code = 2
                    break

                try:
                    chunk = sock.recv(4096)
                except socket.timeout:
                    continue

                if not chunk:
                    print("[MGMT] サーバー側から切断されました。")
                    if self.state != "DONE":
                        self.exit_code = 1
                    break

                rx_buf.extend(chunk)
                while self.state != "DONE":
                    nl = rx_buf.find(b"\n")
                    if nl < 0:
                        break
                    raw_line = bytes(rx_buf[:nl]).strip()
                    del rx_buf[:nl + 1]
                    if not raw_line:
                        continue
                    try:
                        msg = json.loads(raw_line.decode("utf-8"))
                    except Exception as e:
                        print(f"[RX ERR] JSON解析失敗: {e}")
                        continue
                    if isinstance(msg, dict):
                        self.handle_message(msg)

        except KeyboardInterrupt:
            print("\n[EXIT] 中断されました。回線を切断します...")
            if self.state in ("RINGING", "CALLING_TO"):
                self.send_json({"id": self.next_id(), "cmd": "hangup", "ext": str(FROM_EXT)})
            self.exit_code = 130
        except OSError as e:
            print(f"[MGMT ERR] 接続エラー: {e}")
            self.exit_code = 1
        finally:
            with self.send_lock:
                self.sock = None
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass

        return self.exit_code


if __name__ == "__main__":
    sys.exit(ClickToCallClient().run())