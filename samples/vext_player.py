#!/usr/bin/env python3
"""
Pico PBX 管理インタフェース サンプルクライアント1
注意:このコードは管理インタフェースを使うクライアント用。cPythonでLinuxマシン等で動作させる用。
- 指定したUDPポートに対する stream_open イベントのみに応答し、音声ファイルを送出する
- 対象外のポートには一切応答しない
- 再生完了後、クライアント側から stream_eof を送信して回線を終了（BUSY移行）させる
"""

import json
import os
import shutil
import socket
import subprocess
import threading
import time
import wave

# ============================================================
# 設定セクション（環境に合わせて変更してください）
# ============================================================
PICO_IP = "192.168.1.50"        # Pico PBX のIPアドレス
MGMT_PORT = 5050                # 管理インタフェースのTCPポート (wifi_config.json の mgmt_port)
MGMT_TOKEN = "my-secret-token"  # 認証トークン (不要な場合は "")

TARGET_UDP_PORT = 5001          # 応答対象とするUDPポート番号 (例: VEXT 302 -> STREAM:5002)
AUDIO_FILE = "Sunlit_Waiting_Room.mp3" # 再生する音声ファイルパス (8kHz/8bit/mono WAV または ffmpeg対応形式)

RECONNECT_DELAY_SEC = 3.0       # 切断時の再接続待機秒数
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
    # 1. まず標準の 8kHz / 8bit / mono WAV として直接読めるか確認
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

    # 2. 形式が異なる場合は ffmpeg で 8kHz / u8 / mono に変換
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


