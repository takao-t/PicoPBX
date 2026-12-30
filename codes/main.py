from machine import Pin, PWM, UART, WDT, ADC, reset, disable_irq, enable_irq, mem32
from array import array
import micropython
from micropython import const
import _thread
import time
import json
import os
import sys
import select
import gc
import struct
import math
import machine

VERSION = "1.7.0"
START_TIME = time.time()

# デフォルトの回線設定
DEFAULT_CONFIG = {
    "1": {"ext": "11", "hotline": None, "tcid": False},
    "2": {"ext": "12", "hotline": None, "tcid": False},
    "3": {"ext": "13", "hotline": None, "tcid": False},
    "4": {"ext": "14", "hotline": None, "tcid": False}
}

# PBX設定ファイル
CONFIG_FILE = "pbx_config.json"
# 仮想内線設定ファイル
VIRTUAL_CONFIG_FILE = "virtual_ext.json"
DEFAULT_VIRTUAL_CONFIG = {}

# チューニング設定ファイル
TUNING_FILE = "tuning.json"
_LEGACY_TUNING_TMP = ".tuning.tmp"

_LEGACY_DIAL_TONE_KEY = "dial_tone_amp"
_DIAL_TONE_KEYS = (
    "dial_tone_amp_l1",
    "dial_tone_amp_l2",
    "dial_tone_amp_l3",
    "dial_tone_amp_l4",
)
_AUDIO_GAIN_KEYS = (
    "audio_gain_l1",
    "audio_gain_l2",
    "audio_gain_l3",
    "audio_gain_l4",
)
_LEGACY_DTMF_TWIST_KEY = "dtmf_twist_ratio"
_DTMF_TWIST_KEYS = (
    "dtmf_twist_ratio_l1",
    "dtmf_twist_ratio_l2",
    "dtmf_twist_ratio_l3",
)

# チューニング定義の単一ソース: (key, type, min, max, default, description)
_TUNING_DEFS = (
    ("adc_gain_l1",         "float", 0.5, 4.0,    2.0,  "Line 1 DUPLEX ADC gain (x)"),
    ("adc_gain_l2",         "float", 0.5, 4.0,    2.0,  "Line 2 DUPLEX ADC gain (x)"),
    ("adc_gain_l3",         "float", 0.5, 4.0,    2.0,  "Line 3 DUPLEX ADC gain (x)"),
    ("dtmf_gain_l1",        "float", 0.5, 4.0,    1.0,  "Line 1 DTMF ADC gain (x)"),
    ("dtmf_gain_l2",        "float", 0.5, 4.0,    1.0,  "Line 2 DTMF ADC gain (x)"),
    ("dtmf_gain_l3",        "float", 0.5, 4.0,    1.0,  "Line 3 DTMF ADC gain (x)"),
    ("dial_tone_amp_l1",    "int",   10,  100,    60,   "Line 1 400Hz tone amplitude"),
    ("dial_tone_amp_l2",    "int",   10,  100,    60,   "Line 2 400Hz tone amplitude"),
    ("dial_tone_amp_l3",    "int",   10,  100,    60,   "Line 3 400Hz tone amplitude"),
    ("dial_tone_amp_l4",    "int",   10,  100,    60,   "Line 4 400Hz tone amplitude"),
    ("audio_gain_l1",       "float", 0.1, 2.0,    1.0,  "Line 1 PWM audio gain (x)"),
    ("audio_gain_l2",       "float", 0.1, 2.0,    1.0,  "Line 2 PWM audio gain (x)"),
    ("audio_gain_l3",       "float", 0.1, 2.0,    1.0,  "Line 3 PWM audio gain (x)"),
    ("audio_gain_l4",       "float", 0.1, 2.0,    1.0,  "Line 4 PWM audio gain (x)"),
    ("dtmf_min_power",      "int",   500, 100000, 6000, "DTMF min Goertzel power"),
    ("dtmf_peak_ratio",     "int",   2,   30,     6,    "DTMF 1st/2nd peak power ratio"),
    ("dtmf_twist_ratio_l1", "int",   2,   30,     6,    "Line 1 DTMF high/low twist ratio"),
    ("dtmf_twist_ratio_l2", "int",   2,   30,     6,    "Line 2 DTMF high/low twist ratio"),
    ("dtmf_twist_ratio_l3", "int",   2,   30,     6,    "Line 3 DTMF high/low twist ratio"),
    ("dtmf_hit_frames",     "int",   1,   8,      2,    "DTMF hit frames (x16ms)"),
    ("dtmf_release_frames", "int",   1,   8,      2,    "DTMF release frames (x16ms)"),
    ("duplex_preroll_ms",   "int",   64,  512,    128,  "DUPLEX RX preroll (ms)"),
    ("duplex_target_ms",    "int",   64,  512,    128,  "DUPLEX RX target buffer (ms)"),
    ("adc_gate_l1",         "float", 0.0, 40.0,   0.5,  "Line 1 DUPLEX noise gate MAD (0=OFF)"),
    ("adc_gate_l2",         "float", 0.0, 40.0,   0.5,  "Line 2 DUPLEX noise gate MAD (0=OFF)"),
    ("adc_gate_l3",         "float", 0.0, 40.0,   0.5,  "Line 3 DUPLEX noise gate MAD (0=OFF)"),
    ("adc_gate_hold_ms",    "int",   0,   1000,   256,  "DUPLEX noise gate hold time (ms)"),
)

_TUNING_ORDER = tuple(d[0] for d in _TUNING_DEFS)
DEFAULT_TUNING = {d[0]: d[4] for d in _TUNING_DEFS}
_TUNING_SPECS = {d[0]: (d[1], d[2], d[3], d[5]) for d in _TUNING_DEFS}

# 存在しない内線番号ダイヤル時のアナウンス音声ファイル（Noneまたはファイルがない場合は即ビジー）
INVALID_EXT_WAV = "no_route.wav"

# 各SLICの接続先ピン(GPIO)定義
# ピン変更時はTONEのPWMスライスに注意
L1_SHK = 2
L1_FR = 3
L1_RM = 4
L1_TONE = 5
L2_SHK = 6
L2_FR = 7
L2_RM = 8
L2_TONE = 9
L3_SHK = 10
L3_FR = 11
L3_RM = 12
L3_TONE = 13
L4_SHK = 14
L4_FR = 15
L4_RM = 16
L4_TONE = 17

# (line_id, shk_pin, fr_pin, rm_pin, tone_pin)
LINE_HW_PINS = (
    (1, L1_SHK, L1_FR, L1_RM, L1_TONE),
    (2, L2_SHK, L2_FR, L2_RM, L2_TONE),
    (3, L3_SHK, L3_FR, L3_RM, L3_TONE),
    (4, L4_SHK, L4_FR, L4_RM, L4_TONE),
)

# 実行中表示LED(PILOT).起動時はオフ
run_led = Pin(21, Pin.OUT, value=0)

class LedIndicator:
    """PILOT LED (GPIO 21) の状態表示コントローラ (25ms tick駆動)"""

    def __init__(self, pin):
        self.pin = pin
        self._tick = 0
        self._act_seen = False
        self._act_hold = 0
        self._act_phase = 0
        self.has_crash_log = self._check_crash_log()
        self._last_crash_chk_ms = time.ticks_ms()

    def _check_crash_log(self):
        try:
            os.stat("crash.log")
            return True
        except OSError:
            return False

    def trigger_act(self):
        """IP側アクティビティ発生時に呼ぶ (ゼロアロケーション)"""
        self._act_seen = True

    def update(self, now, pbx, web_ui):
        self._tick = (self._tick + 1) % 400  # 10秒周期 (80/100の公倍数)

        # アイドル時のみ5秒おきに crash.log の有無を再確認（WebUIから削除したら自動解除）
        if time.ticks_diff(now, self._last_crash_chk_ms) >= 5000 and pbx.is_quiet_for_gc():
            self._last_crash_chk_ms = now
            self.has_crash_log = self._check_crash_log()

        # 1. 最優先: Wi-Fi 未接続警告 (100ms ON / 100ms OFF)
        if web_ui is not None and web_ui.state in (web_ui.STATE_CONNECTING, web_ui.STATE_WAIT_RETRY):
            self._act_seen = False
            self._act_hold = 0
            self.pin.value(1 if (self._tick & 4) == 0 else 0)
            return

        # 2. crash.log 存在警告 (3連点滅 / 2.0秒周期)
        if self.has_crash_log:
            self._act_seen = False
            self._act_hold = 0
            t = self._tick % 80
            self.pin.value(1 if t in (0, 1, 4, 5, 8, 9) else 0)
            return

        # 3. IP アクティビティ (ACT ランプ動作)
        if self._act_seen:
            self._act_seen = False
            if self._act_hold == 0:
                self._act_phase = 0  # 単発通信でも即点灯から開始
            self._act_hold = 4       # 100ms 維持
        if self._act_hold > 0:
            self._act_hold -= 1
            val = 1 if (self._act_phase & 2) == 0 else 0
            self._act_phase += 1
            self.pin.value(val)
            return

        # 4. IDLE ハートビート (2.5秒周期)
        t = self._tick % 100
        self.pin.value(1 if (t < 3 or (7 <= t < 10)) else 0)

# Switchboard制御用シフトレジスタ(4094) 制御ピン
DATA_PIN  = Pin(19, Pin.OUT)
LATCH_PIN = Pin(20, Pin.OUT)
CLOCK_PIN = Pin(18, Pin.OUT)

# ウオッチドッグ有効化
wdt_enabled = True
WDT_TIMEOUT = 5000

# --- 25ms (40Hz) 固定周期tick制御用定数 ---
TICK_MS             = 25    # 回線更新の基本周期 (25ms = 40Hz / 20Hzベル半周期)
CADENCE_ON_TICKS    = 40    # 着信ベル ON時間 (1.0秒)
CADENCE_CYCLE_TICKS = 120   # 着信ベル 全体周期 (3.0秒 = 1秒ON / 2秒OFF)
DIGIT_END_TICKS     = 12    # 1桁のパルス終了判定 (300ms)
ONHOOK_TICKS        = 20    # オンフック判定 (500ms)
DIAL_TIMEOUT_TICKS       = 140   # ダイヤル完了判定 (3.5秒)
DIAL_ROUTE_TIMEOUT_TICKS = 120   # 未設定番号ダイヤル時の管理I/F応答待ちタイムアウト (3.0秒)
TCID_DELAY_TICKS    = 40    # オフフックからTCID読み上げ開始までの待機時間 (1.0秒)
CADENCE_PRE_ON_TICKS = 2    # ON再開前のWebUI事前抑止マージン (50ms)
GC_SAFE_MARGIN_TICKS = 4    # 計画的GCを許可する次期ONまでの最小余裕 (100ms)
GC_MIN_INTERVAL_MS   = 2000 # 計画的GCの最小実行間隔 (2.0秒)

# --- ダイヤルパルス検出用定数 (10PPS/20PPS両対応) ---
PULSE_MIN_BREAK_MS  = 15   # 有効ブレーク最小幅 (チャタリング除外 / 20PPS標準: 約33ms)
PULSE_MAX_BREAK_MS  = 120  # 有効ブレーク最大幅 (10PPS標準: 約67ms / オンフック除外)
PULSE_MIN_MAKE_MS   = 8    # メーク後不感時間 (メーク時バウンス除外 / 20PPS標準: 約17ms)
PULSE_MIN_PERIOD_MS = 40   # パルス間最小周期 (20PPS標準50msに対する二重カウント防止)

# --- PWM音声再生 (TCID / トーキー) 用定数 ---
CARRIER       = 125_000     # PWMキャリア周波数 (125kHz)
MAXDIGITS     = 12          # 最大読み上げ桁数
CENTER        = 128         # Unsigned 8-bit の無音（中間）レベル
FADE_SAMPLES  = 80          # 80サンプル = 10ms (8kHz時) のフェード長
GAP_SAMPLES   = 240         # 桁間の無音（240サンプル = 30ms)

# ガベージコレクション設定
GC_PERIODIC_INTERVAL_MS = 30_000   # 通常時（IDLE/通話中）の定期GC間隔 (30秒)
GC_LOW_MEM_BYTES        = 65_536   # 空きRAMがこの値未満なら最小間隔で早めにGC

# 回線状態定数 (hard IRQ からも定数展開で安全に参照できるよう const 化)
_LINE_STATE_IDLE      = const(0)
_LINE_STATE_DIAL_TONE = const(1)
_LINE_STATE_DIALING   = const(2)
_LINE_STATE_CALLING   = const(3)
_LINE_STATE_RINGING   = const(4)
_LINE_STATE_CONNECTED = const(5)
_LINE_STATE_BUSY      = const(6)
_LINE_STATE_TCID      = const(7)
_LINE_STATE_PLAYING   = const(8)
_LINE_STATE_ROUTING   = const(9)

# 現在のシフトレジスタの出力状態を保存するグローバル変数（0x00で初期化）
current_switch_state = 0x00

# シフトレジスタへのデータ送信(SPIは使わない)
def shift_out(data_int):
    """
    8ビットのデータをビットバンギングで送信(MSBファースト)
    """
    LATCH_PIN.value(0)
    for i in range(8):
        CLOCK_PIN.value(0)
        bit = (data_int >> (7 - i)) & 1
        DATA_PIN.value(bit)
        CLOCK_PIN.value(1)
    LATCH_PIN.value(1)

# 回線のペアとシフトレジスタのビット位置（Q1=0, Q2=1...）のマッピング
SWITCH_MAPPING = {
    (1, 2): 0,  # Q1 (Bit 0)
    (1, 3): 1,  # Q2 (Bit 1)
    (1, 4): 2,  # Q3 (Bit 2)
    (2, 3): 3,  # Q4 (Bit 3)
    (2, 4): 4,  # Q5 (Bit 4)
    (3, 4): 5   # Q6 (Bit 5)
}

def SwitchControl(action, line_id1, line_id2):
    """
    スイッチボード制御関数 (ハードウェアのline_id 1〜4で制御)
    action: "con" (接続) または "rel" (切断)
    line_id1,line_id2 接続/断する回線番号 (1〜4)
    """
    global current_switch_state

    if action not in ("con", "rel"):
        return
    if line_id1 == line_id2:
        return

    pair = tuple(sorted((line_id1, line_id2)))
    if pair not in SWITCH_MAPPING:
        return

    bit_index = SWITCH_MAPPING[pair]

    if action == "con":
        current_switch_state |= (1 << bit_index)
    elif action == "rel":
        current_switch_state &= ~(1 << bit_index)

    shift_out(current_switch_state)

# --- WAVデータ読み込み・加工ヘルパー関数 (Core 0側で実行) ---
def _find_wav_data_chunk(f):
    """WAVファイルの 'data' チャンクを探し、そのサイズを返す（ファイル位置はデータ先頭）"""
    if f.read(4) != b"RIFF":
        raise ValueError("Not a WAV file")
    f.seek(12)
    while True:
        header = f.read(8)
        if len(header) < 8:
            raise ValueError("data chunk not found")
        chunk_id, chunk_size = struct.unpack("<4sI", header)
        if chunk_id == b"data":
            return chunk_size
        f.seek(chunk_size + (chunk_size & 1), 1)

def validate_wav_file(filename):
    """キュー投入前の事前検証（存在・WAV形式のみチェック。サイズ上限なし）"""
    with open(filename, "rb") as f:
        return _find_wav_data_chunk(f)

def _apply_segment_fade(buf, dst_off, read_len, seg_pos, seg_len, fade_len):
    """
    チャンク境界を跨いでも正しく動作するマイクロフェード。
    セグメント全体の先頭 fade_len サンプルと末尾 fade_len サンプルだけを中間電位(128)へ繋ぐ。
    """
    if fade_len <= 0:
        return

    seg_end = seg_pos + read_len

    # フェードイン区間: [0, fade_len)
    if seg_pos < fade_len:
        end = fade_len if seg_end > fade_len else seg_end
        for p in range(seg_pos, end):
            idx = dst_off + (p - seg_pos)
            buf[idx] = CENTER + ((buf[idx] - CENTER) * p) // fade_len

    # フェードアウト区間: [seg_len - fade_len, seg_len)
    fade_out_start = seg_len - fade_len
    if seg_end > fade_out_start:
        start = seg_pos if seg_pos > fade_out_start else fade_out_start
        last = seg_len - 1
        for p in range(start, seg_end):
            idx = dst_off + (p - seg_pos)
            rem = last - p
            buf[idx] = CENTER + ((buf[idx] - CENTER) * rem) // fade_len

# --- RP2350 / RP2040 ハードウェアレジスタ定義 ---
_IS_RP2350 = "RP2350" in os.uname().machine
_PWM_BASE = 0x400A8000 if _IS_RP2350 else 0x40050000
_TIMERAWL_ADDR = 0x400B0028 if _IS_RP2350 else 0x40054028
_ADC_BASE = 0x400A0000 if _IS_RP2350 else 0x4004C000
# WDTハードウェアレジスタアドレス
_WDT_CTRL_ADDR = 0x400D8000 if _IS_RP2350 else 0x40058000

# AudioWorker 定数
AUDIO_MAX_CH       = const(4)
AUDIO_CHUNK_SIZE   = const(2048)  # 2048サンプル = 256ms/面 (4ch×2面 = 16KB)
AUDIO_RAMP_SAMPLES = const(640)   # 80ms @ 8kHz (キャンセル時は4倍速=20ms)

# DUPLEX (ADC 上り送出 / 低遅延下り再生) & DTMF 定数
ADC_MAX_CH         = const(3)     # Line 1 (ch0=GPIO26/AIN0), Line 2 (ch1=GPIO27/AIN1), Line 3 (ch2=GPIO28/AIN2)
ADC_PKT_SIZE       = const(256)   # 256サンプル = 32ms @ 8kHz
ADC_NUM_SLOTS      = const(8)     # 8スロットリング (最大224msのCore0遅延を吸収)
ADC_SLOT_MASK      = const(7)     # ADC_NUM_SLOTS - 1
ADC_GAIN_Q4        = const(32)    # DUPLEX音声用ゲイン (16=1.0x, 32=2.0x)
DTMF_GAIN_Q4       = const(16)    # DTMF検出用ゲイン (16=1.0x: クリップ防止)
DUPLEX_SLOT_SIZE   = const(512)   # DUPLEX時の下り再生スロット長 (64ms)
L1_ADC_PIN         = const(26)    # Line 1 SLIC Vout (ADC0)
L2_ADC_PIN         = const(27)    # Line 2 SLIC Vout (ADC1)
L3_ADC_PIN         = const(28)    # Line 3 SLIC Vout (ADC2)

# ADC 動作モード
_ADC_MODE_OFF    = const(0)
_ADC_MODE_DUPLEX = const(1)
_ADC_MODE_DTMF   = const(2)

# 信号音 (Dial / Busy / RBT) 用定数
_SINE400_LEN   = const(20)
_MOD16_LEN     = const(500)
_SINE400_AMP   = const(60)        # DEFAULT_TUNING の dial_tone_amp_l1..l4 初期値と一致
_T_SINE400_OFF = const(256 + AUDIO_RAMP_SAMPLES + 1)                    # 897..976 (20ワード x 4ch)
_T_MOD16_OFF   = const(_T_SINE400_OFF + _SINE400_LEN * AUDIO_MAX_CH)    # 977..1476 (500ワード)
_T_PCM_LUT_OFF = const(_T_MOD16_OFF + _MOD16_LEN)                       # 1477..2500 (256ワード x 4ch)

# 信号音モード (_F_TONE_MODE に格納)
_TONE_NONE = const(0)  # 通常 PCM 再生
_TONE_DIAL = const(1)  # 発信音: 400Hz 連続正弦波
_TONE_BUSY = const(2)  # 話中音: 400Hz 正弦波 (0.5s ON / 0.5s OFF, S字ソフトキーイング)
_TONE_RBT  = const(3)  # 呼出音: 400Hz 正弦波 × 16Hz 正弦波AM (1.0s ON / 2.0s OFF)

# チャンネル状態コード (Core 0 / Core 1 共有)
_ST_IDLE      = const(0)
_ST_RAMP_UP   = const(1)
_ST_PLAY      = const(2)
_ST_RAMP_DOWN = const(3)
_ST_FINISHED  = const(4)
_ST_TONE      = const(5)  # Core 1: 信号音 (DIAL / BUSY / RBT) 出力中

# ctrl (ptr32, 長さ64) のインデックス定義
_C_RUNNING     = const(0)
_C_TIMER_ADDR  = const(1)
_C_CHUNK_SIZE  = const(2)
_C_CENTER_CC   = const(3)
_C_UNDERRUN    = const(4)
_C_PERIOD_US   = const(5)
_C_RAMP_LEN    = const(6)
_C_CH_BASE     = const(8)   # 各ch 8ワード (8..39)
_C_SLOT_LEN    = const(40)  # 各ch×2スロットの有効長 (40..47)

# --- ADC 用拡張領域 (48..63) ---
_C_ADC_BASE    = const(48)  # ADCレジスタベースアドレス
_C_ADC_PKTSZ   = const(49)  # 1パケットあたりのサンプル数 (256)
_C_ADC_OVERRUN = const(50)  # Core 0 送信遅延によるオーバーラン回数
_C_ADC_BUF_OFF = const(51)  # pcm 配列内の ADC バッファ開始オフセット
_C_ADC_IDX     = const(52)  # [52..55] 各ADC chの書き込み位置
_C_ADC_AIN     = const(56)  # [56..59] 各ADC chのAINSEL番号 (0=GPIO26, 1=GPIO27, 2=GPIO28)
_C_ADC_GAIN    = const(60)  # [60..63] 各ADC chの12-bitデジタルゲイン (Q4: 16=1.0x, 32=2.0x)

