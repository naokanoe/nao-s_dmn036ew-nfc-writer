# DMN036EW NFC E-Paper Writer

Good Display DMN036EW（3.6インチ、400×600、Spectra 6、NFC給電）へ、PC/SC対応の非接触リーダーから画像を書き込むためのPythonスクリプトです。

公式アプリが使えない環境でも、ローカルのスクリプトだけで名札画像を書き換えられるようにすることを目的にしています。

※スクリプト作成において、Meta社のAI、Museを使用しています。

## 特徴

- 400×600、Spectra 6の6色へ減色
- ディザなし、Floyd–Steinberg、Atkinsonに対応
- Tcl/Tk GUIで元画像と減色プレビューを並べて確認
- D4のwait方式で描画完了まで待ち、描画途中のリセットを避ける
- 書き込みデータを180度回転し、名札で正しい向きに表示
- D1設定情報、D5表示中画像、DE busy状態の読み取り

## 動作確認環境

- Good Display DMN036EW
- Circle CIR315 CL
- macOS
- Python 3.9以降
- Pillow
- pyscard
- numpy

ほかのPC/SCリーダーでも動く可能性がありますが、未確認です。

## インストール

```bash
python3 -m pip install -r requirements.txt
```

## GUI

```bash
python3 epaper_trans_to.py --gui
```

画像を選ぶと、元画像と減色プレビューが並んで表示されます。ディザリングとリサイズ方法を切り替えて、見た目を確認してから「名札へ書き込む」を押してください。

書き込み中は、名札をリーダーから動かさないでください。転送に約15秒、描画に約16秒かかります。

## コマンドライン

```bash
python3 epaper_trans_to.py image.png --method atkinson --resample lanczos
```

設定情報だけ読む場合:

```bash
python3 epaper_trans_to.py --info-only
```

すでに上下逆にした画像を使う場合は、180度回転を切ってください。

```bash
python3 epaper_trans_to.py image.png --no-rotate-180
```

## 注意

- このスクリプトは非公式です。Good DisplayやE Inkとは関係ありません。
- 対応を確認しているのはDMN036EWだけです。ほかのNFC電子ペーパーでは、画面サイズ、色数、コマンド、初期化方法が違う可能性があります。
- 画面種別やドライバフローを書き換えるDA/DBコマンド、PIN認証・PIN変更は実装していません。
- NFCリーダーは、利用する国や地域の法令・認証に合ったものを使ってください。
- 書き込みに失敗した場合は、名札の置き位置を少しずつ変えて、LEDが強く光る位置を探してください。
- GUIにはPython標準ライブラリのtkinterを使います。
  macOS付属のPythonではtkinterが正常に動かない場合があるため、GUIを使う場合はpython.org版、MacPorts版、Homebrew版など、Tcl/Tk対応のPythonを使ってください。
  `python3 -m tkinter`で小さなウィンドウが開けば、GUIを使えます。

## 背景

当初はD4の即時リターン方式（`F0 D4 05 80 00`）を使い、DEで描画完了を確認していましたが、描画途中でカードがリセットされることがありました。

D4のwait方式（`F0 D4 05 00 00`）へ変え、描画が終わるまでD4応答を待つようにしたところ、今まで失敗していた画像でも、D4応答`90 00`とDE `data=0`まで成功するようになりました。

## ライセンス

MIT License
