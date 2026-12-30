## API
WebUI有効時にはmain.pyのPBXメソッドに対応するAPIが用意されています。外部から制御する場合にはこのAPIが使えます。現在のコードでは要BASIC認証です。

Linux上で動かすクライアントを使ってPico PBXを制御したい場合には、以下のドキュメントをAIに読ませれば良さげなプログラムを作ってくれるはずです。

### APIエンドポイント一覧
|Method|Endpoint|概要|リクエスト（Query / Body）|レスポンス（200 OK）|主なエラー / 備考|
|-----|-----|-----|-----|-----|-----|
|GET|/api/status|PBXの現在状態を取得|なし|pbx.get_status() のJSON出力|-|
|POST|/api/reboot|PBXを再起動|なし（空JSON可）|{"ok": true, "msg": "Rebooting PBX..."}|応答送信および全クライアント切断後、300ms遅延して再起動|
|POST|/api/save/settings|PBX本体設定をFlashへ保存|なし（空JSON可）|{"ok": bool, "msg": string}|ok: false 時もHTTP 200を返却|
|POST|/api/save/vext|仮想内線設定をFlashへ保存|なし（空JSON可）|{"ok": bool, "msg": string}|ok: false 時もHTTP 200を返却|
|POST|/api/line/ext|物理回線の内線番号を変更（メモリ上）|JSON: {"line_id": int, "ext": string}|{"ok": bool, "msg": string}|400: パラメータ不正 / 永続化には /api/save/settings が必要|
|POST|/api/line/hotline|物理回線のホットラインを設定・解除（メモリ上）|JSON: {"line_id": int, "hotline": string / null}|{"ok": bool, "msg": string}|hotline が "" または null で解除 / 400: line_id 不正|
|POST|/api/line/tcid|物理回線のTCID設定を変更（メモリ上）|JSON: {"line_id": int, "tcid": bool / string}|{"ok": bool, "msg": string}|tcid が bool の場合 "ON" / "OFF" に変換 / 400: line_id 不正|
|POST|/api/vext/set|仮想内線を登録・更新（メモリ上）|JSON: {"ext": string, "file": string, "loop": bool}|{"ok": bool, "msg": string}|file 必須（WAV名または STREAM / STREAM:<port>）、loop 省略時 false / 400: file 未指定|
|POST|/api/vext/del|仮想内線を削除（メモリ上）|JSON: {"ext": string}|{"ok": bool, "msg": string}|永続化には /api/save/vext が必要|
|GET|/api/wavs|WAVファイル名一覧を取得|なし|["a.wav", "b.wav", ...]（ソート済み配列）|—|
|GET|/api/wavs/list|WAV詳細一覧とストレージ容量を取得|なし|{"ok": true, "free_bytes": int, "total_bytes": int, "files": [...]}files| 要素の構造は下記参照|
|GET|/api/wavs/download|指定WAVファイルをダウンロード|Query: name=<filename>|audio/wav バイナリ（Content-Disposition: attachment）|400: ファイル名不正 / 404: ファイル未存在|
|POST|/api/wavs/upload|WAVファイルをストリーミングアップロード|Query: name=<filename>Header: Content-Length (44B以上)Body: 生WAVバイナリ|{"ok": true, "msg": string, "name": string, "size": int, "reboot_recommended": bool}|先頭12Bで RIFF/WAVE 検証。既存ファイルは上書き。digit0.wav〜digit9.wav は reboot_recommended: true400: 名称不正・サイズ不足・非WAV409: 他アップロード中またはPBXビジー507: 空き容量不足（必要サイズ + 16KBマージン超過）500: 書込・リネーム失敗|
|POST|/api/wavs/delete|指定WAVファイルを削除|JSON: {"name": string, "force": bool}|{"ok": true, "msg": string}|force 省略時 false400: ファイル名不正 / 404: 削除失敗409: PBXビジー・アップロード中、または仮想内線で使用中かつ force: false（in_use 配列を返却）|
|GET|/api/streams|UDPストリームのACLと稼働状況を取得|なし|{"ok": true, "acl_mode": string, "acl": [...], "streams": [...]}|acl_mode は "deny_all" / "filter" / "allow_all"。streams 要素の構造は下記参照|
|POST|/api/stream/acl|UDPストリームACLを動的更新（メモリ上）|JSON: {"allow": [string, ...] / null}|{"ok": true, "msg": string, "acl_mode": string, "acl": [...]}|IPv4 / CIDR / "*" を最大32件指定可。空配列・null で deny_all（全ストリーム切断）400: 形式不正・上限超過|
|POST|/api/save/stream_acl|UDPストリームACLを wifi_config.json へ保存|なし（空JSON可）|{"ok": true, "msg": string}|409: PBXビジー・アップロード中・保存失敗|

