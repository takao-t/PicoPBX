# tcid_synth.py - Formant Speech Synthesizer Plugin (Q14 Fixed-Point + Viper)
from array import array
import math
import micropython
from micropython import const

VERSION = "1.1.0"

FS            = const(8000)
CENTER        = const(128)
FADE_SAMPLES  = const(48)     # 6ms @ 8kHz (各桁の先頭・末尾マイクロフェード)

# --- パラメータを調整する場合は voice_test.pyの単体で調整してから転記するのが簡単  ---
MASTER_GAIN   = 0.65          # 0.1 ~ 1.0 (最終音量は main.py の audio_gain_l1..l4 でも調整可)
BASE_F0       = 240.0
FORMANT_SCALE = 1.22
SPEED         = 1.0
GAP_MS        = 180           # 桁間ギャップ基準値 (SPEED で自動スケーリング)

# (F1, B1, F2, B2, F3, B3, 有声ゲイン, ノイズゲイン, 継続ms, ピッチ倍率)
PHONEMES = {
    "_":  (0,    100, 0,    100, 0,    100, 0.0,  0.0,  40,  1.0),
    # 母音
    "a":  (750,   80, 1250, 110, 2600, 140, 1.0,  0.0, 150,  1.00),
    "i":  (300,   60, 2250, 120, 3000, 150, 1.0,  0.0, 140,  1.02),
    "u":  (350,   70, 1300, 110, 2400, 140, 1.0,  0.0, 140,  1.00),
    "e":  (500,   70, 1950, 110, 2650, 140, 1.0,  0.0, 150,  1.00),
    "o":  (500,   70,  900, 100, 2450, 140, 1.0,  0.0, 150,  0.98),
    # 鼻音・撥音
    "N":  (260,   90, 1200, 150, 2300, 180, 0.75, 0.0, 150,  0.95),
    "n":  (300,   90, 1600, 140, 2500, 180, 0.65, 0.0,  70,  1.00),
    # 弾き音・半母音
    "r":  (420,  100, 1500, 150, 2350, 180, 0.55, 0.05, 55,  0.98),
    "y":  (300,   70, 2100, 120, 2900, 150, 0.85, 0.0,  65,  1.04),
    # 有声破裂・摩擦
    "g":  (250,  100, 1500, 160, 2400, 200, 0.35, 0.08, 60,  0.96),
    "dz": (240,   90, 1700, 200, 2800, 260, 0.80, 0.15, 25,  0.96),
    "z":  (260,   80, 2300, 220, 3400, 320, 0.80, 0.30, 45,  0.98),
    # 無声摩擦・破擦・破裂
    "s":  (0,    200, 2600, 400, 3400, 450, 0.0,  0.25, 110, 1.00),
    "h":  (550,  160, 1300, 220, 2600, 260, 0.0,  0.35,  85, 1.00),
    "k":  (0,    200, 1800, 300, 2800, 350, 0.8,  0.45,  65, 1.00),
    "ch": (0,    200, 2400, 320, 3300, 380, 0.0,  0.25,  85, 1.00),
}

# 数字 -> 音素列 (0〜9)
DIGITS = {
    "0": (("dz", 1.08, 1.08), ("z", 1.08, 1.08), ("e", 1.10, 1.02), ("r", 0.98, 0.95), ("o", 0.96, 0.86)),
    "1": (("i",  0.96, 1.02), "_", ("ch", 1.06, 1.06), ("i", 1.06, 0.94)),
    "2": (("n",  1.05, 1.08), ("i", 1.08, 0.88)),
    "3": (("s",  1.00, 1.00), ("a", 1.06, 1.02), ("N", 0.98, 0.86)),
    "4": (("y",  1.06, 1.08), ("o", 1.08, 0.96), ("N", 0.94, 0.84)),
    "5": (("g",  1.06, 1.08), ("o", 1.08, 0.98), ("o", 1.08, 0.90)),
    "6": (("r",  0.96, 1.00), ("o", 1.00, 1.04), "_", ("k", 0.80, 1.00), ("u", 0.96, 0.86)),
    "7": (("n",  1.06, 1.08), ("a", 1.08, 1.04), ("n", 0.96, 0.94), ("a", 0.94, 0.86)),
    "8": (("h",  1.00, 1.00), ("a", 0.98, 1.04), "_", ("ch", 1.06, 1.06), ("i", 1.06, 0.92)),
    "9": (("k",  1.00, 1.00), ("y", 1.08, 1.10), ("u", 1.10, 0.98), ("u", 0.96, 0.84)),
}

