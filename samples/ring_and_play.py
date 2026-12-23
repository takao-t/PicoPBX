#!/usr/bin/env python3
"""
Pico PBX 管理インタフェース サンプルクライアント2
注意:このコードは管理インタフェースを使うクライアント用。cPythonでLinuxマシン等で動作させる用。
- 起動すると指定した内線番号へ ring_play コマンドで着信（鳴動）させる
- 電話機が応答すると、クライアント指定のUDPポートに対して音声ファイルを再生する
- 再生完了後は stream_eof を送信し、PBX側の再生完了(stream_close)を待って終了する
- 指定時間(30秒)応答がなければPBX側で自動切断(no_answer)され、クライアントも終了する
"""

import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import wave

# ============================================================
# 設定セクション（環境に合わせて変更してください）
# ============================================================
PICO_IP = "192.168.1.50"        # Pico PBX のIPアドレス
MGMT_PORT = 5050                # 管理インタフェースのTCPポート (wifi_config.json の mgmt_port)
MGMT_TOKEN = "my-secret-token"  # 認証トークン (不要な場合は "")

TARGET_EXT = "201"              # 呼び出す物理内線番号
UDP_PORT = 5003                 # 使用するUDPポート番号 (クライアント側で指定)
AUDIO_FILE = "Sunlit_Waiting_Room.mp3" # 再生する音声ファイルパス (8kHz/8bit/mono WAV または ffmpeg対応形式)
RING_TIMEOUT_SEC = 30           # 鳴動タイムアウト秒数 (1..120)

CHUNK_BYTES = 160               # 1パケットあたりのサンプル数 (160B = 20ms @ 8kHz)
SAMPLE_RATE = 8000              # Pico PBX 固定仕様: 8kHz / Unsigned 8-bit / Mono

DEBUG_JSON = True               # True で送受信JSONを標準出力へダンプ
MASK_AUTH_TOKEN = True          # True で auth コマンドのトークンを伏せ字にする
# ============================================================


def iter_pcm_u8_8k_chunks(filepath: str, chunk_bytes: int):
    """
    音声ファイルから 8kHz / Unsigned 8-bit / Mono の生PCMチャンクを順次生成する。
    - 対象形式のWAVであれば標準ライブラリ(wave)のみで直接読み込む。
    - 異なる形式(16bit WAV / 44.1kHz / MP3等)の場合は ffmpeg でリアルタイム変換する。
    """
    try:
        with wave.open(filepath, "rb") as wf:
            if (
                wf.getnchannels() == 1
                and wf.getsampwidth() == 1
                and wf.getframerate() == SAMPLE_RATE
                and wf.getcomptype() == "NONE"
            ):
                while True:
                    data = wf.readframes(chunk_bytes)
                    if not data:
                        break
                    yield data
                return
    except (wave.Error, EOFError):
        pass

    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin:
        raise RuntimeError(
            f"'{filepath}' は 8kHz/8bit/mono のWAVではありません。"
            "別形式を再生するには ffmpeg をインストールしてください。"
        )

    cmd = [
        ffmpeg_bin,
        "-hide_banner",
        "-loglevel", "error",
        "-i", filepath,
        "-f", "u8",
        "-acodec", "pcm_u8",
        "-ar", str(SAMPLE_RATE),
        "-ac", "1",
        "pipe:1",
    ]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        assert proc.stdout is not None
        while True:
            data = proc.stdout.read(chunk_bytes)
            if not data:
                break
            yield data
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                proc.kill()
        if proc.stdout:
            proc.stdout.close()
        if proc.stderr:
            proc.stderr.close()


