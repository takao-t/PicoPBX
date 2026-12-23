#!/usr/bin/env python3
"""
Pico PBX ネットラジオチューナー (cPython / Linux)
- 局リストを外部 JSON ファイル (既定: stations.json) から読み込み
- SIGHUP (kill -HUP <PID>) で無停止リロード
- 稼働中ストリームがある場合、変更なしは継続 / 設定変更は再起動 / 削除は停止
- ストリームURL、音源ファイル両対応
- Pico PBX側設定:
-    VEXT: 308 -> STREAM:5016
-    stations.jsonのポート番号5016を再生する
"""

import argparse
import json
import os
import shutil
import signal
import socket
import subprocess
import threading
import time

# ============================================================
# 設定セクション（環境に合わせて変更してください）
# ============================================================
PICO_IP = "192.168.254.15"        # Pico PBX のIPアドレス
MGMT_PORT = 5050                # 管理インタフェースのTCPポート
MGMT_TOKEN = "my-secret-token"  # 認証トークン (不要な場合は "")

DEFAULT_STATIONS_FILE = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "stations.json"
)

RX_DEAD_TIMEOUT_SEC = 75.0  # PBXの30秒pingが2回以上途絶えたら切断とみなして再接続

SAMPLE_RATE = 8000              # Pico PBX 固定仕様: 8kHz / u8 / mono
UDP_PKT_SIZE = 512              # ffmpeg udp://...?pkt_size=512
RECONNECT_DELAY_SEC = 3.0       # TCP切断時の再接続待機秒数
STREAM_RETRY_DELAY_SEC = 2.0    # ffmpeg異常終了時の再起動待機秒数

DEBUG_JSON = True               # True で送受信JSONを標準出力へダンプ
MASK_AUTH_TOKEN = True          # True で auth コマンドのトークンを伏せ字にする
# ============================================================


def load_stations_file(filepath: str) -> dict[int, dict]:
    """JSONファイルから局リストを読み込み、バリデーションして返す"""
    with open(filepath, "r", encoding="utf-8") as f:
        raw = json.load(f)

    if not isinstance(raw, dict):
        raise ValueError("stations.json のルートはオブジェクト（辞書）である必要があります")

    stations: dict[int, dict] = {}
    for port_str, entry in raw.items():
        try:
            port = int(port_str)
        except ValueError as e:
            raise ValueError(f"無効なポート番号キー: {port_str!r}") from e

        if not (1024 <= port <= 65535):
            raise ValueError(f"ポート番号が範囲外です (1024..65535): {port}")
        if not isinstance(entry, dict) or not entry.get("url"):
            raise ValueError(f"ポート {port} の設定に 'url' がありません")

        stations[port] = {
            "name": str(entry.get("name", f"Port {port}")),
            "url": str(entry["url"]),
            "volume": float(entry.get("volume", 0.8)),
        }

    return stations


