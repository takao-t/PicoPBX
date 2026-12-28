# Pico PBX ブリッジ(pbx_bridge.py)

2台のPico PBXをネットワーク経由で相互接続し、内線通話を可能にします。DPULEXモードを使い相互に通話します。このpbx_bridge.pyが外部の交換機の機能を提供します。

## シナリオ

* PBX1とPBX2があり、それぞれに内線201,202を持っているものとします。
* PBX1からはプレフィクス`2`を付けてPBX2に向けて発信
* PBX2からはプレフィクス`1`を付けてPBX1に向けて発信
* Pico PBX自体にはプレフィクスの概念はないので、それぞれ`2201`,`1201`のようにダイヤル

## プランニング
Pico PBX自体は「相手側に」ダイヤルするという概念はないので、全内線番号をDUPLEXのポート番号として識別します。例えば以下のように計画します。
|PBX|内線番号|ポート番号|
|-----|-----|-----|
|1|201|5011|
|1|202|5012|
|2|201|5021|
|2|202|5022|

## 設定
### PBX1
* VEXT 2201 DUPLEX:5021
* VEXT 2202 DUPLEX:5022
### PBX2
* VEXT 1201 DUPLEX:5011
* VEXT 1202 DUPLEX:5012
### pbx_bridge.py
それぞれのPico PBXのIPアドレス、管理インタフェースのポート番号、トークンを設定します。
```
PBX_CONFIGS = {
    1: {
        "host": "192.168.1.10",
        "mgmt_port": 5050,
        "token": "my-secret-token",     # PBX1の管理IFトークン
    },
    2: {
        "host": "192.168.1.20",
        "mgmt_port": 5050,
        "token": "my-secret-token",     # PBX2の管理IFトークン
    },
}
```
先ほどの計画に基づき、それぞれの内線情報を設定します。remote_vextは『相手からみた』場合の番号になります。
```
# 内線とUDPポート・他PBX向け仮想内線番号のマッピング
EXT_TABLE: Dict[Tuple[int, str], Dict[str, Any]] = {
    (1, "201"): {"port": 5011, "remote_vext": "1201"},
    (1, "202"): {"port": 5012, "remote_vext": "1202"},
    (2, "201"): {"port": 5021, "remote_vext": "2201"},
    (2, "202"): {"port": 5022, "remote_vext": "2202"},
}
```
あとは通常通り、Python3 ./pbx_bridge.py で実行してお試しください。
