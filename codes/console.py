from machine import Pin, UART
import os, sys, select

VERSION = "1.6.0"

# UART(シリアルコンソール)設定
Pin(1, Pin.IN, Pin.PULL_UP)
uart = UART(0, baudrate=115200, tx=Pin(0), rx=Pin(1), txbuf=2048, rxbuf=256)

_LOG_MAX_ENTRIES = 80
_log_buf = []
_log_seq = 0

def _append_log(s):
    global _log_seq
    if not s:
        return
    _log_seq += 1
    _log_buf.append((_log_seq, s))
    if len(_log_buf) > _LOG_MAX_ENTRIES:
        del _log_buf[:len(_log_buf) - _LOG_MAX_ENTRIES]

def get_console_logs(since_seq=0, max_bytes=512):
    """since_seq より新しい出力を max_bytes 以内で連結して (返却済みseq, テキスト) で返す"""
    if since_seq < 0:
        since_seq = 0
    out = []
    total = 0
    last_seq = _log_seq
    for seq, text in _log_buf:
        if seq > since_seq:
            tlen = len(text)
            if out and total + tlen > max_bytes:
                break
            out.append(text)
            total += tlen
            last_seq = seq
    return last_seq, "".join(out)

def dual_write(s):
    """USB(stdout)とUARTの両方に文字列を出力し、Webコンソール用バッファへ記録する"""
    _append_log(s)
    sys.stdout.write(s)
    if uart:
        try:
            uart.write(s)
        except OSError:
            pass

def print(*args, sep=" ", end="\r\n"):
    """main.py内のprint()をUSBとUARTの両方へ出力する"""
    msg = sep.join(str(a) for a in args) + end
    dual_write(msg)

