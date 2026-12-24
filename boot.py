# boot.py
from machine import Pin
Pin(0, Pin.OUT, value=1)  # UART0 TX を最速でアイドル状態(High)に固定