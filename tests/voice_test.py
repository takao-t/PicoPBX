from machine import Pin, PWM
import time
import math

# --- 元コードの L1 ピン定義 ---
L1_SHK  = 2
L1_FR   = 3
L1_RM   = 4
L1_TONE = 5

CARRIER   = 125_000   # PWMキャリア周波数 (125kHz)
FS        = 8000      # サンプリング周波数 (8kHz)
PERIOD_US = 125       # 1 / 8000秒

# 音量・ピッチ調整（聴きながら好みで変更してください）
MASTER_GAIN   = 0.65   # 0.1 ~ 1.0 (歪む場合は下げる)
BASE_F0       = 240.0  # 220〜250Hz くらいが女性域
FORMANT_SCALE = 1.22   # 1.15〜1.22 くらいで聴き比べる（1.5は高すぎてクランプされます）
SPEED         = 1.4

# SMPSをPWMモード固定にしてノイズ低減（Pico 2 W / Pico 2 両対応）
try:
    Pin("WL_GPIO1", Pin.OUT, value=1)
except (ValueError, OSError):
    Pin(23, Pin.OUT, value=1)

shk = Pin(L1_SHK, Pin.IN, Pin.PULL_DOWN)
fr  = Pin(L1_FR, Pin.OUT, value=0)
rm  = Pin(L1_RM, Pin.OUT, value=0)
pwm = PWM(Pin(L1_TONE))
pwm.freq(CARRIER)
pwm.duty_u16(0)

# --- 2次共振フィルタ (ホルマント用) ---
class Resonator:
    __slots__ = ("a0", "a1", "a2", "y1", "y2")
    def __init__(self):
        self.a0 = 0.0
        self.a1 = 0.0
        self.a2 = 0.0
        self.y1 = 0.0
        self.y2 = 0.0

    def reset(self):
        self.y1 = 0.0
        self.y2 = 0.0

    def set_params(self, freq, bw):
        if freq <= 0:
            self.a0 = self.a1 = self.a2 = 0.0
            return
        r = math.exp(-math.pi * bw / FS)
        self.a2 = -(r * r)
        self.a1 = 2.0 * r * math.cos(2.0 * math.pi * freq / FS)
        self.a0 = 1.0 - r

    def process(self, x):
        y = self.a0 * x + self.a1 * self.y1 + self.a2 * self.y2
        self.y2 = self.y1
        self.y1 = y
        return y

