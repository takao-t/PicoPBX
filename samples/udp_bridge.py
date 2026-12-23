#!/usr/bin/env python3
"""
Pico PBX DUPLEX 音声クロス接続ブリッジ (UDP 5005 <-> 5006)
8kHz / Unsigned 8-bit モノラル PCM パケットを相互転送する
"""

import argparse
import selectors
import socket
import time


class Endpoint:
    def __init__(self, name: str, bind_port: int):
        self.name = name
        self.bind_port = bind_port
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("0.0.0.0", bind_port))
        self.sock.setblocking(False)

        self.peer: tuple[str, int] | None = None
        self.last_rx: float = 0.0
        self.rx_pkts: int = 0
        self.tx_pkts: int = 0
        self.last_stats: tuple[float, int, int] | None = None  # (avg, min, max)

    def close(self):
        self.sock.close()


def run_bridge(port_a: int, port_b: int, timeout_sec: float, stats_interval: float):
    ep_a = Endpoint("A", port_a)
    ep_b = Endpoint("B", port_b)

    sel = selectors.DefaultSelector()
    sel.register(ep_a.sock, selectors.EVENT_READ, (ep_a, ep_b))
    sel.register(ep_b.sock, selectors.EVENT_READ, (ep_b, ep_a))

    print(f"UDP Audio Bridge started: :{port_a} <-> :{port_b} (peer timeout={timeout_sec}s)")
    print("Waiting for packets... (Ctrl+C to stop)")

    last_log = time.monotonic()

    try:
        while True:
            events = sel.select(timeout=0.2)
            now = time.monotonic()

            for key, _ in events:
                src_ep, dst_ep = key.data
                while True:
                    try:
                        data, addr = src_ep.sock.recvfrom(2048)
                    except BlockingIOError:
                        break
                    except OSError:
                        break

                    if not data:
                        continue

                    # 送信元を学習・更新
                    if src_ep.peer != addr:
                        print(f"[{src_ep.name}:{src_ep.bind_port}] Connected: {addr[0]}:{addr[1]}")
                        src_ep.peer = addr

                    src_ep.last_rx = now
                    src_ep.rx_pkts += 1

                    # 1秒ごとの統計表示用に最新パケットのレベルを保持
                    if stats_interval > 0:
                        src_ep.last_stats = (sum(data) / len(data), min(data), max(data))

                    # 対向側がアクティブなら転送（対向ポートのソケットから送出）
                    if dst_ep.peer is not None:
                        try:
                            dst_ep.sock.sendto(data, dst_ep.peer)
                            dst_ep.tx_pkts += 1
                        except OSError:
                            pass

            # 無通信タイムアウト判定（片側がオンフックした後の誤送出を停止）
            for ep in (ep_a, ep_b):
                if ep.peer is not None and (now - ep.last_rx) >= timeout_sec:
                    print(f"[{ep.name}:{ep.bind_port}] Disconnected (timeout): {ep.peer[0]}:{ep.peer[1]}")
                    ep.peer = None
                    ep.last_stats = None

            # 定期ステータス表示
            if stats_interval > 0 and (now - last_log) >= stats_interval:
                last_log = now
                if ep_a.peer is not None or ep_b.peer is not None:
                    parts = []
                    for ep in (ep_a, ep_b):
                        if ep.peer is None:
                            parts.append(f"{ep.name}(:{ep.bind_port})=IDLE")
                        else:
                            st = ""
                            if ep.last_stats:
                                avg, vmin, vmax = ep.last_stats
                                st = f" avg={avg:.1f} [{vmin}..{vmax}]"
                            parts.append(
                                f"{ep.name}(:{ep.bind_port}<-{ep.peer[0]}:{ep.peer[1]} "
                                f"rx={ep.rx_pkts} tx={ep.tx_pkts}{st})"
                            )
                    print(" | ".join(parts))

    except KeyboardInterrupt:
        print("\nStopping bridge...")
    finally:
        sel.close()
        ep_a.close()
        ep_b.close()


def main():
    parser = argparse.ArgumentParser(description="UDP Audio Cross-Connect Bridge")
    parser.add_argument("--port-a", type=int, default=5005, help="Port A (default: 5005)")
    parser.add_argument("--port-b", type=int, default=5006, help="Port B (default: 5006)")
    parser.add_argument("--timeout", type=float, default=2.0, help="Peer idle timeout in sec (default: 2.0)")
    parser.add_argument("--stats", type=float, default=2.0, help="Stats print interval in sec, 0 to disable (default: 2.0)")
    args = parser.parse_args()

    run_bridge(args.port_a, args.port_b, args.timeout, args.stats)


if __name__ == "__main__":
    main()