### 主なレスポンスオブジェクト構造
GET /api/wavs/list の files[] 要素
|フィールド|型|説明
|-----|-----|-----|
|name|string|WAVファイル名|
|size|int|ファイルサイズ（バイト）|
|in_use|string[]|このWAVを参照している仮想内線番号のリスト（ソート済み）|
|is_digit|bool|TCID用数字音声（digit0.wav〜digit9.wav）であるか|

GET /api/streams の streams[] 要素
|フィールド|型|説明|
|-----|-----|------|
|port|int|待受中のUDPポート番号（1024〜65535、デフォルト5000）|
|listeners|int|該当ストリームを再生中の回線数|
|receiving|bool|直近1,500ms以内にパケットを受信しているか|
|buffered_ms|int|リーダー間の最大バッファ残量（ミリ秒、8kHz 8-bit PCM換算）|
|rx_packets|int|許可された累積受信パケット|
|dropped_packets|int|ACLにより拒否された累積パケット数|
|last_dropped_ip|string / null|最後にACL拒否された送信元IPアドレス|
|underruns|int|再生中の全リーダーの累積アンダーラン回数|

## 管理インタフェース

ネットワーク機能有効時には TCPによる管理/制御インタフェースが使用できます。NDJSON形式によるAPIを用意しており、PBXの発信状況を検出したり、あるいは電話機に対して発信する機能を持ちます。この機能はmgmt_if.pyで実装されています。

AMI(Asterisk Management Interface)のような凄いものではありませんが、モダンな形(NDJSON)でイベントを検出したり代理発信ができるようになっています。

管理インタフェースを使用するにはwifi_config.jsonを編集するかWebUIから設定を行います。ACLおよび管理インタフェース用のトークンを設定する必要があります。

アナログPBX側はちゃんとしたVoIP機能を持っているわけではないので、呼制御の一部といった限定された機能しか持っていませんが管理(Management)用インタフェースと呼んでいます。

リアルタイムなイベント購読、外部発呼、強制切断、およびオンデマンド UDP 音声ストリーム連携を行うクライアント向けプロトコルとなっています。外部から代理発信(Click to Call)し、内線同士を接続させる用途にも使えます。

### 接続仕様と実装上の制約
- トランスポート: TCP/IPv4（ポート番号は PBX 側設定に依存）
- フレーミング: NDJSON（UTF-8 エンコードの 1 行 1 JSON オブジェク
 ト、終端は \n。PBX 受信時に前後の空白と \r は除去される）
- 最大行サイズ: 1 行あたり 1,024 バイトまで（超過時は {"ok": false, "error": "line_too_long"} を返して即切断）
- 同時接続・アクセス制御: 最大 2 クライアントまで。接続元 IP が許可リスト外、または上限超過時は即座に切断される
 - 流量・バッファの注意点:PBX 側の送信キュー上限は 1 クライアントあたり 24 メッセージ または 合計 6,144 バイト（超過時は古いものから破棄）他回線の呼出音（RBT）や着信ベル ON 区間（最大約 1 秒間）は PBX のネットワーク処理が一時抑止されるため、イベント配送に最大約 1 秒の遅延・バーストが発生し得る


### 接続ライフサイクル・認証
- Keepalive接続〜認証フロー

  - TCP 接続が受理されると、PBX から直ちに hello イベントが届く。
```
JSON
{"event": "hello", "version": "1.4.5", "auth_required": true}
```
- auth_required が true の場合、接続から 5 秒以内に auth コマンドを送信する。
  - 5 秒タイムアウト: {"ok": false, "error": "auth_timeout"} を受信後、切断される。
  - トークン不一致: {"ok": false, "cmd": "auth", "msg": "Invalid token"} を受信後、切断される。
  - 未認証での他コマンド送信: {"ok": false, "cmd": "...", "msg": "Unauthorized"} が返る（切断はされないが 5 秒制限は継続）。
- Keepalive とアイドルタイムアウト
  - 最終データ送信（PBX 側の最終受信）から 30 秒経過すると、PBX は 30 秒間隔で {"event": "ping"} を送信してくる。
  - クライアントは {"cmd": "pong"}（または任意のコマンド）を送ることでタイムアウトをリセットできる。
  - 70 秒間クライアントから何も送信されない場合、幽霊接続とみなされ PBX 側から切断される。