class RingAndPlayClient:
    def __init__(self):
        self.sock: socket.socket | None = None
        self.send_lock = threading.Lock()
        self.req_id = 0

        # この実行で発行する一意な call_id
        self.call_id = f"ring_{os.getpid()}_{int(time.time())}"
        self.state = "INIT"  # INIT -> AUTHING -> RINGING -> PLAYING -> DONE
        self.ring_started_at = 0.0
        self.exit_code = 0

        self.play_stop_ev = threading.Event()
        self.play_thread: threading.Thread | None = None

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

    def _start_ring_play(self):
        """必要なイベントを購読し、ring_play で指定内線を鳴動させる"""
        self.send_json({
            "id": self.next_id(),
            "cmd": "subscribe",
            "events": ["call_result", "stream_open", "stream_close"],
        })
        source = f"STREAM:{UDP_PORT}"
        print(f"[CALL] 内線 {TARGET_EXT} を呼び出します (source={source}, timeout={RING_TIMEOUT_SEC}s)...")
        self.state = "RINGING"
        self.ring_started_at = time.monotonic()
        self.send_json({
            "id": self.next_id(),
            "cmd": "ring_play",
            "ext": str(TARGET_EXT),
            "source": source,
            "timeout": int(RING_TIMEOUT_SEC),
            "call_id": self.call_id,
        })

    def _start_playback(self):
        if self.play_thread is not None and self.play_thread.is_alive():
            return
        self.state = "PLAYING"
        self.play_stop_ev.clear()
        self.play_thread = threading.Thread(
            target=self._playback_worker,
            daemon=True,
        )
        self.play_thread.start()

    def _stop_playback(self):
        self.play_stop_ev.set()
        if self.play_thread is not None and self.play_thread.is_alive():
            self.play_thread.join(timeout=2.0)

    def _playback_worker(self):
        print(f"[PLAY] UDP送出開始: '{AUDIO_FILE}' -> {PICO_IP}:{UDP_PORT}")
        udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        chunk_sec = CHUNK_BYTES / float(SAMPLE_RATE)
        sent_bytes = 0
        completed = False

        try:
            next_send = time.monotonic()
            for chunk in iter_pcm_u8_8k_chunks(AUDIO_FILE, CHUNK_BYTES):
                if self.play_stop_ev.is_set():
                    break
                udp.sendto(chunk, (PICO_IP, UDP_PORT))
                sent_bytes += len(chunk)

                next_send += len(chunk) / float(SAMPLE_RATE)
                sleep_time = next_send - time.monotonic()
                if sleep_time > 0:
                    if self.play_stop_ev.wait(timeout=sleep_time):
                        break
                elif sleep_time < -chunk_sec * 4:
                    next_send = time.monotonic()
            else:
                completed = not self.play_stop_ev.is_set()
        except Exception as e:
            print(f"[PLAY ERR] 音声送出中にエラー発生: {e}")
            completed = not self.play_stop_ev.is_set()
        finally:
            udp.close()

        if completed:
            print(f"[PLAY] 送出完了 ({sent_bytes} bytes)。stream_eof を送信します。")
            self.send_json({
                "id": self.next_id(),
                "cmd": "stream_eof",
                "port": UDP_PORT,
            })
        else:
            print(f"[PLAY] 送出を中断しました ({sent_bytes} bytes)。")

    def handle_message(self, msg: dict):
        self._dump_json("<<", msg)
        etype = msg.get("event")

        # --- コマンドレスポンス処理 ---
        if etype is None:
            cmd = msg.get("cmd")
            if cmd == "auth":
                if msg.get("ok"):
                    print("[MGMT] 認証成功。")
                    self._start_ring_play()
                else:
                    print(f"[MGMT ERR] 認証失敗: {msg.get('msg')}")
                    self.exit_code = 1
                    self.state = "DONE"
                return

            if cmd == "ring_play":
                if msg.get("ok"):
                    print(f"[CALL] 鳴動開始: {msg.get('msg')}")
                else:
                    print(f"[CALL ERR] 発信失敗: {msg.get('msg')}")
                    self.exit_code = 1
                    self.state = "DONE"
                return

            if not msg.get("ok"):
                print(f"[MGMT WARN] コマンドエラー ({cmd}): {msg}")
            return

        # --- イベント処理 ---
        if etype == "hello":
            print(f"[MGMT] 接続完了 (PBX Ver.{msg.get('version')}, auth_required={msg.get('auth_required')})")
            if msg.get("auth_required"):
                self.state = "AUTHING"
                self.send_json({"id": self.next_id(), "cmd": "auth", "token": MGMT_TOKEN})
            else:
                self._start_ring_play()
            return

        if etype == "ping":
            self.send_json({"cmd": "pong"})
            return

        if etype == "call_result":
            if msg.get("call_id") != self.call_id:
                return
            result = msg.get("result")
            if result == "answered":
                print(f"[CALL] 内線 {TARGET_EXT} が応答しました。ストリーム開始を待機中...")
            elif result == "no_answer":
                print(f"[CALL] {RING_TIMEOUT_SEC}秒応答がなかったため切断されました。")
                self.exit_code = 2
                self.state = "DONE"
            elif result == "cancelled":
                print("[CALL] 呼び出しがキャンセルされました。")
                self.exit_code = 2
                self.state = "DONE"
            return

        if etype == "stream_open":
            # PBX側でUDPポートのbindが完了したタイミングで送出を開始する
            if msg.get("port") == UDP_PORT and msg.get("call_id") == self.call_id:
                self._start_playback()
            return

        if etype == "stream_close":
            if msg.get("port") == UDP_PORT and (
                msg.get("call_id") == self.call_id or msg.get("last")
            ):
                if self.state == "PLAYING":
                    print("[PLAY] PBX側での再生・切断が完了しました。")
                    self._stop_playback()
                    self.exit_code = 0
                    self.state = "DONE"
            return

    def run(self) -> int:
        # 起動前に音声ファイルの存在を確認（無いファイルで電話だけ鳴るのを防ぐ）
        if not os.path.isfile(AUDIO_FILE):
            print(f"[ERR] 音声ファイルが見つかりません: '{AUDIO_FILE}'")
            return 1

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
                    self.send_json({"id": self.next_id(), "cmd": "hangup", "ext": str(TARGET_EXT)})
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
            if self.state in ("RINGING", "PLAYING"):
                self.send_json({"id": self.next_id(), "cmd": "hangup", "ext": str(TARGET_EXT)})
            self.exit_code = 130
        except OSError as e:
            print(f"[MGMT ERR] 接続エラー: {e}")
            self.exit_code = 1
        finally:
            self._stop_playback()
            with self.send_lock:
                self.sock = None
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass

        return self.exit_code


if __name__ == "__main__":
    sys.exit(RingAndPlayClient().run())