class RadioStreamWorker:
    """1つのUDPポートに対する ffmpeg 送出プロセスを管理"""

    def __init__(self, udp_port: int, station: dict, ffmpeg_bin: str):
        self.udp_port = udp_port
        self.station = dict(station)
        self.name = self.station["name"]
        self.url = self.station["url"]
        self.volume = self.station["volume"]
        self.ffmpeg_bin = ffmpeg_bin

        self.stop_ev = threading.Event()
        self.proc: subprocess.Popen | None = None
        self.proc_lock = threading.Lock()
        self.thread: threading.Thread | None = None

    def start(self):
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def stop(self):
        self.stop_ev.set()
        with self.proc_lock:
            proc = self.proc
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                proc.kill()

    def _is_remote_stream(self) -> bool:
        return self.url.lower().startswith(("http://", "https://"))

    def _build_cmd(self) -> list[str]:
        target_udp = f"udp://{PICO_IP}:{self.udp_port}?pkt_size={UDP_PKT_SIZE}"
        cmd = [
            self.ffmpeg_bin,
            "-hide_banner",
            "-loglevel", "warning",
            "-re",
        ]

        if self._is_remote_stream():
            # ネットストリーム用：再接続オプションを付与
            cmd += [
                "-reconnect", "1",
                "-reconnect_streamed", "1",
                "-reconnect_delay_max", "5",
            ]
        elif self.station.get("loop", False):
            # ローカルファイルでループ再生する場合
            cmd += ["-stream_loop", "-1"]

        cmd += [
            "-i", self.url,
            "-vn",
            "-af", f"volume={self.volume}",
            "-f", "u8",
            "-acodec", "pcm_u8",
            "-ar", str(SAMPLE_RATE),
            "-ac", "1",
            target_udp,
        ]
        return cmd

    def _run(self):
        cmd = self._build_cmd()
        print(f"{cmd}")
        while not self.stop_ev.is_set():
            print(f"[RADIO] 送出開始: UDP:{self.udp_port} '{self.name}' -> {PICO_IP}:{self.udp_port}")
            try:
                proc = subprocess.Popen(
                    cmd,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                    text=True,
                )
            except OSError as e:
                print(f"[RADIO ERR] ffmpeg 起動失敗 (UDP:{self.udp_port}): {e}")
                break

            with self.proc_lock:
                self.proc = proc

            _, stderr_out = proc.communicate()

            with self.proc_lock:
                self.proc = None

            if self.stop_ev.is_set():
                print(f"[RADIO] 送出停止: UDP:{self.udp_port} '{self.name}'")
                break

            err_msg = (stderr_out or "").strip().splitlines()
            tail = err_msg[-1] if err_msg else f"rc={proc.returncode}"
            print(f"[RADIO WARN] UDP:{self.udp_port} ffmpeg 異常終了 ({tail})。{STREAM_RETRY_DELAY_SEC}s 後に再接続します。")
            if self.stop_ev.wait(timeout=STREAM_RETRY_DELAY_SEC):
                break