# 状態配列 (array("i", 25)) のインデックス定義
_S_A10   = const(0)
_S_A11   = const(1)
_S_A12   = const(2)
_S_Y11   = const(3)
_S_Y12   = const(4)
_S_A20   = const(5)
_S_A21   = const(6)
_S_A22   = const(7)
_S_Y21   = const(8)
_S_Y22   = const(9)
_S_A30   = const(10)
_S_A31   = const(11)
_S_A32   = const(12)
_S_Y31   = const(13)
_S_Y32   = const(14)
_S_PHASE = const(15)
_S_PINC  = const(16)
_S_ISTEP = const(17)
_S_LFSR  = const(18)
_S_VGAIN = const(19)
_S_NGAIN = const(20)
_S_GAIN  = const(21)
_S_DPOS  = const(22)
_S_DLEN  = const(23)
_S_FLEN  = const(24)
_S_LEN   = const(25)


@micropython.viper
def _synth_chunk_viper(dst: ptr8, dst_off: int, count: int, st: ptr32):  # type:ignore
    """Q14固定小数点で count サンプル分をゼロアロケーション合成する"""
    a10: int = st[_S_A10]
    a11: int = st[_S_A11]
    a12: int = st[_S_A12]
    y11: int = st[_S_Y11]
    y12: int = st[_S_Y12]
    a20: int = st[_S_A20]
    a21: int = st[_S_A21]
    a22: int = st[_S_A22]
    y21: int = st[_S_Y21]
    y22: int = st[_S_Y22]
    a30: int = st[_S_A30]
    a31: int = st[_S_A31]
    a32: int = st[_S_A32]
    y31: int = st[_S_Y31]
    y32: int = st[_S_Y32]

    phase: int = st[_S_PHASE]
    pinc: int = st[_S_PINC]
    istep: int = st[_S_ISTEP]
    lfsr: int = st[_S_LFSR]
    vg: int = st[_S_VGAIN]
    ng: int = st[_S_NGAIN]
    gain: int = st[_S_GAIN]
    d_pos: int = st[_S_DPOS]
    d_len: int = st[_S_DLEN]
    f_len: int = st[_S_FLEN]
    fade_out_start: int = d_len - f_len

    for k in range(count):
        src: int = 0
        if vg > 0:
            voiced: int = (phase >> 9) - 16384
            bit: int = ((lfsr >> 0) ^ (lfsr >> 2) ^ (lfsr >> 3) ^ (lfsr >> 5)) & 1
            lfsr = (lfsr >> 1) | (bit << 15)
            breath: int = ((lfsr - 32768) * 492) >> 15
            src += ((voiced * vg) >> 14) + breath

        phase += pinc
        if phase >= 16777216:
            phase -= 16777216
        pinc += istep

        if ng > 0:
            bit2: int = ((lfsr >> 0) ^ (lfsr >> 2) ^ (lfsr >> 3) ^ (lfsr >> 5)) & 1
            lfsr = (lfsr >> 1) | (bit2 << 15)
            noise: int = (lfsr - 32768) >> 1
            src += (noise * ng) >> 14

        y1: int = (a10 * src + a11 * y11 + a12 * y12 + 8192) >> 14
        y12 = y11
        y11 = y1
        y2: int = (a20 * src + a21 * y21 + a22 * y22 + 8192) >> 14
        y22 = y21
        y21 = y2
        y3: int = (a30 * src + a31 * y31 + a32 * y32 + 8192) >> 14
        y32 = y31
        y31 = y3

        ymix: int = (y1 * 9830 + y2 * 4915 + y3 * 3277 + 8192) >> 14
        val: int = (ymix * gain + 8192) >> 14
        if val > 16384:
            val = 16384
        elif val < -16384:
            val = -16384

        s: int = (val * 120) >> 14
        if f_len > 0:
            if d_pos < f_len:
                s = (s * d_pos) // f_len
            elif d_pos >= fade_out_start:
                s = (s * (d_len - 1 - d_pos)) // f_len

        v: int = 128 + s
        if v < 0:
            v = 0
        elif v > 255:
            v = 255
        dst[dst_off + k] = v
        d_pos += 1

    st[_S_Y11] = y11
    st[_S_Y12] = y12
    st[_S_Y21] = y21
    st[_S_Y22] = y22
    st[_S_Y31] = y31
    st[_S_Y32] = y32
    st[_S_PHASE] = phase
    st[_S_PINC] = pinc
    st[_S_LFSR] = lfsr
    st[_S_DPOS] = d_pos