# flags (ptr8, 長さ48) のオフセット定義
_F_STATE       = const(0)   # [0..3]   チャンネル状態
_F_CANCEL      = const(4)   # [4..7]   Core 0 -> Core 1 キャンセル要求
_F_EOF         = const(8)   # [8..11]  Core 0 -> Core 1 ストリーム終端
_F_READ_SLOT   = const(12)  # [12..15] Core 1 現在再生スロット (0 or 1)
_F_SLOT_READY  = const(16)  # [16..23] スロット準備完了 (ch*2 + s)
_F_UNDERRUN    = const(24)  # [24..27] アンダーラン継続中フラグ
_F_ADC_ENABLE  = const(28)  # [28..31] Core 0 -> Core 1 ADC有効フラグ (Line 1..3)
_F_ADC_WR      = const(32)  # [32..35] Core 1 書き込みスロット番号 (0..7)
_F_ADC_RD      = const(36)  # [36..39] Core 0 読み出しスロット番号 (0..7)
_F_ADC_RUNNING = const(40)  # [40..43] Core 1 -> Core 0 稼働中通知
_F_TONE_MODE   = const(44)  # [44..47] 0=PCM / 1=DIAL / 2=BUSY / 3=RBT

# --- オーバーライドトーン用拡張領域 (ctrl: 64..79 / flags: 48..55) ---
_C_OV_BASE     = const(64)  # 各ch 4ワード: [0]=sine_idx, [1]=cad_idx, [2]=mod_idx, [3]=rem_samples
_F_OV_TONE     = const(48)  # [48..51] 0=OFF / 1=DIAL / 2=BUSY / 3=RBT
_F_OV_OWNED    = const(52)  # [52..55] 1=IDLEからオーバーライド用にPWM起動 / 0=既存再生へ相乗り

# --- DUPLEX DCブロッカー状態用拡張領域 (ctrl: 80..83) ---
_C_ADC_DC      = const(80)          # [80..82] 各ADC chのDC推定値 (Q8固定小数点)
_ADC_DC_UNINIT = const(0x10000000)  # 未初期化マーク (MicroPython small int 範囲内)

# --- オーバーライド PCM (TCID 割り込み再生) 用定数・拡張領域 ---
OV_PCM_SLOT_SIZE   = const(512)  # 512サンプル = 64ms @ 8kHz (4ch×2面 = 4KB)

# ctrl (ptr32, 長さ104) の追加領域 (84..99)
_C_OV_PCM_OFF      = const(84)   # pcm 配列内のオーバーライド PCM バッファ開始オフセット
_C_OV_PCM_SLOT_LEN = const(88)   # [88..95] 各ch×2スロットの有効長 (ch*2 + s)
_C_OV_PCM_IDX      = const(96)   # [96..99] 各chの現在再生インデックス

# flags (ptr8, 長さ76) の追加領域 (56..75)
_F_OV_PCM          = const(56)   # [56..59] 0=OFF / 1=ON
_F_OV_PCM_EOF      = const(60)   # [60..63] Core 0 -> Core 1 ストリーム終端
_F_OV_PCM_RSLOT    = const(64)   # [64..67] Core 1 現在再生スロット (0 or 1)
_F_OV_PCM_READY    = const(68)   # [68..75] スロット準備完了 (ch*2 + s)

@micropython.viper
def _audio_viper_loop(ctrl: ptr32, flags: ptr8, pcm: ptr8, tables: ptr16): # type:ignore
    """Core 1 で全4chのPWM再生と最大3chのADCキャプチャを 8kHz (125us) 同期駆動する"""
    timer = ptr32(ctrl[_C_TIMER_ADDR]) # type:ignore
    adc = ptr32(ctrl[_C_ADC_BASE]) # type:ignore
    chunk_size: int = ctrl[_C_CHUNK_SIZE]
    period_us: int = ctrl[_C_PERIOD_US]
    ramp_len: int = ctrl[_C_RAMP_LEN]
    adc_pktsz: int = ctrl[_C_ADC_PKTSZ]
    adc_buf_off: int = ctrl[_C_ADC_BUF_OFF]
    ov_pcm_off: int = ctrl[_C_OV_PCM_OFF]
    next_t: int = timer[0]

    while ctrl[_C_RUNNING] != 0:
        active: int = 0
        center_cc: int = ctrl[_C_CENTER_CC]

        # --- (1) PWM 再生処理 (4ch) ---
        for ch in range(4):
            st: int = int(flags[_F_STATE + ch])
            if st == _ST_IDLE or st == _ST_FINISHED:
                continue

            active = 1
            base: int = _C_CH_BASE + (ch << 3)
            reg = ptr32(ctrl[base]) # type:ignore
            cc_shift: int = ctrl[base + 1]
            cc_mask: int = ctrl[base + 2]
            cancel: int = int(flags[_F_CANCEL + ch])
            ov_tm: int = int(flags[_F_OV_TONE + ch])
            ov_pm: int = int(flags[_F_OV_PCM + ch])
            t_mode: int = 0
            t_use_ov: int = 0
            use_ov_pcm: int = 0

            if cancel != 0 and st != _ST_RAMP_DOWN:
                ctrl[base + 5] = ctrl[base + 3]
                ctrl[base + 4] = 0
                ctrl[base + 6] = 4  # 20ms 高速フェードアウト
                flags[_F_STATE + ch] = _ST_RAMP_DOWN

            elif st == _ST_RAMP_UP:
                pos: int = ctrl[base + 4] + 1
                if pos >= ramp_len:
                    ctrl[base + 3] = center_cc
                    ctrl[base + 4] = ramp_len
                    reg[0] = (reg[0] & cc_mask) | (center_cc << cc_shift)
                    if flags[_F_TONE_MODE + ch] != _TONE_NONE or flags[_F_OV_OWNED + ch] != 0:
                        flags[_F_STATE + ch] = _ST_TONE
                    else:
                        flags[_F_STATE + ch] = _ST_PLAY
                else:
                    ctrl[base + 4] = pos
                    cc_val: int = (center_cc * int(tables[256 + pos])) >> 14
                    ctrl[base + 3] = cc_val
                    reg[0] = (reg[0] & cc_mask) | (cc_val << cc_shift)

            elif st == _ST_TONE:
                if ov_pm != 0:
                    use_ov_pcm = 1
                elif ov_tm != _TONE_NONE:
                    t_mode = ov_tm
                    t_use_ov = 1
                else:
                    tm: int = int(flags[_F_TONE_MODE + ch])
                    if tm != _TONE_NONE:
                        t_mode = tm
                    else:
                        # IDLE から起動したオーバーライド (トーン/TCID) が終了 → フェードアウト
                        ctrl[base + 5] = ctrl[base + 3]
                        ctrl[base + 4] = 0
                        ctrl[base + 6] = 4
                        flags[_F_STATE + ch] = _ST_RAMP_DOWN

            elif st == _ST_PLAY:
                s: int = int(flags[_F_READ_SLOT + ch])
                slot_i: int = (ch << 1) + s
                if flags[_F_SLOT_READY + slot_i] != 0:
                    flags[_F_UNDERRUN + ch] = 0
                    idx: int = ctrl[base + 7]
                    if ov_pm != 0:
                        use_ov_pcm = 1
                    elif ov_tm != _TONE_NONE:
                        t_mode = ov_tm
                        t_use_ov = 1
                    else:
                        sample: int = int(pcm[slot_i * chunk_size + idx])
                        cc_val: int = int(tables[_T_PCM_LUT_OFF + (ch << 8) + sample])
                        ctrl[base + 3] = cc_val
                        reg[0] = (reg[0] & cc_mask) | (cc_val << cc_shift)
                    idx += 1
                    if idx >= ctrl[_C_SLOT_LEN + slot_i]:
                        ctrl[base + 7] = 0
                        flags[_F_SLOT_READY + slot_i] = 0
                        flags[_F_READ_SLOT + ch] = s ^ 1
                    else:
                        ctrl[base + 7] = idx
                else:
                    if flags[_F_EOF + ch] != 0 and flags[_F_SLOT_READY + slot_i] == 0:
                        ctrl[base + 5] = ctrl[base + 3]
                        ctrl[base + 4] = 0
                        ctrl[base + 6] = 1
                        flags[_F_STATE + ch] = _ST_RAMP_DOWN
                    else:
                        if flags[_F_UNDERRUN + ch] == 0:
                            flags[_F_UNDERRUN + ch] = 1
                            ctrl[_C_UNDERRUN] = ctrl[_C_UNDERRUN] + 1
                        if ov_pm != 0:
                            use_ov_pcm = 1
                        elif ov_tm != _TONE_NONE:
                            t_mode = ov_tm
                            t_use_ov = 1
                        elif ctrl[base + 3] != center_cc:
                            ctrl[base + 3] = center_cc
                            reg[0] = (reg[0] & cc_mask) | (center_cc << cc_shift)

            elif st == _ST_RAMP_DOWN:
                step: int = ctrl[base + 6]
                if cancel != 0 and step < 4:
                    step = 4
                    ctrl[base + 6] = 4
                pos: int = ctrl[base + 4] + step
                if pos >= ramp_len:
                    ctrl[base + 3] = 0
                    reg[0] = reg[0] & cc_mask
                    flags[_F_STATE + ch] = _ST_FINISHED
                else:
                    ctrl[base + 4] = pos
                    cc_val: int = (ctrl[base + 5] * int(tables[256 + ramp_len - pos])) >> 14
                    ctrl[base + 3] = cc_val
                    reg[0] = (reg[0] & cc_mask) | (cc_val << cc_shift)

            # --- 共通トーン生成ブロック (通常トーン / オーバーライドトーン兼用) ---
            if t_mode != 0:
                if t_use_ov != 0:
                    ov_base: int = _C_OV_BASE + (ch << 2)
                    i_s: int = ov_base
                    i_c: int = ov_base + 1
                    i_m: int = ov_base + 2
                else:
                    i_s: int = base + 7
                    i_c: int = base + 5
                    i_m: int = base + 6

                sine_off: int = _T_SINE400_OFF + ch * _SINE400_LEN
                cc_val: int = center_cc

                if t_mode == _TONE_DIAL:
                    idx: int = ctrl[i_s]
                    cc_val = int(tables[sine_off + idx])
                    idx += 1
                    if idx >= _SINE400_LEN:
                        idx = 0
                    ctrl[i_s] = idx

                elif t_mode == _TONE_BUSY:
                    cad: int = ctrl[i_c]
                    if cad < 4000:
                        idx: int = ctrl[i_s]
                        cc_val = int(tables[sine_off + idx])
                        if cad < 64:
                            diff: int = cc_val - center_cc
                            cc_val = center_cc + ((diff * int(tables[256 + cad * 10])) >> 14)
                        elif cad >= 3936:
                            diff: int = cc_val - center_cc
                            cc_val = center_cc + ((diff * int(tables[256 + (4000 - cad) * 10])) >> 14)
                        idx += 1
                        if idx >= _SINE400_LEN:
                            idx = 0
                        ctrl[i_s] = idx
                    else:
                        ctrl[i_s] = 0
                    cad += 1
                    if cad >= 8000:
                        cad = 0
                    ctrl[i_c] = cad

                else:
                    # _TONE_RBT
                    cad: int = ctrl[i_c]
                    if cad < 8000:
                        idx: int = ctrl[i_s]
                        midx: int = ctrl[i_m]
                        diff: int = int(tables[sine_off + idx]) - center_cc
                        cc_val = center_cc + ((diff * int(tables[_T_MOD16_OFF + midx])) >> 14)
                        idx += 1
                        if idx >= _SINE400_LEN:
                            idx = 0
                        ctrl[i_s] = idx
                        midx += 1
                        if midx >= _MOD16_LEN:
                            midx = 0
                        ctrl[i_m] = midx
                    else:
                        ctrl[i_s] = 0
                        ctrl[i_m] = 0
                    cad += 1
                    if cad >= 24000:
                        cad = 0
                    ctrl[i_c] = cad

                ctrl[base + 3] = cc_val
                reg[0] = (reg[0] & cc_mask) | (cc_val << cc_shift)

                if t_use_ov != 0:
                    rem: int = ctrl[ov_base + 3]
                    if rem > 0:
                        rem -= 1
                        ctrl[ov_base + 3] = rem
                        if rem == 0:
                            flags[_F_OV_TONE + ch] = _TONE_NONE

            # --- オーバーライド PCM (TCID 割り込み) 出力ブロック ---
            elif use_ov_pcm != 0:
                oslot: int = int(flags[_F_OV_PCM_RSLOT + ch])
                oslot_i: int = (ch << 1) + oslot
                if flags[_F_OV_PCM_READY + oslot_i] != 0:
                    oidx: int = ctrl[_C_OV_PCM_IDX + ch]
                    osample: int = int(pcm[ov_pcm_off + (oslot_i << 9) + oidx])
                    cc_val: int = int(tables[_T_PCM_LUT_OFF + (ch << 8) + osample])
                    ctrl[base + 3] = cc_val
                    reg[0] = (reg[0] & cc_mask) | (cc_val << cc_shift)
                    oidx += 1
                    if oidx >= ctrl[_C_OV_PCM_SLOT_LEN + oslot_i]:
                        ctrl[_C_OV_PCM_IDX + ch] = 0
                        flags[_F_OV_PCM_READY + oslot_i] = 0
                        oslot_next: int = oslot ^ 1
                        flags[_F_OV_PCM_RSLOT + ch] = oslot_next
                        if flags[_F_OV_PCM_EOF + ch] != 0 and flags[_F_OV_PCM_READY + (ch << 1) + oslot_next] == 0:
                            flags[_F_OV_PCM + ch] = 0
                    else:
                        ctrl[_C_OV_PCM_IDX + ch] = oidx
                else:
                    if flags[_F_OV_PCM_EOF + ch] != 0:
                        flags[_F_OV_PCM + ch] = 0
                    elif ctrl[base + 3] != center_cc:
                        ctrl[base + 3] = center_cc
                        reg[0] = (reg[0] & cc_mask) | (center_cc << cc_shift)

        # --- (2) ADC サンプリング処理 (Line 1=ch0, Line 2=ch1, Line 3=ch2) ---
        # (※ここから下は既存コードと完全同一のため省略せずそのまま維持してください)
        # --- (2) ADC サンプリング処理 (Line 1=ch0, Line 2=ch1, Line 3=ch2) ---
        for ach in range(3):
            adc_mode: int = int(flags[_F_ADC_ENABLE + ach])
            if adc_mode != 0:
                active = 1
                flags[_F_ADC_RUNNING + ach] = 1
                ain: int = ctrl[_C_ADC_AIN + ach]
                g: int = ctrl[_C_ADC_GAIN + ach]
                cmd: int = (ain << 12) | 5
                v: int = 128

                if adc_mode == _ADC_MODE_DUPLEX:
                    # DUPLEX専用: 4xオーバーサンプリング平均 (約8us) + 12-bit 1次DCブロッカー
                    raw_sum: int = 0
                    for _ in range(4):
                        adc[0] = cmd
                        wcnt: int = 500
                        while (adc[0] & 0x100) == 0:
                            wcnt -= 1
                            if wcnt <= 0:
                                break
                        raw_sum += adc[1] & 0xFFF
                    raw: int = (raw_sum + 2) >> 2

                    # 1次ハイパス (>>5 ≒ カットオフ40Hz / 開始1サンプル目で即時シード)
                    dc: int = ctrl[_C_ADC_DC + ach]
                    if dc >= _ADC_DC_UNINIT:
                        dc = raw << 8
                    else:
                        dc = dc + (((raw << 8) - dc) >> 5)
                    ctrl[_C_ADC_DC + ach] = dc

                    ac: int = raw - (dc >> 8)
                    v = ((ac * g + 128) >> 8) + 128
                else:
                    # DTMFモード: 既存の1xサンプリング・変換式を完全維持
                    adc[0] = cmd
                    wcnt: int = 500
                    while (adc[0] & 0x100) == 0:
                        wcnt -= 1
                        if wcnt <= 0:
                            break
                    raw: int = adc[1] & 0xFFF
                    v = ((raw * g) >> 8) + 128 - (g << 3)

                if v < 0:
                    v = 0
                elif v > 255:
                    v = 255

                wr: int = int(flags[_F_ADC_WR + ach])
                next_wr: int = (wr + 1) & 7
                if next_wr != int(flags[_F_ADC_RD + ach]):
                    aidx: int = ctrl[_C_ADC_IDX + ach]
                    pcm[adc_buf_off + ((ach << 3) + wr) * adc_pktsz + aidx] = v
                    aidx += 1
                    if aidx >= adc_pktsz:
                        ctrl[_C_ADC_IDX + ach] = 0
                        flags[_F_ADC_WR + ach] = next_wr
                    else:
                        ctrl[_C_ADC_IDX + ach] = aidx
                else:
                    ctrl[_C_ADC_OVERRUN] = ctrl[_C_ADC_OVERRUN] + 1
            else:
                flags[_F_ADC_RUNNING + ach] = 0

        if active == 0:
            return

        next_t += period_us
        now_t: int = timer[0]
        if (now_t - next_t) > 1000:
            next_t = now_t
        else:
            while (next_t - timer[0]) > 0:
                pass
# --- DTMF デコーダ (8kHz / 256サンプル窓 × 16msオーバーラップ / Viper Goertzel) ---
# 周波数: [697, 770, 852, 941, 1209, 1336, 1477, 1633] Hz の Q14係数 (2*cos(2*pi*f/8000)*16384)
_DTMF_COEFFS = array("h", [27980, 26956, 25701, 24219, 19073, 16325, 13085, 9315])
_DTMF_KEYMAP = (
    ("1", "2", "3", "A"),
    ("4", "5", "6", "B"),
    ("7", "8", "9", "C"),
    ("*", "0", "#", "D"),
)
_DTMF_MIN_POWER      = const(6000)  # 最小検出パワー (無音ノイズ除去 / 振幅5以上相当)
_DTMF_PEAK_RATIO     = const(6)     # 群内 1位/2位 パワー比 (>= 6 ≒ 7.8dB)
_DTMF_TWIST_RATIO    = const(6)     # 高群/低群 許容パワー比 (<= 6 ≒ ±7.8dB)
_DTMF_HIT_FRAMES     = const(2)     # 2連続一致 (32ms) で押下確定
_DTMF_RELEASE_FRAMES = const(2)     # 2連続非検出 (32ms) で離鍵確定


@micropython.viper
def _dtmf_goertzel_viper(buf: ptr8, offset: int, coeffs: ptr16, out: ptr32): # type:ignore
    """buf[offset : offset+256] に対して 8周波数の Goertzel パワーと総エネルギーを算出"""
    s_sum: int = 0
    for i in range(256):
        s_sum += int(buf[offset + i])
    dc: int = s_sum >> 8

    total_e: int = 0
    for i in range(256):
        x: int = int(buf[offset + i]) - dc
        total_e += x * x
    out[8] = total_e

    for k in range(8):
        c: int = int(coeffs[k])
        s1: int = 0
        s2: int = 0
        for i in range(256):
            x: int = int(buf[offset + i]) - dc
            s0: int = x + ((c * s1) >> 14) - s2
            s2 = s1
            s1 = s0
        q1: int = s1 >> 3
        q2: int = s2 >> 3
        out[k] = q1 * q1 + q2 * q2 - (((c * q1) >> 14) * q2)

@micropython.viper
def _adc_stats_viper(buf: ptr8, offset: int, length: int, out: ptr32): # type:ignore
    """buf[offset : offset+length] の合計・最小・最大・クリップ数・平均絶対偏差合計(SAD)を高速集計する"""
    s: int = 0
    vmin: int = 255
    vmax: int = 0
    clips: int = 0
    for i in range(length):
        v: int = int(buf[offset + i])
        s += v
        if v < vmin:
            vmin = v
        if v > vmax:
            vmax = v
        if v == 0 or v == 255:
            clips += 1
    avg: int = (s + (length >> 1)) // length
    sad: int = 0
    for i in range(length):
        d: int = int(buf[offset + i]) - avg
        if d < 0:
            d = -d
        sad += d
    out[0] = s
    out[1] = vmin
    out[2] = vmax
    out[3] = clips
    out[4] = sad

@micropython.viper
def _apply_noise_gate_viper(buf: ptr8, offset: int, length: int, action: int): # type:ignore
    """
    DUPLEX 送信パケットへノイズゲートをインプレース適用する
    action: 1=フェードイン(閉->開, 4ms), 2=フェードアウト+無音(開->閉, 8ms), 3=全無音(閉->閉)
    """
    if action == 3:
        for i in range(length):
            buf[offset + i] = 128
    elif action == 1:
        n: int = 32
        if n > length:
            n = length
        for i in range(n):
            v: int = int(buf[offset + i])
            buf[offset + i] = 128 + ((v - 128) * i) // n
    elif action == 2:
        n: int = 64
        if n > length:
            n = length
        for i in range(n):
            v: int = int(buf[offset + i])
            buf[offset + i] = 128 + ((v - 128) * (n - 1 - i)) // n
        for i in range(n, length):
            buf[offset + i] = 128

