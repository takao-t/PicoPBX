import machine
import time
import math
import array

# --- 設定 ---
ADC_PIN = 26
adc = machine.ADC(ADC_PIN)

SAMPLE_RATE = 8000  # サンプリング周波数 (8kHz)
N_SAMPLES = 205     # 1ブロックのサンプル数 (約25.6ms分)
#THRESHOLD = 15000000 # 判定閾値（1500万）
THRESHOLD = 150_000_000

REQUIRED_MATCHES = 2 # デバウンス設定: 連続で何回同じ文字と判定されたら確定するか（2〜3推奨）

# デバッグ用
DEBUG_POWER = False

# DTMF周波数定義
ROW_FREQS = [697, 770, 852, 941]
COL_FREQS = [1209, 1336, 1477, 1633]

DTMF_MATRIX = [
    ['1', '2', '3', 'A'],
    ['4', '5', '6', 'B'],
    ['7', '8', '9', 'C'],
    ['*', '0', '#', 'D']
]

# --- 初期化処理 ---
samples = array.array('H', [0] * N_SAMPLES)

def get_coeff(freq):
    return 2.0 * math.cos(2.0 * math.pi * freq / SAMPLE_RATE)

row_coeffs = [get_coeff(f) for f in ROW_FREQS]
col_coeffs = [get_coeff(f) for f in COL_FREQS]

# --- コア関数 ---

@micropython.native
def sample_adc(adc_obj, buf):
    """8kHz(125us間隔)で正確にADCからサンプリングを行う"""
    next_t = time.ticks_us()
    for i in range(len(buf)):
        buf[i] = adc_obj.read_u16()
        next_t = time.ticks_add(next_t, 125)
        while time.ticks_diff(next_t, time.ticks_us()) > 0:
            pass

@micropython.native
def goertzel(buf, coeff, mean_val):
    """指定された係数の周波数成分のパワー（エネルギー）を計算"""
    s_prev = 0.0
    s_prev2 = 0.0
    for val in buf:
        s = (val - mean_val) + coeff * s_prev - s_prev2
        s_prev2 = s_prev
        s_prev = s
    return s_prev**2 + s_prev2**2 - coeff * s_prev * s_prev2

# --- メインループ ---
print("DTMF Decoder Started. Listening on ADC0 (GPIO26)...")

tentative_char = None  # 現在連続で検出中の文字（仮）
match_count = 0        # 連続検出回数
confirmed_char = None  # 確定済み文字（押しっぱなし防止用）

while True:
    # 1. データのサンプリング
    sample_adc(adc, samples)

    # 2. DCバイアスの除去用に平均値を計算
    mean_val = sum(samples) / N_SAMPLES

    # 3. 各DTMF周波数のパワーを計算
    row_powers = [goertzel(samples, c, mean_val) for c in row_coeffs]
    col_powers = [goertzel(samples, c, mean_val) for c in col_coeffs]

    # 4. 最大パワーを持つ行と列を特定
    max_row_power = max(row_powers)
    max_col_power = max(col_powers)

    if DEBUG_POWER:
        print(f"Row Max: {max_row_power:e} | Col Max: {max_col_power:e}")

    # 5. 判定とデバウンス処理
    if max_row_power > THRESHOLD and max_col_power > THRESHOLD:
        row_idx = row_powers.index(max_row_power)
        col_idx = col_powers.index(max_col_power)
        char = DTMF_MATRIX[row_idx][col_idx]

        # 前回と同じ文字が検出された場合
        if char == tentative_char:
            match_count += 1
            # 指定回数連続で一致したら確定
            if match_count == REQUIRED_MATCHES:
                if char != confirmed_char:
                    print("Decoded DTMF:", char)
                    confirmed_char = char  # 押しっぱなしによる連続出力を防ぐ
        else:
            # 違う文字が来た場合はカウントをリセットして仮文字を更新
            tentative_char = char
            match_count = 1

    else:
        # 信号が無くなった（ボタンを離した、または無音）場合、状態をすべてリセット
        tentative_char = None
        match_count = 0
        confirmed_char = None