@micropython.viper
def _fill_silence_viper(dst: ptr8, dst_off: int, count: int):  # type:ignore
    for k in range(count):
        dst[dst_off + k] = 128


def _calc_resonator_q14(freq, bw):
    if freq <= 0.0:
        return (0, 0, 0)
    r = math.exp(-math.pi * bw / FS)
    return (
        int(round((1.0 - r) * 16384.0)),
        int(round((2.0 * r * math.cos(2.0 * math.pi * freq / FS)) * 16384.0)),
        int(round(-(r * r) * 16384.0)),
    )


def _build_phoneme_table(formant_scale, speed):
    """起動時に全音素の Q14 フィルタ係数とサンプル数を事前計算する"""
    table = {}
    for code, p in PHONEMES.items():
        f1, b1, f2, b2, f3, b3, v_gain, n_gain, dur_ms, pitch_mul = p
        n_samples = int((dur_ms * FS) / (1000.0 * speed))
        if n_samples < 8:
            n_samples = 8

        if code == "_":
            coeffs = None
        else:
            sf1 = min(f1 * formant_scale, 3600.0) if f1 > 0 else 0.0
            sf2 = min(f2 * formant_scale, 3600.0) if f2 > 0 else 0.0
            sf3 = min(f3 * formant_scale, 3600.0) if f3 > 0 else 0.0
            c1 = _calc_resonator_q14(sf1, b1 * 1.6)
            c2 = _calc_resonator_q14(sf2, b2 * 1.4)
            c3 = _calc_resonator_q14(sf3, b3 * 1.3)
            coeffs = (c1[0], c1[1], c1[2], c2[0], c2[1], c2[2], c3[0], c3[1], c3[2])

        table[code] = (
            n_samples,
            coeffs,
            int(round(v_gain * 16384.0)),
            int(round(n_gain * 16384.0)),
            pitch_mul,
        )
    return table


