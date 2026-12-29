# `pbx_mgmt_test.py` クイックスタートガイド

Pico 2W アナログ PBX の管理インタフェース（`mgmt_if`）拡張機能（`originate` の DUPLEX 外部着信、`dial` イベント＋`dial_route` による外部発信、およびポート競合・制約チェック）を動作確認するための CLI テストツールです。

## 動作環境

- Python 3（Debian trixie 等の標準環境）
- **追加パッケージ不要**（Python 標準ライブラリのみ使用）

## 事前準備

1. **PBX 側の設定確認（`wifi_config.json` または Web UI）**
   - `mgmt_port`: 管理 I/F の TCP ポートを有効化（例: `5050`）
   - `mgmt_allow`: テストを実行する PC の IP アドレスまたはサブネットを許可
   - `stream_allow`: テストを実行する PC の IP アドレスまたはサブネットを許可（DUPLEX 音声の送受信に必要）
   - `mgmt_token`: 認証トークンを設定している場合は実行時に `--token` で指定
2. **PC 側のファイアウォール確認**
   - `ufw` / `nftables` 等を有効にしている場合、テストに使用する UDP ポート（既定: `6000`〜`6200`）の着信を許可してください。

---

## 基本書式・共通オプション

```bash
python3 pbx_mgmt_test.py --host <PBX_IP> [共通オプション] <サブコマンド> [サブコマンドオプション]
```
|共通オプション|必須|既定値|説明|
|-----|-----|-----|-----|
|`--host`|○|—|Pico 2W PBX の IP アドレス|
|`--port`|—|`5050`|管理 I/F の TCP ポート番号|
|`--token`|—|""|管理 I/F の認証トークン（認証なしの場合は省略）|
|`--local-ip`|—|自動検出|PC 側の IPv4 アドレス（複数 NIC / VPN 環境では明示推奨）|
|`-v`,`--verbose`|—|OFF|送受信するすべての NDJSON メッセージを表示|
注: 接続中は PBX からの定期 Keepalive（ping）に対し自動的に pong を返します。

## 動作確認の手順（推奨順）
### 1. 自動チェック（受話器操作なし）
stat の疎通、不正 DUPLEX 書式の拒否、VEXT 予約ポートとの競合拒否、未待機時の dial_route 拒否、Line 4（ADC 非対応）の DUPLEX 拒否を一括検証します。

```
python3 pbx_mgmt_test.py --host 192.168.1.50 --port 5050 --token YOUR_TOKEN check
```
他回線の鳴動予約中ポート競合もあわせてテストする場合は --ring-conflict を追加します（Line 1〜3 のうち 1 回線が一瞬だけ鳴動し、直後に自動 hangup されます）。

```
python3 pbx_mgmt_test.py --host 192.168.1.50 --port 5050 --token YOUR_TOKEN \
  check --ring-conflict --test-port 6200
```

### 2. 外部着信テスト（inbound: originate → DUPLEX）

指定した内線（Line 1〜3）を鳴動させ、受話器を上げると双方向 UDP 通話へ移行します。終了時は電話機をオンフックするか、Ctrl+C で hangup を送信して終了します。
```
# エコーバックで双方向音声を確認（既定: 200ms 遅延で自分の声が返る）
python3 pbx_mgmt_test.py --host 192.168.1.50 --port 5050 --token YOUR_TOKEN \
  inbound --ext 11 --rx-port 6000 --audio echo

# 440Hz のテストトーンを下り送出し、上り音声レベル (rx_mad) を確認
python3 pbx_mgmt_test.py --host 192.168.1.50 --port 5050 --token YOUR_TOKEN \
  inbound --ext 11 --rx-port 6000 --audio tone --tone-hz 440

# Pico 側と PC 側で別ポートを使用（DUPLEX:6000:<PC_IP>:6001）
python3 pbx_mgmt_test.py --host 192.168.1.50 --port 5050 --token YOUR_TOKEN \
  inbound --ext 11 --rx-port 6000 --local-port 6001 --audio echo
```

|オプション|既定値|説明|
|-----|-----|-----|
|`--ext`|（必須）|呼び出す内線番号（Line 1〜3 のみ対応）|
|`--rx-port`|`6000`|Pico 側の UDP 待ち受けポート|
|`--local-port|`--rx-port` と同値|PC 側の UDP 待ち受けポート|
|`--timeout`|`20`|呼出タイムアウト秒数|
|`--audio`|`echo`|通話中の音声モード（echo / tone / none）|
|`--tone-hz`|440.0|tone モード時の正弦波周波数（Hz）|
|`--echo-delay-ms`|`200`|echo モード時の折り返し遅延（ms）|

### 3. 外部発信テスト（outbound: dial → dial_route）

管理 I/F に接続して待ち受け、内線（Line 1〜3）から 未設定の番号 をダイヤルした際の挙動を 4 パターン確認できます。起動時に stat から VEXT 予約ポートを取得し、空きポートを自動選択します。
```
# (a) DUPLEX 発信へルーティング（エコーバックで双方向通話）
python3 pbx_mgmt_test.py --host 192.168.1.50 --port 5050 --token YOUR_TOKEN \
  outbound --action duplex --base-port 6100 --audio echo