class DtmfDecoder:
    """1回線分の DTMF 状態管理・チャタリング除去デコーダ (動的チューニング・デバッグ対応)"""

    def __init__(self, line_id=1):
        self.line_id = line_id
        self._win = bytearray(384)
        self._win_mv = memoryview(self._win)
        self._out = array("i", [0] * 9)

        # 動的チューニング対象パラメータ
        self.min_power = _DTMF_MIN_POWER
        self.peak_ratio = _DTMF_PEAK_RATIO
        self.twist_ratio = _DTMF_TWIST_RATIO
        self.hit_frames = _DTMF_HIT_FRAMES
        self.release_frames = _DTMF_RELEASE_FRAMES

        # デバッグ出力制御 (UART 9600bps 保護のため間引き出力)
        self.debug = False
        self._last_dbg_ms = time.ticks_add(time.ticks_ms(), -500)
        self.reset()

    def reset(self):
        for i in range(128):
            self._win[i] = CENTER
        self._has_prev = False
        self._cand = None
        self._cand_cnt = 0
        self._latched = None
        self._rel_cnt = 0

    def _detect_window(self, offset):
        _dtmf_goertzel_viper(self._win, offset, _DTMF_COEFFS, self._out)
        out = self._out
        total_e = out[8]
        min_p = self.min_power

        # 通常時は最小パワー未満を即スキップ。デバッグ時は微小ノイズ(e<1500)のみ除外
        if not self.debug:
            if total_e < min_p:
                return None
        elif total_e < 1500:
            return None

        # 低群 (0..3) の 1位・2位
        l1 = 0
        l2 = 0
        li = 0
        for i in range(4):
            p = out[i]
            if p > l1:
                l2 = l1
                l1 = p
                li = i
            elif p > l2:
                l2 = p

        # 高群 (4..7) の 1位・2位
        h1 = 0
        h2 = 0
        hi = 0
        for i in range(4):
            p = out[4 + i]
            if p > h1:
                h2 = h1
                h1 = p
                hi = i
            elif p > h2:
                h2 = p

        reason = None
        if l1 < min_p or h1 < min_p:
            reason = "min_power"
        elif l1 < l2 * self.peak_ratio or h1 < h2 * self.peak_ratio:
            reason = "peak"
        elif l1 > h1 * self.twist_ratio or h1 > l1 * self.twist_ratio:
            reason = "twist"
        elif (l1 + h1) * 2 < total_e:
            reason = "energy"

        key = _DTMF_KEYMAP[li][hi] if reason is None else None

        if self.debug:
            now = time.ticks_ms()
            interval = 100 if reason is None else 150
            if time.ticks_diff(now, self._last_dbg_ms) >= interval:
                self._last_dbg_ms = now
                cand_key = _DTMF_KEYMAP[li][hi]
                res_str = f"OK({key})" if reason is None else f"NG:{reason}({cand_key})"
                print(
                    f"[DTMF L{self.line_id}] e={total_e} "
                    f"L={l1}/{l2}(r{li}) H={h1}/{h2}(c{hi}) -> {res_str}"
                )

        return key

    def _step(self, key, result_list):
        if key is not None:
            self._rel_cnt = 0
            if key == self._latched:
                return
            if key == self._cand:
                self._cand_cnt += 1
            else:
                self._cand = key
                self._cand_cnt = 1
            if self._cand_cnt >= self.hit_frames:
                self._latched = key
                self._cand = None
                self._cand_cnt = 0
                result_list.append(key)
        else:
            self._cand = None
            self._cand_cnt = 0
            if self._latched is not None:
                self._rel_cnt += 1
                if self._rel_cnt >= self.release_frames:
                    self._latched = None
                    self._rel_cnt = 0

    def feed(self, pcm256_mv, result_list):
        """256サンプル(32ms)を入力し、確定したDTMF文字を result_list へ追加する"""
        self._win_mv[128:384] = pcm256_mv
        if self._has_prev:
            self._step(self._detect_window(0), result_list)
        self._step(self._detect_window(128), result_list)
        self._win_mv[0:128] = self._win_mv[256:384]
        self._has_prev = True

