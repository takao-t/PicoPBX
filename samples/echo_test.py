import socket

LISTEN_PORT = 5005
sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
sock.bind(("0.0.0.0", LISTEN_PORT))
print(f"Echo server listening on UDP:{LISTEN_PORT}")

pkt_count = 0
while True:
    data, addr = sock.recvfrom(2048)
    # そのまま送信元 (Pico の rx_port) へ折り返す
    sock.sendto(data, addr)
    pkt_count += 1
    if pkt_count % 30 == 0:  # 約1秒ごとにレベル表示
        avg = sum(data) / len(data)
        vmin, vmax = min(data), max(data)
        print(f"from {addr} len={len(data)} avg={avg:.1f} min={vmin} max={vmax}")