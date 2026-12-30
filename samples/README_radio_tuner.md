# ラジオチューナー (radio_tuner.py)

Python(cPython)で書かれたPico PBX応用のプログラムです。一般のLinuxマシン上等で動作します。ストリーミング方式によるネットラジオ、あるいはファイルによるBGM再生等に対応し、設定した番号をダイヤルすることによりネットラジオや音楽などを聴くことができます。

# 設定
## Pico PBXとの接続設定
スクリプトの先頭付近にある設定セクションの値を変更してください。
```
# ============================================================
# 設定セクション（環境に合わせて変更してください）
# ============================================================
PICO_IP = "192.168.1.50"        # Pico PBX のIPアドレス
MGMT_PORT = 5050                # 管理インタフェースのTCPポート
MGMT_TOKEN = "my-secret-token"  # 認証トークン (不要な場合は "")

DEFAULT_STATIONS_FILE = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "stations.json"
)
```
Pico PBXのIPアドレス、管理インタフェースのポートとトークンを設定します。

## 局の設定
stations.jsonファイルを編集します。

```
{
  "5011": {
    "name": "FluxFM Chillhop",
    "url": "https://channels.fluxfm.de/chillhop/externalembedflxhp/stream.mp3",
    "volume": 0.8
  },
  "5012": {
    "name": "FluxFM FluxLounge",
    "url": "https://channels.fluxfm.de/flux-lounge/externalembedflxhp/stream.mp3",
    "volume": 0.8
  },
  "5013": {
    "name": "FluxFM Xjazz",
    "url": "https://channels.fluxfm.de/x-jazz/externalembedflxhp/stream.mp3",
    "volume": 0.8
  },
  "5014": {
    "name": "FluxFM 80s",
    "url": "https://channels.fluxfm.de/80s/externalembedflxhp/stream.mp3",
    "volume": 0.8
  },
  "5015": {
    "name": "SomaFM Groove Salad",
    "url": "https://ice5.somafm.com/groovesalad-256-mp3",
    "volume": 0.8
  },
    "5016": {
    "name": "This is BGM File",
    "url": "/path/to/bgmfile.mp3",
    "volume": 0.8,
    "loop": true
  }

}
```
### ストリームURL
```
  "5011": {
    "name": "FluxFM Chillhop",
    "url": "https://channels.fluxfm.de/chillhop/externalembedflxhp/stream.mp3",
    "volume": 0.8
  },
```
"5011"がUDPポート番号(Pico PBX側とあわせる)、"url"がストリームURLです。"volume"は局によって音量が異なる場合の調整に用います。
### ファイル再生
```
    "5016": {
    "name": "This is BGM File",
    "url": "/path/to/bgmfile.mp3",
    "volume": 0.8,
    "loop": true
  }
```
ポート番号の指定等は同じですが、URLにローカル(このスクリプトが動作している環境)のファイルのパスを指定します。"loop"がtrueならばループ再生されます。Falseならば一回再生して切断されます。

## Pico PBX側内線設定
VEXT(仮想内線)でポート番号を指定します。stations.jsonに設定したポート番号を指定すると、そのラジオを聴くことができます。

![設定例](radio_tuner.png)

上記の例では内線303がダイヤルされるとSTREAM:5011、ここで示している例ならば "FluxFM Chillhop"を聴くことができます。

# しくみ
Pico PBXは特定のポート番号に送り付けられたUDPを再生する機能を持ちます。例えば上の例で内線"303"をダイヤルすると、PBX側はポート"5011"で受信待ち受けに入ります。

radio_tuner.pyは管理インタフェースを通じてPico PBXと接続し、自分が知っている(stations.jsonで指定された)ポート番号に対して要求があるかどうかを見張ります。指定されたポートがあった場合には、ffmpegを使って外部URL、あるいはローカルファイルを変換してPBXの所定のポートに送り付ける動作をします。内線番号から『選曲』ができるラジオチューナーとなっています。

PBX内部の挙動としてポート番号が同一なストリームがあるとその場合には"リスナー"追加をします。このためチューナーからPBXへのパスは増えることなく、同一の局を複数の内線で聞くことができます。ただし、ファイル再生の場合には後からダイヤルした内線は『途中参加』になるので、音楽等を途中から聴くことになります。

PBX内部挙動でのリスナー追加なので、このチューナーは同じポートに複数依頼があった場合には、新たにUDPの送り出しをすることはありません。

全てのリスナー、つまり聞いている内線がいなくなったら、チューナーはffmpegを停止し、ストリームの送り出しを止めます。要するにオンデマンド式なので、誰も聴いていない場合にはネットワークのトラフィックを食わないようにしてあります。
