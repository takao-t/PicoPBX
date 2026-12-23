import machine
import time
import gc
import struct
import math

CARRIER = 125_000
MAXDIGITS = 8
CENTER = 128          # Unsigned 8-bit の無音（中間）レベル
CENTER_U16 = 128 << 8 # 32768 (中間電位)
FADE_SAMPLES = 80     # 80サンプル = 10ms (8kHz時) のフェード長
GAP_SAMPLES = 240     # 桁間の無音（240サンプル = 30ms、不要なら0）

# シフトレジスタ(4094) 制御ピン
DATA_PIN  = machine.Pin(19, machine.Pin.OUT)
LATCH_PIN = machine.Pin(20, machine.Pin.OUT)
CLOCK_PIN = machine.Pin(18, machine.Pin.OUT)


def shift_out(data_int):
    LATCH_PIN.value(0)
    for i in range(8):
        CLOCK_PIN.value(0)
        bit = (data_int >> (7 - i)) & 1
        DATA_PIN.value(bit)
        CLOCK_PIN.value(1)
    LATCH_PIN.value(1)

def ramp_pwm(pwm_obj, start_duty, end_duty, duration_ms=80):
    """S字カーブ(コサイン補間)でデューティ比を滑らかに変更する"""
    steps = duration_ms * 2  # 0.5ms (500us) ごとに更新
    diff = end_duty - start_duty
    for i in range(1, steps + 1):
        # 0.0 〜 1.0 のS字カーブ係数を計算
        progress = (1.0 - math.cos(math.pi * i / steps)) * 0.5
        duty = int(start_duty + diff * progress)
        pwm_obj.duty_u16(duty)
        time.sleep_us(500)

def read_wav_pcm(filename):
    """WAVファイルから 'data' チャンクの正確な範囲だけをbytearrayで取得する"""
    with open(filename, "rb") as f:
        if f.read(4) != b"RIFF":
            raise ValueError("Not a WAV file")
        f.seek(12)
        # 'data' チャンクを探す（LIST等の不要チャンクをスキップ）
        while True:
            header = f.read(8)
            if len(header) < 8:
                raise ValueError("data chunk not found")
            chunk_id, chunk_size = struct.unpack("<4sI", header)
            if chunk_id == b"data":
                return bytearray(f.read(chunk_size))
            # 他のチャンクなら読み飛ばす（奇数サイズ時のパディング考慮）
            f.seek(chunk_size + (chunk_size & 1), 1)

def apply_micro_fade(buf, fade_len=FADE_SAMPLES):
    """先頭と末尾を中間電位(128)へ滑らかに繋ぐインプレース処理"""
    n = len(buf)
    fl = min(fade_len, n // 2)
    for i in range(fl):
        # フェードイン (128 -> 元の波形)
        s_in = buf[i]
        buf[i] = CENTER + ((s_in - CENTER) * i) // fl

        # フェードアウト (元の波形 -> 128)
        idx_out = n - 1 - i
        s_out = buf[idx_out]
        buf[idx_out] = CENTER + ((s_out - CENTER) * i) // fl

# 数字読み上げ処理
def say_digits(digits):
    audio_data = bytearray()
    gap = bytes([CENTER] * GAP_SAMPLES)

    for digits_count, char in enumerate(digits):
        if digits_count >= MAXDIGITS:
            break

        chunk = read_wav_pcm("digit" + char + ".wav")
        apply_micro_fade(chunk)

        audio_data.extend(chunk)
        if GAP_SAMPLES > 0:
            audio_data.extend(gap)

    period_us = 1_000_000 // 8000

    gc.collect()
    gc.disable()

    next_time = time.ticks_us()
    try:
        for sample in audio_data:
            pwm.duty_u16(sample << 8)
            next_time = time.ticks_add(next_time, period_us)
            while time.ticks_diff(next_time, time.ticks_us()) > 0:
                pass
    finally:
        pwm.duty_u16(CENTER << 8)
        gc.enable()

shift_out(0)

# ピン設定とPWM初期化
pwm = machine.PWM(machine.Pin(5), freq=CARRIER, duty_u16=0)
# 80msかけて 0V → 中間電位(32768) へ滑らかに立ち上げる
ramp_pwm(pwm, 0, CENTER_U16, duration_ms=80)

print("1")
say_digits("201")
time.sleep(1)
print("2")
say_digits("20261201")

ramp_pwm(pwm, CENTER_U16, 0, duration_ms=80)