class MgmtClient:
    def __init__(self):
        self.sock: socket.socket | None = None
        self.send_lock = threading.Lock()
        self.req_id = 0

        # 対象ポートの再生スレッド管理
        self.play_lock = threading.Lock()
        self.play_stop_ev: threading.Event | None = None
        self.play_thread: threading.Thread | None = None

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

    def next_id(self) -> int:
        self.req_id += 1
        return self.req_id

    def start_playback(self, udp_port: int, vext: str | None, ext: str | None):
        """指定ポートへ音声ファイルをUDP送出するスレッドを起動"""
        with self.play_lock:
            if self.play_thread is not None and self.play_thread.is_alive():
                print(f"[PLAY] UDP:{udp_port} は既に再生中のため新規起動をスキップします")
                return
            stop_ev = threading.Event()
            t = threading.Thread(
                target=self._playback_worker,
                args=(udp_port, AUDIO_FILE, stop_ev, vext, ext),
                daemon=True,
            )
            self.play_stop_ev = stop_ev
            self.play_thread = t
            t.start()

    def stop_playback(self, reason: str = ""):
        """再生中のスレッドがあれば停止させる"""
        with self.play_lock:
            if self.play_stop_ev is not None:
                self.play_stop_ev.set()
                if reason:
                    print(f"[PLAY] 送出を中断しました ({reason})")

    def _playback_worker(
        self,
        udp_port: int,
        filepath: str,
        stop_ev: threading.Event,
        vext: str | None,
        ext: str | None,
    ):
        print(f"[PLAY] 送出開始: file='{filepath}' -> {PICO_IP}:{udp_port} (from Ext:{ext}, VEXT:{vext})")
        udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        chunk_sec = CHUNK_BYTES / float(SAMPLE_RATE)
        sent_bytes = 0
        completed = False

        try:
            next_send = time.monotonic()
            for chunk in iter_pcm_u8_8k_chunks(filepath, CHUNK_BYTES):
                if stop_ev.is_set():
                    break
                udp.sendto(chunk, (PICO_IP, udp_port))
                sent_bytes += len(chunk)

                # 実データ長に応じたドリフト補正付きペーシング
                next_send += len(chunk) / float(SAMPLE_RATE)
                sleep_time = next_send - time.monotonic()
                if sleep_time > 0:
                    if stop_ev.wait(timeout=sleep_time):
                        break
                elif sleep_time < -chunk_sec * 4:
                    # 大幅遅延時はバースト送出を防ぐため基準時刻を再同期
                    next_send = time.monotonic()
            else:
                completed = not stop_ev.is_set()
        except Exception as e:
            print(f"[PLAY ERR] 音声送出中にエラー発生: {e}")
            # エラー時も電話機が無音待ちし続けないようEOFで終了させる
            completed = not stop_ev.is_set()
        finally:
            udp.close()

        if completed:
            print(f"[PLAY] 送出完了 ({sent_bytes} bytes). stream_eof を送信して切断します。")
            self.send_json({
                "id": self.next_id(),
                "cmd": "stream_eof",
                "port": udp_port,
            })
        else:
            print(f"[PLAY] 途中終了 ({sent_bytes} bytes).")

    def handle_message(self, msg: dict):
        self._dump_json("<<", msg)
        etype = msg.get("event")

        # レスポンスメッセージの表示
        if etype is None:
            cmd = msg.get("cmd")
            if cmd == "auth":
                if msg.get("ok"):
                    print("[MGMT] 認証成功。着信待機中...")
                else:
                    print(f"[MGMT] 認証失敗: {msg.get('msg')}")
            elif not msg.get("ok"):
                print(f"[MGMT WARN] コマンドエラー ({cmd}): {msg}")
            return

        # 接続バナー
        if etype == "hello":
            print(f"[MGMT] 接続完了 (PBX Ver.{msg.get('version')}, auth_required={msg.get('auth_required')})")
            if msg.get("auth_required"):
                self.send_json({"id": self.next_id(), "cmd": "auth", "token": MGMT_TOKEN})
            else:
                print("[MGMT] 認証不要。着信待機中...")
            # ストリーム関連イベントのみ購読して通信量を抑える
            self.send_json({
                "id": self.next_id(),
                "cmd": "subscribe",
                "events": ["stream_open", "stream_close"],
            })
            return

        # Keepalive 応答
        if etype == "ping":
            self.send_json({"cmd": "pong"})
            return

        # UDPストリーム着信
        if etype == "stream_open":
            port = msg.get("port")
            if port != TARGET_UDP_PORT:
                # 対象外ポートは何もしない
                return
            if msg.get("first"):
                self.start_playback(port, msg.get("vext"), msg.get("ext"))
            else:
                print(f"[MGMT] UDP:{port} に追加リスナー参加 (listeners={msg.get('listeners')})")
            return

        # UDPストリーム終了（電話機オンフック・再生完了など）
        if etype == "stream_close":
            port = msg.get("port")
            if port != TARGET_UDP_PORT:
                return
            if msg.get("last"):
                self.stop_playback(reason=f"UDP:{port} stream_close")
            return

    def run_forever(self):
        if not os.path.isfile(AUDIO_FILE):
            print(f"[WARN] 指定された音声ファイルが見つかりません: '{AUDIO_FILE}'")

        print(f"[INIT] 監視対象: {PICO_IP}:{MGMT_PORT} / 応答UDPポート: {TARGET_UDP_PORT} / ファイル: {AUDIO_FILE}")

        while True:
            sock = None
            try:
                print(f"[MGMT] {PICO_IP}:{MGMT_PORT} へ接続中...")
                sock = socket.create_connection((PICO_IP, MGMT_PORT), timeout=5.0)
                sock.settimeout(1.0)
                with self.send_lock:
                    self.sock = sock

                rx_buf = bytearray()
                while True:
                    try:
                        chunk = sock.recv(4096)
                    except socket.timeout:
                        continue
                    if not chunk:
                        print("[MGMT] サーバー側から切断されました。")
                        break
                    rx_buf.extend(chunk)
                    while True:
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
                print("\n[EXIT] 終了します。")
                self.stop_playback(reason="KeyboardInterrupt")
                break
            except OSError as e:
                print(f"[MGMT] 接続エラー: {e}")
            finally:
                self.stop_playback(reason="TCP disconnected")
                with self.send_lock:
                    self.sock = None
                if sock is not None:
                    try:
                        sock.close()
                    except OSError:
                        pass

            try:
                time.sleep(RECONNECT_DELAY_SEC)
            except KeyboardInterrupt:
                print("\n[EXIT] 終了します。")
                break


if __name__ == "__main__":
    MgmtClient().run_forever()