### 共通メッセージフォーマット
- コマンド（Client → PBX）: {"id": 1, "cmd": "<コマンド名>", ...}
  - cmd（必須・string）は大文字・小文字を区別しない。
  - id（任意・任意型）を付与すると、対応するレスポンスにそのままエコーバックされる。
- レスポンス（PBX → Client）: {"ok": true, "id": 1, "cmd": "<コマンド名>", "msg": "...", ...}
  - JSON パース失敗時は {"ok": false, "msg": "Invalid JSON"} が返る。
- イベント（PBX → Client）: {"event": "<イベント名>", ...}

### コマンドリファレンス（Client → PBX）

| コマンド | 目的 | パラメータ（`*` は必須） | レスポンス・挙動の要点 |
| --- | --- | --- | --- |
| `auth` | 認証 | `*token` (string) | 成功時 `ok: true`。失敗時は切断。 |
| `pong` | Keepalive 応答 | なし | レスポンスは返らない。アイドルタイマー更新用。 |
| `ping` | 疎通確認 | なし | `{"ok": true, "cmd": "ping", "pong": true}` を返す。 |
| `subscribe` | イベント購読フィルタ | `events` (string[] / `"*"`) | 初期状態は全受信。配列で絞り込み、`"*"`・`["*"]`・省略で全受信に復帰。 |
| `stat` | 現在の状態取得 | なし | `status`（稼働時間、空きRAM、各回線状態、仮想内線一覧）と `streams`（稼働中UDPポートの統計）を返す。 |
| `stream_eof` | UDP ストリーム正常終了通知 | `*port` (int) | 音声送出完了後に送信。残バッファ再生後に回線を自動終了させる。 |
| `ring_play` | システム着信・再生 | `*ext` (string), `*source` (string), `timeout` (int, 既定30, 1..120), `loop` (bool, 既定false), `call_id` (string, 自動採番) | IDLE かつオンフック中の物理内線を鳴動し、応答後に `source` を再生。レスポンスに `call_id` が含まれる。 |
| `originate` | Click-to-Call（代理発信） / 外部着信 | `*from` (string), `*to` (string), `timeout` (int, 既定20, 1..120), `call_id` (string, 自動採番) | IDLE かつオンフック中の物理内線 `from` を鳴動し、応答後に物理/仮想内線 `to` へ自動ダイヤル、または `DUPLEX` 指定で双方向 UDP 通話へ移行。レスポンスに `call_id` が含まれる。 |
| `dial_route` | 未設定番号ダイヤルの外部ルーティング応答 | `line_id` (int) または `ext` (string), `*route_id` (int), `*action` (string: `"duplex"` / `"reject"`), `to` (string, `duplex` 時必須) | `ROUTING` 状態で応答待ちの回線に対し、`action: "duplex"` で双方向 UDP 発信を開始、`action: "reject"` で即座に `NO_ROUTE` へ移行。`duplex` 指定時の検証エラー時もエラーを返し `NO_ROUTE` へ移行。 |
| `hangup` | 鳴動キャンセル・強制切断 | `ext` (string) または `line_id` (int) | システム着信中なら IDLE に戻し `call_result` (`cancelled`) を発火。通話/再生/ルーティング待ち中なら切断（通話相手も解放）。 |
| `tone` | オーバーライドトーン送出・停止 | `ext` (string) または `line_id` (int), `tone` (string, 既定 `"dt"`), `duration_ms` (int, 既定 `0`, `0` または `50..60000`) | オフフック中の回線に対し、既存の再生（WAV/TCID/STREAM/DUPLEX）や通話を維持したままトーンを差し込み出力。停止後は元の再生/通話へ復帰（オンフック中はエラー）。 |
| `tcid` | オーバーライド数字読み上げ（TCID）送出・停止 | `ext` (string) または `line_id` (int), `*digits` (string: 数字 1〜12 桁 または `"stop"` 等) | オフフック中の回線に対し、既存の再生（WAV/TCID/STREAM/DUPLEX）や通話を維持したまま数字列を割り込み読み上げ。完了・停止後は元の再生/通話へ復帰（オンフック中はエラー）。`tone` とは相互排他。 |

- `ring_play` の `source` 指定形式
  - WAV ファイル: `"alarm.wav"`
  - UDP ストリーム: `"STREAM:5001"`（`loop` 指定は無効）
  - 双方向 UDP 通話: `"DUPLEX:<rx_port>:<tx_host>[:<tx_port>]"`（Line 1〜3 のみ対応、`loop` 指定は無効）
  - 登録済み仮想内線: `"303"`
  - 数字読み上げ: `"DIGITS:1234"`（最大 12 桁）

