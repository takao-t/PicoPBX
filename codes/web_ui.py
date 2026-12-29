import socket
import select
import json
import os
import time
import gc
import binascii
from micropython import const

try:
    import network
except ImportError:
    network = None

try:
    import rp2
except ImportError:
    rp2 = None

VERSION = "1.6.0"

WIFI_CONFIG_FILE = "wifi_config.json"
_WIFI_CFG_TMP_FILE = ".wifi_config.tmp"
INDEX_FILE = "index.html"
_UPLOAD_TMP_FILE = ".upload.tmp"

_MAX_CLIENTS = const(3)
_MAX_REQ_SIZE = const(4096)
_CHUNK_SIZE = const(1024)
_CLIENT_TIMEOUT_MS = const(4000)
_UPLOAD_TIMEOUT_MS = const(15000)
_WIFI_RETRY_MS = const(10000)
_WIFI_CHECK_MS = const(5000)
_STORAGE_MARGIN_BYTES = const(16384)  # LittleFSメタデータ用の安全マージン(16KB)

_PHASE_RECV = const(0)
_PHASE_SEND = const(1)
_PHASE_CLOSED = const(2)
_PHASE_UPLOAD = const(3)

# --- UDP 音声ストリーム (8kHz / Unsigned 8-bit / Mono PCM) 定数 ---
_STREAM_DEFAULT_PORT = const(5000)
_STREAM_MIN_PORT = const(1024)
_STREAM_MAX_PORT = const(65535)
_STREAM_MAX_PORTS = const(4)            # 同時オープン可能な最大UDPポート数
_STREAM_RING_SIZE = const(16384)        # 16KB = 2.048秒分
_STREAM_RING_MASK = const(16383)
_STREAM_PREROLL = const(4096)           # 再生開始前の初期バッファ量 (512ms)
_STREAM_TARGET = const(4096)            # 目標バッファ量 (512ms)
_STREAM_LOW = const(3072)               # 伸長開始しきい値 (384ms)
_STREAM_HIGH = const(6144)              # 間引き開始しきい値 (768ms)
_STREAM_MAX_LEVEL = const(12288)        # 再同期しきい値 (1536ms)
_STREAM_RX_MAX_PKT = const(1500)        # 1パケット最大受信サイズ
_STREAM_MAX_PKTS_PER_POLL = const(8)    # 1回のpollで処理する最大パケット数/ポート
_STREAM_CENTER = const(128)
_STREAM_FADE_LEN = const(80)            # 10ms マイクロフェード
_STREAM_SEQ_WRAP = const(0x10000000)    # small int 維持用の正規化単位
_STREAM_DROP_LOG_MS = const(10000)      # ACL拒否ログの最小出力間隔 (10秒)
_STREAM_MAX_ACL_RULES = const(32)       # ACL最大ルール数
_STREAM_EOF_GRACE_MS = const(200)       # stream_eof受信後、遅延UDPパケットを待つ猶予時間

# --- DUPLEX (双方向通話) 用 低遅延バッファ定数 ---
_DUPLEX_PREROLL    = const(1024)  # 128ms
_DUPLEX_TARGET     = const(1024)  # 128ms
_DUPLEX_LOW        = const(768)   # 96ms
_DUPLEX_HIGH       = const(1536)  # 192ms
_DUPLEX_MAX_LEVEL  = const(3072)  # 384ms
_DUPLEX_FADE_LEN   = const(32)    # 4ms

_STREAM_PREALLOC_RINGS = const(2)       # 起動時に事前確保する16KBリングバッファ数(これ以上必要な場合はオンデマンド)

# ACL モード定数 (mgmt_if.py と共有するため MicroPython const 公開規則に従い先頭 _ なし)
ACL_DENY_ALL = const(0)
ACL_FILTER = const(1)
ACL_ALLOW_ALL = const(2)
ACL_MODE_NAMES = ("deny_all", "filter", "allow_all")

_DIGIT_WAVS = frozenset("digit" + str(i) + ".wav" for i in range(10))

_log = print  # デフォルトは標準print

def _default_wifi_config():
    return {
        "ssid": "",
        "password": "",
        "country": "JP",
        "hostname": "pico-pbx",
        "port": 80,
        "static_ip": None,
        "auth_user": "",
        "auth_password": "",
        "stream_allow": [],
        "mgmt_port": 0,
        "mgmt_token": "",
        "mgmt_allow": [],
        "web_console": False,
        "web_console_timeout": 0
    }

def _remove_quiet(path):
    try:
        os.remove(path)
    except OSError:
        pass

def _close_quiet(obj):
    if obj is not None:
        try:
            obj.close()
        except OSError:
            pass

def _unregister_quiet(poller, sock):
    if sock is not None:
        try:
            poller.unregister(sock)
        except Exception:
            pass

def _save_json_atomic(filename, tmp_file, data):
    """一時ファイル経由で安全にJSONを保存する (失敗時はOSErrorを送出)"""
    try:
        with open(tmp_file, "w") as f:
            json.dump(data, f)
        _remove_quiet(filename)
        os.rename(tmp_file, filename)
    except OSError:
        _remove_quiet(tmp_file)
        raise

def _is_would_block(err):
    return bool(err.args) and err.args[0] in (11, 115)

def _parse_ipv4_int(ip_str):
    """IPv4文字列 ('a.b.c.d') を 32-bit 整数へ変換する。不正なら None"""
    parts = ip_str.split(".")
    if len(parts) != 4:
        return None
    val = 0
    for p in parts:
        if not p or not p.isdigit():
            return None
        n = int(p)
        if n < 0 or n > 255:
            return None
        val = (val << 8) | n
    return val


def _ipv4_int_to_str(val):
    return f"{(val >> 24) & 255}.{(val >> 16) & 255}.{(val >> 8) & 255}.{val & 255}"


def compile_acl(raw_list, strict=False, log_prefix="[STREAM]"):
    """
    IPv4 / CIDR / '*' の ACL 設定を検証・コンパイルする (web_ui / mgmt_if 共通)。
    strict=True の場合、不正なエントリで ValueError を送出する。
    戻り値: (mode, exact_set, cidr_list, normalized_rules)
    """
    if raw_list is None:
        return ACL_DENY_ALL, set(), [], []
    if not isinstance(raw_list, list):
        if strict:
            raise ValueError("ACL must be a list of IPv4 / CIDR strings.")
        return ACL_DENY_ALL, set(), [], []
    if len(raw_list) > _STREAM_MAX_ACL_RULES:
        if strict:
            raise ValueError(f"Too many ACL rules (max {_STREAM_MAX_ACL_RULES}).")
        raw_list = raw_list[:_STREAM_MAX_ACL_RULES]
    if not raw_list:
        return ACL_DENY_ALL, set(), [], []

    exact_ips = set()
    cidr_rules = []
    normalized = []
    seen = set()
    allow_all = False

    def _reject(err_msg, warn_msg):
        if strict:
            raise ValueError(err_msg)
        _log(f"{log_prefix} WARN: {warn_msg}")

    def _add_norm(rule):
        if rule not in seen:
            seen.add(rule)
            normalized.append(rule)
            return True
        return False

    for entry in raw_list:
        if not isinstance(entry, str):
            _reject(f"Invalid ACL entry: {entry}", f"Ignoring non-string ACL entry: {entry}")
            continue
        s = entry.strip()
        if not s:
            continue

        if s == "*":
            allow_all = True
            _add_norm("*")
            continue

        if "/" in s:
            ip_part, _, prefix_part = s.partition("/")
            ip_int = _parse_ipv4_int(ip_part.strip())
            p_str = prefix_part.strip()
            if ip_int is None or not p_str.isdigit():
                _reject(f"Invalid CIDR format: '{s}'", f"Invalid CIDR ACL entry: '{s}'")
                continue
            prefix = int(p_str)
            if prefix < 0 or prefix > 32:
                _reject(f"CIDR prefix must be 0..32: '{s}'", f"Invalid CIDR prefix in '{s}'")
                continue
            if prefix == 0:
                allow_all = True
                _add_norm("0.0.0.0/0")
                continue
            if prefix == 32:
                ip_norm = _ipv4_int_to_str(ip_int)
                if _add_norm(ip_norm):
                    exact_ips.add(ip_norm)
                continue
            mask = (0xFFFFFFFF << (32 - prefix)) & 0xFFFFFFFF
            net = ip_int & mask
            if _add_norm(f"{_ipv4_int_to_str(net)}/{prefix}"):
                cidr_rules.append((net, mask))
        else:
            ip_int = _parse_ipv4_int(s)
            if ip_int is None:
                _reject(f"Invalid IPv4 address: '{s}'", f"Invalid IP ACL entry: '{s}'")
                continue
            ip_norm = _ipv4_int_to_str(ip_int)
            if _add_norm(ip_norm):
                exact_ips.add(ip_norm)

    if allow_all:
        return ACL_ALLOW_ALL, set(), [], normalized
    if not exact_ips and not cidr_rules:
        return ACL_DENY_ALL, set(), [], []
    return ACL_FILTER, exact_ips, cidr_rules, normalized

_compile_stream_acl = compile_acl

def match_acl_cidr(ip_str, cidr_rules):
    if not cidr_rules:
        return False
    ip_int = _parse_ipv4_int(ip_str)
    if ip_int is not None:
        for net, mask in cidr_rules:
            if (ip_int & mask) == net:
                return True
    return False


def _parse_stream_port(val_str, label):
    try:
        port = int(val_str.strip())
    except ValueError:
        raise ValueError(f"Invalid {label}: '{val_str}'")
    if port < _STREAM_MIN_PORT or port > _STREAM_MAX_PORT:
        raise ValueError(f"{label} must be {_STREAM_MIN_PORT}..{_STREAM_MAX_PORT}")
    return port

def _parse_stream_spec(spec):
    """'STREAM' または 'STREAM:<port>' を解析してポート番号(int)を返す。該当外は None"""
    if not isinstance(spec, str):
        return None
    s = spec.strip()
    u = s.upper()
    if u == "STREAM":
        return _STREAM_DEFAULT_PORT
    if u.startswith("STREAM:"):
        return _parse_stream_port(s[7:], "Stream port")
    return None

