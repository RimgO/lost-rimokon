# ロストリモコン

なくした赤外線リモコンの代わりに、スマホやPCのブラウザから家電を操作するWebアプリです。
機種名を入力するか、本体・型番ラベルの写真を選ぶと、その機器のリモコン画面を表示します。

**公開デモ: https://rimgo.github.io/lost-rimokon/**
（ブラウザだけで動く体験版です。リモコン画面の表示、信号の生成と波形表示、書き出しまでで、赤外線は送信しません。写真からの検索も使えません。）

## 対応機種

**スマホやパソコンだけでは赤外線を送信できません。** 赤外線を出すのはラズベリーパイで、スマホはその操作画面です。

| 機器 | 赤外線の送信 | 役割 |
|---|---|---|
| Raspberry Pi Zero / Zero 2 W / 3 / 4 + 赤外線LED（[L_remocon](https://github.com/momorara/L_remocon) 基板と同じ配線、GPIO22） | できる | 送信役。`server.py` を動かす |
| Raspberry Pi 5 | できない | 送信に使う pigpio が未対応 |
| iPhone・iPad | できない | 操作画面（Safari など） |
| Androidスマホ・タブレット | できない | 操作画面。赤外線付きの機種でもブラウザからは使えません |
| パソコン（Windows / Mac / Linux） | できない | 操作画面。`server.py` も動きますが波形表示のみ |

公開デモのページをiPhoneなどで開いても、家電は反応しません。
なお、ラズパイ実機での送信は作者の環境では未確認です。

## 仕組み

- 赤外線の送信は、ラズパイ + 学習リモコン基板 [L_remocon](https://github.com/momorara/L_remocon) と同じ構成
  （pigpio、赤外線LED = GPIO22）を使います。スマホ本体には赤外線の発光部が無いため、ラズパイが送信役です。
- 信号は [赤外線リモコンの通信フォーマット](https://elm-chan.org/docs/ir_format.html) の
  NEC / 家製協(AEHA) / SONY の規格どおりに生成します（ほかに JVC・シャープ・デノン・RC-5・RC-6）。
- テレビ・レコーダー・オーディオなどのボタンのコードは、公開データベース [irdb](https://github.com/probonopd/irdb) から取得します。
- エアコンは [SmartIR](https://github.com/smartHomeHub/SmartIR) の、実機リモコンから取り込まれた信号を再生します
  （運転モード・風量・温度の組み合わせごとに1つの信号）。
- 照明は SmartIR と [Flipper-IRDB](https://github.com/Lucaslhm/Flipper-IRDB) の信号を使います。

## 使い方（ラズパイ）

```bash
sudo pigpiod
python3 server.py
```

同じWi-Fi内のスマホで `http://<ラズパイのIPアドレス>:8765/` を開きます。
pigpio が無いPCでも起動でき、その場合は信号の波形を表示するだけの「シミュレーション」になります。

## 機種名・写真からのAI判定（任意）

```bash
pip install anthropic
ant auth login   # または ANTHROPIC_API_KEY を設定
```

設定しない場合は、機種名のキーワード判定（REGZA → 東芝のテレビ など）と、メーカー・種類の手動選択で使えます。
写真からの判定にはAIの設定が必要です。

## L_remocon で使う

リモコン画面の「L_remocon用に書き出す」で、irrp形式のファイルを保存できます。

```bash
python3 irrp_long.py -p -g22 -f Sony_TV_1_-1.json POWER
```

## 注意

- 同じメーカーでも年式で信号が違うことがあります。候補を上から順に試してください。
- エアコンは約400種類のリモコンに対応しますが、海外向けの型番が中心です。同じメーカーなら信号が共通のことが多いので、
  候補を順に「運転」で試してください。リモコンの型番（例: ARC433B51）を入れると絞り込めます。
- 日本の照明で信号データがあるのは、パナソニック HK9494、アイリスオーヤマ CL-RN2 / LEDHCL-R2、
  NEC（ホタルクス）RE0201、タキズミ TLR-002 です。それ以外のメーカーは公開データが無く未対応です。
- 扇風機は未対応です。
- 認証はありません。家庭内のネットワークだけで使ってください。
- 実機（ラズパイ）での赤外線送信は未確認です。信号の生成はパソコン上で確認しています。

## 公開デモ版について

GitHub Pages では Python のサーバーを動かせないため、デモ版は `server.py` と `ir_protocols.py` を
[Pyodide](https://pyodide.org/) でブラウザ内に読み込んで実行します（`static/worker.js`）。
`main` ブランチに push すると `.github/workflows/pages.yml` が自動で公開します。

## ライセンス

このリポジトリのコードは [MIT License](LICENSE) です。

リモコンのコードや信号のデータはこのリポジトリには含まれず、実行時に irdb・SmartIR・Flipper-IRDB から取得します。
それぞれのデータには各プロジェクトのライセンスが適用されます。