# バックグラウンド音声再生ワーカー (最大4ch同時再生 / Core 0先読み + Core 1 Viper統合出力)
class AudioWorker:
    _DEFAULT_TONE_PINS = {lid: tone for lid, _, _, _, tone in LINE_HW_PINS}

    def __init__(self, chunk_size=AUDIO_CHUNK_SIZE, max_concurrent=AUDIO_MAX_CH):
        self.chunk_size = chunk_size
        self.max_concurrent = max(1, min(AUDIO_MAX_CH, max_concurrent))

        # Core 0 / Core 1 共有の固定配列 (ADC + オーバーライドPCM領域込み)
        adc_buf_off = AUDIO_MAX_CH * 2 * chunk_size
        ov_pcm_off = adc_buf_off + ADC_MAX_CH * ADC_NUM_SLOTS * ADC_PKT_SIZE
        self._ctrl = array("I", [0] * 104)
        self._ctrl[_C_TIMER_ADDR] = _TIMERAWL_ADDR
        self._ctrl[_C_CHUNK_SIZE] = chunk_size
        self._ctrl[_C_PERIOD_US] = 125
        self._ctrl[_C_RAMP_LEN] = AUDIO_RAMP_SAMPLES
        self._ctrl[_C_ADC_BASE] = _ADC_BASE
        self._ctrl[_C_ADC_PKTSZ] = ADC_PKT_SIZE
        self._ctrl[_C_ADC_BUF_OFF] = adc_buf_off
        self._ctrl[_C_OV_PCM_OFF] = ov_pcm_off
        for ach in range(ADC_MAX_CH):
            self._ctrl[_C_ADC_AIN + ach] = ach
            self._ctrl[_C_ADC_GAIN + ach] = ADC_GAIN_Q4
            self._ctrl[_C_ADC_DC + ach] = _ADC_DC_UNINIT

        self._flags = bytearray(76)

        self._pcm = bytearray(ov_pcm_off + AUDIO_MAX_CH * 2 * OV_PCM_SLOT_SIZE)
        self._pcm_mv = memoryview(self._pcm)

        # 通常再生用 (2048B) と DUPLEX 低遅延再生用 (512B) の memoryview を事前確保
        self._slot_mvs = [
            (
                self._pcm_mv[(ch * 2) * chunk_size : (ch * 2 + 1) * chunk_size],
                self._pcm_mv[(ch * 2 + 1) * chunk_size : (ch * 2 + 2) * chunk_size],
            )
            for ch in range(AUDIO_MAX_CH)
        ]
        self._duplex_slot_mvs = [
            (
                self._pcm_mv[(ch * 2) * chunk_size : (ch * 2) * chunk_size + DUPLEX_SLOT_SIZE],
                self._pcm_mv[(ch * 2 + 1) * chunk_size : (ch * 2 + 1) * chunk_size + DUPLEX_SLOT_SIZE],
            )
            for ch in range(AUDIO_MAX_CH)
        ]

        # ADC 送信リング (3ch × 8スロット × 256B) の memoryview を事前確保
        self._adc_slot_mvs = [
            tuple(
                self._pcm_mv[
                    adc_buf_off + (ch * ADC_NUM_SLOTS + s) * ADC_PKT_SIZE :
                    adc_buf_off + (ch * ADC_NUM_SLOTS + s + 1) * ADC_PKT_SIZE
                ]
                for s in range(ADC_NUM_SLOTS)
            )
            for ch in range(ADC_MAX_CH)
        ]

        # オーバーライド PCM (4ch × 2スロット × 512B) の memoryview を事前確保
        self._ov_slot_mvs = [
            (
                self._pcm_mv[ov_pcm_off + (ch * 2) * OV_PCM_SLOT_SIZE : ov_pcm_off + (ch * 2 + 1) * OV_PCM_SLOT_SIZE],
                self._pcm_mv[ov_pcm_off + (ch * 2 + 1) * OV_PCM_SLOT_SIZE : ov_pcm_off + (ch * 2 + 2) * OV_PCM_SLOT_SIZE],
            )
            for ch in range(AUDIO_MAX_CH)
        ]

        # GPIO 26/27/28 のアナログ入力パッド設定 & ADC ペリフェラル初期化
        self._adc_objs = (ADC(Pin(L1_ADC_PIN)), ADC(Pin(L2_ADC_PIN)), ADC(Pin(L3_ADC_PIN)))
        for adc_obj in self._adc_objs:
            adc_obj.read_u16()

        # [0..255]: 基準PCM->CC LUT / [256..896]: S字ランプ / [897..976]: 400Hz正弦波(4ch) / [977..1476]: 16Hz AM変調 / [1477..2500]: ch別PCM->CC LUT(4ch)
        self._tables = array("H", [0] * (_T_PCM_LUT_OFF + 256 * AUDIO_MAX_CH))
        for i in range(AUDIO_RAMP_SAMPLES + 1):
            val = int(((1.0 - math.cos(math.pi * i / AUDIO_RAMP_SAMPLES)) * 0.5) * 16384 + 0.5)
            self._tables[256 + i] = val
        # 16Hz 正弦波 AM 包絡線 (0 -> 16384 -> 0 / 開始・終了ともゼロ振幅のためクリックなし)
        for i in range(_MOD16_LEN):
            val = int(((1.0 - math.cos(2.0 * math.pi * i / _MOD16_LEN)) * 0.5) * 16384 + 0.5)
            self._tables[_T_MOD16_OFF + i] = val

        default_sine = tuple(
            int(round(CENTER + _SINE400_AMP * math.sin(2.0 * math.pi * i / _SINE400_LEN)))
            for i in range(_SINE400_LEN)
        )
        self._sine400_pcm = [default_sine] * AUDIO_MAX_CH
        self._pcm_gain = [1.0] * AUDIO_MAX_CH

        self._lut_top = -1

        # ADC モード管理・チャンネル別ゲイン・DTMF デコーダ (Line 1〜3)
        self._ch_adc_mode = [_ADC_MODE_OFF] * ADC_MAX_CH
        self._adc_gain_q4 = [ADC_GAIN_Q4] * ADC_MAX_CH
        self._dtmf_gain_q4 = [DTMF_GAIN_Q4] * ADC_MAX_CH
        self._dtmf_decoders = tuple(DtmfDecoder(line_id=i + 1) for i in range(ADC_MAX_CH))
        self._dtmf_queue = tuple([] for _ in range(ADC_MAX_CH))

        # ADC 診断統計 (ゼロアロケーション更新用 / 切断後も直前値を保持)
        self._diag_tmp = array("i", [0, 0, 0, 0, 0])
        self._adc_diag_mode = [_ADC_MODE_OFF] * ADC_MAX_CH
        self._adc_diag_pkts = [0] * ADC_MAX_CH
        self._adc_diag_avg10 = [1280] * ADC_MAX_CH
        self._adc_diag_mad10 = [0] * ADC_MAX_CH
        self._adc_diag_cmin = [128] * ADC_MAX_CH
        self._adc_diag_cmax = [128] * ADC_MAX_CH
        self._adc_diag_pmin = [255] * ADC_MAX_CH
        self._adc_diag_pmax = [0] * ADC_MAX_CH
        self._adc_diag_clips = [0] * ADC_MAX_CH

        # DUPLEX ノイズゲート状態 (Line 1〜3)
        self._gate_open_sad = [0] * ADC_MAX_CH
        self._gate_close_sad = [0] * ADC_MAX_CH
        self._gate_hold_pkts = 8  # 256ms / 32ms
        self._gate_open = [False] * ADC_MAX_CH
        self._gate_hold_rem = [0] * ADC_MAX_CH

        silence_len = max(1, min(GAP_SAMPLES, chunk_size))
        self._silence_mv = memoryview(bytearray([CENTER] * silence_len))
        self._digit_cache = {}

        self._ch_line = [None] * AUDIO_MAX_CH
        self._ch_cancelled = [False] * AUDIO_MAX_CH
        self._ch_write_slot = [0] * AUDIO_MAX_CH
        self._ch_stream_done = [True] * AUDIO_MAX_CH
        self._ch_items = [None] * AUDIO_MAX_CH
        self._ch_item_idx = [0] * AUDIO_MAX_CH
        self._ch_file = [None] * AUDIO_MAX_CH
        self._ch_mem_mv = [None] * AUDIO_MAX_CH
        self._ch_seg_len = [0] * AUDIO_MAX_CH
        self._ch_seg_pos = [0] * AUDIO_MAX_CH
        self._ch_fade_len = [0] * AUDIO_MAX_CH
        self._ch_gap_samples = [0] * AUDIO_MAX_CH
        self._ch_gap_rem = [0] * AUDIO_MAX_CH

        self.stream_provider = None
        self._ch_stream_reader = [None] * AUDIO_MAX_CH
        self._ch_is_duplex = [False] * AUDIO_MAX_CH
        self.digit_synth = None
        self._ch_is_synth = [False] * AUDIO_MAX_CH

        self._rr_cursor = 0
        self.pending_queue = []
        self.completed_lines = set()
        self.running = False
        self.thread_alive = False

        self._ch_ov_tone = [None] * AUDIO_MAX_CH   # 鳴動中のトーン名 ("dt"/"bt"/"rbt" または None)
        self._ch_ov_line = [None] * AUDIO_MAX_CH   # 対象 Line オブジェクト
        self.on_tone_end = None                    # コールバック: fn(line, tone_name, reason)

        self._ch_ov_digits = [None] * AUDIO_MAX_CH       # 読み上げ中の数字列 (または None)
        self._ch_ov_digits_line = [None] * AUDIO_MAX_CH  # 対象 Line オブジェクト
        self._ov_write_slot = [0] * AUDIO_MAX_CH
        self._ov_stream_done = [True] * AUDIO_MAX_CH
        self._ov_reader = [None] * AUDIO_MAX_CH
        self._ov_items = [None] * AUDIO_MAX_CH
        self._ov_item_idx = [0] * AUDIO_MAX_CH
        self._ov_file = [None] * AUDIO_MAX_CH
        self._ov_mem_mv = [None] * AUDIO_MAX_CH
        self._ov_seg_len = [0] * AUDIO_MAX_CH
        self._ov_seg_pos = [0] * AUDIO_MAX_CH
        self._ov_fade_len = [0] * AUDIO_MAX_CH
        self._ov_gap_rem = [0] * AUDIO_MAX_CH
        self.on_tcid_end = None                          # コールバック: fn(line, digits, reason)

    # ストリームプロバイダ登録・判定ヘルパー
    def set_stream_provider(self, provider):
        self.stream_provider = provider

    def set_digit_synth(self, synth):
        self.digit_synth = synth

    def is_duplex_spec(self, spec):
        if not isinstance(spec, str):
            return False
        return spec.strip().upper().startswith("DUPLEX:")

    def is_stream_spec(self, spec):
        if not isinstance(spec, str):
            return False
        u = spec.strip().upper()
        return u == "STREAM" or u.startswith("STREAM:") or u.startswith("DUPLEX:")

    def init_lut(self, line):
        """起動時に1回だけ、125kHz固定PWMの実測TOP値からLUTを構築する"""
        _, top_addr, _, _ = self._resolve_pwm_regs(line)
        self._ensure_lut(top_addr)

    def _notify_ov_tone_end(self, ch, reason):
        """オーバーライドトーン終了をクリアしてコールバックへ通知する (Core 0専用)"""
        tone_name = self._ch_ov_tone[ch]
        line = self._ch_ov_line[ch]
        self._ch_ov_tone[ch] = None
        self._ch_ov_line[ch] = None
        if tone_name is not None and line is not None and self.on_tone_end is not None:
            try:
                self.on_tone_end(line, tone_name, reason)
            except Exception as e:
                print(f"[AUDIO] tone_end callback error: {e}")

    @property
    def adc_overrun_count(self):
        return int(self._ctrl[_C_ADC_OVERRUN])

    def _stop_adc(self, ch):
        if ch < 0 or ch >= ADC_MAX_CH:
            return
        self._flags[_F_ADC_ENABLE + ch] = 0
        if self.thread_alive:
            t0 = time.ticks_ms()
            while self._flags[_F_ADC_RUNNING + ch] != 0:
                if time.ticks_diff(time.ticks_ms(), t0) >= 10:
                    break
                time.sleep_ms(1)
        self._ch_adc_mode[ch] = _ADC_MODE_OFF
        self._ctrl[_C_ADC_IDX + ch] = 0
        self._flags[_F_ADC_WR + ch] = 0
        self._flags[_F_ADC_RD + ch] = 0

    def pop_dtmf_digits(self, line):
        """検出確定した DTMF 桁を取り出して返す (無ければ None)"""
        ch = self._ch_index(line)
        if ch < 0 or ch >= ADC_MAX_CH:
            return None
        q = self._dtmf_queue[ch]
        if not q:
            return None
        out = list(q)
        q.clear()
        return out

    def _setup_pwm_channel(self, ch, line, param6=0):
        """指定チャンネルの PWM レジスタ情報と制御ワークを初期化する"""
        cc_addr, _, cc_shift, cc_mask = self._resolve_pwm_regs(line)
        line.tone_pwm.duty_u16(0)

        base = _C_CH_BASE + (ch << 3)
        self._ctrl[base] = cc_addr
        self._ctrl[base + 1] = cc_shift
        self._ctrl[base + 2] = cc_mask
        self._ctrl[base + 3] = 0      # cur_cc
        self._ctrl[base + 4] = 0      # ramp_pos
        self._ctrl[base + 5] = 0      # ramp_start / cad_idx
        self._ctrl[base + 6] = param6 # ramp_step / mod_idx
        self._ctrl[base + 7] = 0      # play_idx / sine_idx

    def start_tone(self, line, tone_mode):
        """Core 1 で信号音 (_TONE_DIAL / _TONE_BUSY / _TONE_RBT) を開始する"""
        self.cancel(line, wait=True)
        ch = self._ch_index(line)
        self._setup_pwm_channel(ch, line, param6=0)

        self._ch_line[ch] = line
        self._ch_cancelled[ch] = False
        self._flags[_F_CANCEL + ch] = 0
        self._flags[_F_EOF + ch] = 0
        self._flags[_F_OV_OWNED + ch] = 0
        self._flags[_F_TONE_MODE + ch] = tone_mode
        self._flags[_F_STATE + ch] = _ST_RAMP_UP

    @property
    def underrun_count(self):
        return int(self._ctrl[_C_UNDERRUN])

    def _ch_index(self, line):
        return line.line_id - 1

    def _resolve_pwm_regs(self, line):
        """回線のTONEピンから PWM の CC/TOP レジスタ情報を計算する"""
        pin_num = getattr(line, "tone_pin", self._DEFAULT_TONE_PINS[line.line_id])
        slice_num = (pin_num >> 1) & 7
        is_ch_b = pin_num & 1
        base = _PWM_BASE + slice_num * 0x14
        cc_addr = base + 0x0C
        top_addr = base + 0x10
        cc_shift = 16 if is_ch_b else 0
        cc_mask = 0x0000FFFF if is_ch_b else 0xFFFF0000
        return cc_addr, top_addr, cc_shift, cc_mask

    def _rebuild_pcm_lut(self, ch):
        """指定チャンネルの PCM(0..255) -> PWM CC 変換テーブルを現在のゲインで再構築する"""
        top = self._lut_top
        if top <= 0:
            return
        scale = top + 1
        tables = self._tables
        center_cc = tables[CENTER]
        factor = self._pcm_gain[ch] * scale / 256.0
        base = _T_PCM_LUT_OFF + (ch << 8)
        for v in range(256):
            if v == CENTER:
                cc = center_cc
            else:
                cc = int(round(center_cc + (v - CENTER) * factor))
                if cc < 0:
                    cc = 0
                elif cc > top:
                    cc = top
            tables[base + v] = cc

    def _ensure_lut(self, top_addr):
        """PWM の実測 TOP 値に合わせて PCM -> CC 変換テーブルと400Hz正弦波テーブルを構築する"""
        top = mem32[top_addr] & 0xFFFF
        if top != self._lut_top and top > 0:
            scale = top + 1
            tables = self._tables
            for v in range(256):
                tables[v] = (v * scale) >> 8
            for ch in range(AUDIO_MAX_CH):
                base = _T_SINE400_OFF + ch * _SINE400_LEN
                pcm_ch = self._sine400_pcm[ch]
                for i in range(_SINE400_LEN):
                    tables[base + i] = tables[pcm_ch[i]]
            self._ctrl[_C_CENTER_CC] = tables[CENTER]
            self._lut_top = top
            for ch in range(AUDIO_MAX_CH):
                self._rebuild_pcm_lut(ch)

    def preload_digits(self):
        """TCID用 digit0.wav〜digit9.wav をフェード処理済みで RAM へ常駐させる"""
        """音声合成エンジン有効時はロードさせない"""
        if self.digit_synth is not None or self._digit_cache:
            return
        loaded = 0
        total_bytes = 0
        gc.collect()
        for d in "0123456789":
            fname = "digit" + d + ".wav"
            try:
                with open(fname, "rb") as f:
                    seg_len = _find_wav_data_chunk(f)
                    if seg_len <= 0:
                        continue
                    buf = bytearray(seg_len)
                    n = f.readinto(buf)
                    if n != seg_len:
                        continue
                fade_len = min(FADE_SAMPLES, seg_len // 2)
                _apply_segment_fade(buf, 0, seg_len, 0, seg_len, fade_len)
                # bytes(buf) による二重コピーをやめる
                self._digit_cache[d] = memoryview(buf)
                loaded += 1
                total_bytes += seg_len
            except Exception:
                pass
            gc.collect()
        if loaded:
            print(f"[AUDIO] Cached {loaded} digit WAVs in RAM ({total_bytes} bytes)")

    def start(self):
        """数字音声をキャッシュし、Core 1 に音声再生用の常駐スレッドを起動する"""
        if self.thread_alive:
            return
        self.preload_digits()
        self.running = True
        self._ctrl[_C_RUNNING] = 1
        _thread.start_new_thread(self._worker_loop, ())

    def shutdown(self):
        """シャットダウン・リセット時に Core 1 スレッドと全リソースを安全停止する"""
        self.pending_queue.clear()

        for ach in range(ADC_MAX_CH):
            self._stop_adc(ach)

        # アクティブなチャンネルがあれば高速フェードダウンを要求
        any_active = False
        for ch in range(AUDIO_MAX_CH):
            self._close_ch_stream(ch)
            self._flags[_F_OV_PCM + ch] = 0
            self._close_ov_stream(ch)
            st = self._flags[_F_STATE + ch]
            if st in (_ST_RAMP_UP, _ST_PLAY, _ST_TONE, _ST_RAMP_DOWN):
                self._ch_cancelled[ch] = True
                self._flags[_F_CANCEL + ch] = 1
                self._flags[_F_EOF + ch] = 1
                any_active = True

        if any_active and self.thread_alive:
            t0 = time.ticks_ms()
            while time.ticks_diff(time.ticks_ms(), t0) < 60:
                still = False
                for ch in range(AUDIO_MAX_CH):
                    if self._flags[_F_STATE + ch] in (_ST_RAMP_UP, _ST_PLAY, _ST_TONE, _ST_RAMP_DOWN):
                        still = True
                        break
                if not still:
                    break
                time.sleep_ms(1)

        self.running = False
        self._ctrl[_C_RUNNING] = 0

        t0 = time.ticks_ms()
        while self.thread_alive and time.ticks_diff(time.ticks_ms(), t0) < 300:
            time.sleep_ms(5)

        for ch in range(AUDIO_MAX_CH):
            self._finalize_channel(ch, notify_completed=False)

    def enqueue_digits(self, line, digits):
        """指定された数字列(TCID)の再生リクエストを登録する (Core 0専用)"""
        if not digits:
            self.completed_lines.add(line.line_id)
            return

        digits_str = str(digits)[:MAXDIGITS]
        print(f"-[Line-{line.line_id}({line.extension})] Audio queueing digits: '{digits_str}'")
        self.cancel(line, wait=True)
        self.completed_lines.discard(line.line_id)
        self.pending_queue.append({
            "type": "digits",
            "line": line,
            "digits": digits_str
        })
        self.service()

    def enqueue_wav(self, line, filename, meta=None):
        """単一WAVファイルまたはUDPストリーム(STREAM / DUPLEX)の再生リクエストを登録する (Core 0専用)"""
        if self.is_stream_spec(filename):
            is_dup = self.is_duplex_spec(filename)
            if is_dup and line.line_id not in (1, 2, 3):
                print(f"[AUDIO] DUPLEX denied on Line-{line.line_id} (only Line 1..3 supported).")
                return False

            print(f"-[Line-{line.line_id}({line.extension})] Audio queueing stream: '{filename}'")
            if self.stream_provider is None:
                print(f"[AUDIO] Stream '{filename}' unavailable (web_ui/Wi-Fi not loaded).")
                return False
            try:
                self.stream_provider.validate_stream_spec(filename)
            except Exception as e:
                print(f"[AUDIO] Stream validation error on Line-{line.line_id} ({filename}): {e}")
                return False

            self.cancel(line, wait=True)
            self.completed_lines.discard(line.line_id)
            self.pending_queue.append({
                "type": "duplex" if is_dup else "stream",
                "line": line,
                "spec": filename,
                "meta": meta
            })
            self.service()
            return True

        print(f"-[Line-{line.line_id}({line.extension})] Audio queueing file: '{filename}'")
        try:
            validate_wav_file(filename)
        except Exception as e:
            print(f"[AUDIO] WAV validation error on Line-{line.line_id} ({filename}): {e}")
            self.completed_lines.add(line.line_id)
            return False

        self.cancel(line, wait=True)
        self.completed_lines.discard(line.line_id)
        self.pending_queue.append({
            "type": "wav",
            "line": line,
            "file": filename
        })
        self.service()
        return True

    # --- Core 0 専用ストリーム制御 ---
    def _close_ch_stream(self, ch):
        """指定チャンネルのADC・ファイルハンドル・ストリームリーダーを解放する"""
        if ch < ADC_MAX_CH and self._ch_adc_mode[ch] == _ADC_MODE_DUPLEX:
            self._stop_adc(ch)
        self._ch_is_duplex[ch] = False
        self._ch_is_synth[ch] = False
        reader = self._ch_stream_reader[ch]
        if reader is not None:
            try:
                reader.close()
            except Exception:
                pass
            self._ch_stream_reader[ch] = None

        f = self._ch_file[ch]
        if f is not None:
            try:
                f.close()
            except OSError:
                pass
            self._ch_file[ch] = None
        self._ch_mem_mv[ch] = None
        self._ch_items[ch] = None
        self._ch_item_idx[ch] = 0
        self._ch_seg_len[ch] = 0
        self._ch_seg_pos[ch] = 0
        self._ch_fade_len[ch] = 0
        self._ch_gap_samples[ch] = 0
        self._ch_gap_rem[ch] = 0
        self._ch_stream_done[ch] = True

    def _init_ch_stream(self, ch, req):
        """リクエストに応じた再生セグメント列（ストリーム / キャッシュ / ファイル）を準備する"""
        self._close_ch_stream(ch)
        rtype = req["type"]
        if rtype in ("stream", "duplex"):
            if self.stream_provider is None:
                raise ValueError("Stream provider not available")
            self._ch_stream_reader[ch] = self.stream_provider.open_stream(
                req["spec"], meta=req.get("meta")
            )
            self._ch_is_duplex[ch] = (rtype == "duplex")
            self._ch_items[ch] = None
            self._ch_gap_samples[ch] = 0
        elif rtype == "wav":
            self._ch_items[ch] = [req["file"]]
            self._ch_gap_samples[ch] = 0
        else:
            if self.digit_synth is not None:
                self._ch_stream_reader[ch] = self.digit_synth.open_digits(req["digits"])
                self._ch_is_synth[ch] = True
                self._ch_items[ch] = None
                self._ch_gap_samples[ch] = 0
            else:
                items = []
                cache = self._digit_cache
                for d in req["digits"]:
                    cached = cache.get(d)
                    if cached is not None:
                        items.append(cached)
                    else:
                        items.append("digit" + d + ".wav")
                self._ch_items[ch] = items
                self._ch_gap_samples[ch] = GAP_SAMPLES

        self._ch_item_idx[ch] = 0
        self._ch_write_slot[ch] = 0
        self._ch_stream_done[ch] = False

    def _fill_ch_slot(self, ch, slot_idx):
        """指定チャンネル・スロットへ PCM を充填する"""
        mv = self._duplex_slot_mvs[ch][slot_idx] if self._ch_is_duplex[ch] else self._slot_mvs[ch][slot_idx]

        # UDPストリームリーダーからの充填
        reader = self._ch_stream_reader[ch]
        if reader is not None:
            return reader.read_pcm(mv)

        cap = self.chunk_size
        written = 0

        while written < cap:
            # 桁間無音ギャップの充填
            gap_rem = self._ch_gap_rem[ch]
            if gap_rem > 0:
                take = cap - written
                if take > gap_rem:
                    take = gap_rem
                if take > len(self._silence_mv):
                    take = len(self._silence_mv)
                mv[written : written + take] = self._silence_mv[:take]
                written += take
                self._ch_gap_rem[ch] = gap_rem - take
                continue

            # 現在のソース（メモリキャッシュ or ファイル）が無ければ次を開く
            if self._ch_file[ch] is None and self._ch_mem_mv[ch] is None:
                items = self._ch_items[ch]
                idx = self._ch_item_idx[ch]
                if not items or idx >= len(items):
                    break
                item = items[idx]
                self._ch_item_idx[ch] = idx + 1

                if isinstance(item, str):
                    f = open(item, "rb")
                    try:
                        seg_len = _find_wav_data_chunk(f)
                    except Exception:
                        f.close()
                        raise
                    if seg_len <= 0:
                        f.close()
                        self._ch_gap_rem[ch] = self._ch_gap_samples[ch]
                        continue
                    self._ch_file[ch] = f
                    self._ch_seg_len[ch] = seg_len
                    self._ch_seg_pos[ch] = 0
                    self._ch_fade_len[ch] = min(FADE_SAMPLES, seg_len // 2)
                else:
                    # RAM キャッシュ済みの桁データ（フェード適用済み）
                    seg_len = len(item)
                    if seg_len <= 0:
                        self._ch_gap_rem[ch] = self._ch_gap_samples[ch]
                        continue
                    self._ch_mem_mv[ch] = item
                    self._ch_seg_len[ch] = seg_len
                    self._ch_seg_pos[ch] = 0
                    self._ch_fade_len[ch] = 0

            # 現在ソースから空き容量分だけコピー / 読み込み
            seg_pos = self._ch_seg_pos[ch]
            seg_len = self._ch_seg_len[ch]
            rem = seg_len - seg_pos
            to_read = cap - written
            if to_read > rem:
                to_read = rem

            mem_src = self._ch_mem_mv[ch]
            if mem_src is not None:
                mv[written : written + to_read] = mem_src[seg_pos : seg_pos + to_read]
                n = to_read
            else:
                n = self._ch_file[ch].readinto(mv[written : written + to_read])
                if not n:
                    raise ValueError("Unexpected EOF")
                _apply_segment_fade(mv, written, n, seg_pos, seg_len, self._ch_fade_len[ch])

            seg_pos += n
            self._ch_seg_pos[ch] = seg_pos
            written += n

            if seg_pos >= seg_len:
                if self._ch_file[ch] is not None:
                    self._ch_file[ch].close()
                    self._ch_file[ch] = None
                self._ch_mem_mv[ch] = None
                self._ch_gap_rem[ch] = self._ch_gap_samples[ch]

        items = self._ch_items[ch]
        is_eof = (
            self._ch_file[ch] is None
            and self._ch_mem_mv[ch] is None
            and self._ch_gap_rem[ch] == 0
            and (not items or self._ch_item_idx[ch] >= len(items))
        )
        return written, is_eof

    def _finalize_channel(self, ch, notify_completed=True):
        self._close_ch_stream(ch)
        line = self._ch_line[ch]
        was_cancelled = self._ch_cancelled[ch]
        was_ov_owned = (self._flags[_F_OV_OWNED + ch] != 0)

        if line is not None:
            line.tone_pwm.duty_u16(0)
            if notify_completed and not was_cancelled and not was_ov_owned and self.running:
                self.completed_lines.add(line.line_id)

        self._ch_line[ch] = None
        self._ch_cancelled[ch] = False
        self._flags[_F_CANCEL + ch] = 0
        self._flags[_F_EOF + ch] = 0
        self._flags[_F_READ_SLOT + ch] = 0
        self._flags[_F_SLOT_READY + (ch << 1)] = 0
        self._flags[_F_SLOT_READY + (ch << 1) + 1] = 0
        self._flags[_F_UNDERRUN + ch] = 0
        self._flags[_F_TONE_MODE + ch] = _TONE_NONE
        was_ov_running = (self._flags[_F_OV_TONE + ch] != _TONE_NONE)
        self._flags[_F_OV_TONE + ch] = _TONE_NONE
        self._flags[_F_OV_OWNED + ch] = 0
        self._ctrl[_C_OV_BASE + (ch << 2) + 3] = 0
        was_ov_pcm = (self._flags[_F_OV_PCM + ch] != 0)
        self._flags[_F_OV_PCM + ch] = 0
        self._flags[_F_OV_PCM_EOF + ch] = 0
        self._flags[_F_OV_PCM_RSLOT + ch] = 0
        self._flags[_F_OV_PCM_READY + (ch << 1)] = 0
        self._flags[_F_OV_PCM_READY + (ch << 1) + 1] = 0
        self._ctrl[_C_OV_PCM_IDX + ch] = 0
        self._close_ov_stream(ch)
        self._flags[_F_STATE + ch] = _ST_IDLE
        if self._ch_ov_tone[ch] is not None:
            self._notify_ov_tone_end(ch, "cancelled" if was_ov_running else "completed")
        if self._ch_ov_digits[ch] is not None:
            self._notify_ov_digits_end(ch, "cancelled" if was_ov_pcm else "completed")

    def _active_count(self):
        cnt = 0
        for ch in range(AUDIO_MAX_CH):
            if self._flags[_F_STATE + ch] != _ST_IDLE:
                cnt += 1
        return cnt

    def _start_request(self, req):
        """新規リクエストを該当チャンネルで開始する (Core 0専用)"""
        line = req["line"]
        ch = self._ch_index(line)

        try:
            self._init_ch_stream(ch, req)
            written, is_eof = self._fill_ch_slot(ch, 0)

            if written <= 0:
                self._close_ch_stream(ch)
                self.completed_lines.add(line.line_id)
                return

            self._setup_pwm_channel(ch, line, param6=1)

            slot0 = ch << 1
            self._ctrl[_C_SLOT_LEN + slot0] = written
            self._ctrl[_C_SLOT_LEN + slot0 + 1] = 0

            self._ch_line[ch] = line
            self._ch_cancelled[ch] = False
            self._ch_write_slot[ch] = 1

            # 書き込み順序重要: slot_ready -> stream_eof -> tone_mode -> ST_RAMP_UP
            self._flags[_F_CANCEL + ch] = 0
            self._flags[_F_READ_SLOT + ch] = 0
            self._flags[_F_UNDERRUN + ch] = 0
            self._flags[_F_SLOT_READY + slot0] = 1
            self._flags[_F_SLOT_READY + slot0 + 1] = 0
            self._flags[_F_EOF + ch] = 1 if is_eof else 0
            self._flags[_F_OV_OWNED + ch] = 0
            self._flags[_F_TONE_MODE + ch] = _TONE_NONE
            self._flags[_F_STATE + ch] = _ST_RAMP_UP

            if self._ch_is_duplex[ch] and not is_eof:
                self._start_adc(ch, _ADC_MODE_DUPLEX, self._adc_gain_q4[ch])

            if is_eof:
                self._close_ch_stream(ch)
        except Exception as e:
            print(f"[AUDIO] WAV load error on Line-{line.line_id}: {e}")
            self._close_ch_stream(ch)
            line.playing_vext = None
            line.playing_source = None
            line.tone_pwm.duty_u16(0)
            self.completed_lines.add(line.line_id)

    def service(self):
        """
        Core 0 メインループから高頻度に呼び出す。
        1. Core 1 で完了したチャンネルの PWM 復帰・完了通知を行う。
        2. 再生中チャンネルの空きスロットをラウンドロビンで最大1スロット補充する。
        3. 同時再生数に空きがあれば保留キューから最大1件を開始する。
        """
        # --- (0) オーバーライドトーン / TCID の自動停止検知と先読み補充 ---
        for ch in range(AUDIO_MAX_CH):
            if self._ch_ov_tone[ch] is not None and self._flags[_F_OV_TONE + ch] == _TONE_NONE:
                self._notify_ov_tone_end(ch, "completed")
            if self._ch_ov_digits[ch] is not None and self._flags[_F_OV_PCM + ch] == 0:
                self._close_ov_stream(ch)
                self._notify_ov_digits_end(ch, "completed")
            elif self._flags[_F_OV_PCM + ch] != 0 and not self._ov_stream_done[ch]:
                wslot = self._ov_write_slot[ch]
                oslot_i = (ch << 1) + wslot
                if self._flags[_F_OV_PCM_READY + oslot_i] == 0:
                    try:
                        written, is_eof = self._fill_ov_slot(ch, wslot)
                        if self._flags[_F_OV_PCM + ch] == 0:
                            self._close_ov_stream(ch)
                        else:
                            if written > 0:
                                self._ctrl[_C_OV_PCM_SLOT_LEN + oslot_i] = written
                                self._flags[_F_OV_PCM_READY + oslot_i] = 1
                                self._ov_write_slot[ch] = wslot ^ 1
                            if is_eof:
                                self._flags[_F_OV_PCM_EOF + ch] = 1
                                self._close_ov_stream(ch)
                    except Exception as e:
                        print(f"[AUDIO] Override TCID read error on ch{ch + 1}: {e}")
                        self._flags[_F_OV_PCM_EOF + ch] = 1
                        self._close_ov_stream(ch)

        # --- (A) 完了済みチャンネルの後始末 ---
        for ch in range(AUDIO_MAX_CH):
            if self._flags[_F_STATE + ch] == _ST_FINISHED:
                self._finalize_channel(ch, notify_completed=True)

        # --- (B) 再生中ストリームの先読み補充 (1回あたり最大1ch・1スロット) ---
        for offset in range(AUDIO_MAX_CH):
            ch = (self._rr_cursor + offset) & 3
            st = self._flags[_F_STATE + ch]
            if st not in (_ST_RAMP_UP, _ST_PLAY):
                continue
            if self._ch_stream_done[ch] or self._flags[_F_CANCEL + ch] != 0:
                continue

            wslot = self._ch_write_slot[ch]
            slot_i = (ch << 1) + wslot
            if self._flags[_F_SLOT_READY + slot_i] != 0:
                continue

            # 空きスロットを補充
            try:
                written, is_eof = self._fill_ch_slot(ch, wslot)
                if self._flags[_F_CANCEL + ch] != 0:
                    self._close_ch_stream(ch)
                else:
                    if written > 0:
                        self._ctrl[_C_SLOT_LEN + slot_i] = written
                        self._flags[_F_SLOT_READY + slot_i] = 1
                        self._ch_write_slot[ch] = wslot ^ 1
                    if is_eof:
                        self._flags[_F_EOF + ch] = 1
                        self._close_ch_stream(ch)
            except Exception as e:
                line = self._ch_line[ch]
                lid = line.line_id if line else (ch + 1)
                print(f"[AUDIO] Stream read error on Line-{lid}: {e}")
                if line is not None:
                    line.playing_vext = None
                    line.playing_source = None
                self._flags[_F_EOF + ch] = 1
                self._close_ch_stream(ch)

            self._rr_cursor = (ch + 1) & 3
            break

        # --- (C) 新規ジョブの開始 (同時再生上限まで最大1件) ---
        if self.pending_queue and self._active_count() < self.max_concurrent:
            for idx, req in enumerate(self.pending_queue):
                ch = self._ch_index(req["line"])
                if self._flags[_F_STATE + ch] == _ST_IDLE:
                    self.pending_queue.pop(idx)
                    self._start_request(req)
                    break

    def cancel(self, line, wait=True):
        """指定回線の再生予約・再生中ジョブを中断する (Core 0専用)"""
        self.completed_lines.discard(line.line_id)

        if self.pending_queue:
            self.pending_queue = [r for r in self.pending_queue if r["line"] is not line]

        ch = self._ch_index(line)
        self._ctrl[_C_OV_BASE + (ch << 2) + 3] = 0
        was_ov_running = (self._flags[_F_OV_TONE + ch] != _TONE_NONE)
        self._flags[_F_OV_TONE + ch] = _TONE_NONE
        if self._ch_ov_tone[ch] is not None:
            self._notify_ov_tone_end(ch, "cancelled" if was_ov_running else "completed")
        was_ov_pcm = (self._flags[_F_OV_PCM + ch] != 0)
        self._flags[_F_OV_PCM + ch] = 0
        self._flags[_F_OV_PCM_EOF + ch] = 1
        self._close_ov_stream(ch)
        if self._ch_ov_digits[ch] is not None:
            self._notify_ov_digits_end(ch, "cancelled" if was_ov_pcm else "completed")
        st = self._flags[_F_STATE + ch]
        if st == _ST_IDLE:
            self._close_ch_stream(ch)
            return

        self._ch_cancelled[ch] = True
        self._close_ch_stream(ch)

        if st != _ST_FINISHED:
            self._flags[_F_CANCEL + ch] = 1
            self._flags[_F_EOF + ch] = 1

            if wait and self.thread_alive:
                t0 = time.ticks_ms()
                while self._flags[_F_STATE + ch] != _ST_FINISHED:
                    if time.ticks_diff(time.ticks_ms(), t0) >= 200:
                        break
                    time.sleep_ms(1)

        if self._flags[_F_STATE + ch] == _ST_FINISHED or (wait and not self.thread_alive):
            self._finalize_channel(ch, notify_completed=False)

    def pop_completed(self, line):
        """指定回線の音声再生が正常完了していれば True を返してフラグを消去する"""
        if line.line_id in self.completed_lines:
            self.completed_lines.remove(line.line_id)
            return True
        return False

    def is_busy(self):
        if self.pending_queue:
            return True
        for ch in range(AUDIO_MAX_CH):
            if self._flags[_F_STATE + ch] != _ST_IDLE:
                return True
        for ach in range(ADC_MAX_CH):
            if self._flags[_F_ADC_ENABLE + ach] != 0 or self._flags[_F_ADC_RUNNING + ach] != 0:
                return True
        return False

    def is_safe_for_stream_gc(self):
        """単方向STREAM定常再生中のみTrue（WAV再生 / DUPLEX / 信号音 / ADC稼働中はFalse）"""
        if self.pending_queue:
            return False
        for ach in range(ADC_MAX_CH):
            if self._flags[_F_ADC_ENABLE + ach] != 0 or self._flags[_F_ADC_RUNNING + ach] != 0:
                return False
        for ch in range(AUDIO_MAX_CH):
            st = self._flags[_F_STATE + ch]
            if st == _ST_IDLE:
                continue
            if (
                st == _ST_PLAY
                and self._flags[_F_CANCEL + ch] == 0
                and self._flags[_F_UNDERRUN + ch] == 0
                and self._ch_stream_reader[ch] is not None
                and not self._ch_is_duplex[ch]
                and not self._ch_is_synth[ch]
                and self._flags[_F_OV_TONE + ch] == _TONE_NONE
                and self._flags[_F_OV_PCM + ch] == 0
            ):
                continue
            return False
        return True

    def _worker_loop(self):
        sleep_ms = time.sleep_ms
        viper_loop = _audio_viper_loop
        flags = self._flags
        ctrl = self._ctrl
        pcm = self._pcm
        tables = self._tables

        self.thread_alive = True
        try:
            while self.running:
                any_active = False
                for ch in range(AUDIO_MAX_CH):
                    st = flags[_F_STATE + ch]
                    if st == _ST_RAMP_UP or st == _ST_PLAY or st == _ST_TONE or st == _ST_RAMP_DOWN:
                        any_active = True
                        break
                if not any_active:
                    for ach in range(ADC_MAX_CH):
                        if flags[_F_ADC_ENABLE + ach] != 0:
                            any_active = True
                            break
                if not any_active:
                    sleep_ms(2)
                    continue
                viper_loop(ctrl, flags, pcm, tables)
        finally:
            self.thread_alive = False

    def apply_tuning(self, cfg):
        """tuning 辞書の内容を AudioWorker / DTMF / StreamProvider へ即座に反映する"""
        for ch in range(ADC_MAX_CH):
            s = str(ch + 1)
            self._adc_gain_q4[ch] = max(8, min(64, int(cfg["adc_gain_l" + s] * 16 + 0.5)))
            self._dtmf_gain_q4[ch] = max(8, min(64, int(cfg["dtmf_gain_l" + s] * 16 + 0.5)))
            gate_th = float(cfg["adc_gate_l" + s])
            open_sad = int(gate_th * ADC_PKT_SIZE + 0.5) if gate_th > 0.0 else 0
            self._gate_open_sad[ch] = open_sad
            self._gate_close_sad[ch] = (open_sad * 3) >> 2  # ヒステリシス (75%)
            mode = self._ch_adc_mode[ch]
            if mode == _ADC_MODE_DUPLEX:
                self._ctrl[_C_ADC_GAIN + ch] = self._adc_gain_q4[ch]
            elif mode == _ADC_MODE_DTMF:
                self._ctrl[_C_ADC_GAIN + ch] = self._dtmf_gain_q4[ch]

        hold_ms = int(cfg["adc_gate_hold_ms"])
        self._gate_hold_pkts = (hold_ms + 31) // 32 if hold_ms > 0 else 0

        # 400Hz 正弦波テーブル再構築 (LUT構築済みなら即座に書き換え)
        for ch in range(AUDIO_MAX_CH):
            amp = int(cfg[_DIAL_TONE_KEYS[ch]])
            pcm_ch = tuple(
                int(round(CENTER + amp * math.sin(2.0 * math.pi * i / _SINE400_LEN)))
                for i in range(_SINE400_LEN)
            )
            self._sine400_pcm[ch] = pcm_ch
            if self._lut_top > 0:
                tables = self._tables
                base = _T_SINE400_OFF + ch * _SINE400_LEN
                for i in range(_SINE400_LEN):
                    tables[base + i] = tables[pcm_ch[i]]

        # 回線別 PWM 音声再生 LUT 再構築 (LUT構築済みなら即座に書き換え)
        for ch in range(AUDIO_MAX_CH):
            self._pcm_gain[ch] = float(cfg[_AUDIO_GAIN_KEYS[ch]])
            self._rebuild_pcm_lut(ch)

        # DTMF デコーダパラメータ反映
        for ch, dec in enumerate(self._dtmf_decoders):
            dec.min_power = int(cfg["dtmf_min_power"])
            dec.peak_ratio = int(cfg["dtmf_peak_ratio"])
            dec.twist_ratio = int(cfg[_DTMF_TWIST_KEYS[ch]])
            dec.hit_frames = int(cfg["dtmf_hit_frames"])
            dec.release_frames = int(cfg["dtmf_release_frames"])

        # DUPLEX 下りバッファ設定を web_ui (_UdpStreamManager) へ反映
        if self.stream_provider is not None and hasattr(self.stream_provider, "apply_duplex_tuning"):
            self.stream_provider.apply_duplex_tuning(
                int(cfg["duplex_preroll_ms"]),
                int(cfg["duplex_target_ms"])
            )

    def set_dtmf_debug(self, enabled):
        flag = bool(enabled)
        for dec in self._dtmf_decoders:
            dec.debug = flag
        return flag

    @property
    def dtmf_debug(self):
        return self._dtmf_decoders[0].debug

    def reset_diag(self, ch=None):
        """ADC 診断ピーク・クリップカウンタをリセットする (ch=None で全ch)"""
        targets = range(ADC_MAX_CH) if ch is None else (ch,)
        for i in targets:
            self._adc_diag_pkts[i] = 0
            self._adc_diag_avg10[i] = 1280
            self._adc_diag_mad10[i] = 0
            self._adc_diag_cmin[i] = 128
            self._adc_diag_cmax[i] = 128
            self._adc_diag_pmin[i] = 255
            self._adc_diag_pmax[i] = 0
            self._adc_diag_clips[i] = 0

    def get_diag(self):
        """コンソール diag コマンド用の診断スナップショットを返す"""
        mode_names = ("IDLE", "DUPLEX", "DTMF")
        rows = []
        for ch in range(ADC_MAX_CH):
            cur_mode = self._ch_adc_mode[ch]
            last_mode = self._adc_diag_mode[ch]
            gain_q4 = self._ctrl[_C_ADC_GAIN + ch] if cur_mode != _ADC_MODE_OFF else self._adc_gain_q4[ch]
            if self._gate_open_sad[ch] <= 0:
                gate_st = "OFF"
            elif cur_mode != _ADC_MODE_DUPLEX:
                gate_st = "IDLE"
            else:
                gate_st = "OPEN" if self._gate_open[ch] else "MUTE"
            rows.append({
                "line_id": ch + 1,
                "active": cur_mode != _ADC_MODE_OFF,
                "mode": mode_names[cur_mode],
                "last_mode": mode_names[last_mode],
                "gain": gain_q4 / 16.0,
                "pkts": self._adc_diag_pkts[ch],
                "avg": self._adc_diag_avg10[ch] / 10.0,
                "mad": self._adc_diag_mad10[ch] / 10.0,
                "gate": gate_st,
                "cmin": self._adc_diag_cmin[ch],
                "cmax": self._adc_diag_cmax[ch],
                "pmin": self._adc_diag_pmin[ch],
                "pmax": self._adc_diag_pmax[ch],
                "clips": self._adc_diag_clips[ch],
            })
        return rows

    def _start_adc(self, ch, mode, gain_q4):
        if ch < 0 or ch >= ADC_MAX_CH:
            return
        self._stop_adc(ch)
        self.reset_diag(ch)
        self._adc_diag_mode[ch] = mode
        self._ctrl[_C_ADC_GAIN + ch] = gain_q4
        self._ctrl[_C_ADC_DC + ch] = _ADC_DC_UNINIT
        self._gate_open[ch] = False
        self._gate_hold_rem[ch] = 0
        self._ch_adc_mode[ch] = mode
        self._ctrl[_C_ADC_IDX + ch] = 0
        self._flags[_F_ADC_WR + ch] = 0
        self._flags[_F_ADC_RD + ch] = 0
        # 動作モード (1=DUPLEX / 2=DTMF) をそのまま Core 1 へ通知する
        self._flags[_F_ADC_ENABLE + ch] = mode

    def poll_tx(self):
        """Core 1 が充填した ADC バッファを統計集計しつつ UDP送出 または DTMFデコードする"""
        flags = self._flags
        pcm = self._pcm
        base_off = self._ctrl[_C_ADC_BUF_OFF]
        dtmp = self._diag_tmp
        for ch in range(ADC_MAX_CH):
            if flags[_F_ADC_ENABLE + ch] == 0:
                continue
            mode = self._ch_adc_mode[ch]
            rd = flags[_F_ADC_RD + ch]
            wr = flags[_F_ADC_WR + ch]
            processed = 0
            while rd != wr and processed < 4:
                # ゲート適用前の生データで ADC レベル統計を集計 (~8us)
                buf_off = base_off + ((ch * ADC_NUM_SLOTS + rd) * ADC_PKT_SIZE)
                _adc_stats_viper(pcm, buf_off, ADC_PKT_SIZE, dtmp)
                self._adc_diag_pkts[ch] += 1
                self._adc_diag_avg10[ch] = (dtmp[0] * 10) // ADC_PKT_SIZE
                self._adc_diag_mad10[ch] = (dtmp[4] * 10 + (ADC_PKT_SIZE >> 1)) // ADC_PKT_SIZE
                cmin = dtmp[1]
                cmax = dtmp[2]
                self._adc_diag_cmin[ch] = cmin
                self._adc_diag_cmax[ch] = cmax
                if cmin < self._adc_diag_pmin[ch]:
                    self._adc_diag_pmin[ch] = cmin
                if cmax > self._adc_diag_pmax[ch]:
                    self._adc_diag_pmax[ch] = cmax
                self._adc_diag_clips[ch] += dtmp[3]

                mv = self._adc_slot_mvs[ch][rd]
                if mode == _ADC_MODE_DUPLEX:
                    # DUPLEX 専用ノイズゲート (ヒステリシス + ホールド + マイクロフェード)
                    open_sad = self._gate_open_sad[ch]
                    if open_sad > 0:
                        sad = dtmp[4]
                        was_open = self._gate_open[ch]
                        if sad >= open_sad:
                            now_open = True
                            self._gate_hold_rem[ch] = self._gate_hold_pkts
                        elif was_open:
                            if sad >= self._gate_close_sad[ch]:
                                now_open = True
                                self._gate_hold_rem[ch] = self._gate_hold_pkts
                            elif self._gate_hold_rem[ch] > 0:
                                self._gate_hold_rem[ch] -= 1
                                now_open = True
                            else:
                                now_open = False
                        else:
                            now_open = False
                        self._gate_open[ch] = now_open

                        if not was_open and now_open:
                            _apply_noise_gate_viper(pcm, buf_off, ADC_PKT_SIZE, 1)
                        elif was_open and not now_open:
                            _apply_noise_gate_viper(pcm, buf_off, ADC_PKT_SIZE, 2)
                        elif not now_open:
                            _apply_noise_gate_viper(pcm, buf_off, ADC_PKT_SIZE, 3)
                    else:
                        self._gate_open[ch] = True
                        self._gate_hold_rem[ch] = 0

                    reader = self._ch_stream_reader[ch]
                    if reader is not None:
                        reader.send_pcm(mv)
                elif mode == _ADC_MODE_DTMF:
                    self._dtmf_decoders[ch].feed(mv, self._dtmf_queue[ch])
                rd = (rd + 1) & ADC_SLOT_MASK
                flags[_F_ADC_RD + ch] = rd
                processed += 1

    def set_dtmf_rx(self, line, enabled, reset=True):
        """Line 1〜3 の DTMF ダイヤル監視モードを ON/OFF する (Core 0専用)"""
        ch = self._ch_index(line)
        if ch < 0 or ch >= ADC_MAX_CH:
            return
        if enabled:
            if reset:
                self._dtmf_decoders[ch].reset()
                self._dtmf_queue[ch].clear()
            if self._ch_adc_mode[ch] != _ADC_MODE_DTMF:
                self._start_adc(ch, _ADC_MODE_DTMF, self._dtmf_gain_q4[ch])
        else:
            if self._ch_adc_mode[ch] == _ADC_MODE_DTMF:
                self._stop_adc(ch)
            self._dtmf_decoders[ch].reset()
            self._dtmf_queue[ch].clear()

    def start_override_tone(self, line, tone_mode, duration_ms=0, tone_name="dt"):
        """現在の再生/通話を維持したままトーンを差し込み出力する (Core 0専用)"""
        ch = self._ch_index(line)
        ov_base = _C_OV_BASE + (ch << 2)
        rem_samples = int(duration_ms) * 8 if duration_ms > 0 else 0

        # カウントダウン停止のうえ、既に鳴動中のオーバーライドトーンがあれば終了通知
        self._ctrl[ov_base + 3] = 0
        if self._ch_ov_tone[ch] is not None:
            was_running = (self._flags[_F_OV_TONE + ch] != _TONE_NONE)
            self._flags[_F_OV_TONE + ch] = _TONE_NONE
            self._notify_ov_tone_end(ch, "replaced" if was_running else "completed")

        if self._ch_ov_digits[ch] is not None:
            was_pcm = (self._flags[_F_OV_PCM + ch] != 0)
            self._flags[_F_OV_PCM + ch] = 0
            self._flags[_F_OV_PCM_EOF + ch] = 1
            self._close_ov_stream(ch)
            self._notify_ov_digits_end(ch, "replaced" if was_pcm else "completed")

        # 終了直前なら完了を待ってクリーンに開始する
        if self._flags[_F_STATE + ch] == _ST_RAMP_DOWN and self.thread_alive:
            t0 = time.ticks_ms()
            while self._flags[_F_STATE + ch] == _ST_RAMP_DOWN:
                if time.ticks_diff(time.ticks_ms(), t0) >= 100:
                    break
                time.sleep_ms(1)
        if self._flags[_F_STATE + ch] == _ST_FINISHED:
            self._finalize_channel(ch, notify_completed=True)

        self._ctrl[ov_base + 0] = 0
        self._ctrl[ov_base + 1] = 0
        self._ctrl[ov_base + 2] = 0
        self._ch_ov_tone[ch] = tone_name
        self._ch_ov_line[ch] = line

        st = self._flags[_F_STATE + ch]
        if st == _ST_IDLE:
            self._setup_pwm_channel(ch, line, param6=0)
            self._ch_line[ch] = line
            self._ch_cancelled[ch] = False
            self._flags[_F_CANCEL + ch] = 0
            self._flags[_F_EOF + ch] = 0
            self._flags[_F_TONE_MODE + ch] = _TONE_NONE
            self._flags[_F_OV_OWNED + ch] = 1
            self._flags[_F_OV_TONE + ch] = tone_mode
            self._ctrl[ov_base + 3] = rem_samples
            self._flags[_F_STATE + ch] = _ST_RAMP_UP
        else:
            self._flags[_F_OV_TONE + ch] = tone_mode
            self._ctrl[ov_base + 3] = rem_samples

    def stop_override_tone(self, line):
        """オーバーライドトーンを停止し、元の再生または無音へ戻す (Core 0専用)"""
        ch = self._ch_index(line)
        self._ctrl[_C_OV_BASE + (ch << 2) + 3] = 0
        was_running = (self._flags[_F_OV_TONE + ch] != _TONE_NONE)
        self._flags[_F_OV_TONE + ch] = _TONE_NONE
        if self._ch_ov_tone[ch] is not None:
            self._notify_ov_tone_end(ch, "stopped" if was_running else "completed")

    def _notify_ov_digits_end(self, ch, reason):
        """オーバーライド TCID 終了をクリアしてコールバックへ通知する (Core 0専用)"""
        digits = self._ch_ov_digits[ch]
        line = self._ch_ov_digits_line[ch]
        self._ch_ov_digits[ch] = None
        self._ch_ov_digits_line[ch] = None
        if digits is not None and line is not None and self.on_tcid_end is not None:
            try:
                self.on_tcid_end(line, digits, reason)
            except Exception as e:
                print(f"[AUDIO] tcid_end callback error: {e}")

    def _close_ov_stream(self, ch):
        """オーバーライド TCID 用のリーダー・ファイルハンドルを解放する"""
        reader = self._ov_reader[ch]
        if reader is not None:
            try:
                reader.close()
            except Exception:
                pass
            self._ov_reader[ch] = None
        f = self._ov_file[ch]
        if f is not None:
            try:
                f.close()
            except OSError:
                pass
            self._ov_file[ch] = None
        self._ov_mem_mv[ch] = None
        self._ov_items[ch] = None
        self._ov_item_idx[ch] = 0
        self._ov_seg_len[ch] = 0
        self._ov_seg_pos[ch] = 0
        self._ov_fade_len[ch] = 0
        self._ov_gap_rem[ch] = 0
        self._ov_stream_done[ch] = True

    def _init_ov_digits(self, ch, digits_str):
        """オーバーライド TCID 用の数字ストリームを初期化する"""
        self._close_ov_stream(ch)
        if self.digit_synth is not None:
            self._ov_reader[ch] = self.digit_synth.open_digits(digits_str)
            self._ov_items[ch] = None
        else:
            items = []
            cache = self._digit_cache
            for d in digits_str:
                cached = cache.get(d)
                items.append(cached if cached is not None else ("digit" + d + ".wav"))
            self._ov_items[ch] = items
        self._ov_item_idx[ch] = 0
        self._ov_write_slot[ch] = 0
        self._ov_stream_done[ch] = False

    def _fill_ov_slot(self, ch, slot_idx):
        """オーバーライド TCID の指定スロット (512B) へ PCM を充填する"""
        mv = self._ov_slot_mvs[ch][slot_idx]
        reader = self._ov_reader[ch]
        if reader is not None:
            return reader.read_pcm(mv)

        cap = OV_PCM_SLOT_SIZE
        written = 0
        while written < cap:
            gap_rem = self._ov_gap_rem[ch]
            if gap_rem > 0:
                take = cap - written
                if take > gap_rem:
                    take = gap_rem
                if take > len(self._silence_mv):
                    take = len(self._silence_mv)
                mv[written : written + take] = self._silence_mv[:take]
                written += take
                self._ov_gap_rem[ch] = gap_rem - take
                continue

            if self._ov_file[ch] is None and self._ov_mem_mv[ch] is None:
                items = self._ov_items[ch]
                idx = self._ov_item_idx[ch]
                if not items or idx >= len(items):
                    break
                item = items[idx]
                self._ov_item_idx[ch] = idx + 1

                if isinstance(item, str):
                    f = open(item, "rb")
                    try:
                        seg_len = _find_wav_data_chunk(f)
                    except Exception:
                        f.close()
                        raise
                    if seg_len <= 0:
                        f.close()
                        self._ov_gap_rem[ch] = GAP_SAMPLES
                        continue
                    self._ov_file[ch] = f
                    self._ov_seg_len[ch] = seg_len
                    self._ov_seg_pos[ch] = 0
                    self._ov_fade_len[ch] = min(FADE_SAMPLES, seg_len // 2)
                else:
                    seg_len = len(item)
                    if seg_len <= 0:
                        self._ov_gap_rem[ch] = GAP_SAMPLES
                        continue
                    self._ov_mem_mv[ch] = item
                    self._ov_seg_len[ch] = seg_len
                    self._ov_seg_pos[ch] = 0
                    self._ov_fade_len[ch] = 0

            seg_pos = self._ov_seg_pos[ch]
            seg_len = self._ov_seg_len[ch]
            rem = seg_len - seg_pos
            to_read = cap - written
            if to_read > rem:
                to_read = rem

            mem_src = self._ov_mem_mv[ch]
            if mem_src is not None:
                mv[written : written + to_read] = mem_src[seg_pos : seg_pos + to_read]
                n = to_read
            else:
                n = self._ov_file[ch].readinto(mv[written : written + to_read])
                if not n:
                    raise ValueError("Unexpected EOF")
                _apply_segment_fade(mv, written, n, seg_pos, seg_len, self._ov_fade_len[ch])

            seg_pos += n
            self._ov_seg_pos[ch] = seg_pos
            written += n

            if seg_pos >= seg_len:
                if self._ov_file[ch] is not None:
                    self._ov_file[ch].close()
                    self._ov_file[ch] = None
                self._ov_mem_mv[ch] = None
                self._ov_gap_rem[ch] = GAP_SAMPLES

        items = self._ov_items[ch]
        is_eof = (
            self._ov_file[ch] is None
            and self._ov_mem_mv[ch] is None
            and self._ov_gap_rem[ch] == 0
            and (not items or self._ov_item_idx[ch] >= len(items))
        )
        return written, is_eof

    def _wait_ramp_down_if_needed(self, ch):
        """フェードアウト直前なら完了を待ってクリーンな状態にする"""
        if self._flags[_F_STATE + ch] == _ST_RAMP_DOWN and self.thread_alive:
            t0 = time.ticks_ms()
            while self._flags[_F_STATE + ch] == _ST_RAMP_DOWN:
                if time.ticks_diff(time.ticks_ms(), t0) >= 100:
                    break
                time.sleep_ms(1)
        if self._flags[_F_STATE + ch] == _ST_FINISHED:
            self._finalize_channel(ch, notify_completed=True)

    def start_override_digits(self, line, digits):
        """現在の再生/通話を維持したまま数字列を差し込み読み上げする (Core 0専用)"""
        digits_str = str(digits)[:MAXDIGITS]
        if not digits_str:
            return False

        ch = self._ch_index(line)

        # 既存のオーバーライドトーン・オーバーライド TCID があれば排他停止
        ov_base = _C_OV_BASE + (ch << 2)
        self._ctrl[ov_base + 3] = 0
        if self._ch_ov_tone[ch] is not None:
            was_tone = (self._flags[_F_OV_TONE + ch] != _TONE_NONE)
            self._flags[_F_OV_TONE + ch] = _TONE_NONE
            self._notify_ov_tone_end(ch, "replaced" if was_tone else "completed")
        if self._ch_ov_digits[ch] is not None:
            was_pcm = (self._flags[_F_OV_PCM + ch] != 0)
            self._flags[_F_OV_PCM + ch] = 0
            self._flags[_F_OV_PCM_EOF + ch] = 1
            self._close_ov_stream(ch)
            self._notify_ov_digits_end(ch, "replaced" if was_pcm else "completed")

        self._wait_ramp_down_if_needed(ch)

        try:
            self._init_ov_digits(ch, digits_str)
            written, is_eof = self._fill_ov_slot(ch, 0)
        except Exception as e:
            print(f"[AUDIO] Override TCID init error on Line-{line.line_id}: {e}")
            self._close_ov_stream(ch)
            return False

        if written <= 0:
            self._close_ov_stream(ch)
            return False

        # スロット充填中に元音声が終わった場合に備えて再確認
        self._wait_ramp_down_if_needed(ch)

        slot0 = ch << 1
        self._ctrl[_C_OV_PCM_IDX + ch] = 0
        self._ctrl[_C_OV_PCM_SLOT_LEN + slot0] = written
        self._ctrl[_C_OV_PCM_SLOT_LEN + slot0 + 1] = 0
        self._flags[_F_OV_PCM_RSLOT + ch] = 0
        self._flags[_F_OV_PCM_READY + slot0] = 1
        self._flags[_F_OV_PCM_READY + slot0 + 1] = 0
        self._flags[_F_OV_PCM_EOF + ch] = 1 if is_eof else 0
        self._ov_write_slot[ch] = 1
        if is_eof:
            self._close_ov_stream(ch)

        self._ch_ov_digits[ch] = digits_str
        self._ch_ov_digits_line[ch] = line

        st = self._flags[_F_STATE + ch]
        if st == _ST_IDLE:
            self._setup_pwm_channel(ch, line, param6=0)
            self._ch_line[ch] = line
            self._ch_cancelled[ch] = False
            self._flags[_F_CANCEL + ch] = 0
            self._flags[_F_EOF + ch] = 0
            self._flags[_F_TONE_MODE + ch] = _TONE_NONE
            self._flags[_F_OV_OWNED + ch] = 1
            self._flags[_F_OV_PCM + ch] = 1
            self._flags[_F_STATE + ch] = _ST_RAMP_UP
        else:
            self._flags[_F_OV_PCM + ch] = 1
        return True

    def stop_override_digits(self, line):
        """オーバーライド TCID を停止し、元の再生または無音へ戻す (Core 0専用)"""
        ch = self._ch_index(line)
        was_running = (self._flags[_F_OV_PCM + ch] != 0)
        self._flags[_F_OV_PCM + ch] = 0
        self._flags[_F_OV_PCM_EOF + ch] = 1
        self._close_ov_stream(ch)
        if self._ch_ov_digits[ch] is not None:
            self._notify_ov_digits_end(ch, "stopped" if was_running else "completed")

# グローバル音声ワーカーインスタンス (max_concurrent=で同時再生可能数を指定)
audio_worker = AudioWorker(chunk_size=AUDIO_CHUNK_SIZE, max_concurrent=4)

# --- 回線 (Line) クラス ---
class Line:
    # 状態定数 (後方互換のためクラス属性としても公開)
    STATE_IDLE      = _LINE_STATE_IDLE      # 待機中（オンフック）
    STATE_DIAL_TONE = _LINE_STATE_DIAL_TONE # 発信音(ダイヤルトーン)
    STATE_DIALING   = _LINE_STATE_DIALING   # ダイヤル中
    STATE_CALLING   = _LINE_STATE_CALLING   # 呼出中（リングバックトーン）
    STATE_RINGING   = _LINE_STATE_RINGING   # 着信中（着信先でベル鳴動）
    STATE_CONNECTED = _LINE_STATE_CONNECTED # 通話中
    STATE_BUSY      = _LINE_STATE_BUSY      # 話中（ビジートーン）
    STATE_TCID      = _LINE_STATE_TCID      # 発信者番号音声読み上げ中 (Talking CID)
    STATE_PLAYING   = _LINE_STATE_PLAYING   # 仮想内線（トーキー）音声再生中
    STATE_ROUTING   = _LINE_STATE_ROUTING   # 外部ルーティング応答待ち (管理I/F)

    _STATE_NAMES = (
        "IDLE", "DIAL_TONE", "DIALING", "CALLING",
        "RINGING", "CONNECTED", "BUSY", "TCID", "PLAYING", "ROUTING",
    )

    def __init__(self, line_id, extension, shk_pin, rm_pin, fr_pin, tone_pin, hotline=None, tcid=False):
        self.line_id = line_id          # ハードウェア制御用ID (1〜4):物理回線番号
        self.extension = str(extension) # 内線番号 (文字列として保持)
        self.hotline = str(hotline) if hotline else None  # ホットライン先番号
        self.tcid = bool(tcid)          # Talking CID 有効フラグ
        self.tone_pin = tone_pin

        # SHK入力ピンのディスチャージにプルダウン必要
        self.shk = Pin(shk_pin, Pin.IN, Pin.PULL_DOWN)
        self.rm = Pin(rm_pin, Pin.OUT, value=0)
        self.fr = Pin(fr_pin, Pin.OUT, value=0)

        # PWMのキャリア周波数を設定しトーン停止
        self.tone_pwm = PWM(Pin(tone_pin))
        self.tone_pwm.freq(CARRIER)
        self.tone_pwm.duty_u16(0)

        self.state = self.STATE_IDLE
        self.connected_to = None # 通話相手のLineオブジェクト

        # ダイヤルパルス検出用ハードウェア割り込み（10PPS/20PPS両対応）
        self._irq_pulses = 0
        self._irq_in_break = False
        now = time.ticks_ms()
        self._irq_break_start_ms = now
        self._irq_make_start_ms = time.ticks_add(now, -100)
        self._irq_last_pulse_ms = time.ticks_add(now, -100)
        self._shk_irq_cb = self._on_shk_edge
        self.shk.irq(
            trigger=Pin.IRQ_FALLING | Pin.IRQ_RISING,
            handler=self._shk_irq_cb,
            hard=True
        )

        # 状態監視・デバウンス・ダイヤル用カウンタ（すべて25ms tick単位）
        self.last_shk = self.shk.value()
        self.raw_shk = self.last_shk
        self.is_offhook = (self.last_shk == 1)
        self.edge_ticks = 0
        self.pulse_count = 0
        self.dialed_number = ""        # ダイヤルされた文字列をバッファ
        self.dial_ticks = 0            # 最後に桁を確定してからの経過tick数

        # ケイデンス・TCID待機制御用カウンタ（25ms tick単位）
        self.cadence_tick = 0
        self.tcid_ticks = 0
        self.tcid_started = False

        self.playing_vext = None
        self.playing_source = None
        self.playing_loop = False
        self.pending_action = None      # システム発呼時の応答後アクション
        self.ring_timeout_ticks = 0     # システム着信タイムアウト残tick数
        self.route_timeout_ticks = 0    # 外部ルーティング応答待ち残tick数
        self.route_id = None            # 外部ルーティング識別ID
        self.route_number = ""          # 外部ルーティング対象ダイヤル番号
        self._pbx = None



    def _on_shk_edge(self, pin):
        if not self.is_offhook or (self.state != _LINE_STATE_DIAL_TONE and self.state != _LINE_STATE_DIALING):
            self._irq_in_break = False
            return

        now = time.ticks_ms()
        val = pin.value()

        if val == 0:
            # 立ち下がり（ブレーク開始）
            # 直前のメーク復帰から一定時間経っている場合のみ受け付け、メーク時バウンスを無視する
            if not self._irq_in_break:
                if time.ticks_diff(now, self._irq_make_start_ms) >= PULSE_MIN_MAKE_MS:
                    self._irq_in_break = True
                    self._irq_break_start_ms = now
        else:
            # 立ち上がり（メーク復帰）
            if self._irq_in_break:
                break_ms = time.ticks_diff(now, self._irq_break_start_ms)
                self._irq_in_break = False
                if break_ms >= PULSE_MIN_BREAK_MS:
                    self._irq_make_start_ms = now
                    if break_ms <= PULSE_MAX_BREAK_MS:
                        if time.ticks_diff(now, self._irq_last_pulse_ms) >= PULSE_MIN_PERIOD_MS:
                            self._irq_pulses += 1
                            self._irq_last_pulse_ms = now

    def set_state(self, new_state):
        if self.state == new_state:
            return
        old_state = self.state
        self.state = new_state
        print(f"-[Line-{self.line_id}({self.extension})] STATE -> {self._state_name(new_state)}")
        self.stop_all_tones_and_rings()

        if new_state == self.STATE_DIAL_TONE:
            audio_worker.start_tone(self, _TONE_DIAL)
            audio_worker.set_dtmf_rx(self, True, reset=True)
        elif new_state == self.STATE_DIALING:
            audio_worker.set_dtmf_rx(self, True, reset=(old_state != self.STATE_DIAL_TONE))
        elif new_state == self.STATE_CALLING:
            audio_worker.set_dtmf_rx(self, False)
            audio_worker.start_tone(self, _TONE_RBT)
        elif new_state == self.STATE_BUSY:
            audio_worker.set_dtmf_rx(self, False)
            audio_worker.start_tone(self, _TONE_BUSY)
        else:
            audio_worker.set_dtmf_rx(self, False)

        if self._pbx is not None:
            self._pbx._emit_event("line_state", {
                "line_id": self.line_id,
                "ext": self.extension,
                "prev_state": self._state_name(old_state),
                "state": self._state_name(new_state),
                "offhook": self.is_offhook
            })

    def _state_name(self, state):
        return self._STATE_NAMES[state]

    def stop_all_tones_and_rings(self):
        # Core 1がこの回線で音声再生中なら先に安全停止させてPWM競合を防ぐ
        audio_worker.cancel(self, wait=True)
        self.cadence_tick = 0
        self.tone_pwm.duty_u16(0)
        self.rm.value(0)
        self.fr.value(0)
        self.tcid_started = False
        self.tcid_ticks = 0
        self.playing_vext = None
        self.playing_source = None
        self.playing_loop = False
        self.ring_timeout_ticks = 0
        self.pending_action = None
        self.route_timeout_ticks = 0
        self.route_id = None
        self.route_number = ""

    def _update_cadence(self):
        if self.state != self.STATE_RINGING:
            return
        t = self.cadence_tick
        # 着信ベル: 1秒ON(40tick) / 2秒OFF(80tick), 20Hz駆動(1tickごとにFR反転)
        if t < CADENCE_ON_TICKS:
            self.rm.value(1)
            self.fr.value(t & 1)
        else:
            self.rm.value(0)
            self.fr.value(0)
        self.cadence_tick = (t + 1) % CADENCE_CYCLE_TICKS

    def update(self, pbx):
        # 25ms固定周期で呼ばれる更新処理 (Core 0で常時ノンブロッキング実行)
        self._update_cadence()

        # 割り込みで計測したパルスを安全に取り込む
        irq_state = disable_irq()
        n_pulses = self._irq_pulses
        self._irq_pulses = 0
        enable_irq(irq_state)

        if n_pulses > 0 and self.is_offhook and self.state in (self.STATE_DIAL_TONE, self.STATE_DIALING):
            self.pulse_count += n_pulses
            self.edge_ticks = 0
            self.set_state(self.STATE_DIALING)

        # DTMF (プッシュホン) 入力の取り込み (Line 1〜3)
        if self.is_offhook and self.state in (self.STATE_DIAL_TONE, self.STATE_DIALING):
            dtmf_keys = audio_worker.pop_dtmf_digits(self)
            if dtmf_keys and self.pulse_count == 0 and self.last_shk == 1:
                for key in dtmf_keys:
                    if key.isdigit():
                        self.set_state(self.STATE_DIALING)
                        self.dialed_number += key
                        self.dial_ticks = 0
                        print(f"-[Line-{self.line_id}({self.extension})] DTMF digit: {key} (Buffer: {self.dialed_number})")
                    elif key == "#":
                        # '#' でタイムアウトを待たずに即時発信
                        if self.dialed_number:
                            number = self.dialed_number
                            self.dialed_number = ""
                            self.dial_ticks = 0
                            print(f"-[Line-{self.line_id}({self.extension})] DTMF '#' -> immediate dial '{number}'")
                            pbx.handle_dial(self, number)
                            return
                    elif key == "*":
                        # '*' で入力クリアしてダイヤルトーンへ戻す
                        if self.dialed_number:
                            self.dialed_number = ""
                            self.dial_ticks = 0
                            print(f"-[Line-{self.line_id}({self.extension})] DTMF '*' -> buffer cleared")
                            self.set_state(self.STATE_DIAL_TONE)
                            break

        # SHKの25ms・2回連続一致デバウンスとオフフック検出
        current_shk = self.shk.value()
        if current_shk != self.raw_shk:
            self.raw_shk = current_shk
        elif current_shk != self.last_shk:
            self.edge_ticks = 0
            if current_shk == 1 and not self.is_offhook:
                irq_state = disable_irq()
                now_ms = time.ticks_ms()
                self._irq_pulses = 0
                self._irq_in_break = False
                self._irq_make_start_ms = time.ticks_add(now_ms, -100)
                self._irq_last_pulse_ms = time.ticks_add(now_ms, -100)
                self.is_offhook = True
                enable_irq(irq_state)
                pbx.handle_offhook(self)
            self.last_shk = current_shk

        # システム着信の無応答タイムアウト監視
        if self.state == self.STATE_RINGING and self.ring_timeout_ticks > 0:
            self.ring_timeout_ticks -= 1
            if self.ring_timeout_ticks == 0:
                pbx.handle_ring_timeout(self)
                return

        # ダイヤル・オンフック・TCID・トーキー進行判定（デバウンス済みの last_shk を使用）
        if self.is_offhook:
            # 1桁のパルス終了判定 (300ms = 12 ticks)
            if self.last_shk == 1 and self.pulse_count > 0:
                self.edge_ticks += 1
                if self.edge_ticks >= DIGIT_END_TICKS:
                    digit = "0" if self.pulse_count == 10 else str(self.pulse_count)
                    self.dialed_number += digit
                    self.pulse_count = 0
                    self.edge_ticks = 0
                    self.dial_ticks = 0
                    print(f"-[Line-{self.line_id}({self.extension})] Dialed digit: {digit} (Buffer: {self.dialed_number})")

            # オンフック判定 (500ms = 20 ticks)
            elif self.last_shk == 0:
                self.edge_ticks += 1
                if self.edge_ticks >= ONHOOK_TICKS:
                    self.is_offhook = False
                    self.pulse_count = 0
                    self.edge_ticks = 0
                    self.dial_ticks = 0
                    self.dialed_number = ""
                    pbx.handle_onhook(self)
                    return

            # ダイヤル完了判定 (3.5秒 = 140 ticks)
            if self.state == self.STATE_DIALING and self.last_shk == 1 and self.dialed_number and self.pulse_count == 0:
                self.dial_ticks += 1
                if self.dial_ticks >= DIAL_TIMEOUT_TICKS:
                    number = self.dialed_number
                    self.dialed_number = ""
                    self.dial_ticks = 0
                    pbx.handle_dial(self, number)

            # 外部ルーティング応答待ちタイムアウト監視 (3.0秒 = 120 ticks)
            if self.state == self.STATE_ROUTING and self.route_timeout_ticks > 0:
                self.route_timeout_ticks -= 1
                if self.route_timeout_ticks == 0:
                    pbx.handle_dial_route_timeout(self)

            # TCIDバックグラウンド再生の開始・完了監視 (待機1.0秒 = 40 ticks)
            if self.state == self.STATE_TCID:
                if not self.tcid_started:
                    self.tcid_ticks += 1
                    if self.tcid_ticks >= TCID_DELAY_TICKS:
                        self.tcid_started = True
                        pbx.start_tcid(self)
                elif audio_worker.pop_completed(self):
                    pbx.complete_tcid(self)

            # 仮想内線（トーキー）バックグラウンド再生の完了監視
            if self.state == self.STATE_PLAYING:
                if audio_worker.pop_completed(self):
                    pbx.complete_virtual_ext(self)

# --- PBX コントローラー クラス ---
class PBX:
    def __init__(self, lines, virtual_exts=None, tuning=None):
        self.line_list = sorted(lines, key=lambda l: l.line_id) # type:ignore
        self.lines = {line.extension: line for line in lines}
        self.virtual_exts = {}
        self.tuning = tuning if isinstance(tuning, dict) else DEFAULT_TUNING.copy()
        self.event_sink = None
        self.can_route_dial_cb = None
        self._route_seq = 0
        self.module_versions = {"main": VERSION}
        self.last_gc_ms = time.ticks_ms()
        audio_worker.on_tone_end = self._on_override_tone_end
        audio_worker.on_tcid_end = self._on_override_tcid_end

        for line in self.line_list:
            line._pbx = self

        # 物理内線と重複しない仮想内線のみ登録
        if virtual_exts:
            for ext, cfg in virtual_exts.items():
                if ext in self.lines:
                    print(f"[CONFIG] WARN: Virtual Ext '{ext}' conflicts with physical Line-{self.lines[ext].line_id}. Skipped.")
                else:
                    self.virtual_exts[ext] = cfg

    def _get_line_by_id(self, line_id):
        for line in self.line_list:
            if line.line_id == line_id:
                return line
        return None

    def _clamp_timeout(self, timeout, default):
        try:
            t_sec = int(timeout)
        except (TypeError, ValueError):
            t_sec = default
        if t_sec < 1:
            return 1
        if t_sec > 120:
            return 120
        return t_sec

    def _validate_media_source(self, line, src):
        """単一メディアソース(STREAM / DUPLEX / WAV)の妥当性を検証し、正規化済み文字列を返す"""
        if audio_worker.is_stream_spec(src):
            if audio_worker.is_duplex_spec(src) and line.line_id not in (1, 2, 3):
                return False, f"DUPLEX is only supported on Line 1..3 (got Line {line.line_id})."
            if audio_worker.stream_provider is None:
                return False, "Stream provider not available."
            try:
                return True, audio_worker.stream_provider.validate_stream_spec(src)
            except Exception as e:
                return False, str(e)
        try:
            validate_wav_file(src)
        except Exception as e:
            return False, f"Invalid WAV '{src}': {e}"
        return True, src

    def _get_active_caller_or_abort(self, callee):
        """TCID 対象の発信者が呼出中なら返し、切断済みなら着信側を解放して None を返す"""
        caller = callee.connected_to
        if not caller or caller.state != Line.STATE_CALLING:
            callee.set_state(Line.STATE_BUSY if callee.is_offhook else Line.STATE_IDLE)
            callee.connected_to = None
            return None
        return caller

    def is_quiet_for_gc(self):
        """全回線が待機中または通話中で、音声再生も行われていない静かな状態ならTrue"""
        if audio_worker.is_busy():
            return False
        for l in self.line_list:
            if l.state not in (Line.STATE_IDLE, Line.STATE_CONNECTED):
                return False
        return True

    def is_safe_for_periodic_gc(self):
        """定期GC・空きRAM監視GCを安全に実行できる状態ならTrue（単方向STREAM再生中を許容）"""
        if self.is_quiet_for_gc():
            return True
        if not audio_worker.is_safe_for_stream_gc():
            return False
        for l in self.line_list:
            if l.state in (Line.STATE_IDLE, Line.STATE_CONNECTED):
                continue
            if l.state == Line.STATE_PLAYING:
                src = None
                if l.playing_vext:
                    vcfg = self.virtual_exts.get(l.playing_vext)
                    src = vcfg["file"] if vcfg else None
                elif l.playing_source:
                    src = l.playing_source
                if src and audio_worker.is_stream_spec(src) and not audio_worker.is_duplex_spec(src):
                    continue
            return False
        return True

    def can_run_gc(self):
        """計画的GCを安全に実行できるタイミングならTrue"""
        if audio_worker.is_busy():
            return False

        safe_limit = CADENCE_CYCLE_TICKS - GC_SAFE_MARGIN_TICKS
        for l in self.line_list:
            if l.state in (Line.STATE_TCID, Line.STATE_PLAYING, Line.STATE_DIALING, Line.STATE_CALLING, Line.STATE_BUSY, Line.STATE_ROUTING):
                return False
            if l.state == Line.STATE_RINGING:
                if not (CADENCE_ON_TICKS < l.cadence_tick <= safe_limit):
                    return False
        return True

    def run_gc(self):
        """GCを実行し最終実行時刻を更新する"""
        gc.collect()
        self.last_gc_ms = time.ticks_ms()

    def try_gc(self, now=None, min_interval_ms=GC_MIN_INTERVAL_MS, allow_ringing_off=False):
        """間隔と回線状態を確認し、安全ならGCを実行する"""
        if now is None:
            now = time.ticks_ms()
        if time.ticks_diff(now, self.last_gc_ms) < min_interval_ms:
            return False
        ok = self.can_run_gc() if allow_ringing_off else self.is_quiet_for_gc()
        if not ok:
            return False
        self.run_gc()
        return True

    def _emit_event(self, event_name, data):
        """管理インタフェース等の外部イベント購読者へ通知する"""
        sink = self.event_sink
        if sink is not None:
            try:
                sink(event_name, data)
            except Exception as e:
                print(f"[PBX] Event sink error ({event_name}): {e}")

    def handle_offhook(self, line):
        print(f"[PBX] Line-{line.line_id}({line.extension}) Off-Hook")
        if line.state == Line.STATE_IDLE:
            if line.hotline:
                print(f"[PBX] Line-{line.line_id}({line.extension}) Hotline -> '{line.hotline}'")
                self.handle_dial(line, line.hotline)
            else:
                line.set_state(Line.STATE_DIAL_TONE)
        elif line.state == Line.STATE_RINGING:
            # 外部発呼(originate / ring_play)の応答
            if line.pending_action:
                action = line.pending_action
                line.pending_action = None
                self._execute_pending_action(line, action)
                return

            # 通常の着信応答
            caller = line.connected_to
            if caller and caller.state == Line.STATE_CALLING:
                if line.tcid:
                    line.set_state(Line.STATE_TCID)
                else:
                    line.set_state(Line.STATE_CONNECTED)
                    caller.set_state(Line.STATE_CONNECTED)
                    SwitchControl("con", line.line_id, caller.line_id)

    def handle_ring_timeout(self, line):
        """システム着信のタイムアウト処理"""
        action = line.pending_action
        line.pending_action = None
        line.set_state(Line.STATE_IDLE)
        if action:
            print(f"[PBX] Line-{line.line_id}({line.extension}) Ring timeout (call_id={action.get('call_id')})")
            self._emit_event("call_result", {
                "call_id": action.get("call_id"),
                "type": action.get("type"),
                "line_id": line.line_id,
                "ext": line.extension,
                "result": "no_answer"
            })

    def _execute_pending_action(self, line, action):
        """システム着信に応答した際のアクションを実行する"""
        atype = action.get("type")
        call_id = action.get("call_id")

        if atype == "play":
            src = action["source"]
            loop = bool(action.get("loop", False))
            self._emit_event("call_result", {
                "call_id": call_id,
                "type": "play",
                "line_id": line.line_id,
                "ext": line.extension,
                "source": src,
                "result": "answered"
            })
            if src.upper().startswith("DIGITS:"):
                digits = src[7:].strip()
                line.connected_to = None
                line.set_state(Line.STATE_PLAYING)
                line.playing_source = src
                line.playing_loop = loop
                audio_worker.enqueue_digits(line, digits)
            elif src in self.virtual_exts:
                self.start_virtual_ext(line, src, call_id=call_id)
            elif audio_worker.is_stream_spec(src):
                line.connected_to = None
                line.set_state(Line.STATE_PLAYING)
                line.playing_source = src
                line.playing_loop = False
                meta = {"line_id": line.line_id, "ext": line.extension, "vext": None, "call_id": call_id}
                if not audio_worker.enqueue_wav(line, src, meta=meta):
                    line.set_state(Line.STATE_BUSY)
            else:
                line.connected_to = None
                line.set_state(Line.STATE_PLAYING)
                line.playing_source = src
                line.playing_loop = loop
                if not audio_worker.enqueue_wav(line, src):
                    line.set_state(Line.STATE_BUSY)

        elif atype == "call":
            target = action["target"]
            if action.get("duplex"):
                ok, err_or_norm = self._validate_duplex_route(line, target, ignore_line=line)
                if not ok:
                    print(f"[PBX] Originate DUPLEX failed on answer ({target}): {err_or_norm}")
                    self._emit_event("call_result", {
                        "call_id": call_id,
                        "type": "call",
                        "line_id": line.line_id,
                        "ext": line.extension,
                        "target": target,
                        "result": "failed",
                        "msg": err_or_norm
                    })
                    line.set_state(Line.STATE_BUSY)
                    return
                self._emit_event("call_result", {
                    "call_id": call_id,
                    "type": "call",
                    "line_id": line.line_id,
                    "ext": line.extension,
                    "target": err_or_norm,
                    "result": "answered"
                })
                self._start_duplex_call(line, err_or_norm, call_id=call_id)
                return
            self._emit_event("call_result", {
                "call_id": call_id,
                "type": "call",
                "line_id": line.line_id,
                "ext": line.extension,
                "target": target,
                "result": "answered"
            })
            self.handle_dial(line, target)

    def start_tcid(self, callee):
        """Core 1ワーカーへ発信者番号の読み上げジョブを投入する"""
        caller = self._get_active_caller_or_abort(callee)
        if caller is not None:
            audio_worker.enqueue_digits(callee, caller.extension)

    def complete_tcid(self, callee):
        """Core 1でのTCID読み上げ完了後、RBTを停止してスイッチボードを接続する"""
        caller = self._get_active_caller_or_abort(callee)
        if caller is None:
            return
        callee.set_state(Line.STATE_CONNECTED)
        caller.set_state(Line.STATE_CONNECTED)
        SwitchControl("con", callee.line_id, caller.line_id)

    def start_virtual_ext(self, caller, vext_num, call_id=None):
        """仮想内線に割り当てられた音声ファイルまたはストリームの再生を開始する"""
        cfg = self.virtual_exts.get(vext_num)
        if not cfg:
            caller.set_state(Line.STATE_BUSY)
            return

        caller.connected_to = None
        caller.set_state(Line.STATE_PLAYING)
        caller.playing_vext = vext_num
        meta = {"line_id": caller.line_id, "ext": caller.extension, "vext": vext_num}
        if call_id is not None:
            meta["call_id"] = call_id
        if not audio_worker.enqueue_wav(caller, cfg["file"], meta=meta):
            caller.set_state(Line.STATE_BUSY)

    def complete_virtual_ext(self, caller):
        """仮想内線・システム再生の音声完了時の処理"""
        if caller.state != Line.STATE_PLAYING or not caller.is_offhook:
            return

        if caller.playing_vext:
            cfg = self.virtual_exts.get(caller.playing_vext)
            if cfg and cfg.get("loop") and not audio_worker.is_stream_spec(cfg["file"]):
                if not audio_worker.enqueue_wav(caller, cfg["file"]):
                    caller.set_state(Line.STATE_BUSY)
                return
        elif caller.playing_source and caller.playing_loop:
            src = caller.playing_source
            if src.upper().startswith("DIGITS:"):
                audio_worker.enqueue_digits(caller, src[7:].strip())
                return
            if not audio_worker.is_stream_spec(src):
                if not audio_worker.enqueue_wav(caller, src):
                    caller.set_state(Line.STATE_BUSY)
                return

        caller.set_state(Line.STATE_BUSY)

    def play_invalid_ext_announce(self, caller):
        """存在しない内線番号時のアナウンスを再生する（ファイルがない場合は即ビジー）"""
        if not INVALID_EXT_WAV:
            caller.set_state(Line.STATE_BUSY)
            return

        try:
            os.stat(INVALID_EXT_WAV)
        except OSError:
            print(f"[PBX] Announce file '{INVALID_EXT_WAV}' not found. Fallback to BUSY.")
            caller.set_state(Line.STATE_BUSY)
            return

        caller.connected_to = None
        caller.set_state(Line.STATE_PLAYING)
        caller.playing_source = INVALID_EXT_WAV
        if not audio_worker.enqueue_wav(caller, INVALID_EXT_WAV):
            caller.set_state(Line.STATE_BUSY)

    def handle_onhook(self, line):
        print(f"[PBX] Line-{line.line_id}({line.extension}) On-Hook")

        if line.connected_to:
            other = line.connected_to
            SwitchControl("rel", other.line_id, line.line_id)

            if other.is_offhook:
                other.set_state(Line.STATE_BUSY)
                other.connected_to = None
            else:
                other.set_state(Line.STATE_IDLE)
                other.connected_to = None

        line.set_state(Line.STATE_IDLE)
        line.connected_to = None

    def _resolve_target_line(self, ext=None, line_id=None):
        """ext または line_id から対象 Line を解決する。(line, err_msg) を返す"""
        target = None
        if ext is not None:
            target = self.lines.get(str(ext).strip())
        elif line_id is not None:
            try:
                target = self._get_line_by_id(int(line_id))
            except (TypeError, ValueError):
                return None, "Invalid line_id."
        if not target:
            return None, "Target line/extension not found."
        return target, None

    def _check_stream_port_reserved(self, port, ignore_line=None):
        """指定UDPポートが仮想内線(VEXT)または他回線の鳴動予約で使用されていればエラー文字列を返す"""
        sp = audio_worker.stream_provider
        if sp is None or port is None:
            return None
        for vext, vcfg in self.virtual_exts.items():
            vport = sp.get_stream_port(vcfg.get("file"))
            if vport == port:
                return f"UDP:{port} is already reserved by Virtual Ext '{vext}'."
        for l in self.line_list:
            if l is ignore_line or l.state != Line.STATE_RINGING or not l.pending_action:
                continue
            act = l.pending_action
            src = act.get("target") if act.get("type") == "call" else act.get("source")
            if src and sp.get_stream_port(src) == port:
                return f"UDP:{port} is already reserved by ringing Line-{l.line_id}({l.extension})."
        return None

    def _validate_duplex_route(self, line, spec, ignore_line=None):
        """DUPLEX発信/着信の事前検証（Line1..3 / 構文 / Wi-Fi / ACL / 稼働中排他 / VEXT予約競合）"""
        if not audio_worker.is_duplex_spec(spec):
            return False, "Target must be DUPLEX:<rx_port>:<tx_host>[:<tx_port>]."
        ok, err_or_norm = self._validate_media_source(line, spec)
        if not ok:
            return False, err_or_norm
        sp = audio_worker.stream_provider
        port = sp.get_stream_port(err_or_norm) if sp is not None else None
        conflict = self._check_stream_port_reserved(port, ignore_line=ignore_line)
        if conflict:
            return False, conflict
        return True, err_or_norm

    def _start_duplex_call(self, line, spec, call_id=None, route_id=None):
        """検証済み DUPLEX 仕様で双方向UDP通話を開始する"""
        line.connected_to = None
        line.set_state(Line.STATE_PLAYING)
        line.playing_source = spec
        line.playing_loop = False
        meta = {"line_id": line.line_id, "ext": line.extension, "vext": None}
        if call_id is not None:
            meta["call_id"] = call_id
        if route_id is not None:
            meta["route_id"] = route_id
        if not audio_worker.enqueue_wav(line, spec, meta=meta):
            line.set_state(Line.STATE_BUSY)
            return False
        return True

    def handle_dial_route_timeout(self, line):
        """未設定番号ダイヤル時の外部ルーティング応答待ちタイムアウト処理"""
        if line.state != Line.STATE_ROUTING:
            return
        num = line.route_number
        rid = line.route_id
        print(f"[PBX] Dial route timeout (route_id={rid}) for '{num}' -> NO_ROUTE")
        self._emit_event("dial_route_result", {
            "line_id": line.line_id,
            "ext": line.extension,
            "route_id": rid,
            "number": num,
            "result": "timeout"
        })
        self.play_invalid_ext_announce(line)

    def route_dial(self, line_id=None, ext=None, route_id=None, action="", to=None):
        """管理I/Fからの外部ルーティング応答 (DUPLEX発信 / 拒否) を処理する"""
        target, err = self._resolve_target_line(ext=ext, line_id=line_id)
        if err:
            return False, err
        if target.state != Line.STATE_ROUTING or not target.is_offhook:
            return False, f"Line-{target.line_id}({target.extension}) is not waiting for dial route ({target._state_name(target.state)})."
        try:
            rid = int(route_id)
        except (TypeError, ValueError):
            return False, "Invalid route_id."
        if target.route_id is None or rid != target.route_id:
            return False, f"route_id mismatch (expected {target.route_id}, got {rid})."

        act = str(action or "").strip().lower()
        num = target.route_number
        if act == "reject":
            print(f"[PBX] Dial route rejected (route_id={rid}) for '{num}' -> NO_ROUTE")
            self.play_invalid_ext_announce(target)
            return True, f"Route {rid} rejected -> NO_ROUTE"

        if act == "duplex":
            to_str = str(to or "").strip()
            ok, err_or_norm = self._validate_duplex_route(target, to_str)
            if not ok:
                print(f"[PBX] Dial route DUPLEX error (route_id={rid}): {err_or_norm} -> NO_ROUTE")
                self.play_invalid_ext_announce(target)
                return False, err_or_norm
            print(f"[PBX] Dial route DUPLEX (route_id={rid}): Line-{target.line_id}({target.extension}) '{num}' -> '{err_or_norm}'")
            if not self._start_duplex_call(target, err_or_norm, route_id=rid):
                self.play_invalid_ext_announce(target)
                return False, f"Failed to start DUPLEX '{err_or_norm}'."
            return True, f"Routed Line-{target.line_id}({target.extension}) to '{err_or_norm}'"

        return False, "Invalid action (use 'duplex' or 'reject')."

    def handle_dial(self, caller, dialed_ext):
        print(f"[PBX] Line-{caller.line_id}({caller.extension}) DIALED '{dialed_ext}'")
        # 仮想内線チェック
        if dialed_ext in self.virtual_exts:
            self._emit_event("dial", {
                "line_id": caller.line_id,
                "ext": caller.extension,
                "number": dialed_ext,
                "target_type": "virtual"
            })
            print(f"[PBX] Virtual Ext '{dialed_ext}' -> '{self.virtual_exts[dialed_ext]['file']}'")
            self.start_virtual_ext(caller, dialed_ext)
            return

        # 物理内線チェック
        if dialed_ext not in self.lines:
            can_route = (
                caller.line_id in (1, 2, 3)
                and audio_worker.stream_provider is not None
                and self.can_route_dial_cb is not None
                and bool(self.can_route_dial_cb())
            )
            if can_route:
                self._route_seq += 1
                route_id = self._route_seq
                caller.connected_to = None
                caller.set_state(Line.STATE_ROUTING)
                caller.route_id = route_id
                caller.route_number = dialed_ext
                caller.route_timeout_ticks = DIAL_ROUTE_TIMEOUT_TICKS
                print(f"[PBX] Waiting external route (route_id={route_id}) for '{dialed_ext}'...")
                self._emit_event("dial", {
                    "line_id": caller.line_id,
                    "ext": caller.extension,
                    "number": dialed_ext,
                    "target_type": "invalid",
                    "routing_wait": True,
                    "route_id": route_id,
                    "timeout_ms": DIAL_ROUTE_TIMEOUT_TICKS * TICK_MS
                })
                return

            self._emit_event("dial", {
                "line_id": caller.line_id,
                "ext": caller.extension,
                "number": dialed_ext,
                "target_type": "invalid",
                "routing_wait": False
            })
            print(f"[PBX] No ROUTE or Invalid Number: {dialed_ext}")
            self.play_invalid_ext_announce(caller)
            return

        self._emit_event("dial", {
            "line_id": caller.line_id,
            "ext": caller.extension,
            "number": dialed_ext,
            "target_type": "physical"
        })

        callee = self.lines[dialed_ext]

        if caller.extension == callee.extension:
            caller.set_state(Line.STATE_BUSY)
            return

        if callee.state == Line.STATE_IDLE and not callee.is_offhook:
            caller.connected_to = callee
            callee.connected_to = caller
            caller.set_state(Line.STATE_CALLING)
            callee.set_state(Line.STATE_RINGING)
        else:
            caller.set_state(Line.STATE_BUSY)

    # 内線番号設定
    def set_extension(self, line_id, new_ext):
        target = self._get_line_by_id(line_id)
        if not target:
            return False, f"Line {line_id} not found."

        if not new_ext.isdigit():
            return False, "Extension must be digits only."

        if new_ext in self.lines and self.lines[new_ext] is not target:
            other = self.lines[new_ext]
            return False, f"Extension {new_ext} is already used by Line {other.line_id}."

        if new_ext in self.virtual_exts:
            return False, f"Extension {new_ext} is already used by a Virtual Extension."

        old_ext = target.extension
        if old_ext in self.lines:
            del self.lines[old_ext]
        target.extension = new_ext
        self.lines[new_ext] = target

        return True, f"Line {line_id} extension changed: {old_ext} -> {new_ext} (in memory)"

    # ホットライン設定
    def set_hotline(self, line_id, target_ext):
        target = self._get_line_by_id(line_id)
        if not target:
            return False, f"Line {line_id} not found."

        if target_ext is None or target_ext.lower() in ("off", "none"):
            target.hotline = None
            return True, f"Line {line_id} hotline disabled (in memory)"

        if not target_ext.isdigit():
            return False, "Hotline target must be digits only (or 'OFF')."

        target.hotline = target_ext
        return True, f"Line {line_id} hotline set to '{target_ext}' (in memory)"

    # Talking CID (TCID) 設定
    def set_tcid(self, line_id, mode_str):
        target = self._get_line_by_id(line_id)
        if not target:
            return False, f"Line {line_id} not found."

        val = mode_str.lower()
        if val == "on":
            target.tcid = True
            return True, f"Line {line_id} TCID enabled (in memory)"
        elif val == "off":
            target.tcid = False
            return True, f"Line {line_id} TCID disabled (in memory)"
        else:
            return False, "TCID mode must be 'ON' or 'OFF'."

    # 仮想内線 追加・更新
    def set_virtual_ext(self, ext, filename, loop=False):
        if not ext.isdigit():
            return False, "Virtual extension must be digits only."

        if ext in self.lines:
            return False, f"Extension {ext} is already used by Line {self.lines[ext].line_id}."

        warn = ""
        if audio_worker.is_stream_spec(filename):
            if audio_worker.stream_provider is not None:
                try:
                    filename = audio_worker.stream_provider.check_stream_syntax(filename)
                except ValueError as e:
                    return False, str(e)
            else:
                warn = " [WARN: STREAM/DUPLEX requires Wi-Fi/web_ui]"
        else:
            # ファイル存在チェック（未配置でも登録は許可し警告のみ表示）
            try:
                os.stat(filename)
            except OSError:
                warn = f" [WARN: '{filename}' not found]"

        self.virtual_exts[ext] = {"file": filename, "loop": bool(loop)}
        mode = "LOOP" if loop else "ONCE"
        return True, f"Virtual Ext '{ext}' set to '{filename}' ({mode}, in memory){warn}"

    # 仮想内線 削除
    def del_virtual_ext(self, ext):
        if ext not in self.virtual_exts:
            return False, f"Virtual Ext '{ext}' not found."
        del self.virtual_exts[ext]
        return True, f"Virtual Ext '{ext}' deleted (in memory)"

    # 物理回線設定の保存
    def save_settings(self, filename=CONFIG_FILE):
        if audio_worker.is_busy():
            return False, "Cannot save while audio is playing. Try again later."
        config_data = {
            str(line.line_id): {
                "ext": line.extension,
                "hotline": line.hotline,
                "tcid": line.tcid
            }
            for line in self.line_list
        }
        return _save_json_atomic(filename, config_data, "Settings")

    # 仮想内線設定の保存
    def save_vext(self, filename=VIRTUAL_CONFIG_FILE):
        if audio_worker.is_busy():
            return False, "Cannot save while audio is playing. Try again later."
        return _save_json_atomic(filename, self.virtual_exts, "Virtual extensions")

    def apply_tuning(self):
        """現在の tuning 設定を AudioWorker / WebUI へ反映する"""
        audio_worker.apply_tuning(self.tuning)

    def set_tuning(self, key, raw_val):
        """チューニングパラメータをメモリ上で更新し即座に反映する"""
        k = str(key).strip().lower()
        try:
            val = _parse_tuning_value(k, raw_val)
        except ValueError as e:
            return False, str(e)

        # 旧キー 'dial_tone_amp' 指定時は 4 回線へ一括適用（操作互換エイリアス）
        if k == _LEGACY_DIAL_TONE_KEY:
            for dk in _DIAL_TONE_KEYS:
                self.tuning[dk] = val
            self.apply_tuning()
            return True, f"Tuning 'dial_tone_amp_l1..l4' set to {val} (applied, in memory)"

        # 旧キー 'dtmf_twist_ratio' 指定時は 3 回線へ一括適用（操作互換エイリアス）
        if k == _LEGACY_DTMF_TWIST_KEY:
            for tk in _DTMF_TWIST_KEYS:
                self.tuning[tk] = val
            self.apply_tuning()
            return True, f"Tuning 'dtmf_twist_ratio_l1..l3' set to {val} (applied, in memory)"

        old = self.tuning.get(k)
        self.tuning[k] = val
        self.apply_tuning()
        return True, f"Tuning '{k}': {old} -> {val} (applied, in memory)"

    def reset_tuning(self):
        """全チューニングパラメータをデフォルト値へ戻し即座に反映する"""
        self.tuning = DEFAULT_TUNING.copy()
        self.apply_tuning()
        return True, "All tuning parameters reset to defaults (applied, in memory)"

    def save_tuning(self, filename=TUNING_FILE):
        """チューニング設定を tuning.json へ安全に保存する（旧FW互換キー付き）"""
        if audio_worker.is_busy():
            return False, "Cannot save while audio is active. Try again when idle."
        return _save_json_atomic(filename, _build_tuning_save_data(self.tuning), "Tuning")

    def is_cadence_active(self):
        """着信ベルのON区間（発呼直後・ON再開直前を含む）ならTrue"""
        pre_on_start = CADENCE_CYCLE_TICKS - CADENCE_PRE_ON_TICKS
        for l in self.line_list:
            if l.state == Line.STATE_RINGING:
                t = l.cadence_tick
                if t <= CADENCE_ON_TICKS or t >= pre_on_start:
                    return True
        return False

    # システム・回線・仮想内線の状態取得（そのまま json.dumps() 可能）
    def get_status(self):
        self.try_gc()
        lines_status = []
        for line in self.line_list:
            conn_line_id = None
            conn_ext = None
            playing_vext = None
            playing_file = None

            if line.state in (Line.STATE_CONNECTED, Line.STATE_TCID) and line.connected_to:
                conn_line_id = line.connected_to.line_id
                conn_ext = line.connected_to.extension
            elif line.state == Line.STATE_PLAYING:
                if line.playing_vext:
                    playing_vext = line.playing_vext
                    vcfg = self.virtual_exts.get(line.playing_vext)
                    playing_file = vcfg["file"] if vcfg else "?"
                elif line.playing_source:
                    playing_file = line.playing_source
                else:
                    playing_file = INVALID_EXT_WAV

            lines_status.append({
                "line_id": line.line_id,
                "ext": line.extension,
                "state": line._state_name(line.state),
                "state_code": line.state,
                "offhook": line.is_offhook,
                "pin_high": bool(line.shk.value()),
                "hotline": line.hotline,
                "tcid": line.tcid,
                "connected_line_id": conn_line_id,
                "connected_ext": conn_ext,
                "playing_vext": playing_vext,
                "playing_file": playing_file
            })

        vext_status = {
            ext: {"file": cfg["file"], "loop": cfg.get("loop", False)}
            for ext, cfg in self.virtual_exts.items()
        }

        return {
            "version": VERSION,
            "versions": self.module_versions,
            "uptime": int(time.time() - START_TIME),
            "free_ram": gc.mem_free(),
            "audio_core1": audio_worker.thread_alive,
            "lines": lines_status,
            "virtual_exts": vext_status
        }

    # マイコン再起動
    def reboot(self, delay_ms=1000):
        for line in self.line_list:
            line.stop_all_tones_and_rings()
        audio_worker.shutdown()
        if delay_ms > 0:
            time.sleep_ms(delay_ms)
        reset()

    def _begin_originate_ring(self, line, action, timeout_sec):
        """システム発呼の鳴動を開始する (set_state後に pending_action を設定する順序を維持)"""
        line.connected_to = None
        line.set_state(Line.STATE_RINGING)
        line.pending_action = action
        line.ring_timeout_ticks = (timeout_sec * 1000) // TICK_MS

    def originate_play(self, ext, source, timeout=30, loop=False, call_id=None):
        """指定内線を鳴動させ、応答後に WAV / STREAM / VEXT / DIGITS を再生する"""
        ext_str = str(ext).strip()
        line = self.lines.get(ext_str)
        if not line:
            return False, f"Extension '{ext_str}' not found."
        if line.state != Line.STATE_IDLE or line.is_offhook:
            return False, f"Extension '{ext_str}' is busy ({line._state_name(line.state)})."

        src = str(source).strip()
        if not src:
            return False, "Source is required."

        if src.upper().startswith("DIGITS:"):
            digits = src[7:].strip()
            if not digits or not digits.isdigit():
                return False, "DIGITS source must contain digits only."
            if len(digits) > MAXDIGITS:
                return False, f"DIGITS length exceeds max ({MAXDIGITS})."
        elif src in self.virtual_exts:
            ok, err_or_norm = self._validate_media_source(line, self.virtual_exts[src]["file"])
            if not ok:
                return False, err_or_norm
        else:
            ok, err_or_norm = self._validate_media_source(line, src)
            if not ok:
                return False, err_or_norm
            src = err_or_norm

        t_sec = self._clamp_timeout(timeout, 30)
        self._begin_originate_ring(
            line,
            {"type": "play", "source": src, "loop": bool(loop), "call_id": call_id},
            t_sec,
        )
        print(f"[PBX] Originate Play -> Line-{line.line_id}({line.extension}) source='{src}' timeout={t_sec}s")
        return True, f"Ringing Ext {line.extension} for '{src}' (timeout {t_sec}s)"

    def originate_call(self, from_ext, to_ext, timeout=20, call_id=None):
        """Click-to-Call / 外部着信: from_extを鳴動させ、応答後にto_extまたはDUPLEXへ接続する"""
        f_str = str(from_ext).strip()
        t_str = str(to_ext).strip()
        line = self.lines.get(f_str)
        if not line:
            return False, f"Source extension '{f_str}' not found."
        if line.state != Line.STATE_IDLE or line.is_offhook:
            return False, f"Source extension '{f_str}' is busy ({line._state_name(line.state)})."

        if audio_worker.is_duplex_spec(t_str):
            ok, err_or_norm = self._validate_duplex_route(line, t_str)
            if not ok:
                return False, err_or_norm
            t_sec = self._clamp_timeout(timeout, 20)
            self._begin_originate_ring(
                line,
                {"type": "call", "target": err_or_norm, "duplex": True, "call_id": call_id},
                t_sec,
            )
            print(f"[PBX] Originate DUPLEX -> Line-{line.line_id}({line.extension}) to '{err_or_norm}' timeout={t_sec}s")
            return True, f"Ringing Ext {line.extension} for '{err_or_norm}' (timeout {t_sec}s)"

        if not t_str.isdigit():
            return False, "Target must be digits only or DUPLEX:<rx_port>:<tx_host>[:<tx_port>]."
        if f_str == t_str:
            return False, "Source and target extensions must be different."
        if t_str not in self.lines and t_str not in self.virtual_exts:
            return False, f"Target extension '{t_str}' not found."

        t_sec = self._clamp_timeout(timeout, 20)
        self._begin_originate_ring(
            line,
            {"type": "call", "target": t_str, "call_id": call_id},
            t_sec,
        )
        print(f"[PBX] Originate Call -> Line-{line.line_id}({line.extension}) to '{t_str}' timeout={t_sec}s")
        return True, f"Ringing Ext {line.extension} to call Ext {t_str} (timeout {t_sec}s)"

    def force_hangup(self, ext=None, line_id=None):
        """指定回線の鳴動キャンセル・通話/再生の強制終了"""
        target, err = self._resolve_target_line(ext=ext, line_id=line_id)
        if err:
            return False, err

        if target.state == Line.STATE_IDLE:
            return True, f"Line-{target.line_id}({target.extension}) is already IDLE."

        # システム着信中のキャンセル
        if target.state == Line.STATE_RINGING and target.pending_action:
            action = target.pending_action
            target.pending_action = None
            target.set_state(Line.STATE_IDLE)
            self._emit_event("call_result", {
                "call_id": action.get("call_id"),
                "type": action.get("type"),
                "line_id": target.line_id,
                "ext": target.extension,
                "result": "cancelled"
            })
            return True, f"Cancelled ringing on Ext {target.extension}."

        # 通話・呼出・再生等の強制切断
        if target.connected_to:
            other = target.connected_to
            SwitchControl("rel", other.line_id, target.line_id)
            other.connected_to = None
            other.set_state(Line.STATE_BUSY if other.is_offhook else Line.STATE_IDLE)
            target.connected_to = None

        target.dialed_number = ""
        target.pulse_count = 0
        target.dial_ticks = 0
        target.set_state(Line.STATE_BUSY if target.is_offhook else Line.STATE_IDLE)
        return True, f"Forced hangup on Ext {target.extension}."

    _MGMT_TONE_MAP = {
        "dt": _TONE_DIAL, "dial": _TONE_DIAL,
        "bt": _TONE_BUSY, "busy": _TONE_BUSY,
        "rbt": _TONE_RBT, "ringback": _TONE_RBT,
    }

    def control_tone(self, line_id=None, ext=None, tone="dt", duration_ms=0):
        """管理I/Fから指定回線へオーバーライドトーンを送出・停止する"""
        target, err = self._resolve_target_line(ext=ext, line_id=line_id)
        if err:
            return False, err

        t_str = str(tone or "").strip().lower()
        if t_str in ("off", "stop", "none", ""):
            audio_worker.stop_override_tone(target)
            return True, f"Stopped override tone on Line-{target.line_id}({target.extension})."

        tone_mode = self._MGMT_TONE_MAP.get(t_str)
        if tone_mode is None:
            return False, "Invalid tone (use 'dt', 'bt', 'rbt', or 'stop')."

        if not target.is_offhook:
            return False, f"Line-{target.line_id}({target.extension}) is on-hook."

        try:
            dur = int(duration_ms) if duration_ms is not None else 0
        except (TypeError, ValueError):
            return False, "duration_ms must be an integer (0 or 50..60000)."
        if dur < 0 or (0 < dur < 50) or dur > 60000:
            return False, "duration_ms must be 0 (manual stop) or 50..60000."

        _TONE_CANON = {_TONE_DIAL: "dt", _TONE_BUSY: "bt", _TONE_RBT: "rbt"}
        audio_worker.start_override_tone(target, tone_mode, dur, tone_name=_TONE_CANON[tone_mode])
        dur_str = f"{dur}ms" if dur > 0 else "until stop"
        return True, f"Playing tone '{t_str}' on Line-{target.line_id}({target.extension}) ({dur_str})."

    def _on_override_tone_end(self, line, tone_name, reason):
        self._emit_event("tone_end", {
            "line_id": line.line_id,
            "ext": line.extension,
            "tone": tone_name,
            "reason": reason,
        })

    def control_tcid(self, line_id=None, ext=None, digits=""):
        """管理I/Fから指定回線へオーバーライド数字読み上げ(TCID)を送出・停止する"""
        target, err = self._resolve_target_line(ext=ext, line_id=line_id)
        if err:
            return False, err

        d_str = str(digits if digits is not None else "").strip()
        if d_str.lower() in ("off", "stop", "none", ""):
            audio_worker.stop_override_digits(target)
            return True, f"Stopped override TCID on Line-{target.line_id}({target.extension})."

        if not target.is_offhook:
            return False, f"Line-{target.line_id}({target.extension}) is on-hook."

        if not d_str.isdigit():
            return False, "digits must contain digits only (or 'stop')."

        if len(d_str) > MAXDIGITS:
            return False, f"digits length exceeds max ({MAXDIGITS})."

        if not audio_worker.start_override_digits(target, d_str):
            return False, f"Failed to start TCID '{d_str}' on Line-{target.line_id}({target.extension})."

        return True, f"Playing TCID '{d_str}' on Line-{target.line_id}({target.extension})."

    def _on_override_tcid_end(self, line, digits, reason):
        self._emit_event("tcid_end", {
            "line_id": line.line_id,
            "ext": line.extension,
            "digits": digits,
            "reason": reason,
        })

# --- JSON 読み書き共通ヘルパー ---
def _tmp_filename(filename):
    return "." + filename + ".tmp"

def _remove_quiet(path):
    try:
        os.remove(path)
    except OSError:
        pass

def _save_json_atomic(filename, data, label):
    """一時ファイル経由で安全にJSON保存を行う"""
    tmp_file = _tmp_filename(filename)
    try:
        with open(tmp_file, "w") as f:
            json.dump(data, f)
        _remove_quiet(filename)
        os.rename(tmp_file, filename)
        return True, f"{label} saved to {filename}"
    except OSError as e:
        _remove_quiet(tmp_file)
        return False, f"Failed to save {filename}: {e}"

def _load_json_dict(filename, default_write_data, label):
    """JSONファイルから辞書を読み込む。失敗時はデフォルトを作成し None を返す"""
    _remove_quiet(_tmp_filename(filename))
    try:
        with open(filename, "r") as f:
            raw = json.load(f)
        if not isinstance(raw, dict):
            raise ValueError("Not a JSON object")
        print(f"[CONFIG] Loaded {label} from {filename}")
        return raw
    except (OSError, ValueError):
        print(f"[CONFIG] {filename} not found or invalid. Creating default {filename}")
        ok, msg = _save_json_atomic(filename, default_write_data, label)
        if not ok:
            print(f"[CONFIG] {msg}")
        return None

# 内線設定初期化
def load_config(filename=CONFIG_FILE):
    """JSONファイルから物理回線設定を読み込む"""
    raw_config = _load_json_dict(filename, DEFAULT_CONFIG, "settings")
    if raw_config is None:
        return {k: v.copy() for k, v in DEFAULT_CONFIG.items()}

    # 旧形式との互換処理（正規化）
    normalized = {}
    for line_str, default_val in DEFAULT_CONFIG.items():
        val = raw_config.get(line_str)
        if isinstance(val, str):
            normalized[line_str] = {"ext": val, "hotline": None, "tcid": False}
        elif isinstance(val, dict):
            normalized[line_str] = {
                "ext": str(val.get("ext", default_val["ext"])),
                "hotline": val.get("hotline", None),
                "tcid": bool(val.get("tcid", default_val["tcid"])),
            }
        else:
            normalized[line_str] = default_val.copy()

    return normalized

def load_virtual_config(filename=VIRTUAL_CONFIG_FILE):
    """仮想内線用のJSONファイルから設定を読み込む"""
    raw_config = _load_json_dict(filename, DEFAULT_VIRTUAL_CONFIG, "virtual extensions")
    if raw_config is None:
        return {}

    normalized = {}
    for ext_key, val in raw_config.items():
        ext_str = str(ext_key)
        if not ext_str.isdigit():
            continue
        if isinstance(val, str):
            normalized[ext_str] = {"file": val, "loop": False}
        elif isinstance(val, dict) and val.get("file"):
            normalized[ext_str] = {
                "file": str(val["file"]),
                "loop": bool(val.get("loop", False)),
            }
    return normalized

def _parse_tuning_value(key, raw_val):
    """チューニング値の型・範囲検証を行う。旧キー ('dial_tone_amp', 'dtmf_twist_ratio') も検証可能。不正時は ValueError"""
    if key == _LEGACY_DIAL_TONE_KEY:
        spec_key = _DIAL_TONE_KEYS[0]
    elif key == _LEGACY_DTMF_TWIST_KEY:
        spec_key = _DTMF_TWIST_KEYS[0]
    else:
        spec_key = key
    spec = _TUNING_SPECS.get(spec_key)
    if spec is None:
        raise ValueError(f"Unknown tuning key: '{key}'")
    vtype, vmin, vmax, _ = spec
    try:
        if vtype == "float":
            val = round(float(raw_val), 2)
        else:
            val = int(float(raw_val)) if isinstance(raw_val, str) and "." in raw_val else int(raw_val)
    except (TypeError, ValueError):
        raise ValueError(f"'{key}' must be a {vtype} ({vmin}..{vmax}).")
    if val < vmin or val > vmax:
        raise ValueError(f"'{key}' out of range ({vmin}..{vmax}).")
    return val

def _build_tuning_save_data(cfg):
    """
    tuning.json 保存用の辞書を生成する。
    正規キー (_TUNING_ORDER) に加え、旧バージョン FW へのロールバック互換用として
    'dial_tone_amp' (4回線の平均値) および 'dtmf_twist_ratio' (3回線の平均値) を併記する。
    """
    data = {}
    for k in _TUNING_ORDER:
        data[k] = cfg.get(k, DEFAULT_TUNING[k])

    total_amp = 0
    for k in _DIAL_TONE_KEYS:
        total_amp += int(data[k])
    data[_LEGACY_DIAL_TONE_KEY] = (total_amp + (len(_DIAL_TONE_KEYS) // 2)) // len(_DIAL_TONE_KEYS)

    total_twist = 0
    for k in _DTMF_TWIST_KEYS:
        total_twist += int(data[k])
    data[_LEGACY_DTMF_TWIST_KEY] = (total_twist + (len(_DTMF_TWIST_KEYS) // 2)) // len(_DTMF_TWIST_KEYS)

    return data

def load_tuning(filename=TUNING_FILE):
    """
    tuning.json を読み込む。
    - 存在しない / 破損時はデフォルト値でファイルを作成する。
    - 旧キー ('dial_tone_amp', 'dtmf_twist_ratio') のみ存在する場合は各回線キーへ自動引き継ぎする。
    - 新キーと旧キーが両方存在する場合は新キーを優先する。
    """
    _remove_quiet(_LEGACY_TUNING_TMP)
    default_cfg = DEFAULT_TUNING.copy()
    raw_cfg = _load_json_dict(filename, _build_tuning_save_data(default_cfg), "tuning")
    if raw_cfg is None:
        return default_cfg

    # 旧キーがあればフォールバック値として検証・保持
    legacy_amp = None
    if _LEGACY_DIAL_TONE_KEY in raw_cfg:
        try:
            legacy_amp = _parse_tuning_value(_LEGACY_DIAL_TONE_KEY, raw_cfg[_LEGACY_DIAL_TONE_KEY])
        except ValueError as e:
            print(f"[CONFIG] WARN: {filename} {e} Ignoring legacy key.")

    legacy_twist = None
    if _LEGACY_DTMF_TWIST_KEY in raw_cfg:
        try:
            legacy_twist = _parse_tuning_value(_LEGACY_DTMF_TWIST_KEY, raw_cfg[_LEGACY_DTMF_TWIST_KEY])
        except ValueError as e:
            print(f"[CONFIG] WARN: {filename} {e} Ignoring legacy key.")

    normalized = {}
    migrated_amp = []
    migrated_twist = []
    for k in _TUNING_ORDER:
        if k in raw_cfg:
            try:
                normalized[k] = _parse_tuning_value(k, raw_cfg[k])
                continue
            except ValueError as e:
                print(f"[CONFIG] WARN: {filename} {e} Using fallback/default.")

        if k in _DIAL_TONE_KEYS and legacy_amp is not None:
            normalized[k] = legacy_amp
            migrated_amp.append(k)
        elif k in _DTMF_TWIST_KEYS and legacy_twist is not None:
            normalized[k] = legacy_twist
            migrated_twist.append(k)
        else:
            normalized[k] = DEFAULT_TUNING[k]

    if migrated_amp:
        print(f"[CONFIG] Migrated legacy '{_LEGACY_DIAL_TONE_KEY}'={legacy_amp} -> {', '.join(migrated_amp)}")
    if migrated_twist:
        print(f"[CONFIG] Migrated legacy '{_LEGACY_DTMF_TWIST_KEY}'={legacy_twist} -> {', '.join(migrated_twist)}")

    return normalized

def switchboard_test():
    """スイッチボードのテストと言いつつ単にイルミネータ"""
    if any(l.state != Line.STATE_IDLE for l in pbx.line_list):
        print("[PBX] TS: Line(s) in-use.")
        return

    # LEDを順次ONして順次OFF
    print("[PBX] Testing switchs.")
    TEST_PAIRS = ((1, 2), (1, 3), (1, 4), (2, 3), (2, 4), (3, 4))

    for cmd in ("con", "rel"):
        for a, b in TEST_PAIRS:
            SwitchControl(cmd, a, b)
            time.sleep_ms(100)

def set_smps_pwm_mode():
    """SMPSをPWMモード固定にする（Pico 2 W / Pico 2 両対応）"""
    try:
        Pin("WL_GPIO1", Pin.OUT, value=1)
    except (ValueError, OSError):
        Pin(23, Pin.OUT, value=1)  # 非W機フォールバック

#
#  PBX 起動
#
_rc = machine.reset_cause()
_rc_name = {
    machine.PWRON_RESET: "PWRON_RESET",
    machine.WDT_RESET:   "WDT_RESET",
}.get(_rc, f"UNKNOWN({_rc})")

# --- メインセットアップ ---
ext_config = load_config()
vext_config = load_virtual_config()
tuning_config = load_tuning()

# 各物理回線のセットアップ
lines = [
    Line(
        line_id=lid,
        extension=ext_config[str(lid)]["ext"],
        hotline=ext_config[str(lid)]["hotline"],
        tcid=ext_config[str(lid)]["tcid"],
        shk_pin=shk,
        rm_pin=rm,
        fr_pin=fr,
        tone_pin=tone,
    )
    for lid, shk, fr, rm, tone in LINE_HW_PINS
]

pbx = PBX(lines, vext_config, tuning_config)
console = None
try:
    import console as _console_mod
    pbx.module_versions["console"] = getattr(_console_mod, "VERSION", "?")
    console = _console_mod.create(
        pbx,
        audio_worker,
        switch_test_fn=switchboard_test,
        tuning_meta=(_TUNING_ORDER, _TUNING_SPECS, DEFAULT_TUNING),
    )
    print = _console_mod.print  # 以降の print() を USB+UART+Webログ対応へ差し替え
except ImportError:
    print("[PBX] console module not found. Running headless.")

# リセットした場合の要因表示
print(f"[PBX] Reset cause: {_rc_name}")

time.sleep(1)

# スイッチボードをリセット
current_switch_state = 0
shift_out(current_switch_state)

# イルミネーションで起動表示
switchboard_test()

# 念のためスイッチボードをリセット
current_switch_state = 0
shift_out(current_switch_state)
print("[PBX] Switch test done.")

# 内線設定情報を表示
for l in pbx.line_list:
    print(f"[CONFIG] Physical Line {l.line_id} -> Ext: {l.extension}, HL: {l.hotline}, TCID: {'ON' if l.tcid else 'OFF'}")

for ext in sorted(pbx.virtual_exts.keys()):
    vcfg = pbx.virtual_exts[ext]
    print(f"[CONFIG] Virtual Ext {ext} -> File: {vcfg['file']}, Mode: {'LOOP' if vcfg['loop'] else 'ONCE'}")

# --- TCID 音声合成プラグイン自動読み込み (未配置時は従来の WAV プリロードへフォールバック) ---
tcid_synth = None
try:
    import tcid_synth as _tcid_synth_mod
    tcid_synth = _tcid_synth_mod.create()
    if tcid_synth:
        pbx.module_versions["tcid_synth"] = getattr(_tcid_synth_mod, "VERSION", "?")
        audio_worker.set_digit_synth(tcid_synth)
        print("[AUDIO] Loaded TCID formant synth plugin (skipping digit WAV preload)")
except ImportError:
    pass
except Exception as e:
    print(f"[AUDIO] Failed to initialize tcid_synth: {e} (fallback to WAV)")

# digit WAV を連続確保しておく (合成プラグイン有効時は自動スキップ)
audio_worker.preload_digits()

gc.collect()

# --- Web UI プラグイン自動読み込み ---
web_ui = None
try:
    import web_ui as _web_ui_mod
    gc.collect()
    web_ui = _web_ui_mod.create(pbx, log_fn=print)
    if web_ui:
        pbx.module_versions["web_ui"] = getattr(_web_ui_mod, "VERSION", "?")
        if console:
            console.web_ui = web_ui  # type:ignore
        web_ui.console = console
        audio_worker.set_stream_provider(web_ui)
except ImportError:
    print("[WEB] web_ui.py not found. Running without Web UI.")
except Exception as e:
    print(f"[WEB] Failed to initialize Web UI: {e}")

gc.collect()

# SMPSをPWMモードに
set_smps_pwm_mode()

# チューニング設定を AudioWorker / WebUI へ反映
pbx.apply_tuning()

# PWM実測TOP値からLUTを1回だけ構築（Core 1起動前）
audio_worker.init_lut(pbx.line_list[0])

# Core 1 音声ワーカー起動
audio_worker.start()
print("[PBX] AudioWorker started on Core 1")

# web_ui 初期化の後にオンボード LED を初期化
onboard_led = Pin('LED', Pin.OUT, value=0)

if wdt_enabled:
    # ウオッチドッグを有効化
    wdt = WDT(timeout=WDT_TIMEOUT)
    print("[PBX] NOTICE: Watchdog enabled")

# メインループ (Core 0)
next_tick = time.ticks_ms()
led_ind = LedIndicator(run_led)
skip_net = False
prev_skip_net = False
pbx.last_gc_ms = next_tick


# 全初期化完了の後にPico オンボード LED を点灯
onboard_led.value(1)

last_mem_check_ms = next_tick

gc.collect()

try:
    while True:
        now = time.ticks_ms()
        if time.ticks_diff(now, next_tick) >= 0:
            next_tick = time.ticks_add(next_tick, TICK_MS)
            # 処理遅延で複数回分まとめて発火するのを防ぐガード
            if time.ticks_diff(now, next_tick) >= TICK_MS:
                next_tick = time.ticks_add(now, TICK_MS)

            for l in pbx.line_list:
                l.update(pbx)

            # GC制御
            skip_net = pbx.is_cadence_active()
            gc_elapsed = time.ticks_diff(now, pbx.last_gc_ms)

            # 呼出・着信のON->OFFエッジ（ビジーやダイヤル中は除外）
            if prev_skip_net and not skip_net:
                pbx.try_gc(now, allow_ringing_off=True)

            # 待機中・通話中、または単方向STREAM定常再生中のみ定期GC / 空きRAM監視を行う
            elif gc_elapsed >= GC_MIN_INTERVAL_MS and pbx.is_safe_for_periodic_gc():
                if gc_elapsed >= GC_PERIODIC_INTERVAL_MS:
                    pbx.run_gc()
                elif time.ticks_diff(now, last_mem_check_ms) >= 1000:
                    last_mem_check_ms = now
                    if gc.mem_free() < GC_LOW_MEM_BYTES:
                        pbx.run_gc()

            prev_skip_net = skip_net

            if web_ui and web_ui.pop_net_activity():
                led_ind.trigger_act()
            led_ind.update(now, pbx, web_ui)

        if web_ui:
            web_ui.poll_streams() # type:ignore
        audio_worker.poll_tx()
        audio_worker.service()
        if console:
            console.update()
        if web_ui and not skip_net:
            web_ui.update()

        if wdt_enabled:
            wdt.feed()

        time.sleep_ms(1)

except KeyboardInterrupt:
    # 開発時の Ctrl-C / Stop 停止時のみ WDT を解除してリセット・切断を防ぐ
    if wdt_enabled:
        mem32[_WDT_CTRL_ADDR] &= ~(1 << 30)
    print("\n=== PBX Shutting down ===")
    for l in pbx.line_list:
        l.stop_all_tones_and_rings()
    if web_ui:
        web_ui.shutdown()
    audio_worker.shutdown()
except Exception as e:
    print("[PBX] FATAL EXCEPTION:")
    sys.print_exception(e)
    try:
        # 音声を止めてから安全にログ保存（Core 1 の Flash 競合回避）
        audio_worker.shutdown()
        with open("crash.log", "w") as f:
            sys.print_exception(e, f)
    except Exception:
        pass
    time.sleep_ms(500)
    reset()