# --- 日本語音素パラメータ ---
# (F1, B1, F2, B2, F3, B3, 有声ゲイン, ノイズゲイン, 継続ms, ピッチ倍率)
PHONEMES = {
    "_":  (0,    100, 0,    100, 0,    100, 0.0,  0.0,  40,  1.0),  # 無音
    # 母音
    "a":  (750,   80, 1250, 110, 2600, 140, 1.0,  0.0, 150,  1.00),
    "i":  (300,   60, 2250, 120, 3000, 150, 1.0,  0.0, 140,  1.02),
    "u":  (350,   70, 1300, 110, 2400, 140, 1.0,  0.0, 140,  1.00),
    "e":  (500,   70, 1950, 110, 2650, 140, 1.0,  0.0, 150,  1.00),
    "o":  (500,   70,  900, 100, 2450, 140, 1.0,  0.0, 150,  0.98),
    # 鼻音・撥音
    "N":  (260,   90, 1200, 150, 2300, 180, 0.75, 0.0, 150,  0.95),  # ん
    "n":  (300,   90, 1600, 140, 2500, 180, 0.65, 0.0,  70,  1.00),  # な・に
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

# 数字 -> 音素列の対応 (0〜9)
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

# --- 合成器 ---
class FormantSynth:

    def __init__(self, pwm_obj):
        self.pwm = pwm_obj
        self.f1 = Resonator()
        self.f2 = Resonator()
        self.f3 = Resonator()
        self.phase = 0.0
        self.lfsr = 0xACE1
        # 1桁分まるごと入れるバッファ（最大約750ms @ 8kHz = 6000バイト）
        self._buf = bytearray(6000)

    def _noise(self):
        bit = ((self.lfsr >> 0) ^ (self.lfsr >> 2) ^ (self.lfsr >> 3) ^ (self.lfsr >> 5)) & 1
        self.lfsr = (self.lfsr >> 1) | (bit << 15)
        return (self.lfsr / 32768.0) - 1.0

    def reset(self):
        self.f1.reset()
        self.f2.reset()
        self.f3.reset()
        self.phase = 0.0

    def ramp_to_center(self):
        for i in range(0, 32768, 256):
            self.pwm.duty_u16(i)
            time.sleep_us(200)
        self.pwm.duty_u16(32768)

    def ramp_to_zero(self):
        for i in range(32768, -1, -256):
            self.pwm.duty_u16(i if i > 0 else 0)
            time.sleep_us(200)
        self.pwm.duty_u16(0)

    @micropython.native
    def _synth_phoneme_append(self, code, offset, p_start=1.0, p_end=None):
        """1音素分を self._buf[offset:] に追記し、新しい offset を返す（フェードなし）"""
        f1, b1, f2, b2, f3, b3, v_gain, n_gain, dur_ms, pitch_mul = PHONEMES[code]
        if p_end is None:
            p_end = p_start

        if code != "_":
            sf1 = min(f1 * FORMANT_SCALE, 3600) if f1 > 0 else 0
            sf2 = min(f2 * FORMANT_SCALE, 3600) if f2 > 0 else 0
            sf3 = min(f3 * FORMANT_SCALE, 3600) if f3 > 0 else 0

            self.f1.set_params(sf1, b1 * 1.6)
            self.f2.set_params(sf2, b2 * 1.4)
            self.f3.set_params(sf3, b3 * 1.3)

        n_samples = int((dur_ms * FS) / (1000 * SPEED))
        if n_samples < 8:
            n_samples = 8

        buf = self._buf
        if offset + n_samples > len(buf):
            n_samples = len(buf) - offset
            if n_samples <= 0:
                return offset

        inc_start = (BASE_F0 * pitch_mul * p_start) / FS
        inc_end   = (BASE_F0 * pitch_mul * p_end) / FS
        inc_step  = (inc_end - inc_start) / n_samples
        phase_inc = inc_start
        gain = MASTER_GAIN * 2.2

        for i in range(n_samples):
            if v_gain > 0.0:
                voiced = 2.0 * self.phase - 1.0
            else:
                voiced = 0.0

            self.phase += phase_inc
            if self.phase >= 1.0:
                self.phase -= 1.0
            phase_inc += inc_step

            breath = self._noise() * 0.03 if v_gain > 0.0 else 0.0
            noise  = self._noise() if n_gain > 0.0 else 0.0
            src = voiced * v_gain + noise * n_gain + breath

            y = (self.f1.process(src) * 0.60 +
                 self.f2.process(src) * 0.30 +
                 self.f3.process(src) * 0.20)

            val = y * gain
            if val > 1.0:
                val = 1.0
            elif val < -1.0:
                val = -1.0

            buf[offset + i] = 128 + int(val * 120)

        return offset + n_samples

    def _apply_edge_fade(self, length, fade_len=48):
        """1桁分の先頭と末尾だけにマイクロフェードをかける"""
        buf = self._buf
        fl = min(fade_len, length // 4)
        for i in range(fl):
            s = buf[i] - 128
            buf[i] = 128 + (s * i) // fl
            j = length - 1 - i
            s2 = buf[j] - 128
            buf[j] = 128 + (s2 * i) // fl

    def _play_buf(self, length, stop_check=None):
        buf = self._buf
        duty_u16 = self.pwm.duty_u16
        ticks_us = time.ticks_us
        ticks_add = time.ticks_add
        ticks_diff = time.ticks_diff

        next_t = ticks_us()
        for i in range(length):
            if (i & 63) == 0 and stop_check and stop_check():
                return False
            duty_u16(buf[i] << 8)
            next_t = ticks_add(next_t, PERIOD_US)
            while ticks_diff(next_t, ticks_us()) > 0:
                pass
        return True

    def say_digits(self, digits_str, gap_ms=180, stop_check=None):
        gap_ms = int(gap_ms / SPEED)
        self.ramp_to_center()
        try:
            for ch in digits_str:
                seq = DIGITS.get(ch)
                if not seq:
                    continue
                self.reset()
                offset = 0
                for item in seq:
                    if isinstance(item, tuple):
                        ph, p_start, p_end = item
                    else:
                        ph, p_start, p_end = item, 1.0, 1.0
                    offset = self._synth_phoneme_append(ph, offset, p_start=p_start, p_end=p_end)

                self._apply_edge_fade(offset, fade_len=48)
                if not self._play_buf(offset, stop_check=stop_check):
                    return

                t0 = time.ticks_ms()
                while time.ticks_diff(time.ticks_ms(), t0) < gap_ms:
                    if stop_check and stop_check():
                        return
                    time.sleep_ms(5)
        finally:
            self.ramp_to_zero()

# --- メインループ ---
synth = FormantSynth(pwm)
print("=== Formant Synth Demo (L1: GPIO5, bytearray) ===")
print("Pick up the handset connected to L1 to hear 0-9.")

try:
    while True:
        if shk.value() == 1:
            time.sleep_ms(50)  # デバウンス
            if shk.value() == 1:
                print("[DEMO] Off-hook detected. Speaking...")
                time.sleep_ms(450)
                if shk.value() == 1:
                    stop_fn = lambda: shk.value() == 0
                    for s in ("0123456789","201", "202"):
                        if shk.value() == 0:
                            break
                        synth.say_digits(s, stop_check=stop_fn)
                    print("[DEMO] Done. Hang up to test again.")
                while shk.value() == 1:
                    time.sleep_ms(20)
                time.sleep_ms(50)
        time.sleep_ms(20)
except KeyboardInterrupt:
    pwm.duty_u16(0)
    print("\nStopped.")