# (a') DUPLEX 確立後に 3 秒間だけ擬似呼出音 (tone rbt) を鳴らしてから通話へ移行
python3 pbx_mgmt_test.py --host 192.168.1.50 --port 5050 --token YOUR_TOKEN \
  outbound --action duplex --base-port 6100 --rbt-ms 3000 --audio echo

# (b) 即時拒否 (action="reject" -> NO_ROUTE)
python3 pbx_mgmt_test.py --host 192.168.1.50 --port 5050 --token YOUR_TOKEN \
  outbound --action reject

# (c) 3 秒タイムアウト検証 (無応答 -> dial_route_result: timeout -> NO_ROUTE)
python3 pbx_mgmt_test.py --host 192.168.1.50 --port 5050 --token YOUR_TOKEN \
  outbound --action timeout

# (d) VEXT 競合ポート指定時のエラー -> NO_ROUTE 検証
python3 pbx_mgmt_test.py --host 192.168.1.50 --port 5050 --token YOUR_TOKEN \
  outbound --action conflict
```

|オプション|既定値|説明|
|-----|-----|-----|
|`--action`|`duplex`|応答モード（duplex / reject / timeout / conflict）|
|`--base-port`|`6100`|自動割り当ての開始 UDP ポート（VEXT 予約ポートを自動回避）|
|`--local-port-offset`|`0`|PC 側 UDP ポートのオフセット（0 で Pico と同ポート）|
|`--reject-prefix`|""|指定プレフィックスの番号のみ reject を返す（例: 099）|
|`--conflict-port`|自動選択|action=conflict 時に指定するポート（省略時は VEXT ポート、無ければ 5000）|
|`--delay-ms`|`0`|dial 受信から dial_route 送信までの意図的な待機時間（ms）|
|`--rbt-ms`|`0`|DUPLEX 開始直後に tone rbt を鳴らす時間（ms, 0 で無効）|
|`--audio`|`echo`|通話中の音声モード（echo / tone / none）|

ヒント: Line 4 から未設定番号をダイヤルした場合は、管理 I/F が接続中でも即座に NO_ROUTE（routing_wait: false）となります。

### 4. イベント監視 & 対話シェル（monitor）

PBX からのイベントをリアルタイム表示しつつ、標準入力から手動コマンドを送信できます。外部連携プログラム開発時のプロトコル確認に便利です。

```
hpython3 pbx_mgmt_test.py --host 192.168.1.50 --port 5050 --token YOUR_TOKEN -v monitor
```
対話シェル内で使用できるコマンド:
```
stat
originate <from> <to> [timeout]
dial_route <line_id> <route_id> <duplex|reject> [to]
hangup <ext>
tone <ext> <dt|bt|rbt|stop> [ms]
raw <JSON文字列>
quit
```
入力例:
```
originate 11 DUPLEX:6000:192.168.1.10
dial_route 1 1 duplex DUPLEX:6100:192.168.1.10:6100
tone 11 rbt 3000
hangup 11
raw {"cmd": "subscribe", "events": ["dial", "line_state"]}
```
### トラブルシューティング
|症状|確認ポイント|
|-----|-----|
|接続直後に切断される / タイムアウトする|mgmt_port の設定値、mgmt_allow に PC の IP が含まれているか、--token が一致しているか確認してください。|
|originate / dial_route は成功するが受話器から音が聞こえない|stream_allow に PC の IP が含まれているか、および PC に複数 NIC がある場合は --local-ip で正しい IP を指定しているか確認してください。|
|rx=0 pkts のまま上り音声が届かない|PC 側のファイアウォールで --local-port（または --rx-port / --base-port）の UDP 着信がブロックされていないか確認してください。|
|未設定番号をダイヤルしても 3 秒待機せず即 NO_ROUTE になる|Line 4 から発信していないか、管理 I/F クライアントが認証済みで dial イベントを購読中か確認してください。|

# AI Notice
もし、AIにゲートウェイプログラムを書かせる場合には、この管理IFテスト用のPythonコードを見せてください。管理コードを見ることで効果的にコード作成ができるはずです。