# --- シリアルコンソール クラス ---
class Console:
    MAX_BUF_LEN = 128
    MAX_CHARS_PER_POLL = 16  # 1回のupdate()での最大処理文字数(25ms tick保護)
    MAX_HISTORY = 16         # 保持するコマンド履歴の最大件数

    def __init__(self, pbx, uart_dev=None, audio_worker=None, switch_test_fn=None, tuning_meta=None):
        self.pbx = pbx
        self.uart = uart_dev
        self.audio_worker = audio_worker
        self.switch_test_fn = switch_test_fn
        self.tuning_meta = tuning_meta
        self.web_ui = None
        self._storage_cache = None

        # コマンド履歴（USB/UARTで共有）
        self._history = []

        # USB(False)とUART(True)で入力バッファ・カーソル位置・エスケープ解析・履歴位置を独立管理
        self._ports = {
            False: {"buf": "", "pos": 0, "last_cr": False, "esc": 0, "esc_param": "", "hist_idx": None, "saved_buf": ""},
            True:  {"buf": "", "pos": 0, "last_cr": False, "esc": 0, "esc_param": "", "hist_idx": None, "saved_buf": ""},
        }

        self.poller = select.poll()
        self.poller.register(sys.stdin, select.POLLIN)

    def _print_res(self, ok, msg):
        print(f"[{'OK' if ok else 'ERR'}] {msg}")

    def _require_web_ui(self):
        if not self.web_ui:
            print("[ERR] Wi-Fi / Web UI is not available on this board.")
            return False
        return True

    def get_logs(self, since_seq=0):
        return get_console_logs(since_seq)

    def execute_from_web(self, cmd_line):
        """Webコンソール経由のコマンド実行（出力差分と最新seqを返す）"""
        cmd = cmd_line.strip()
        if not cmd:
            return _log_seq, ""
        before_seq = _log_seq
        dual_write(f"PBX> [WEB] {cmd}\r\n")
        self._add_history(cmd)
        self.execute(cmd, from_web=True)
        return get_console_logs(before_seq)

    def _write_port(self, is_uart, text):
        if is_uart:
            if self.uart:
                try:
                    self.uart.write(text)
                except OSError:
                    pass
        else:
            sys.stdout.write(text)

    def _redraw_line(self, is_uart, buf):
        """現在の入力行をプロンプトごと再描画する（カーソルは末尾へ）"""
        self._write_port(is_uart, "\rPBX> " + buf + "\x1b[K")

    def _add_history(self, cmd):
        """空でなく、直前と異なるコマンドのみ履歴へ追加する"""
        if not cmd:
            return
        if self._history and self._history[-1] == cmd:
            return
        self._history.append(cmd)
        if len(self._history) > self.MAX_HISTORY:
            self._history.pop(0)

    def _recall_history(self, st, is_uart, direction):
        """direction: -1=上矢印(古い履歴へ), +1=下矢印(新しい履歴へ)"""
        hist_len = len(self._history)
        if hist_len == 0:
            return

        idx = st["hist_idx"]
        if idx is not None and idx >= hist_len:
            idx = hist_len - 1

        if direction < 0:  # 上矢印
            if idx is None:
                st["saved_buf"] = st["buf"]
                idx = hist_len - 1
            elif idx > 0:
                idx -= 1
            else:
                return
            st["hist_idx"] = idx
            st["buf"] = self._history[idx]
        else:  # 下矢印
            if idx is None:
                return
            if idx < hist_len - 1:
                idx += 1
                st["hist_idx"] = idx
                st["buf"] = self._history[idx]
            else:
                st["hist_idx"] = None
                st["buf"] = st["saved_buf"]
                st["saved_buf"] = ""

        st["pos"] = len(st["buf"])
        self._redraw_line(is_uart, st["buf"])

    def _move_cursor_home(self, st, is_uart):
        if st["pos"] > 0:
            self._write_port(is_uart, f"\x1b[{st['pos']}D")
            st["pos"] = 0

    def _move_cursor_end(self, st, is_uart):
        diff = len(st["buf"]) - st["pos"]
        if diff > 0:
            self._write_port(is_uart, f"\x1b[{diff}C")
            st["pos"] = len(st["buf"])

    def _delete_at_cursor(self, st, is_uart):
        """Deleteキー: カーソル位置の1文字を削除する"""
        buf = st["buf"]
        pos = st["pos"]
        if pos >= len(buf):
            return
        buf = buf[:pos] + buf[pos + 1:]
        st["buf"] = buf
        tail = buf[pos:]
        if tail:
            self._write_port(is_uart, f"{tail}\x1b[K\x1b[{len(tail)}D")
        else:
            self._write_port(is_uart, "\x1b[K")

    def _handle_byte(self, b, is_uart):
        """1バイトの入力を処理（CR+LF重複防止・履歴・カーソル移動・途中挿入/削除対応）"""
        st = self._ports[is_uart]

        # --- ANSI エスケープシーケンス解析 ---
        esc = st["esc"]
        if esc == 1:
            if b in (0x5B, 0x4F):  # '[' (CSI) または 'O' (SS3)
                st["esc"] = 2
                st["esc_param"] = ""
                return
            st["esc"] = 0
        elif esc == 2:
            if 0x30 <= b <= 0x3F:
                # パラメータバイト (例: '3' in 'ESC [ 3 ~') を蓄積
                if len(st["esc_param"]) < 8:
                    st["esc_param"] += chr(b)
                return
            param = st["esc_param"]
            st["esc"] = 0
            st["esc_param"] = ""

            if not param:
                if b == 0x41:    # 'A' 上矢印
                    self._recall_history(st, is_uart, -1)
                elif b == 0x42:  # 'B' 下矢印
                    self._recall_history(st, is_uart, +1)
                elif b == 0x43:  # 'C' 右矢印
                    if st["pos"] < len(st["buf"]):
                        st["pos"] += 1
                        self._write_port(is_uart, "\x1b[C")
                elif b == 0x44:  # 'D' 左矢印
                    if st["pos"] > 0:
                        st["pos"] -= 1
                        self._write_port(is_uart, "\x1b[D")
                elif b == 0x48:  # 'H' Home
                    self._move_cursor_home(st, is_uart)
                elif b == 0x46:  # 'F' End
                    self._move_cursor_end(st, is_uart)
            elif b == 0x7E:  # '~' 終端シーケンス
                if param == "3":          # Delete
                    self._delete_at_cursor(st, is_uart)
                elif param in ("1", "7"): # Home
                    self._move_cursor_home(st, is_uart)
                elif param in ("4", "8"): # End
                    self._move_cursor_end(st, is_uart)
            return

        if b == 0x1B:  # ESC
            st["esc"] = 1
            st["esc_param"] = ""
            st["last_cr"] = False
            return

        # CR+LFの連続改行でプロンプトが2回出るのを防ぐ
        if b == 0x0A and st["last_cr"]:
            st["last_cr"] = False
            return

        if b in (0x0D, 0x0A):  # CR or LF
            self._write_port(is_uart, "\r\n")
            cmd = st["buf"].strip()
            st["buf"] = ""
            st["pos"] = 0
            st["last_cr"] = (b == 0x0D)
            st["hist_idx"] = None
            st["saved_buf"] = ""

            if cmd:
                self._add_history(cmd)
                self.execute(cmd)
            self._write_port(is_uart, "PBX> ")
            return

        st["last_cr"] = False

        if b == 0x01:    # Ctrl+A (行頭へ)
            self._move_cursor_home(st, is_uart)
        elif b == 0x05:  # Ctrl+E (行末へ)
            self._move_cursor_end(st, is_uart)
        elif b in (0x08, 0x7F):  # Backspace
            pos = st["pos"]
            if pos > 0:
                buf = st["buf"]
                st["buf"] = buf[:pos - 1] + buf[pos:]
                st["pos"] = pos - 1
                tail = st["buf"][pos - 1:]
                if tail:
                    self._write_port(is_uart, f"\b{tail}\x1b[K\x1b[{len(tail)}D")
                else:
                    self._write_port(is_uart, "\b \b")
        elif 0x20 <= b <= 0x7E:  # 印字可能なASCII文字をカーソル位置に挿入
            buf = st["buf"]
            if len(buf) < self.MAX_BUF_LEN:
                ch = chr(b)
                pos = st["pos"]
                if pos == len(buf):
                    st["buf"] = buf + ch
                    st["pos"] = pos + 1
                    self._write_port(is_uart, ch)
                else:
                    tail = buf[pos:]
                    st["buf"] = buf[:pos] + ch + tail
                    st["pos"] = pos + 1
                    self._write_port(is_uart, f"{ch}{tail}\x1b[{len(tail)}D")

    def _get_storage_kb(self):
        # 音声再生中は LittleFS の重複カウントと Flash 走査を避けてキャッシュを返す
        if not self.audio_worker.is_busy() or self._storage_cache is None:
            fs_stat = os.statvfs('/')  # type:ignore
            block_size = fs_stat[0]
            total_kb = block_size * fs_stat[2] / 1024
            free_kb = block_size * fs_stat[3] / 1024
            # 念のため初回起動直後などオープン中ファイルで負数になった場合のガード
            if free_kb >= 0:
                self._storage_cache = (free_kb, total_kb)
            elif self._storage_cache is None:
                return 0.0, total_kb
        return self._storage_cache

    def update(self):
        # 1. USB (sys.stdin) からの入力
        count = 0
        while count < self.MAX_CHARS_PER_POLL:
            ready = False
            for _ in self.poller.ipoll(0):
                ready = True
            if not ready:
                break
            ch = sys.stdin.read(1)
            if not ch:
                break
            self._handle_byte(ord(ch), is_uart=False)
            count += 1

        # 2. UART からの入力
        if self.uart:
            count = 0
            while count < self.MAX_CHARS_PER_POLL and self.uart.any():
                data = self.uart.read(1)
                if not data:
                    break
                self._handle_byte(data[0], is_uart=True)
                count += 1

    def _extract_tail(self, cmd_line, skip_tokens):
        """cmd_lineの先頭からskip_tokens個の空白区切りトークンと直後の空白を飛ばした残りを返す"""
        i = 0
        n = len(cmd_line)
        for _ in range(skip_tokens):
            while i < n and cmd_line[i] in (" ", "\t"):
                i += 1
            while i < n and cmd_line[i] not in (" ", "\t"):
                i += 1
        while i < n and cmd_line[i] in (" ", "\t"):
            i += 1
        return cmd_line[i:]

    def execute(self, cmd_line, from_web=False):
        parts = cmd_line.split()
        cmd = parts[0].lower()

        if cmd == "stat":
            self.cmd_stat()
        elif cmd == "set":
            self.cmd_set(parts[1:], cmd_line, from_web=from_web)
        elif cmd == "del":
            self.cmd_del(parts[1:])
        elif cmd == "save_settings":
            self._print_res(*self.pbx.save_settings())
        elif cmd == "save_vext":
            self._print_res(*self.pbx.save_vext())
        elif cmd == "save_wifi":
            if self._require_web_ui():
                self._print_res(*self.web_ui.save_wifi_config())
        elif cmd == "wifi_reconnect":
            if self._require_web_ui():
                self._print_res(*self.web_ui.reconnect_wifi())
        elif cmd == "do_full_reset":
            self.cmd_board_reset(from_web=from_web)
        elif cmd == "switch_test":
            if self.switch_test_fn:
                self.switch_test_fn()
        elif cmd == "tune":
            self.cmd_tune()
        elif cmd == "save_tune":
            self._print_res(*self.pbx.save_tuning())
        elif cmd == "diag":
            self.cmd_diag(parts[1:])
        elif cmd == "debug":
            self.cmd_debug(parts[1:])
        elif cmd == "help":
            self._print_help()
        else:
            print(f"Unknown command: {cmd}")

    def _print_set_commands(self):
        print("  SET EXT  <line> <ext>               - Change extension (in memory)")
        print("  SET HL   <line> <ext|OFF>           - Set Hotline number (in memory)")
        print("  SET TCID <line> <ON|OFF>            - Enable/Disable Talking CID (in memory)")
        print("  SET VEXT <ext> <file> [ONCE|LOOP]   - Set Virtual Extension (in memory)")
        print("  SET TUNE <key> <val> | RESET        - Update tuning param (applied immediately)")
        if self.web_ui:
            print("  SET WIFI SSID <ssid>                - Set Wi-Fi SSID (in memory)")
            print("  SET WIFI PASS <pass|OFF>            - Set Wi-Fi password / OFF for open")
            print("  SET AUTH <user> <pass> | OFF        - Set or disable Web UI Basic Auth")
            print("  SET WEBCON ON [min|0] | OFF         - Enable (0=forever, serial only) / Disable WebCon")

    def _print_help(self):
        print("Available commands:")
        print("  stat                                - Show system & line status")
        self._print_set_commands()
        print("  DEL VEXT <ext>                      - Delete Virtual Extension (in memory)")
        if self.web_ui:
            print("  save_wifi                           - Save Wi-Fi, Auth & WebCon to wifi_config.json")
            print("  wifi_reconnect                      - Reconnect Wi-Fi with current settings")
        print("  save_settings                       - Save line settings to pbx_config.json")
        print("  save_vext                           - Save virtual ext to virtual_ext.json")
        print("  tune                                - Show tuning parameters")
        print("  save_tune                           - Save tuning params to tuning.json")
        print("  diag [reset]                        - Show ADC level & buffer diagnostics")
        print("  debug dtmf <ON|OFF>                 - Toggle DTMF Goertzel debug logs")
        print("  do_full_reset                       - Reset micro controller")
        print("  help                                - Show this help")

    def cmd_stat(self):
        st = self.pbx.get_status()
        days, rem = divmod(st["uptime"], 86400)
        hours, rem = divmod(rem, 3600)
        mins, secs = divmod(rem, 60)

        print(f"** Pi Pico PBX Ver. {st['version']}")
        vers = st.get("versions")
        if vers:
            ver_str = ", ".join(f"{k}={vers[k]}" for k in sorted(vers.keys()) if k != "main")
            if ver_str:
                print(f" Modules: {ver_str}")
        print(f" Uptime {days} days {hours} hours {mins} mins {secs} secs")
        print(f" Free RAM: {st['free_ram']} bytes")
        free_size_kb, total_size_kb = self._get_storage_kb()
        suffix = " (cached)" if self.audio_worker.is_busy() else ""
        print(f" Storage: {free_size_kb:.1f}/{total_size_kb:.1f} KB Free.{suffix}")
        print(f" Audio Core1: {'RUNNING' if st['audio_core1'] else 'STOPPED'}")
        print(f" Audio underrun count: {self.audio_worker.underrun_count}")
        print(f" Audio ADC overrun count: {self.audio_worker.adc_overrun_count}")

        if self.web_ui:
            print(f" Web UI: {self.web_ui.get_status_text()}")
            print(f" Wi-Fi/Auth: {self.web_ui.get_wifi_summary()}")
            stream_info = self.web_ui.get_stream_status_text()
            if stream_info:
                print(f" Streams: {stream_info}")
            mgmt_info = self.web_ui.get_mgmt_status_text()
            if mgmt_info:
                print(f" Mgmt IF: {mgmt_info}")
        print("--- Line Status -------")
        for l in st["lines"]:
            hook_str = "OFF" if l["offhook"] else "ON"
            pin_level = "H" if l["pin_high"] else "L"
            conn_info = ""
            if l["connected_line_id"] is not None:
                conn_info = f" -> Line {l['connected_line_id']} [Ext:{l['connected_ext']}]"
            elif l["playing_vext"] is not None:
                conn_info = f" -> VEXT:{l['playing_vext']} ({l['playing_file']})"
            elif l["playing_file"] is not None:
                conn_info = f" -> Announce ({l['playing_file']})"
            hl_info = f" [HL:{l['hotline']}]" if l["hotline"] else ""
            tcid_info = " [TCID:ON]" if l["tcid"] else ""
            print(f"Line {l['line_id']} [Ext:{l['ext']}] (SLIC) : {l['state']:<9} | Hook:{hook_str:<3}({pin_level}){hl_info}{tcid_info}{conn_info}")

        if st["virtual_exts"]:
            print("--- Virtual Ext -------")
            for ext in sorted(st["virtual_exts"].keys()):
                vcfg = st["virtual_exts"][ext]
                mode = "LOOP" if vcfg["loop"] else "ONCE"
                print(f"VEXT [Ext:{ext}] -> {vcfg['file']} ({mode})")
        print("-----------------------")

    def cmd_board_reset(self, from_web=False):
        print("[PBX] Resetting")
        if from_web and self.web_ui:
            self.web_ui.pending_reboot = True
            return
        self.pbx.reboot()

    def _print_set_usage(self):
        print("Usage:")
        self._print_set_commands()

    def _cmd_set_wifi(self, args, cmd_line):
        if not self._require_web_ui():
            return
        if len(args) < 3:
            print("Usage: SET WIFI SSID <ssid> | SET WIFI PASS <password|OFF>")
            return
        param = args[1].lower()
        val = self._extract_tail(cmd_line, 3)
        if param == "ssid":
            self._print_res(*self.web_ui.set_wifi_ssid(val))
        elif param == "pass":
            self._print_res(*self.web_ui.set_wifi_password("" if val.lower() == "off" else val))
        else:
            print(f"[ERR] Unknown WIFI parameter: {args[1]} (use SSID or PASS)")

    def _cmd_set_auth(self, args, cmd_line):
        if not self._require_web_ui():
            return
        if len(args) == 2 and args[1].lower() in ("off", "none"):
            self._print_res(*self.web_ui.set_auth("", ""))
            return
        if len(args) < 3:
            print("Usage: SET AUTH <user> <password> | SET AUTH OFF")
            return
        self._print_res(*self.web_ui.set_auth(args[1], self._extract_tail(cmd_line, 3)))

    def _cmd_set_webcon(self, args, from_web):
        if not self._require_web_ui():
            return
        if len(args) < 2:
            print("Usage: SET WEBCON ON [minutes|0] | SET WEBCON OFF")
            return
        mode = args[1].lower()
        if mode == "off":
            self._print_res(*self.web_ui.set_web_console(False))
            return
        if mode != "on":
            print("Usage: SET WEBCON ON [minutes|0] | SET WEBCON OFF")
            return
        if from_web:
            print("[ERR] Enabling Web Console is only allowed via physical serial console.")
            return
        timeout_min = 0
        if len(args) >= 3:
            t_arg = args[2].lower()
            if t_arg not in ("0", "inf", "forever", "none"):
                try:
                    timeout_min = int(t_arg)
                except ValueError:
                    print("[ERR] Timeout must be minutes (1..1440) or 0 (unlimited).")
                    return
        self._print_res(*self.web_ui.set_web_console(True, timeout_min))

    def _cmd_set_tune(self, args):
        if len(args) == 2 and args[1].lower() == "reset":
            self._print_res(*self.pbx.reset_tuning())
            return
        if len(args) < 3:
            print("Usage: SET TUNE <key> <value> | SET TUNE RESET (run 'tune' to list keys)")
            return
        self._print_res(*self.pbx.set_tuning(args[1], args[2]))

    def _cmd_set_vext(self, args):
        loop = False
        if len(args) >= 4:
            mode = args[3].lower()
            if mode == "loop":
                loop = True
            elif mode != "once":
                print("[ERR] Mode must be 'ONCE' or 'LOOP'.")
                return
        self._print_res(*self.pbx.set_virtual_ext(args[1], args[2], loop))

    def cmd_set(self, args, cmd_line="", from_web=False):
        if not args:
            self._print_set_usage()
            return

        subcmd = args[0].lower()

        if subcmd == "wifi":
            self._cmd_set_wifi(args, cmd_line)
            return
        if subcmd == "auth":
            self._cmd_set_auth(args, cmd_line)
            return
        if subcmd == "webcon":
            self._cmd_set_webcon(args, from_web)
            return
        if subcmd == "tune":
            self._cmd_set_tune(args)
            return

        if len(args) < 3:
            self._print_set_usage()
            return

        if subcmd == "vext":
            self._cmd_set_vext(args)
            return

        try:
            line_id = int(args[1])
        except ValueError:
            print("Error: <line> must be a number.")
            return

        val = args[2]
        if subcmd == "ext":
            self._print_res(*self.pbx.set_extension(line_id, val))
        elif subcmd == "hl":
            self._print_res(*self.pbx.set_hotline(line_id, val))
        elif subcmd == "tcid":
            self._print_res(*self.pbx.set_tcid(line_id, val))
        else:
            print(f"Unknown SET parameter: {args[0]}")

    def cmd_del(self, args):
        if len(args) < 2 or args[0].lower() != "vext":
            print("Usage: DEL VEXT <ext>")
            return
        self._print_res(*self.pbx.del_virtual_ext(args[1]))

    def cmd_tune(self):
        if not self.tuning_meta:
            print("[ERR] Tuning metadata not available.")
            return
        tuning_order, tuning_specs, default_tuning = self.tuning_meta
        print("--- Tuning Parameters (tuning.json) ---")
        for k in tuning_order:
            _, vmin, vmax, desc = tuning_specs[k]
            cur = self.pbx.tuning[k]
            dfl = default_tuning[k]
            mark = "*" if cur != dfl else " "
            print(f"{mark}{k:<20} = {str(cur):<8} (def:{str(dfl):<6} range:{vmin}..{vmax})  # {desc}")
        print("Use 'SET TUNE <key> <val>' / 'SET TUNE RESET' / 'save_tune'")

    def cmd_diag(self, args):
        if args and args[0].lower() == "reset":
            self.audio_worker.reset_diag()
            print("[OK] ADC diagnostic peaks & clip counters cleared.")
            return

        print("--- Audio / ADC Diagnostics ---")
        print(f" Audio underrun : {self.audio_worker.underrun_count}")
        print(f" ADC overrun    : {self.audio_worker.adc_overrun_count}")
        print(f" DTMF debug     : {'ON' if self.audio_worker.dtmf_debug else 'OFF'}")
        for r in self.audio_worker.get_diag():
            st = f"ACTIVE({r['mode']})" if r["active"] else f"IDLE(last:{r['last_mode']})"
            if r["pkts"] > 0:
                print(
                    f" Line {r['line_id']} [{st:<18}] gain={r['gain']:.2f}x | "
                    f"avg={r['avg']:5.1f} mad={r['mad']:4.1f} gate={r['gate']:<4} "
                    f"cur={r['cmin']:3d}..{r['cmax']:<3d} "
                    f"peak={r['pmin']:3d}..{r['pmax']:<3d} clips={r['clips']} (pkts={r['pkts']})"
                )
            else:
                print(f" Line {r['line_id']} [{st:<18}] gain={r['gain']:.2f}x | (no samples yet)")
        if self.web_ui:
            sinfo = self.web_ui.get_stream_status_text()
            if sinfo:
                print(f" Streams        : {sinfo}")
        print("-------------------------------")

    def cmd_debug(self, args):
        if len(args) < 2 or args[0].lower() != "dtmf":
            print("Usage: debug dtmf <ON|OFF>")
            return
        val = args[1].lower()
        if val == "on":
            self.audio_worker.set_dtmf_debug(True)
            print("[OK] DTMF debug logging enabled.")
        elif val == "off":
            self.audio_worker.set_dtmf_debug(False)
            print("[OK] DTMF debug logging disabled.")
        else:
            print("[ERR] Specify ON or OFF.")

def create(pbx, audio_worker, switch_test_fn=None, tuning_meta=None):
    # 入力ゴミ防止のためUART読み捨て
    while uart.any():
        uart.read()
    return Console(
        pbx,
        uart_dev=uart,
        audio_worker=audio_worker,
        switch_test_fn=switch_test_fn,
        tuning_meta=tuning_meta,
    )