class _DigitSynthReader:
    """AudioWorker の stream_reader I/F (read_pcm / close) を満たす軽量ストリーム合成器"""

    def __init__(self, digits_str, ph_table, base_f0, gain_q14, gap_samples):
        self._digits = tuple(DIGITS[ch] for ch in digits_str if ch in DIGITS)
        self._ph_table = ph_table
        self._base_f0 = base_f0
        self._gap_samples = gap_samples

        self._st = array("i", [0] * _S_LEN)
        self._st[_S_GAIN] = gain_q14
        self._st[_S_LFSR] = 0xACE1

        self._d_idx = 0
        self._cur_seq = None
        self._p_idx = 0
        self._gap_rem = 0
        self._ph_rem = 0
        self._eof = (len(self._digits) == 0)

    def _start_next_digit(self):
        if self._d_idx >= len(self._digits):
            self._eof = True
            return False

        seq = self._digits[self._d_idx]
        self._d_idx += 1
        self._cur_seq = seq
        self._p_idx = 0

        st = self._st
        for i in range(16):  # a10..y32, phase を一括ゼロクリア
            st[i] = 0

        ph_table = self._ph_table
        total = 0
        for item in seq:
            code = item[0] if isinstance(item, tuple) else item
            total += ph_table[code][0]
        st[_S_DPOS] = 0
        st[_S_DLEN] = total
        st[_S_FLEN] = min(FADE_SAMPLES, total >> 2)
        return self._start_next_phoneme()

    def _start_next_phoneme(self):
        seq = self._cur_seq
        if seq is None or self._p_idx >= len(seq):
            self._cur_seq = None
            if self._d_idx < len(self._digits):
                self._gap_rem = self._gap_samples
            else:
                self._eof = True
            return False

        item = seq[self._p_idx]
        self._p_idx += 1
        if isinstance(item, tuple):
            code, p_start, p_end = item
        else:
            code, p_start, p_end = item, 1.0, 1.0

        n_samples, coeffs, vg_q14, ng_q14, pitch_mul = self._ph_table[code]
        st = self._st
        if coeffs is not None:
            st[_S_A10] = coeffs[0]
            st[_S_A11] = coeffs[1]
            st[_S_A12] = coeffs[2]
            st[_S_A20] = coeffs[3]
            st[_S_A21] = coeffs[4]
            st[_S_A22] = coeffs[5]
            st[_S_A30] = coeffs[6]
            st[_S_A31] = coeffs[7]
            st[_S_A32] = coeffs[8]

        st[_S_VGAIN] = vg_q14
        st[_S_NGAIN] = ng_q14
        inc_start = int(round(((self._base_f0 * pitch_mul * p_start) / FS) * 16777216.0))
        inc_end   = int(round(((self._base_f0 * pitch_mul * p_end) / FS) * 16777216.0))
        st[_S_PINC]  = inc_start
        st[_S_ISTEP] = (inc_end - inc_start) // n_samples
        self._ph_rem = n_samples
        return True

    def read_pcm(self, mv):
        cap = len(mv)
        written = 0

        while written < cap and not self._eof:
            gap_rem = self._gap_rem
            if gap_rem > 0:
                take = cap - written
                if take > gap_rem:
                    take = gap_rem
                _fill_silence_viper(mv, written, take)
                written += take
                self._gap_rem = gap_rem - take
                continue

            if self._ph_rem <= 0:
                if self._cur_seq is not None:
                    if not self._start_next_phoneme():
                        continue
                else:
                    if not self._start_next_digit():
                        break

            count = cap - written
            if count > self._ph_rem:
                count = self._ph_rem
            _synth_chunk_viper(mv, written, count, self._st)
            self._ph_rem -= count
            written += count

        if not self._eof and self._gap_rem == 0 and self._ph_rem <= 0:
            if (
                self._cur_seq is not None
                and self._p_idx >= len(self._cur_seq)
                and self._d_idx >= len(self._digits)
            ):
                self._cur_seq = None
                self._eof = True

        return written, self._eof

    def close(self):
        self._cur_seq = None
        self._eof = True


class TcidSynthPlugin:
    def __init__(self, base_f0=BASE_F0, formant_scale=FORMANT_SCALE,
                 speed=SPEED, master_gain=MASTER_GAIN, gap_ms=GAP_MS):
        self.base_f0 = float(base_f0)
        self.formant_scale = float(formant_scale)
        self.speed = float(speed)
        self.gain_q14 = int(round(float(master_gain) * 2.2 * 16384.0))
        self.gap_samples = max(0, int((gap_ms * FS) / (1000.0 * self.speed)))
        self._ph_table = _build_phoneme_table(self.formant_scale, self.speed)

    def open_digits(self, digits_str):
        return _DigitSynthReader(
            digits_str,
            self._ph_table,
            self.base_f0,
            self.gain_q14,
            self.gap_samples,
        )


def create(**kwargs):
    """main.py から呼ばれるプラグイン生成エントリポイント"""
    return TcidSynthPlugin(**kwargs)