def _parse_duplex_spec(spec):
    """
    'DUPLEX:<rx_port>:<tx_host>:<tx_port>' (tx_port省略時はrx_portと同値)
    を解析して (rx_port, tx_host, tx_port) を返す。該当外は None。
    """
    if not isinstance(spec, str):
        return None
    s = spec.strip()
    if not s.upper().startswith("DUPLEX:"):
        return None
    parts = s[7:].strip().split(":")
    if len(parts) == 2:
        rx_str, host_str = parts
        tx_str = rx_str
    elif len(parts) == 3:
        rx_str, host_str, tx_str = parts
    else:
        raise ValueError("DUPLEX format must be DUPLEX:<rx_port>:<tx_host>[:<tx_port>]")

    rx_port = _parse_stream_port(rx_str, "DUPLEX rx_port")
    tx_port = _parse_stream_port(tx_str, "DUPLEX tx_port")

    ip_int = _parse_ipv4_int(host_str.strip())
    if ip_int is None:
        raise ValueError(f"Invalid DUPLEX tx_host IPv4: '{host_str}'")
    return rx_port, _ipv4_int_to_str(ip_int), tx_port

class _UdpStreamChannel:
    """1つのUDPポートに対する共有リングバッファ（複数回線で同時共有可能）"""

    def __init__(self, port, sock, ring_buf, duplex=False, tx_addr=None):
        self.port = port
        self.sock = sock
        self.ring = ring_buf
        self.ring_mv = memoryview(ring_buf)
        self.duplex = bool(duplex)
        self.tx_addr = tx_addr  # (ip_str, port_int) or None
        self.write_total = 0
        self.last_rx_ms = 0
        self.rx_packets = 0
        self.tx_packets = 0
        self.tx_errors = 0
        self.dropped_packets = 0
        self.last_dropped_ip = None
        self.last_drop_log_ms = time.ticks_add(time.ticks_ms(), -_STREAM_DROP_LOG_MS)
        self.readers = []
        self.closed = False
        self.eof_marked = False
        self.eof_marked_ms = 0

    def write_from_mv(self, src_mv, n, now_ms):
        if n <= 0:
            return
        if n >= _STREAM_RING_SIZE:
            src_mv = src_mv[n - _STREAM_RING_SIZE:n]
            n = _STREAM_RING_SIZE

        w_off = self.write_total & _STREAM_RING_MASK
        first = _STREAM_RING_SIZE - w_off
        if n <= first:
            self.ring_mv[w_off:w_off + n] = src_mv[:n]
        else:
            self.ring_mv[w_off:_STREAM_RING_SIZE] = src_mv[:first]
            self.ring_mv[0:n - first] = src_mv[first:n]

        self.write_total += n
        self.last_rx_ms = now_ms
        self.rx_packets += 1

        # 約9.3時間ごとにシーケンス番号を正規化し、small int を維持してヒープ確保を防ぐ
        if self.write_total >= _STREAM_SEQ_WRAP:
            self.write_total -= _STREAM_SEQ_WRAP
            for r in self.readers:
                r.read_total -= _STREAM_SEQ_WRAP