- `originate` の `to` 指定形式（DUPLEX 外部着信）
  - 物理/仮想内線番号（数字のみ）のほか、双方向 UDP 通話 `"DUPLEX:<rx_port>:<tx_host>[:<tx_port>]"` を指定可能。
    - `tx_port` 省略時は `rx_port` と同値として扱われる（例: `"DUPLEX:6000:192.168.1.1"` は `"DUPLEX:6000:192.168.1.1:6000"` と等価）。
  - 対象回線: Line 1〜3 のみ対応（Line 4 は ADC 非対応のためエラー）。
  - ポート競合チェック: 指定 `rx_port` が以下のいずれかと重複する場合はエラーを返す。
    - 仮想内線（VEXT）に静的登録済みの `STREAM` / `DUPLEX` ポート（無通話時を含む）
    - 現在稼働中の UDP ストリーム/DUPLEX ポート
    - 他回線の鳴動中（`pending_action`）で予約されているポート
  - 応答時再検証: 内線応答（オフフック）時にも上記条件を再検証し、競合等が発生していた場合は `call_result` (`"failed"`) を通知して話中（`BUSY`）へ移行する。

- `dial_route` のパラメータ・動作仕様
  - 対象回線は `line_id` または `ext` のいずれかで指定する。
  - `route_id`: `dial` イベント（`routing_wait: true`）で通知された ID を指定。回線が `ROUTING` 状態でない場合や `route_id` が不一致の場合はエラーを返す（待機中のオンフックやタイムアウト後に遅延到着したコマンドの誤爆を防止）。
  - `action` の指定値
    - `"duplex"`: `to` に `"DUPLEX:<rx_port>:<tx_host>[:<tx_port>]"` を指定して双方向 UDP 発信を開始する。ポート競合チェック・Line 1〜3 制約・ACL チェックは `originate` の DUPLEX 指定と同一であり、エラー時は `ok: false` を返しつつ回線を `NO_ROUTE`（`no_route.wav` 再生または `BUSY`）へ移行する。
    - `"reject"`: タイムアウト（3 秒）を待たず即座に `NO_ROUTE` へ移行する（`ok: true`）。
  - 外部ルーティング待機（`ROUTING`）に移行する条件: Line 1〜3 から未設定番号がダイヤルされ、かつ認証済みで `dial` イベントを受信可能な管理 I/F クライアントが 1 台以上接続している場合。Line 4 や管理 I/F 未接続時（未認証・`dial` 非購読・プラグイン不在を含む）は即時 `NO_ROUTE` となる。

- `tone` のパラメータ仕様
  - `tone` の指定値
    - 発信音（400Hz 連続）: `"dt"` / `"dial"`
    - 話中音（400Hz 0.5s ON / 0.5s OFF）: `"bt"` / `"busy"`
    - 呼出音（400Hz × 16Hz AM, 1s ON / 2s OFF）: `"rbt"` / `"ringback"`
    - 停止: `"stop"` / `"off"` / `"none"` / `""`
  - `duration_ms`: `0` は明示停止まで継続、`50..60000` は指定ミリ秒経過後に自動停止。
  - 再生中の扱い: WAV / TCID / STREAM / DUPLEX 再生中は裏で再生が進行し続け（ミュート扱い）、トーン停止後に現在位置へ復帰（DUPLEX の上り送信は継続）。

  - `tcid` のパラメータ仕様
  - `digits` の指定値
    - 数字読み上げ: 数字のみ 1〜12 桁（例: `"090123456789"`）。`tcid_synth` 有効時は合成音声、無効時は `digit0.wav`〜`digit9.wav` を使用。
    - 停止: `"stop"` / `"off"` / `"none"` / `""`
  - 再生中の扱い: WAV / TCID / STREAM / DUPLEX 再生中は裏で再生が進行し続け（ミュート扱い）、読み上げ完了・停止後に現在位置へ復帰（DUPLEX の上り送信は継続）。
  - `tone` との排他: 同一回線でオーバーライドトーンと競合した場合は後から指示された方が優先され、先行側は `reason: "replaced"` で終了する。

### イベントリファレンス（PBX → Client）

