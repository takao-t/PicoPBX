# !/bin/sh
#
# Sample NetRadio to UDP stream.
# Sample station : FluxFM chill hop
# Target Pico PBX's IP address and port must be change.
#

ffmpeg -re \
  -reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5 \
  -i "https://streams.fluxfm.de/Chillhop/mp3-128/streams.fluxfm.de/" \
  -vn \
  -af "volume=0.8" \
  -f u8 -acodec pcm_u8 -ar 8000 -ac 1 udp://192.168.1.50:5000?pkt_size=512