class _UdpStreamReader:
    """1回線分のストリーム読み出し・送出状態（クロックドリフト補正・無音保護つき）"""
    def __init__(self, manager, channel, meta=None):
        self.manager = manager
        self.ch = channel
        self.meta = meta if isinstance(meta, dict) else {}
        self.closed = False
        self.need_fade_in = True
        self.underruns = 0
        self.duplex = channel.duplex
        self.tx_addr = channel.tx_addr
        self._drift_div = 0

        if self.duplex:
            self._preroll = manager.duplex_preroll
            self._target = manager.duplex_target
            self._low = manager.duplex_low
            self._high = manager.duplex_high
            self._max_level = manager.duplex_max_level
            self._fade_len = _DUPLEX_FADE_LEN
        else:
            self._preroll = _STREAM_PREROLL
            self._target = _STREAM_TARGET
            self._low = _STREAM_LOW
            self._high = _STREAM_HIGH
            self._max_level = _STREAM_MAX_LEVEL
            self._fade_len = _STREAM_FADE_LEN

        # 既に別回線が受信中で十分なデータがあれば即座に再生開始（DUPLEXは常に新規）
        now = time.ticks_ms()
        if (
            not self.duplex
            and channel.write_total >= self._preroll
            and channel.rx_packets > 0
            and time.ticks_diff(now, channel.last_rx_ms) < 1000
        ):
            self.read_total = channel.write_total - self._target
            self.buffering = False
        else:
            self.read_total = channel.write_total
            self.buffering = True

    def send_pcm(self, mv):
        """Core 0 から ADC キャプチャ済み PCM をゼロアロケーションで UDP 送出する"""
        ch = self.ch
        if self.closed or ch.closed or ch.sock is None or self.tx_addr is None:
            return False
        try:
            ch.sock.sendto(mv, self.tx_addr)
            ch.tx_packets += 1
            self.manager.act_flag = True
            return True
        except OSError:
            ch.tx_errors += 1
            return False

    def _copy_from_ring(self, dst_mv, dst_off, seq, length):
        if length <= 0:
            return
        r_off = seq & _STREAM_RING_MASK
        first = _STREAM_RING_SIZE - r_off
        ring_mv = self.ch.ring_mv
        if length <= first:
            dst_mv[dst_off:dst_off + length] = ring_mv[r_off:r_off + length]
        else:
            dst_mv[dst_off:dst_off + first] = ring_mv[r_off:_STREAM_RING_SIZE]
            dst_mv[dst_off + first:dst_off + length] = ring_mv[0:length - first]

    def _fill_silence(self, dst_mv, dst_off, length):
        sil = self.manager._silence_mv
        sil_len = len(sil)
        pos = dst_off
        rem = length
        while rem > 0:
            take = rem if rem <= sil_len else sil_len
            dst_mv[pos:pos + take] = sil[:take]
            pos += take
            rem -= take

    def _fade_in(self, dst_mv, fade_len):
        n = fade_len if fade_len <= len(dst_mv) else len(dst_mv)
        if n <= 0:
            return
        for i in range(n):
            dst_mv[i] = _STREAM_CENTER + ((dst_mv[i] - _STREAM_CENTER) * i) // n

    def _fade_out(self, dst_mv, start, fade_len):
        if fade_len <= 0:
            return
        last = fade_len - 1
        for i in range(fade_len):
            idx = start + i
            dst_mv[idx] = _STREAM_CENTER + ((dst_mv[idx] - _STREAM_CENTER) * (last - i)) // fade_len

    def close(self):
        if not self.closed:
            self.closed = True
            self.manager._release_reader(self)

    def _is_eof_drained(self, now_ms):
        ch = self.ch
        if not ch.eof_marked:
            return False
        if time.ticks_diff(now_ms, ch.eof_marked_ms) < _STREAM_EOF_GRACE_MS:
            return False
        if ch.rx_packets > 0 and time.ticks_diff(now_ms, ch.last_rx_ms) < _STREAM_EOF_GRACE_MS:
            return False
        return True

    def read_pcm(self, dst_mv):
        """AudioWorker._fill_ch_slot() から呼ばれるPCM充填メソッド"""
        ch = self.ch
        if self.closed or ch.closed:
            return 0, True

        cap = len(dst_mv)
        now = time.ticks_ms()
        eof_ready = self._is_eof_drained(now)

        # プリロール待ち（必要量溜まるまで無音を供給）
        if self.buffering:
            avail = ch.write_total - self.read_total
            if avail < self._preroll:
                if eof_ready:
                    if avail <= 0:
                        return 0, True
                    # 512ms未満の短尺音声でもEOF確定後にそのまま再生する
                    self.buffering = False
                    self.need_fade_in = True
                else:
                    self._fill_silence(dst_mv, 0, cap)
                    return cap, False
            else:
                if not ch.eof_marked and avail > self._target:
                    self.read_total = ch.write_total - self._target
                self.buffering = False
                self.need_fade_in = True

        avail = ch.write_total - self.read_total

        # バッファ過剰蓄積または書き込み追い越し時は目標位置へ再同期
        if not ch.eof_marked and (avail > self._max_level or avail < 0):
            self.read_total = ch.write_total - self._target
            avail = self._target
            self.need_fade_in = True
        elif avail < 0:
            self.read_total = ch.write_total
            avail = 0

        # 残量不足またはEOFドレイン完了処理
        if avail < cap:
            if eof_ready:
                if avail <= 0:
                    return 0, True
                self._copy_from_ring(dst_mv, 0, self.read_total, avail)
                self.read_total += avail
                if self.need_fade_in:
                    fl_in = self._fade_len if avail >= (self._fade_len * 2) else (avail // 2)
                    if fl_in > 0:
                        self._fade_in(dst_mv, fl_in)
                    self.need_fade_in = False
                fl_out = self._fade_len if avail >= (self._fade_len * 2) else (avail // 2)
                if fl_out > 0:
                    self._fade_out(dst_mv, avail - fl_out, fl_out)
                return avail, True

            if ch.eof_marked:
                # EOF猶予期間中: 残データがあれば先に出し、空なら32ms分だけ無音待ち
                if avail > 0:
                    self._copy_from_ring(dst_mv, 0, self.read_total, avail)
                    self.read_total += avail
                    if self.need_fade_in:
                        fl = self._fade_len if avail >= self._fade_len else avail
                        self._fade_in(dst_mv, fl)
                        self.need_fade_in = False
                    return avail, False
                wait_len = 256 if cap >= 256 else cap
                self._fill_silence(dst_mv, 0, wait_len)
                return wait_len, False

            # 通常配信中のアンダーラン時は残りをフェードアウトしてプリロール待ちへ戻る
            self.underruns += 1
            if avail > 0:
                self._copy_from_ring(dst_mv, 0, self.read_total, avail)
                fl = self._fade_len if avail >= self._fade_len else avail
                self._fade_out(dst_mv, avail - fl, fl)
            self._fill_silence(dst_mv, avail, cap - avail)
            self.read_total = ch.write_total
            self.buffering = True
            self.need_fade_in = True
            return cap, False

        # EOFドレイン中はドリフト補正を行わず等速で読み切る
        if ch.eof_marked:
            self._copy_from_ring(dst_mv, 0, self.read_total, cap)
            self.read_total += cap
            if self.need_fade_in:
                self._fade_in(dst_mv, self._fade_len)
                self.need_fade_in = False
            if eof_ready and self.read_total >= ch.write_total:
                self._fade_out(dst_mv, cap - self._fade_len, self._fade_len)
                return cap, True
            return cap, False

        # クロックドリフト補正
        if self.duplex:
            self._drift_div ^= 1
            if self._drift_div and avail > self._high and avail >= cap + 1:
                half = cap >> 1
                self._copy_from_ring(dst_mv, 0, self.read_total, half)
                self._copy_from_ring(dst_mv, half, self.read_total + half + 1, cap - half)
                self.read_total += cap + 1
            elif self._drift_div and avail < self._low:
                half = cap >> 1
                self._copy_from_ring(dst_mv, 0, self.read_total, half)
                dst_mv[half] = dst_mv[half - 1]
                self._copy_from_ring(dst_mv, half + 1, self.read_total + half, cap - half - 1)
                self.read_total += cap - 1
            else:
                self._copy_from_ring(dst_mv, 0, self.read_total, cap)
                self.read_total += cap
        else:
            if avail > self._high and avail >= cap + 2:
                half = cap >> 1
                self._copy_from_ring(dst_mv, 0, self.read_total, half)
                self._copy_from_ring(dst_mv, half, self.read_total + half + 1, cap - half)
                self.read_total += cap + 2
            elif avail < self._low:
                half = (cap >> 1) - 1
                self._copy_from_ring(dst_mv, 0, self.read_total, half)
                dst_mv[half] = dst_mv[half - 1]
                rem_src = (cap - 2) - half
                self._copy_from_ring(dst_mv, half + 1, self.read_total + half, rem_src)
                dst_mv[cap - 1] = dst_mv[cap - 2]
                self.read_total += cap - 2
            else:
                self._copy_from_ring(dst_mv, 0, self.read_total, cap)
                self.read_total += cap

        if self.need_fade_in:
            fl = self._fade_len if cap >= self._fade_len else cap
            self._fade_in(dst_mv, fl)
            self.need_fade_in = False

        return cap, False

class _UdpStreamManager:
    """複数UDPポートのオンデマンド受信・ACL検証・バッファプールを管理する"""

    def __init__(self, acl_raw=None):
        self.channels = {}     # port -> _UdpStreamChannel
        self.sock_map = {}     # sock -> _UdpStreamChannel
        self.poller = select.poll()
        self._rx_buf = bytearray(_STREAM_RX_MAX_PKT)
        self._rx_mv = memoryview(self._rx_buf)
        self._silence_mv = memoryview(bytearray([_STREAM_CENTER] * 2048))
        self._ring_pool = []   # 解放済み16KBバッファの再利用プール
        gc.collect()
        for _ in range(_STREAM_PREALLOC_RINGS):
            try:
                self._ring_pool.append(bytearray(_STREAM_RING_SIZE))
            except MemoryError:
                _log("[STREAM] WARN: Failed to preallocate 16KB ring buffer.")
                break

        self.acl_mode = ACL_DENY_ALL
        self._acl_exact = set()
        self._acl_cidrs = []
        self.acl_rules = []
        self._last_allowed_ip = None
        self._apply_acl(acl_raw, strict=False)
        self.event_cb = None
        self.act_flag = False

        self.duplex_preroll = _DUPLEX_PREROLL
        self.duplex_target = _DUPLEX_TARGET
        self.duplex_low = _DUPLEX_LOW
        self.duplex_high = _DUPLEX_HIGH
        self.duplex_max_level = _DUPLEX_MAX_LEVEL

    def _apply_acl(self, acl_raw, strict=False):
        mode, exact, cidrs, rules = compile_acl(acl_raw, strict=strict, log_prefix="[STREAM]")
        self.acl_mode = mode
        self._acl_exact = exact
        self._acl_cidrs = cidrs
        self.acl_rules = rules
        self._last_allowed_ip = None

        if mode == ACL_DENY_ALL:
            _log("[STREAM] ACL: empty (all UDP streams denied)")
            if self.channels:
                self.close_all()
        elif mode == ACL_ALLOW_ALL:
            _log("[STREAM] ACL: allow all (*)")
        else:
            _log(f"[STREAM] ACL: {len(rules)} rule(s) active -> {', '.join(rules)}")

    def set_acl(self, raw_list):
        """Web UI等からACLを動的更新する（不正エントリはValueError）"""
        self._apply_acl(raw_list, strict=True)

    def get_acl_mode_name(self):
        return ACL_MODE_NAMES[self.acl_mode]

    def is_ip_allowed(self, src_ip):
        if self.acl_mode == ACL_ALLOW_ALL:
            return True
        if self.acl_mode == ACL_DENY_ALL:
            return False
        if src_ip == self._last_allowed_ip:
            return True
        if src_ip in self._acl_exact:
            self._last_allowed_ip = src_ip
            return True
        if match_acl_cidr(src_ip, self._acl_cidrs):
            self._last_allowed_ip = src_ip
            return True
        return False

    def _close_channel(self, ch):
        ch.closed = True
        if ch.sock is not None:
            _unregister_quiet(self.poller, ch.sock)
            self.sock_map.pop(ch.sock, None)
            _close_quiet(ch.sock)
            ch.sock = None
        self.channels.pop(ch.port, None)
        if ch.ring is not None:
            if len(self._ring_pool) < _STREAM_MAX_PORTS:
                self._ring_pool.append(ch.ring)
            ch.ring = None
            ch.ring_mv = None
        if ch.duplex:
            _log(
                f"[STREAM] Closed DUPLEX UDP:{ch.port} "
                f"(rx_pkts={ch.rx_packets}, tx_pkts={ch.tx_packets}, "
                f"tx_err={ch.tx_errors}, dropped={ch.dropped_packets})"
            )
        else:
            _log(f"[STREAM] Closed UDP:{ch.port} (rx_pkts={ch.rx_packets}, dropped={ch.dropped_packets})")

    def poll(self):
        """メインループから高頻度に呼ばれるノンブロッキングUDP受信"""
        if not self.channels:
            return
        now = time.ticks_ms()
        sock_map = self.sock_map
        use_filter = (self.acl_mode != ACL_ALLOW_ALL)

        for sock_obj, ev in self.poller.ipoll(0):
            if not (ev & select.POLLIN):
                continue
            ch = sock_map.get(sock_obj)
            if ch is None or ch.closed:
                continue

            if use_filter:
                for _ in range(_STREAM_MAX_PKTS_PER_POLL):
                    try:
                        data, addr = sock_obj.recvfrom(_STREAM_RX_MAX_PKT)
                    except OSError:
                        break
                    if not data:
                        break
                    src_ip = addr[0]
                    if self.is_ip_allowed(src_ip):
                        ch.write_from_mv(memoryview(data), len(data), now)
                        self.act_flag = True
                    else:
                        ch.dropped_packets += 1
                        ch.last_dropped_ip = src_ip
                        if time.ticks_diff(now, ch.last_drop_log_ms) >= _STREAM_DROP_LOG_MS:
                            ch.last_drop_log_ms = now
                            _log(f"[STREAM] Denied UDP:{ch.port} from {src_ip} (dropped={ch.dropped_packets})")
            else:
                rx_buf = self._rx_buf
                rx_mv = self._rx_mv
                for _ in range(_STREAM_MAX_PKTS_PER_POLL):
                    try:
                        n = sock_obj.readinto(rx_buf)
                    except OSError:
                        break
                    if not n:
                        break
                    ch.write_from_mv(rx_mv, n, now)
                    self.act_flag = True

    def get_status(self):
        now = time.ticks_ms()
        result = []
        for port in sorted(self.channels.keys()):
            ch = self.channels[port]
            buf_bytes = 0
            underruns = 0
            for r in ch.readers:
                avail = ch.write_total - r.read_total
                if avail > buf_bytes:
                    buf_bytes = avail
                underruns += r.underruns
            receiving = ch.rx_packets > 0 and time.ticks_diff(now, ch.last_rx_ms) < 1500
            entry = {
                "port": port,
                "duplex": ch.duplex,
                "listeners": len(ch.readers),
                "receiving": receiving,
                "buffered_ms": buf_bytes // 8,
                "rx_packets": ch.rx_packets,
                "tx_packets": ch.tx_packets,
                "tx_errors": ch.tx_errors,
                "dropped_packets": ch.dropped_packets,
                "last_dropped_ip": ch.last_dropped_ip,
                "underruns": underruns
            }
            if ch.tx_addr:
                entry["tx_host"] = ch.tx_addr[0]
                entry["tx_port"] = ch.tx_addr[1]
            result.append(entry)
        return result

    def set_event_callback(self, cb):
        self.event_cb = cb

    def _emit_event(self, event_name, data):
        cb = self.event_cb
        if cb is not None:
            try:
                cb(event_name, data)
            except Exception as e:
                _log(f"[STREAM] Event callback error ({event_name}): {e}")

    def mark_eof(self, port):
        """外部管理I/Fからストリーム送出完了(EOF)を予約する"""
        ch = self.channels.get(port)
        if ch is None or ch.closed:
            return False, f"UDP:{port} is not active."
        ch.eof_marked = True
        ch.eof_marked_ms = time.ticks_ms()
        _log(f"[STREAM] EOF marked on UDP:{port}")
        return True, f"EOF marked on UDP:{port}"

    def is_port_busy_for_duplex(self, port):
        return port in self.channels

    def is_port_duplex_locked(self, port):
        ch = self.channels.get(port)
        return (ch is not None) and ch.duplex

    def open_port(self, port, meta=None, duplex=False, tx_addr=None):
        if self.acl_mode == ACL_DENY_ALL:
            raise OSError("Stream ACL is empty (all denied)")

        ch = self.channels.get(port)
        # 排他チェック: DUPLEX は同一ポートの重複不可、また DUPLEX 占有中ポートへの STREAM 相乗りも不可
        if ch is not None:
            if duplex or ch.duplex:
                raise OSError(f"UDP:{port} is already in use (duplex exclusive)")

        is_first = (ch is None)
        if ch is None:
            if len(self.channels) >= _STREAM_MAX_PORTS:
                raise OSError("Max concurrent UDP stream ports reached")

            if self._ring_pool:
                ring_buf = self._ring_pool.pop()
            else:
                try:
                    ring_buf = bytearray(_STREAM_RING_SIZE)
                except MemoryError:
                    gc.collect()
                    ring_buf = bytearray(_STREAM_RING_SIZE)

            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                sock.bind(("0.0.0.0", port))
                sock.setblocking(False)
            except Exception:
                _close_quiet(sock)
                if len(self._ring_pool) < _STREAM_MAX_PORTS:
                    self._ring_pool.append(ring_buf)
                raise

            ch = _UdpStreamChannel(port, sock, ring_buf, duplex=duplex, tx_addr=tx_addr)
            self.channels[port] = ch
            self.sock_map[sock] = ch
            self.poller.register(sock, select.POLLIN)
            if duplex and tx_addr:
                _log(f"[STREAM] Opened DUPLEX UDP:{port} <-> {tx_addr[0]}:{tx_addr[1]}")
            else:
                _log(f"[STREAM] Listening on UDP:{port}")

        reader = _UdpStreamReader(self, ch, meta=meta)
        ch.readers.append(reader)

        ev = {"port": port, "listeners": len(ch.readers), "first": is_first, "duplex": ch.duplex}
        if ch.tx_addr:
            ev["tx_host"] = ch.tx_addr[0]
            ev["tx_port"] = ch.tx_addr[1]
        if reader.meta:
            ev.update(reader.meta)
        self._emit_event("stream_open", ev)
        return reader

    def _release_reader(self, reader):
        ch = reader.ch
        if reader in ch.readers:
            ch.readers.remove(reader)
        remaining = len(ch.readers)
        is_last = (remaining == 0)
        if is_last and not ch.closed:
            self._close_channel(ch)

        ev = {"port": ch.port, "listeners": remaining, "last": is_last, "duplex": ch.duplex}
        if reader.meta:
            ev.update(reader.meta)
        self._emit_event("stream_close", ev)

    def close_all(self):
        for ch in list(self.channels.values()):
            port = ch.port
            is_dup = ch.duplex
            for r in list(ch.readers):
                r.closed = True
            ch.readers.clear()
            self._close_channel(ch)
            self._emit_event("stream_close", {
                "port": port,
                "listeners": 0,
                "last": True,
                "duplex": is_dup
            })

    def set_duplex_tuning(self, preroll_ms, target_ms):
        # DUPLEX_SLOT_SIZE (512B = 64ms) 未満にすると即アンダーランするため下限512Bを保証
        preroll = max(512, min(4096, int(preroll_ms) * 8))
        target = max(512, min(4096, int(target_ms) * 8))
        low = max(512, target - 256)
        high = min(8192, target + 512)
        max_level = min(12288, max(high + 1024, target * 3))

        self.duplex_preroll = preroll
        self.duplex_target = target
        self.duplex_low = low
        self.duplex_high = high
        self.duplex_max_level = max_level

        # 稼働中の DUPLEX リーダーにも即座に反映
        for ch in self.channels.values():
            if ch.duplex:
                for r in ch.readers:
                    r._preroll = preroll
                    r._target = target
                    r._low = low
                    r._high = high
                    r._max_level = max_level

def _load_wifi_config():
    """wifi_config.json を読み込む。未存在・未設定時でもデフォルト辞書を返す。"""
    _remove_quiet(_WIFI_CFG_TMP_FILE)
    default_cfg = _default_wifi_config()
    try:
        with open(WIFI_CONFIG_FILE, "r") as f:
            cfg = json.load(f)
    except (OSError, ValueError):
        _log(f"[WEB] {WIFI_CONFIG_FILE} not found or invalid. Creating template.")
        try:
            _save_json_atomic(WIFI_CONFIG_FILE, _WIFI_CFG_TMP_FILE, default_cfg)
        except OSError as e:
            _log(f"[WEB] Failed to write template {WIFI_CONFIG_FILE}: {e}")
        return default_cfg

    if not isinstance(cfg, dict):
        _log(f"[WEB] Invalid format in {WIFI_CONFIG_FILE}. Using default template.")
        return default_cfg

    default_cfg.update(cfg)
    return default_cfg


def _url_decode(s):
    """簡易URLデコード（ASCII文字のみ）"""
    if "%" not in s:
        return s
    out = bytearray()
    i = 0
    n = len(s)
    while i < n:
        ch = s[i]
        if ch == "%" and i + 2 < n:
            try:
                out.append(int(s[i + 1:i + 3], 16))
                i += 3
                continue
            except ValueError:
                pass
        out.append(ord(ch))
        i += 1
    try:
        return out.decode("utf-8")
    except UnicodeError:
        return ""


def _parse_query_param(raw_path, key):
    """クエリ文字列から指定キーの値を取得する"""
    qpos = raw_path.find("?")
    if qpos < 0:
        return ""
    for part in raw_path[qpos + 1:].split("&"):
        eq = part.find("=")
        if eq > 0 and part[:eq] == key:
            return _url_decode(part[eq + 1:])
    return ""

def _validate_safe_name(name, ext):
    """指定拡張子の安全なファイル名か検証する（パストラバーサル等を防止）"""
    if not name or len(name) > 64:
        return False
    if name[0] == "." or ".." in name or "/" in name or "\\" in name:
        return False
    if not name.lower().endswith(ext):
        return False
    for ch in name:
        c = ord(ch)
        is_alnum = (48 <= c <= 57) or (65 <= c <= 90) or (97 <= c <= 122)
        if not (is_alnum or ch in ("_", "-", ".")):
            return False
    return True

def _validate_wav_name(name):
    return _validate_safe_name(name, ".wav")

def _validate_log_name(name):
    return _validate_safe_name(name, ".log")

def _list_files_by_ext(ext):
    """ルートディレクトリ内の指定拡張子ファイルをソート済みリストで返す"""
    try:
        return sorted(f for f in os.listdir() if f.lower().endswith(ext))
    except OSError:
        return []

def _list_wav_files():
    return _list_files_by_ext(".wav")

def _list_log_files():
    return _list_files_by_ext(".log")

def _get_storage_bytes():
    """ストレージの空き容量・総容量をバイト単位で返す"""
    st = os.statvfs("/")  # type: ignore
    bsize = st[0]
    total = bsize * st[2]
    free = bsize * st[3]
    if free < 0:
        free = 0
    return free, total


class _ClientConn:
    """1クライアント接続の状態管理（完全ノンブロッキング）"""

    def __init__(self, sock, now_ms):
        self.sock = sock
        self.sock.setblocking(False)
        self.phase = _PHASE_RECV
        self.rx_buf = bytearray()
        self.header_end = -1
        self.content_length = 0
        self.req_line = ""
        self.auth_ok = False
        self.tx_hdr = b""
        self.tx_body = b""
        self.tx_pos = 0
        self.tx_file = None
        self.tx_chunk = None
        self.tx_chunk_len = 0
        self.rx_file = None
        self.rx_tmp_name = ""
        self.rx_target_name = ""
        self.rx_written = 0
        self.rx_total = 0
        self.rx_hdr_check = None
        self.timeout_ms = _CLIENT_TIMEOUT_MS
        self.last_active_ms = now_ms
        self.reboot_after_send = False

    def cleanup_upload(self):
        _close_quiet(self.rx_file)
        self.rx_file = None
        if self.rx_tmp_name:
            _remove_quiet(self.rx_tmp_name)
            self.rx_tmp_name = ""
        self.rx_hdr_check = None

    def close(self):
        _close_quiet(self.tx_file)
        self.tx_file = None
        self.cleanup_upload()
        _close_quiet(self.sock)
        self.sock = None
        self.rx_buf = None
        self.req_line = ""
        self.tx_hdr = b""
        self.tx_body = b""
        self.tx_chunk = None
        self.phase = _PHASE_CLOSED


class WebUI:
    STATE_CONNECTING = const(0)
    STATE_RUNNING = const(1)
    STATE_WAIT_RETRY = const(2)
    STATE_DISABLED = const(3)

    def __init__(self, pbx, cfg):
        self.pbx = pbx
        self._base_cfg = cfg
        self.ssid = str(cfg.get("ssid") or "")
        self.password = str(cfg.get("password") or "")
        self.port = int(cfg.get("port", 80))
        self._country = cfg.get("country")
        self._hostname = cfg.get("hostname")
        self._static_ip = cfg.get("static_ip")

        # --- BASIC認証トークンの事前生成 ---
        self.auth_user = str(cfg.get("auth_user") or "")
        self.auth_password = str(cfg.get("auth_password") or "")
        self.auth_expected = None
        self._rebuild_auth_header()
        if self.auth_expected is not None:
            _log("[WEB] Basic authentication enabled.")

        # 国コード設定（日本の12-13ch等に対応）
        if rp2 and self._country:
            try:
                rp2.country(self._country)
            except Exception:
                pass

        # ホスト名設定
        if self._hostname and hasattr(network, "hostname"):
            try:
                network.hostname(self._hostname)
            except Exception:
                pass

        self.wlan = network.WLAN(network.STA_IF)
        self._wlan_configured = False

        self.server_sock = None
        self.poller = select.poll()
        self.clients = []
        self._upload_client = None

        self._storage_cache = None
        try:
            self._storage_cache = _get_storage_bytes()
        except OSError:
            pass

        self.ip = None
        self.pending_reboot = False
        self._net_act = False

        self.console = None
        self.web_console = bool(cfg.get("web_console", False))
        try:
            wc_to = int(cfg.get("web_console_timeout", 0))
        except (TypeError, ValueError):
            wc_to = 0
        self.web_console_timeout = wc_to if 1 <= wc_to <= 1440 else 0
        self._web_console_expire_ts = (
            time.time() + self.web_console_timeout * 60
            if (self.web_console and self.web_console_timeout > 0)
            else 0
        )
        if self.web_console:
            t_str = f"{self.web_console_timeout}min" if self.web_console_timeout > 0 else "unlimited"
            _log(f"[WEB] Web Console enabled at boot (timeout={t_str}).")

        # UDP音声ストリーム管理（ACL適用）
        self._stream_mgr = _UdpStreamManager(cfg.get("stream_allow"))

        # 管理インタフェース (mgmt_if.py) のオプション読み込み
        self.mgmt = None
        try:
            import mgmt_if as _mgmt_if_mod
            self.mgmt = _mgmt_if_mod.create(pbx, self._stream_mgr, cfg, log_fn=_log)
            if self.mgmt:
                pbx.module_versions["mgmt_if"] = getattr(_mgmt_if_mod, "VERSION", "?")
                pbx.event_sink = self.mgmt.on_event
                pbx.can_route_dial_cb = self.mgmt.has_dial_client
                self._stream_mgr.set_event_callback(self.mgmt.on_event)
        except ImportError:
            _log("[MGMT] mgmt_if.py not found. Management interface disabled.")
        except Exception as e:
            _log(f"[MGMT] Failed to initialize Management interface: {e}")
        gc.collect()

        # 前回の中断ゴミが残っていれば起動時に掃除
        _remove_quiet(_UPLOAD_TMP_FILE)
        _remove_quiet(_WIFI_CFG_TMP_FILE)

        # 全クライアント共用の受信一時バッファ（毎回のrecv確保を防止）
        self._rx_tmp = bytearray(_CHUNK_SIZE)
        self._rx_mv = memoryview(self._rx_tmp)

        now = time.ticks_ms()
        self.state_time = now
        self.last_wifi_check = now

        if self.ssid:
            self.state = self.STATE_CONNECTING
            self._start_wifi_connect()
        else:
            self.state = self.STATE_DISABLED
            _log("[WEB] Wi-Fi SSID is not configured. Use 'SET WIFI SSID <ssid>' on console.")

    def _check_web_console_timeout(self):
        """時限設定がある場合、期限経過で自動的に Web Console を無効化する"""
        if self.web_console and self._web_console_expire_ts > 0:
            if time.time() >= self._web_console_expire_ts:
                self.web_console = False
                self._web_console_expire_ts = 0
                _log("[WEB] Web Console auto-disabled (timeout reached).")

    def set_web_console(self, enabled, timeout_min=0):
        if not enabled:
            self.web_console = False
            self._web_console_expire_ts = 0
            _log("[WEB] Web Console disabled.")
            return True, "Web Console disabled (in memory). Run 'save_wifi' to persist."

        if timeout_min < 0 or timeout_min > 1440:
            return False, "Timeout must be 0 (unlimited) or 1..1440 minutes."

        self.web_console = True
        self.web_console_timeout = timeout_min
        if timeout_min > 0:
            self._web_console_expire_ts = time.time() + timeout_min * 60
            msg = f"Web Console enabled for {timeout_min} min (in memory)."
        else:
            self._web_console_expire_ts = 0
            msg = "Web Console enabled (no timeout / unlimited, in memory)."
        if self.auth_expected is None:
            msg += " [WARN: Web UI Basic Auth is OFF]"
        _log(f"[WEB] {msg}")
        return True, msg

    def get_web_console_status(self):
        self._check_web_console_timeout()
        enabled = bool(self.web_console and self.console is not None)
        rem = None
        if enabled and self._web_console_expire_ts > 0:
            rem = max(0, int(self._web_console_expire_ts - time.time()))
        return {
            "enabled": enabled,
            "timeout_min": self.web_console_timeout,
            "remaining_sec": rem
        }

    def _rebuild_auth_header(self):
        if self.auth_user or self.auth_password:
            raw_cred = f"{self.auth_user}:{self.auth_password}".encode("utf-8")
            b64 = binascii.b2a_base64(raw_cred).decode("ascii").replace("\n", "").replace("\r", "")
            self.auth_expected = "Basic " + b64
        else:
            self.auth_expected = None

    def _disable_wlan_pm(self):
        """Wi-Fi省電力モードを無効化してHTTP/UDP応答の遅延を低減する"""
        try:
            self.wlan.config(pm=0xA11140)
        except Exception:
            pass

    def _unregister_sock(self, sock):
        _unregister_quiet(self.poller, sock)

    def _is_flash_busy(self):
        return self._upload_client is not None or not self.pbx.is_quiet_for_gc()

    def _get_storage_bytes(self, force=False):
        """空き容量・総容量を返す。PBXビジー中（音声再生中等）はFlash走査を避けキャッシュを返す"""
        if force or self._storage_cache is None or not self._is_flash_busy():
            try:
                self._storage_cache = _get_storage_bytes()
            except OSError:
                if self._storage_cache is None:
                    return 0, 0
        return self._storage_cache

    def _format_url(self):
        return f"http://{self.ip}/" if self.port == 80 else f"http://{self.ip}:{self.port}/"

    def _ensure_wlan_ready(self):
        if not self.wlan.active():
            self.wlan.active(True)
            time.sleep_ms(300)
            self._wlan_configured = False

        if not self._wlan_configured:
            self._disable_wlan_pm()

            # 固定IP指定がある場合
            sip = self._static_ip
            if isinstance(sip, dict) and sip.get("ip"):
                self.wlan.ifconfig((
                    sip["ip"],
                    sip.get("subnet", "255.255.255.0"),
                    sip.get("gateway", "192.168.1.1"),
                    sip.get("dns", sip.get("gateway", "192.168.1.1"))
                ))
            self._wlan_configured = True

    def _write_wifi_config_file(self, updates):
        """wifi_config.json の指定キーだけを安全に書き換える"""
        if self._is_flash_busy():
            return False, "Cannot save while PBX is busy (audio/dialing/ringing). Try again when idle."

        try:
            with open(WIFI_CONFIG_FILE, "r") as f:
                cfg = json.load(f)
            if not isinstance(cfg, dict):
                cfg = _default_wifi_config()
        except (OSError, ValueError):
            cfg = _default_wifi_config()
            cfg.update(self._base_cfg)

        cfg.update(updates)

        try:
            _save_json_atomic(WIFI_CONFIG_FILE, _WIFI_CFG_TMP_FILE, cfg)
        except OSError as e:
            return False, f"Failed to save {WIFI_CONFIG_FILE}: {e}"

        self._base_cfg = cfg
        return True, f"Saved to {WIFI_CONFIG_FILE}"

    # --- コンソール向け Wi-Fi / Basic 認証設定 I/F ---
    def set_wifi_ssid(self, ssid):
        if not ssid:
            return False, "SSID cannot be empty."
        if len(ssid.encode("utf-8")) > 32:
            return False, "SSID must be 32 bytes or less."
        self.ssid = ssid
        return True, f"Wi-Fi SSID set to '{ssid}' (in memory). Run 'save_wifi' and 'wifi_reconnect' or reboot."

    def set_wifi_password(self, password):
        if password and len(password.encode("utf-8")) > 63:
            return False, "Wi-Fi password must be 63 bytes or less."
        self.password = password
        if password:
            return True, f"Wi-Fi password updated (length={len(password)}, in memory). Run 'save_wifi' and 'wifi_reconnect' or reboot."
        return True, "Wi-Fi password cleared (open network, in memory). Run 'save_wifi' and 'wifi_reconnect' or reboot."

    def set_auth(self, user, password):
        if ":" in user:
            return False, "Auth username cannot contain ':'."
        self.auth_user = user
        self.auth_password = password
        self._rebuild_auth_header()
        if self.auth_expected is None:
            _log("[WEB] Basic authentication disabled (in memory).")
            return True, "Web UI Basic Auth disabled (applied immediately, in memory). Run 'save_wifi' to persist."
        _log(f"[WEB] Basic authentication updated for user '{user}' (in memory).")
        return True, f"Web UI Basic Auth set for user '{user}' (applied immediately, in memory). Run 'save_wifi' to persist."

    def reconnect_wifi(self):
        if not self.ssid:
            self.ip = None
            self._stop_server()
            self.state = self.STATE_DISABLED
            return False, "Wi-Fi SSID is not set. Run 'SET WIFI SSID <ssid>' first."

        self.ip = None
        self._stop_server()
        try:
            if self.wlan.active():
                self.wlan.disconnect()
        except Exception:
            pass
        self._start_wifi_connect()
        return True, f"Reconnecting to Wi-Fi '{self.ssid}'..."

    def save_wifi_config(self):
        """コンソールで変更した Wi-Fi / Basic認証 / Webコンソール設定を wifi_config.json へ保存する"""
        self._check_web_console_timeout()
        ok, msg = self._write_wifi_config_file({
            "ssid": self.ssid,
            "password": self.password,
            "auth_user": self.auth_user,
            "auth_password": self.auth_password,
            "web_console": self.web_console,
            "web_console_timeout": self.web_console_timeout
        })
        if ok:
            _log(f"[WEB] Saved Wi-Fi, Auth & WebCon settings to {WIFI_CONFIG_FILE}")
            return True, f"Wi-Fi, Auth & WebCon settings saved to {WIFI_CONFIG_FILE}"
        return False, msg

    def get_wifi_summary(self):
        """コンソール stat 用の Wi-Fi / 認証 / WebCon サマリ"""
        self._check_web_console_timeout()
        ssid_str = f"'{self.ssid}'" if self.ssid else "(not set)"
        pass_str = "SET" if self.password else "NONE"
        auth_str = f"ON (user='{self.auth_user}')" if self.auth_expected is not None else "OFF"
        if self.web_console:
            if self._web_console_expire_ts > 0:
                rem_m = max(1, (int(self._web_console_expire_ts - time.time()) + 59) // 60)
                wc_str = f"ON (~{rem_m}m left)"
            else:
                wc_str = "ON (unlimited)"
        else:
            wc_str = "OFF"
        return f"SSID={ssid_str}, Pass={pass_str}, Auth={auth_str}, WebCon={wc_str}"

    # --- AudioWorker 向けストリームプロバイダ I/F ---
    def get_stream_port(self, spec):
        """STREAM / DUPLEX 仕様文字列から受信UDPポート番号(int)を抽出する。該当外は None"""
        try:
            dup = _parse_duplex_spec(spec)
            if dup is not None:
                return dup[0]
            return _parse_stream_spec(spec)
        except ValueError:
            return None

    def check_stream_syntax(self, spec):
        """設定登録時の構文チェックを行い、正規化文字列を返す"""
        dup = _parse_duplex_spec(spec)
        if dup is not None:
            rx_port, tx_host, tx_port = dup
            return f"DUPLEX:{rx_port}:{tx_host}:{tx_port}"
        port = _parse_stream_spec(spec)
        if port is not None:
            return f"STREAM:{port}"
        raise ValueError(f"Invalid stream spec: '{spec}'")

    def validate_stream_spec(self, spec):
        """再生・通話開始前の事前チェック（構文 + Wi-Fi + ACL + DUPLEX排他）"""
        norm = self.check_stream_syntax(spec)
        if self.state != self.STATE_RUNNING:
            raise OSError("Wi-Fi is not connected")
        if self._stream_mgr.acl_mode == ACL_DENY_ALL:
            raise OSError("Stream ACL (stream_allow) is empty; all streams denied")

        dup = _parse_duplex_spec(norm)
        if dup is not None:
            rx_port = dup[0]
            if self._stream_mgr.is_port_busy_for_duplex(rx_port):
                raise OSError(f"DUPLEX port UDP:{rx_port} is busy")
        else:
            port = _parse_stream_spec(norm)
            if self._stream_mgr.is_port_duplex_locked(port):
                raise OSError(f"UDP:{port} is locked by DUPLEX")
        return norm

    def open_stream(self, spec, meta=None):
        """指定仕様の UDP ストリームリーダー（単方向 or 双方向）を開く"""
        norm = self.validate_stream_spec(spec)
        dup = _parse_duplex_spec(norm)
        if dup is not None:
            rx_port, tx_host, tx_port = dup
            return self._stream_mgr.open_port(
                rx_port, meta=meta, duplex=True, tx_addr=(tx_host, tx_port)
            )
        port = _parse_stream_spec(norm)
        return self._stream_mgr.open_port(port, meta=meta, duplex=False)

    def apply_duplex_tuning(self, preroll_ms, target_ms):
        self._stream_mgr.set_duplex_tuning(preroll_ms, target_ms)

    def get_mgmt_status_text(self):
        """コンソール stat 用の管理I/F状態サマリ"""
        if self.mgmt:
            return self.mgmt.get_status_text()
        return None

    def poll_streams(self):
        """メインループから毎周期呼ばれる軽量UDP受信処理"""
        if self.state == self.STATE_RUNNING:
            self._stream_mgr.poll()

    def pop_net_activity(self):
        """直前のtick以降にIP側送受信(UDP/HTTP/MGMT)があればTrueを返してクリア"""
        act = self._net_act
        self._net_act = False
        if self._stream_mgr.act_flag:
            self._stream_mgr.act_flag = False
            act = True
        if self.mgmt and self.mgmt.act_flag:
            self.mgmt.act_flag = False
            act = True
        return act

    def get_stream_status_text(self):
        st = self._stream_mgr.get_status()
        if not st:
            return None
        parts = []
        for s in st:
            rx = "RX" if s["receiving"] else "WAIT"
            drop = f", drop={s['dropped_packets']}" if s["dropped_packets"] else ""
            if s.get("duplex"):
                tx_dst = f"{s.get('tx_host')}:{s.get('tx_port')}"
                parts.append(
                    f"DUPLEX:{s['port']}->{tx_dst}({rx}, {s['buffered_ms']}ms, rx={s['rx_packets']}, tx={s['tx_packets']}{drop})"
                )
            else:
                parts.append(
                    f"UDP:{s['port']}({rx}, {s['listeners']}ch, {s['buffered_ms']}ms, pkts={s['rx_packets']}{drop})"
                )
        return " | ".join(parts)

    def save_stream_acl(self):
        """wifi_config.json の stream_allow だけを安全に書き換えてFlash保存する"""
        ok, msg = self._write_wifi_config_file({
            "stream_allow": list(self._stream_mgr.acl_rules)
        })
        if ok:
            _log(f"[STREAM] Saved stream_allow ({len(self._stream_mgr.acl_rules)} rule(s)) to {WIFI_CONFIG_FILE}")
            return True, f"Stream ACL saved to {WIFI_CONFIG_FILE}"
        return False, msg

    def save_mgmt_config(self):
        """wifi_config.json の mgmt_* 設定だけを安全に書き換えてFlash保存する"""
        if not self.mgmt:
            return False, "Management interface (mgmt_if.py) is not loaded."
        ok, msg = self._write_wifi_config_file({
            "mgmt_port": self.mgmt.port,
            "mgmt_token": self.mgmt.token,
            "mgmt_allow": list(self.mgmt.acl_rules)
        })
        if ok:
            _log(f"[MGMT] Saved mgmt settings (port={self.mgmt.port}, acl={len(self.mgmt.acl_rules)}) to {WIFI_CONFIG_FILE}")
            return True, f"Management settings saved to {WIFI_CONFIG_FILE}"
        return False, msg

    # --- Wi-Fi / HTTP サーバー管理 ---
    def _start_wifi_connect(self):
        if not self.ssid:
            self.state = self.STATE_DISABLED
            return
        self._ensure_wlan_ready()
        _log(f"[WEB] Connecting to Wi-Fi '{self.ssid}'...")
        try:
            self.wlan.connect(self.ssid, self.password)
        except Exception as e:
            _log(f"[WEB] Wi-Fi connect error: {e}")
        self.state = self.STATE_CONNECTING
        now = time.ticks_ms()
        self.state_time = now
        self.last_wifi_check = now

    def _start_server(self):
        self._disable_wlan_pm()
        self._stop_server()
        addr = socket.getaddrinfo("0.0.0.0", self.port)[0][-1]
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(addr)
        s.listen(4)
        s.setblocking(False)
        self.server_sock = s
        self.poller.register(s, select.POLLIN)

        self.ip = self.wlan.ifconfig()[0]
        _log(f"[WEB] Wi-Fi connected. Web UI ready at {self._format_url()}")
        if self.mgmt:
            self.mgmt.start(self.ip)

    def _stop_server(self):
        if self.mgmt:
            self.mgmt.stop()
        self._stream_mgr.close_all()
        self._upload_client = None
        for c in self.clients:
            self._unregister_sock(c.sock)
            c.close()
        self.clients.clear()

        if self.server_sock:
            self._unregister_sock(self.server_sock)
            _close_quiet(self.server_sock)
            self.server_sock = None

    def get_status_text(self):
        if self.state == self.STATE_DISABLED:
            return "Disabled (SSID not set)"
        if self.state == self.STATE_RUNNING and self.ip:
            return self._format_url()
        if self.state == self.STATE_CONNECTING:
            return f"Connecting to {self.ssid}..."
        return "Disconnected (retrying)"

    def shutdown(self):
        self._stop_server()
        try:
            if self.wlan:
                self.wlan.disconnect()
                self.wlan.active(False)
        except Exception:
            pass

    def update(self):
        """メインループ(Core 0)から毎ティック呼ばれるノンブロッキング更新"""
        self._check_web_console_timeout()
        if self.state == self.STATE_DISABLED:
            return

        now = time.ticks_ms()

        # Wi-Fi接続管理
        if self.state == self.STATE_CONNECTING:
            if time.ticks_diff(now, self.last_wifi_check) < 250:
                return
            self.last_wifi_check = now

            if self.wlan.isconnected():
                try:
                    self._start_server()
                    self.state = self.STATE_RUNNING
                except Exception as e:
                    _log(f"[WEB] Server start error: {e}")
                    self.state = self.STATE_WAIT_RETRY
                    self.state_time = now
            else:
                st = self.wlan.status()
                if st < 0 or time.ticks_diff(now, self.state_time) > 15000:
                    _log(f"[WEB] Wi-Fi connection failed (status={st}). Retrying in {_WIFI_RETRY_MS // 1000}s...")
                    try:
                        self.wlan.disconnect()
                    except Exception:
                        pass
                    self.state = self.STATE_WAIT_RETRY
                    self.state_time = now
            return

        if self.state == self.STATE_WAIT_RETRY:
            if time.ticks_diff(now, self.state_time) >= _WIFI_RETRY_MS:
                self._start_wifi_connect()
            return

        # 稼働中のWi-Fiリンク監視（5秒ごと）
        if time.ticks_diff(now, self.last_wifi_check) >= _WIFI_CHECK_MS:
            self.last_wifi_check = now
            if not self.wlan.isconnected():
                _log("[WEB] Wi-Fi disconnected. Stopping HTTP server & reconnecting...")
                self.ip = None
                self._stop_server()
                self._start_wifi_connect()
                return

        # 受信イベント処理（ゼロアロケーションの ipoll(0)）
        for sock_obj, ev in self.poller.ipoll(0):
            if sock_obj is self.server_sock:
                self._accept_client(now)
                break
            else:
                client = self._find_client(sock_obj)
                if not client:
                    continue
                phase = client.phase
                if phase == _PHASE_RECV or phase == _PHASE_UPLOAD:
                    if ev & (select.POLLERR | select.POLLHUP):
                        self._remove_client(client)
                        break
                    if ev & select.POLLIN:
                        try:
                            if phase == _PHASE_RECV:
                                self._handle_recv(client, now)
                                if client.phase != _PHASE_RECV:
                                    break
                            else:
                                self._handle_upload_recv(client, now)
                                break
                        except Exception as e:
                            _log(f"[WEB] Client recv/dispatch error: {e}")
                            self._remove_client(client)
                            break

        # 管理I/F更新・送信処理とタイムアウト監視（list複製なしの逆順ループ）
        if self.mgmt:
            try:
                self.mgmt.update()
            except Exception as e:
                _log(f"[MGMT] Update error: {e}")
        for i in range(len(self.clients) - 1, -1, -1):
            client = self.clients[i]
            if client.phase == _PHASE_SEND:
                try:
                    self._handle_send(client, now)
                except Exception as e:
                    _log(f"[WEB] Client send error: {e}")
                    self._remove_client(client)
                    continue
            if client.phase != _PHASE_CLOSED:
                if time.ticks_diff(now, client.last_active_ms) > client.timeout_ms:
                    self._remove_client(client)

        # 再起動APIのレスポンス送信完了後に再起動を実行
        if self.pending_reboot and not self.clients:
            self.pending_reboot = False
            _log("[WEB] Rebooting PBX by Web UI request...")
            self.pbx.reboot(delay_ms=300)

    def _accept_client(self, now):
        try:
            conn, _ = self.server_sock.accept()
        except OSError:
            return

        if len(self.clients) >= _MAX_CLIENTS:
            _close_quiet(conn)
            return

        client = _ClientConn(conn, now)
        self.clients.append(client)
        self.poller.register(conn, select.POLLIN)

    def _find_client(self, sock_obj):
        for c in self.clients:
            if c.sock is sock_obj:
                return c
        return None

    def _remove_client(self, client):
        if self._upload_client is client:
            self._upload_client = None
        self._unregister_sock(client.sock)
        client.close()
        if client in self.clients:
            self.clients.remove(client)

    def _handle_recv(self, client, now):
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

        client.last_active_ms = now
        self._net_act = True
        client.rx_buf.extend(self._rx_mv[:n])

        if client.header_end < 0 and len(client.rx_buf) > _MAX_REQ_SIZE:
            self._unregister_sock(client.sock)
            self._queue_err(client, "Request too large", "413 Payload Too Large")
            return

        if client.header_end < 0:
            idx = client.rx_buf.find(b"\r\n\r\n")
            if idx >= 0:
                client.header_end = idx + 4
                try:
                    header_text = str(memoryview(client.rx_buf)[:idx], "utf-8")
                except UnicodeError:
                    header_text = bytes(memoryview(client.rx_buf)[:idx]).decode("utf-8", "ignore")

                lines = header_text.split("\r\n")
                client.req_line = lines[0] if lines else ""
                auth_ok = (self.auth_expected is None)
                for line in lines[1:]:
                    colon = line.find(":")
                    if colon > 0:
                        k = line[:colon].strip().lower()
                        if k == "content-length":
                            try:
                                cl = int(line[colon + 1:].strip())
                                client.content_length = cl if cl > 0 else 0
                            except ValueError:
                                client.content_length = 0
                        elif not auth_ok and k == "authorization":
                            auth_ok = (line[colon + 1:].strip() == self.auth_expected)
                client.auth_ok = auth_ok

                parts = client.req_line.split(" ")
                if len(parts) >= 2 and parts[0].upper() == "POST":
                    path_only = parts[1].split("?", 1)[0]
                    if path_only == "/api/wavs/upload":
                        self._start_upload(client, parts[1], now)
                        return

                if client.header_end + client.content_length > _MAX_REQ_SIZE:
                    self._unregister_sock(client.sock)
                    self._queue_err(client, "Request too large", "413 Payload Too Large")
                    return

        if client.header_end >= 0:
            if len(client.rx_buf) - client.header_end >= client.content_length:
                self._unregister_sock(client.sock)
                self._dispatch_request(client)

    # --- WAV ストリーミングアップロード処理 ---
    def _abort_upload(self, client, msg, status="400 Bad Request"):
        if self._upload_client is client:
            self._upload_client = None
        client.cleanup_upload()
        self._unregister_sock(client.sock)
        self._queue_err(client, msg, status)

    def _start_upload(self, client, raw_path, now):
        if not client.auth_ok:
            self._unregister_sock(client.sock)
            self._queue_unauthorized(client)
            return

        if self._upload_client is not None:
            self._abort_upload(client, "Another upload is already in progress.", "409 Conflict")
            return

        if not self.pbx.is_quiet_for_gc():
            self._abort_upload(client, "PBX is busy (audio/dialing/ringing). Try again when idle.", "409 Conflict")
            return

        filename = _parse_query_param(raw_path, "name").strip()
        if not _validate_wav_name(filename):
            self._abort_upload(client, "Invalid filename. Use ASCII letters/digits/_/- ending with .wav.", "400 Bad Request")
            return

        total = client.content_length
        if total < 44:
            self._abort_upload(client, "File too small or missing Content-Length.", "400 Bad Request")
            return

        free_bytes, _ = self._get_storage_bytes(force=True)
        if total + _STORAGE_MARGIN_BYTES > free_bytes:
            self._abort_upload(
                client,
                f"Insufficient storage (need {total // 1024} KB + 16 KB margin, free {free_bytes // 1024} KB). Delete old WAV first if overwriting.",
                "507 Insufficient Storage"
            )
            return

        try:
            f = open(_UPLOAD_TMP_FILE, "wb")
        except OSError as e:
            self._abort_upload(client, f"Failed to open temp file: {e}", "500 Internal Server Error")
            return

        self._upload_client = client
        client.rx_file = f
        client.rx_tmp_name = _UPLOAD_TMP_FILE
        client.rx_target_name = filename
        client.rx_total = total
        client.rx_written = 0
        client.rx_hdr_check = bytearray()
        client.timeout_ms = _UPLOAD_TIMEOUT_MS
        client.last_active_ms = now
        client.phase = _PHASE_UPLOAD

        extra_len = len(client.rx_buf) - client.header_end
        if extra_len > 0:
            take = extra_len if extra_len <= total else total
            init_mv = memoryview(client.rx_buf)[client.header_end:client.header_end + take]
            ok = self._write_upload_chunk(client, init_mv)
            if not ok:
                return

        client.rx_buf = None

        if client.rx_written >= client.rx_total:
            self._finish_upload(client)

    def _write_upload_chunk(self, client, mv):
        if client.rx_hdr_check is not None:
            need = 12 - len(client.rx_hdr_check)
            if need > 0:
                take = need if len(mv) >= need else len(mv)
                client.rx_hdr_check.extend(mv[:take])
            if len(client.rx_hdr_check) >= 12:
                if client.rx_hdr_check[0:4] != b"RIFF" or client.rx_hdr_check[8:12] != b"WAVE":
                    self._abort_upload(client, "Not a valid WAV file (RIFF/WAVE header missing).", "400 Bad Request")
                    return False
                client.rx_hdr_check = None

        try:
            client.rx_file.write(mv)
        except OSError as e:
            self._abort_upload(client, f"Flash write error: {e}", "500 Internal Server Error")
            return False

        client.rx_written += len(mv)
        return True

    def _handle_upload_recv(self, client, now):
        if not self.pbx.is_quiet_for_gc():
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

        client.last_active_ms = now
        rem = client.rx_total - client.rx_written
        take = n if n <= rem else rem
        if take > 0:
            if not self._write_upload_chunk(client, self._rx_mv[:take]):
                return

        if client.rx_written >= client.rx_total:
            self._finish_upload(client)

    def _finish_upload(self, client):
        self._unregister_sock(client.sock)
        _close_quiet(client.rx_file)
        client.rx_file = None

        target = client.rx_target_name
        tmp = client.rx_tmp_name
        client.rx_tmp_name = ""
        size = client.rx_written

        try:
            _remove_quiet(target)
            os.rename(tmp, target)
        except OSError as e:
            _remove_quiet(tmp)
            self._upload_client = None
            self._queue_err(client, f"Failed to finalize file: {e}", "500 Internal Server Error")
            return

        self._upload_client = None
        is_digit = target.lower() in _DIGIT_WAVS
        msg = f"Uploaded '{target}' ({size} bytes)."
        if is_digit:
            msg += " Reboot PBX to reload TCID RAM cache."
        _log(f"[WEB] {msg}")
        self._queue_json(client, {
            "ok": True,
            "msg": msg,
            "name": target,
            "size": size,
            "reboot_recommended": is_digit
        })

    # --- レスポンス送信処理 ---
    def _finish_send(self, client):
        reboot_flag = client.reboot_after_send
        self._remove_client(client)
        if reboot_flag:
            self.pending_reboot = True

    def _handle_send(self, client, now):
        if client.tx_hdr:
            buf = client.tx_hdr
            end = min(client.tx_pos + _CHUNK_SIZE, len(buf))
            stage = 0
        elif client.tx_body:
            buf = client.tx_body
            end = min(client.tx_pos + _CHUNK_SIZE, len(buf))
            stage = 1
        elif client.tx_file:
            if client.tx_pos >= client.tx_chunk_len:
                n = client.tx_file.readinto(client.tx_chunk)
                if not n:
                    self._finish_send(client)
                    return
                client.tx_chunk_len = n
                client.tx_pos = 0
            buf = client.tx_chunk
            end = client.tx_chunk_len
            stage = 2
        else:
            self._finish_send(client)
            return

        try:
            sent = client.sock.send(memoryview(buf)[client.tx_pos:end])
        except OSError as e:
            if _is_would_block(e):
                return
            self._remove_client(client)
            return

        if not sent:
            return

        client.tx_pos += sent
        client.last_active_ms = now
        self._net_act = True

        if stage == 0 and client.tx_pos >= len(client.tx_hdr):
            client.tx_hdr = b""
            client.tx_pos = 0
            if not client.tx_body and not client.tx_file:
                self._finish_send(client)
        elif stage == 1 and client.tx_pos >= len(client.tx_body):
            client.tx_body = b""
            client.tx_pos = 0
            if not client.tx_file:
                self._finish_send(client)

    def _prepare_send(self, client, status, content_type, content_len, no_cache=True, extra_headers=""):
        cache_hdr = "Cache-Control: no-store\r\n" if no_cache else ""
        client.tx_hdr = (
            f"HTTP/1.1 {status}\r\n"
            f"Content-Type: {content_type}\r\n"
            f"Content-Length: {content_len}\r\n"
            f"{cache_hdr}"
            f"{extra_headers}"
            "Connection: close\r\n\r\n"
        ).encode("utf-8")
        client.tx_pos = 0
        client.rx_buf = None
        client.req_line = ""
        client.phase = _PHASE_SEND

    def _queue_response(self, client, status, content_type, body_bytes, no_cache=True, extra_headers=""):
        self._prepare_send(client, status, content_type, len(body_bytes), no_cache=no_cache, extra_headers=extra_headers)
        client.tx_body = body_bytes

    def _queue_unauthorized(self, client):
        self._queue_response(
            client,
            "401 Unauthorized",
            "text/plain; charset=utf-8",
            b"Unauthorized",
            no_cache=True,
            extra_headers='WWW-Authenticate: Basic realm="Pico PBX"\r\n'
        )

    def _queue_json(self, client, payload, status="200 OK"):
        body = payload.encode("utf-8") if isinstance(payload, str) else json.dumps(payload).encode("utf-8")
        self._queue_response(client, status, "application/json; charset=utf-8", body, no_cache=True)

    def _queue_err(self, client, msg, status="400 Bad Request"):
        self._queue_json(client, {"ok": False, "msg": msg}, status=status)

    def _queue_result(self, client, ok, msg, fail_status="200 OK"):
        self._queue_json(client, {"ok": ok, "msg": msg}, status="200 OK" if ok else fail_status)

    def _queue_file(self, client, filename, content_type, extra_headers="", no_cache=False):
        try:
            fsize = os.stat(filename)[6]
            f = open(filename, "rb")
        except OSError:
            self._queue_response(client, "404 Not Found", "text/plain; charset=utf-8", f"{filename} not found".encode("utf-8"))
            return

        self._prepare_send(client, "200 OK", content_type, fsize, no_cache=no_cache, extra_headers=extra_headers)
        client.tx_body = b""
        client.tx_file = f
        client.tx_chunk = bytearray(_CHUNK_SIZE)
        client.tx_chunk_len = 0

    def _find_vext_users(self, filename):
        users = [ext for ext, cfg in self.pbx.virtual_exts.items() if cfg.get("file") == filename]
        users.sort()
        return users

    def _require_web_console(self, client):
        self._check_web_console_timeout()
        if not self.web_console or self.console is None:
            self._queue_err(client, "Web Console is disabled.", "403 Forbidden")
            return False
        return True

    def _require_mgmt(self, client):
        if not self.mgmt:
            self._queue_err(client, "Management interface (mgmt_if.py) is not loaded.", "404 Not Found")
            return False
        return True

    def _dispatch_request(self, client):
        parts = client.req_line.split(" ")
        if len(parts) < 2:
            self._queue_err(client, "Bad request")
            return

        method = parts[0].upper()
        raw_path = parts[1]
        path = raw_path.split("?", 1)[0]

        if not client.auth_ok:
            self._queue_unauthorized(client)
            return

        if method == "GET":
            if self._dispatch_get(client, path, raw_path):
                return
        elif method == "POST":
            data = self._parse_json_body(client)
            client.rx_buf = None
            if data is None:
                self._queue_err(client, "Invalid JSON body")
                return
            if self._dispatch_post(client, path, data):
                return

        self._queue_err(client, f"Not found: {path}", "404 Not Found")

    def _parse_json_body(self, client):
        if client.content_length <= 0:
            return {}
        body_mv = memoryview(client.rx_buf)[client.header_end:client.header_end + client.content_length]
        try:
            val = json.loads(str(body_mv, "utf-8"))
            return val if isinstance(val, dict) else {}
        except Exception:
            return None

    def _dispatch_get(self, client, path, raw_path):
        if path in ("/", "/index.html"):
            self._queue_file(client, INDEX_FILE, "text/html; charset=utf-8")
            return True

        if path == "/api/status":
            st = self.pbx.get_status()
            st["web_console"] = self.get_web_console_status()
            self._queue_json(client, st)
            return True

        if path == "/api/streams":
            self._queue_json(client, {
                "ok": True,
                "acl_mode": self._stream_mgr.get_acl_mode_name(),
                "acl": self._stream_mgr.acl_rules,
                "streams": self._stream_mgr.get_status()
            })
            return True

        if path == "/api/mgmt":
            if not self.mgmt:
                self._queue_json(client, {"ok": True, "available": False})
            else:
                self._queue_json(client, self.mgmt.get_web_status())
            return True

        if path == "/api/wavs":
            self._queue_json(client, _list_wav_files())
            return True

        if path == "/api/wavs/list":
            free_b, total_b = self._get_storage_bytes()
            files = []
            for fname in _list_wav_files():
                try:
                    fsize = os.stat(fname)[6]
                except OSError:
                    fsize = 0
                files.append({
                    "name": fname,
                    "size": fsize,
                    "in_use": self._find_vext_users(fname),
                    "is_digit": fname.lower() in _DIGIT_WAVS
                })
            self._queue_json(client, {
                "ok": True,
                "free_bytes": free_b,
                "total_bytes": total_b,
                "files": files
            })
            return True

        if path == "/api/wavs/download":
            fname = _parse_query_param(raw_path, "name").strip()
            if not _validate_wav_name(fname):
                self._queue_err(client, "Invalid WAV filename.")
                return True
            extra = f'Content-Disposition: attachment; filename="{fname}"\r\n'
            self._queue_file(client, fname, "audio/wav", extra_headers=extra)
            return True

        if path == "/api/logs/list":
            files = []
            for fname in _list_log_files():
                try:
                    fsize = os.stat(fname)[6]
                except OSError:
                    fsize = 0
                files.append({"name": fname, "size": fsize})
            self._queue_json(client, {"ok": True, "files": files})
            return True

        if path == "/api/logs/view":
            fname = _parse_query_param(raw_path, "name").strip()
            if not _validate_log_name(fname):
                self._queue_err(client, "Invalid log filename.")
                return True
            self._queue_file(client, fname, "text/plain; charset=utf-8", no_cache=True)
            return True

        if path == "/api/logs/download":
            fname = _parse_query_param(raw_path, "name").strip()
            if not _validate_log_name(fname):
                self._queue_err(client, "Invalid log filename.")
                return True
            extra = f'Content-Disposition: attachment; filename="{fname}"\r\n'
            self._queue_file(client, fname, "text/plain; charset=utf-8", extra_headers=extra, no_cache=True)
            return True

        if path == "/api/console/log":
            if not self._require_web_console(client):
                return True
            if self.pbx.is_safe_for_periodic_gc():
                self.pbx.run_gc()
            since_str = _parse_query_param(raw_path, "since").strip()
            try:
                since = int(since_str) if since_str else 0
            except ValueError:
                since = 0
            seq, text = self.console.get_logs(since)
            self._queue_json(client, {
                "ok": True,
                "seq": seq,
                "text": text,
                "web_console": self.get_web_console_status()
            })
            return True

        return False

    def _api_line_post(self, client, path, data):
        try:
            line_id = int(data.get("line_id"))
        except (TypeError, ValueError):
            msg = "Invalid parameters" if path == "/api/line/ext" else "Invalid line_id"
            self._queue_err(client, msg)
            return

        if path == "/api/line/ext":
            ok, msg = self.pbx.set_extension(line_id, str(data.get("ext", "")).strip())
        elif path == "/api/line/hotline":
            hl = data.get("hotline")
            if hl is not None:
                hl = str(hl).strip() or None
            ok, msg = self.pbx.set_hotline(line_id, hl)
        else:
            raw_tcid = data.get("tcid")
            mode = ("ON" if raw_tcid else "OFF") if isinstance(raw_tcid, bool) else str(raw_tcid).strip()
            ok, msg = self.pbx.set_tcid(line_id, mode)
        self._queue_result(client, ok, msg)

    def _api_mgmt_post(self, client, path, data):
        if not self._require_mgmt(client):
            return
        active_wifi = (self.state == self.STATE_RUNNING)
        if path == "/api/mgmt/config":
            try:
                self.mgmt.set_config(
                    port=data["port"] if "port" in data else None,
                    token=data["token"] if "token" in data else None,
                    clear_token=bool(data.get("clear_token", False)),
                    active_wifi=active_wifi,
                    http_port=self.port
                )
            except ValueError as e:
                self._queue_err(client, str(e))
                return
            except OSError as e:
                self._queue_err(client, str(e), "500 Internal Server Error")
                return
            res = self.mgmt.get_web_status()
            res["msg"] = f"Management settings updated (port={self.mgmt.port}, auth={'ON' if self.mgmt.token else 'OFF'}, in memory)"
            self._queue_json(client, res)
            return

        try:
            self.mgmt.set_acl(data.get("allow"), active_wifi=active_wifi)
        except ValueError as e:
            self._queue_err(client, str(e))
            return
        res = self.mgmt.get_web_status()
        res["msg"] = f"Management ACL updated ({len(self.mgmt.acl_rules)} rule(s), in memory)"
        self._queue_json(client, res)

    def _api_wav_delete(self, client, data):
        if self._is_flash_busy():
            self._queue_err(client, "PBX is busy. Try again when idle.", "409 Conflict")
            return
        fname = str(data.get("name", "")).strip()
        if not _validate_wav_name(fname):
            self._queue_err(client, "Invalid WAV filename.")
            return
        users = self._find_vext_users(fname)
        if users and not bool(data.get("force", False)):
            self._queue_json(
                client,
                {"ok": False, "in_use": users, "msg": f"'{fname}' is used by VEXT {', '.join(users)}."},
                "409 Conflict"
            )
            return
        try:
            os.remove(fname)
        except OSError as e:
            self._queue_err(client, f"Delete failed: {e}", "404 Not Found")
            return
        msg = f"Deleted '{fname}'."
        if fname.lower() in _DIGIT_WAVS:
            msg += " Reboot PBX to reflect TCID change."
        _log(f"[WEB] {msg}")
        self._queue_json(client, {"ok": True, "msg": msg})

    def _api_log_delete(self, client, data):
        if self._is_flash_busy():
            self._queue_err(client, "PBX is busy. Try again when idle.", "409 Conflict")
            return
        fname = str(data.get("name", "")).strip()
        if not _validate_log_name(fname):
            self._queue_err(client, "Invalid log filename.")
            return
        try:
            os.remove(fname)
        except OSError as e:
            self._queue_err(client, f"Delete failed: {e}", "404 Not Found")
            return
        msg = f"Deleted '{fname}'."
        _log(f"[WEB] {msg}")
        self._queue_json(client, {"ok": True, "msg": msg})

    def _dispatch_post(self, client, path, data):
        if path in ("/api/line/ext", "/api/line/hotline", "/api/line/tcid"):
            self._api_line_post(client, path, data)
            return True

        if path in ("/api/mgmt/config", "/api/mgmt/acl"):
            self._api_mgmt_post(client, path, data)
            return True

        if path == "/api/wavs/delete":
            self._api_wav_delete(client, data)
            return True

        if path == "/api/logs/delete":
            self._api_log_delete(client, data)
            return True

        if path == "/api/stream/acl":
            try:
                self._stream_mgr.set_acl(data.get("allow"))
            except ValueError as e:
                self._queue_err(client, str(e))
                return True
            rules = self._stream_mgr.acl_rules
            self._queue_json(client, {
                "ok": True,
                "msg": f"Stream ACL updated ({len(rules)} rule(s), in memory)",
                "acl_mode": self._stream_mgr.get_acl_mode_name(),
                "acl": rules
            })
            return True

        if path == "/api/save/mgmt":
            self._queue_result(client, *self.save_mgmt_config(), fail_status="409 Conflict")
            return True

        if path == "/api/save/stream_acl":
            self._queue_result(client, *self.save_stream_acl(), fail_status="409 Conflict")
            return True

        if path == "/api/save/settings":
            self._queue_result(client, *self.pbx.save_settings())
            return True

        if path == "/api/save/vext":
            self._queue_result(client, *self.pbx.save_vext())
            return True

        if path == "/api/console/exec":
            if not self._require_web_console(client):
                return True
            cmd = str(data.get("cmd", "")).strip()
            if len(cmd) > 128:
                self._queue_err(client, "Command too long (max 128 chars).")
                return True
            if self.pbx.is_safe_for_periodic_gc():
                gc.collect()
            seq, out = self.console.execute_from_web(cmd)
            rebooting = self.pending_reboot
            if rebooting:
                client.reboot_after_send = True
            self._queue_json(client, {
                "ok": True,
                "seq": seq,
                "text": out,
                "rebooting": rebooting,
                "web_console": self.get_web_console_status()
            })
            return True

        if path == "/api/vext/set":
            ext = str(data.get("ext", "")).strip()
            filename = str(data.get("file", "")).strip()
            if not filename:
                self._queue_err(client, "WAV filename, STREAM:<port>, or DUPLEX:<rx>:<ip>[:<tx>] is required.")
                return True
            self._queue_result(client, *self.pbx.set_virtual_ext(ext, filename, bool(data.get("loop", False))))
            return True

        if path == "/api/vext/del":
            self._queue_result(client, *self.pbx.del_virtual_ext(str(data.get("ext", "")).strip()))
            return True

        if path == "/api/reboot":
            client.reboot_after_send = True
            self._queue_json(client, {"ok": True, "msg": "Rebooting PBX..."})
            return True

        return False


def create(pbx, log_fn=None):
    """main.py から呼ばれるプラグインファクトリ。Wi-Fi非対応機のみ None を返す。"""
    global _log
    if log_fn is not None:
        _log = log_fn
    if network is None or not hasattr(network, "WLAN"):
        _log("[WEB] Wi-Fi hardware not available. Web UI disabled.")
        return None

    cfg = _load_wifi_config()
    gc.collect()
    return WebUI(pbx, cfg)