| イベント名 | 発火タイミング | 主なペイロードとクライアント側の利用ポイント |
| --- | --- | --- |
| `hello` | TCP 接続直後 | `version`, `auth_required`。認証要否の判定に使う。 |
| `ping` | 30 秒無通信ごと | なし。受信したら `{"cmd": "pong"}` を返す。 |
| `line_state` | 回線状態の変化時 | `line_id`, `ext`, `prev_state`, `state`, `offhook`。状態は `IDLE`, `DIAL_TONE`, `DIALING`, `CALLING`, `RINGING`, `CONNECTED`, `BUSY`, `TCID`, `PLAYING`, `ROUTING` の 10 種。 |
| `dial` | ダイヤル確定時 | `line_id`, `ext`, `number`, `target_type` (`"virtual"` / `"physical"` / `"invalid"`)。`target_type: "invalid"` 時は `routing_wait` (bool) を含む。`routing_wait: true` の場合は `route_id` (int) と `timeout_ms` (`3000`) が付与され、`dial_route` コマンドによる応答待ちとなる。 |
| `dial_route_result` | 外部ルーティング待ちタイムアウト時 | `line_id`, `ext`, `route_id`, `number`, `result` (`"timeout"`)。`ROUTING` 状態から 3.0 秒以内に `dial_route` 応答がなく `NO_ROUTE` へ移行した際に発火。 |
| `stream_open` | UDP リスナー開始時 | `port`, `listeners`, `first` (bool), `duplex` (bool), `tx_host` / `tx_port` (DUPLEX 時), `line_id`, `ext`, `vext` (直接指定時は `null`), `call_id` (`ring_play` / `originate` 経由時), `route_id` (`dial_route` 経由時)。`first: true` を音声配信の開始トリガーに使う。 |
| `stream_close` | UDP リスナー終了時 | `port`, `listeners`, `last` (bool), `duplex` (bool), `line_id`, `ext`, `vext`, `call_id` / `route_id` (経由時のみ)。オンフック、EOF 完了、`hangup` 等で発火。`last: true` を配信停止トリガーに使う。 |
| `call_result` | `ring_play` / `originate` 結果確定時 | `call_id`, `type` (`"play"` / `"call"`), `line_id`, `ext`, `source` (または `target`), `result` (`"answered"` / `"no_answer"` / `"cancelled"` / `"failed"`), `msg` (`"failed"` 時のみ)。`originate` DUPLEX で応答時に競合等が発生した場合は `"failed"` となる。 |
| `tone_end` | オーバーライドトーン終了時 | `line_id`, `ext`, `tone` (`"dt"` / `"bt"` / `"rbt"`), `reason` (`"completed"` / `"stopped"` / `"cancelled"` / `"replaced"`)。時間指定の完了、明示停止、オンフック・状態遷移・元音声終了による中断、別トーンまたはtcidでの上書き時に発火。 |
| `tcid_end` | オーバーライド TCID 終了時 | `line_id`, `ext`, `digits`, `reason` (`"completed"` / `"stopped"` / `"cancelled"` / `"replaced"`)。読み上げ完了、明示停止、オンフック・状態遷移・元音声終了による中断、別 `tcid` または `tone` での上書き時に発火。 |

### UDP 音声ストリーム送出の仕様
クライアント（または連携サーバー）から PBX へ音声を流し込む際の仕様です。
- 音声フォーマット:
  - 8kHz / Unsigned 8-bit / Mono Raw PCM（無音レベル = 128）
- ポート・アクセス制限:
  - ポート範囲は 1024..65535（既定 5000）、最大同時オープンは 4 ポート。送信元 IP が PBX 側の許可リスト（stream_allow）に含まれている必要がある
- バッファと再生開始（プリロール）:
  - ポートごとのリングバッファは 16,384 バイト（2.048 秒分）。オーバーフローしないペースで送出する初回は 4,096 バイト（512ms 分） 蓄積するまで無音となり、到達後にフェードインして再生が始まる
- 終了処理（stream_eof のドレイン挙動）:
  - 全 PCM パケットを送出し終えたら TCP 側で {"cmd": "stream_eof", "port": <port>} を送るstream_eof
  - 受信時刻と最終 UDP パケット受信時刻の双方から 200ms 経過し、かつ残バッファを再生し終えた時点でフェードアウト終了し、stream_close → line_state (BUSY) へ遷移する。512ms 未満の短尺音声でも、stream_eof を送ればプリロール待ちを解除してそのまま再生・終了される
  - 同じポートに別プロセスから常時 UDP パケットが流れ続けている場合、最終受信時刻が更新され続けるため EOF ドレインは完了しない

実際の利用方法は添付のPythonサンプルコードを参照してください。例えばモーニングコールのように電話を鳴らして、応答したら音声を流すような機能をクライアント側プログラムだけでつくることができます。