class RadioTunerClient:
    def __init__(self, stations_file: str):
        ffmpeg_bin = shutil.which("ffmpeg")
        if not ffmpeg_bin:
            raise RuntimeError("ffmpeg が見つかりません。インストールしてください。")
        self.ffmpeg_bin = ffmpeg_bin
        self.stations_file = stations_file

        self.sock: socket.socket | None = None
        self.send_lock = threading.Lock()
        self.req_id = 0

        # 局リストと稼働中ストリーム管理
        self.stations_lock = threading.Lock()
        self.stations: dict[int, dict] = {}
        self.active_streams: dict[int, RadioStreamWorker] = {}

        # シグナル通知用イベント（シグナルハンドラ内はフラグ操作のみにする）
        self.reload_ev = threading.Event()
        self.shutdown_ev = threading.Event()

    def _dump_json(self, direction: str, obj: dict):
        if not DEBUG_JSON:
            return
        view = obj
        if MASK_AUTH_TOKEN and direction == ">>" and obj.get("cmd") == "auth" and "token" in obj:
            view = dict(obj)
            view["token"] = "***"
        print(f"[JSON {direction}] {json.dumps(view, ensure_ascii=False)}")

    def next_id(self) -> int:
        self.req_id += 1
        return self.req_id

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

    def reload_stations(self, initial: bool = False):
        """stations.json を読み込み、稼働中ストリームに差分反映する"""
        try:
            new_stations = load_stations_file(self.stations_file)
        except Exception as e:
            if initial:
                raise
            print(f"[RELOAD ERR] '{self.stations_file}' の読み込みに失敗したため既存設定を維持します: {e}")
            return

        to_stop: list[tuple[int, RadioStreamWorker, bool]] = []  # (port, worker, send_eof)
        to_restart: list[tuple[int, dict]] = []

        with self.stations_lock:
            old_stations = self.stations
            self.stations = new_stations

            # 稼働中ストリームとの差分チェック
            for port, worker in list(self.active_streams.items()):
                if port not in new_stations:
                    # リストから削除された局 -> 停止 + stream_eof 送信
                    self.active_streams.pop(port)
                    to_stop.append((port, worker, True))
                else:
                    old_st = old_stations.get(port, worker.station)
                    new_st = new_stations[port]
                    if (
                        old_st.get("url") != new_st.get("url")
                        or old_st.get("volume") != new_st.get("volume")
                    ):
                        # URL や音量が変更された局 -> 再起動
                        self.active_streams.pop(port)
                        to_stop.append((port, worker, False))
                        to_restart.append((port, new_st))

        # ロック外で停止・再起動を実行
        for port, worker, send_eof in to_stop:
            worker.stop()
            if send_eof:
                print(f"[RELOAD] UDP:{port} が削除されたため送出を停止し stream_eof を送信します。")
                self.send_json({"id": self.next_id(), "cmd": "stream_eof", "port": port})

        with self.stations_lock:
            for port, st in to_restart:
                if port in self.active_streams:
                    continue
                print(f"[RELOAD] UDP:{port} の設定変更を反映するため再起動します。")
                new_worker = RadioStreamWorker(port, st, self.ffmpeg_bin)
                self.active_streams[port] = new_worker
                new_worker.start()

        label = "INIT" if initial else "RELOAD"
        print(f"[{label}] 局リスト読み込み完了 ({len(new_stations)} 局): {self.stations_file}")
        for port, st in sorted(new_stations.items()):
            print(f"[{label}]   UDP:{port} -> {st['name']} (vol={st['volume']}, url={st['url']})")

    def start_stream(self, port: int, ext: str | None, vext: str | None):
        with self.stations_lock:
            station = self.stations.get(port)
            if station is None:
                return
            if port in self.active_streams:
                print(f"[RADIO] UDP:{port} '{station['name']}' は既に送出中のためスキップします。")
                return
            worker = RadioStreamWorker(port, station, self.ffmpeg_bin)
            self.active_streams[port] = worker
            worker.start()
        print(f"[MGMT] UDP:{port} 要求受信 (from Ext:{ext}, VEXT:{vext})")

    def stop_stream(self, port: int, reason: str = ""):
        with self.stations_lock:
            worker = self.active_streams.pop(port, None)
        if worker is not None:
            if reason:
                print(f"[RADIO] UDP:{port} 停止要求 ({reason})")
            worker.stop()

    def stop_all_streams(self, reason: str = ""):
        with self.stations_lock:
            workers = list(self.active_streams.values())
            self.active_streams.clear()
        if workers and reason:
            print(f"[RADIO] 全ストリーム停止 ({reason})")
        for w in workers:
            w.stop()

    def handle_message(self, msg: dict):
        self._dump_json("<<", msg)
        etype = msg.get("event")

        if etype is None:
            cmd = msg.get("cmd")
            if cmd == "auth":
                if msg.get("ok"):
                    print("[MGMT] 認証成功。要求待機中...")
                else:
                    print(f"[MGMT] 認証失敗: {msg.get('msg')}")
            elif not msg.get("ok"):
                print(f"[MGMT WARN] コマンドエラー ({cmd}): {msg}")
            return

        if etype == "hello":
            print(f"[MGMT] 接続完了 (PBX Ver.{msg.get('version')}, auth_required={msg.get('auth_required')})")
            if msg.get("auth_required"):
                self.send_json({"id": self.next_id(), "cmd": "auth", "token": MGMT_TOKEN})
            else:
                print("[MGMT] 認証不要。要求待機中...")
            self.send_json({
                "id": self.next_id(),
                "cmd": "subscribe",
                "events": ["stream_open", "stream_close"],
            })
            return

        if etype == "ping":
            self.send_json({"cmd": "pong"})
            return

        if etype == "stream_open":
            port = msg.get("port")
            if not isinstance(port, int):
                return
            if msg.get("first"):
                self.start_stream(port, msg.get("ext"), msg.get("vext"))
            else:
                with self.stations_lock:
                    is_target = port in self.stations
                if is_target:
                    print(f"[MGMT] UDP:{port} 追加リスナー参加 (listeners={msg.get('listeners')}) - 送出継続")
            return

        if etype == "stream_close":
            port = msg.get("port")
            if not isinstance(port, int):
                return
            if msg.get("last"):
                self.stop_stream(port, reason="last listener closed")
            else:
                with self.stations_lock:
                    is_target = port in self.stations
                if is_target:
                    print(f"[MGMT] UDP:{port} リスナー離脱 (残り listeners={msg.get('listeners')}) - 送出継続")
            return

    def _check_pending_signals(self):
        if self.reload_ev.is_set():
            self.reload_ev.clear()
            print("[SIGNAL] SIGHUP を受信しました。局リストをリロードします。")
            self.reload_stations(initial=False)

    def _setup_signals(self):
        def _on_sighup(signum, frame):
            self.reload_ev.set()

        def _on_sigterm(signum, frame):
            self.shutdown_ev.set()

        signal.signal(signal.SIGHUP, _on_sighup)
        signal.signal(signal.SIGTERM, _on_sigterm)

    def run_forever(self):
        self.reload_stations(initial=True)
        self._setup_signals()

        print(f"[INIT] 監視対象: {PICO_IP}:{MGMT_PORT} (PID={os.getpid()})")
        print(f"[INIT] 局リスト更新時は: kill -HUP {os.getpid()}")

        while not self.shutdown_ev.is_set():
            self._check_pending_signals()
            sock = None
            try:
                print(f"[MGMT] {PICO_IP}:{MGMT_PORT} へ接続中...")
                sock = socket.create_connection((PICO_IP, MGMT_PORT), timeout=5.0)
                sock.settimeout(1.0)

                # TCP Keepalive を有効化（OSレベルでの早期切断検知用）
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
                if hasattr(socket, "TCP_KEEPIDLE"):
                    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPIDLE, 30)
                if hasattr(socket, "TCP_KEEPINTVL"):
                    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL, 10)
                if hasattr(socket, "TCP_KEEPCNT"):
                    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPCNT, 3)

                with self.send_lock:
                    self.sock = sock

                last_rx = time.monotonic()  # 最終受信時刻
                rx_buf = bytearray()

                while not self.shutdown_ev.is_set():
                    self._check_pending_signals()
                    try:
                        chunk = sock.recv(4096)
                    except socket.timeout:
                        # 一定時間 PBX から一切受信がなければ（ping途絶）再接続へ
                        if time.monotonic() - last_rx > RX_DEAD_TIMEOUT_SEC:
                            print(f"[MGMT] {RX_DEAD_TIMEOUT_SEC:.0f}秒間受信がないため切断とみなし再接続します。")
                            break
                        continue
                    if not chunk:
                        print("[MGMT] サーバー側から切断されました。")
                        break
                    last_rx = time.monotonic()  # 何か受信したら更新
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
                self.shutdown_ev.set()
                break
            except OSError as e:
                print(f"[MGMT] 接続エラー: {e}")
            finally:
                self.stop_all_streams(reason="TCP disconnected or shutting down")
                with self.send_lock:
                    self.sock = None
                if sock is not None:
                    try:
                        sock.close()
                    except OSError:
                        pass

            if not self.shutdown_ev.is_set():
                # 再接続待機中も SIGHUP / SIGTERM にすぐ反応できるように細切れに待つ
                deadline = time.monotonic() + RECONNECT_DELAY_SEC
                while not self.shutdown_ev.is_set() and time.monotonic() < deadline:
                    self._check_pending_signals()
                    time.sleep(0.2)

        print("[EXIT] 停止完了。")


def main():
    parser = argparse.ArgumentParser(description="Pico PBX ネットラジオチューナー")
    parser.add_argument(
        "-c", "--config",
        default=DEFAULT_STATIONS_FILE,
        help=f"局リスト JSON ファイルパス (既定: {DEFAULT_STATIONS_FILE})",
    )
    args = parser.parse_args()
    RadioTunerClient(args.config).run_forever()


if __name__ == "__main__":
    main()
