import machine
import time
import gc

CARRIER = 125_000
MAXDIGITS = 8

# Switchboard制御用
# シフトレジスタ(4094) 制御ピン
DATA_PIN  = machine.Pin(19, machine.Pin.OUT)
LATCH_PIN = machine.Pin(20, machine.Pin.OUT)
CLOCK_PIN = machine.Pin(18, machine.Pin.OUT)

# ピン設定とPWM初期化
pwm = machine.PWM(machine.Pin(5))

# シフトレジスタへのデータ送信(SPIは使わない)
def shift_out(data_int):
    """
    8ビットのデータをビットバンギングで送信(MSBファースト)
    """
    LATCH_PIN.value(0)
    for i in range(8):
        CLOCK_PIN.value(0)
        # MSBファースト: ビット7から順番に送信
        bit = (data_int >> (7 - i)) & 1
        DATA_PIN.value(bit)
        CLOCK_PIN.value(1)
    LATCH_PIN.value(1)


# 引数指定された数字を読み上げ
def say_digits(digits):
    pwm.freq(CARRIER)

    # オーディオデータ用バッファ
    audio_data = b""
    digits_count = 0

    for char in digits:
        # 最大桁数になったら終了
        if digits_count > MAXDIGITS:
            break
        # 数字の音声ファイルをオープン
        # ファイル名は digit0.wav のかたち
        with open("digit" + char + ".wav", "rb") as f:
            # ヘッダをスキップ
            f.seek(44)
            # Picoのメモリが十分あるので結合して保持
            # 数字1文字分で6KB未満なので8桁までなら問題なさそう
            audio_data = audio_data + f.read()
            digits_count = digits_count + 1

    period_us = 1_000_000 // 8000

    # ノイズ防止のため再生中はGCを一時停止
    gc.collect()
    gc.disable()

    next_time = time.ticks_us()
    try:
        for sample in audio_data:
            # 8bit (0-255) を 16bit (0-65535) スケールに変換して出力
            pwm.duty_u16(sample << 8)

            # 正確なサンプリング周期（125us）を待機
            next_time = time.ticks_add(next_time, period_us)
            while time.ticks_diff(next_time, time.ticks_us()) > 0:
                pass
    finally:
        # 無音（中間電位または0）に戻してGC再開
        pwm.duty_u16(32767)
        gc.enable()

# 音声交換スイッチをオフ
shift_out(0)

print(f"1")
say_digits("201")
time.sleep(1)
print(f"2")
say_digits("20261201")
