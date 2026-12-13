# SwirlRip の使い方

Windows の Python 3.10 以降で動作する。吸い出しと GDI の検証には swirlrip.py だけでよい。Redump 関連の3コマンドには XML DAT が必要。以下は swirlrip.py のあるフォルダーで実行する。

## ディスクの吸い出しと検証

対象ドライブは ASUS DRW-24D5MT（FW 2.00）。E: は実際のドライブ文字に置き換える。

```powershell
python swirlrip.py --help
python -u swirlrip.py rip-disc --drive E: --out rip_game
python -u swirlrip.py verify-disc --out rip_game
```

## 既存の GDI を変換する

```powershell
python -u swirlrip.py convert-redump --out rip_mizuiro
python -u swirlrip.py convert-redump --out last_test_sakatsuku
python swirlrip.py verify-redump --out last_test_sakatsuku
```

変換と照合はオフラインで動作する。`--out` は disc.gdi のあるフォルダー。照合のみの場合は BIN/CUE が入った redump フォルダーも指定できる。出力先は `<out>/redump/`。DAT にあるファイル名で BIN/CUE、変換方法を offsets.json、照合結果を verification.json に保存する。GDI と同程度の空き容量が必要。

変換は一時フォルダーで行い、サイズ、CRC32、MD5、SHA-1 のすべてが一致した時だけ公開する。DAT に CUE が含まれない場合は disc.cue を生成し、照合は BIN のみ行う。既存の redump フォルダーがある場合はその内容を再照合する。GDI を変換し直す場合は既存の redump フォルダーを別名で保存してから実行する。終了コードは成功 0、照合・入出力エラー 1、引数エラー 2、中断 130。

## verify-redump でエラーが出たとき

`verify-redump` は既存の BIN/CUE を読み取って照合する。自動変換や実ディスクへのアクセス、ファイルの生成は行わない。

- **Found ... disc.gdi** — GDI のみがある。表示された PowerShell コマンドのうち、オフラインで変換する場合は `convert-redump`、元ディスクから不足分を補う場合は `rip-redump` を選ぶ。どちらも変換後の照合まで行う。
- **No matching DAT entry** — Dreamcast 用の XML DAT と対象ディスクの版を確認する。変換時は Track 1 の SHA-1 とトラック数、照合時は DAT に記載されたファイル名が手掛かりになる。
- **Missing file** — 表示されたファイルの有無と名前を確認する。複数タイトルが同じ場所にある場合は `--game` で DAT のタイトルを正確に指定する。
- **Size or hash mismatch** — `expected` が DAT 登録値、`actual` が実測値。再変換の前に既存の redump フォルダーを別名で保存する。

## 実ディスクから取得する

```powershell
python -u swirlrip.py rip-redump --drive E: --out rip_game --dat "Sega - Dreamcast.dat"
python -u swirlrip.py rip-redump --drive E: --out last_test_sakatsuku --refresh-track2
```

- 新規タイトルでは専用の出力フォルダーを使う。disc.gdi がなければ v3 の rip-disc と同じ処理で GDI を作成・再開してから変換する。GDI 作成は DAT 照合より先に行う。異なるディスクの途中データは混在させない。
- 完成した GDI があれば、まず既存データから変換する。各 trackNN.redump.bin は DAT 一致時のみ再利用する。音声が一致しない場合は INDEX 00 から該当トラックを再取得する。合成した HD DATA プリギャップが一致しない場合もドライブからの取得を試みる。
- `--refresh-track2` は完成した GDI が必要。LD の TOC と Track 1 でディスクを確認し、Track 2 はプリギャップ込みで最大3回読み、2回一致を要求する。既に出力済みの場合は全出力の照合後に Track 2 を再読し、補正結果を redump/track02_read.json に記録する。既存の BIN、RAW、GDI は書き換えない。
- 音声の探索幅は既定で ±588 ステレオサンプル。必要に応じて `--max-samples 1176` などで拡張できる。正の値は先頭に無音を加えて後ろにずらす方向。HD 音声の GDI は v3 が同期補正済みなのでオフラインでは追加シフトを行わない。

## DAT と対応範囲

`--dat` 省略時は [2タイトル限定のサンプル](redump_sample.dat) を使用する。数値の出典は Redump DAT ミラーの [Mizuiro](https://data.spludlow.co.uk/redump/redump/Sega%20-%20Dreamcast/Mizuiro%20%28Japan%29) と [J.League Pro Soccer Club o Tsukurou!](https://data.spludlow.co.uk/redump/redump/Sega%20-%20Dreamcast/J.League%20Pro%20Soccer%20Club%20o%20Tsukurou%21%20%28Japan%29)。別タイトルには展開済みの Logiqx XML DAT を指定する。game または machine 内の (Track N).bin と .cue を扱い、各ファイルに size、crc、md5、sha1 が必要。GDI の Track 1 SHA-1 とトラック数で候補を選び、複数なら `--game "DAT の正確なタイトル"` を指定する。

各密度領域内で DAT のサイズを積算し、GDI の INDEX 01 との差からプリギャップを求める。2352 バイトの Mode 1 / AUDIO、ファイルオフセット 0、LD 2トラックと LBA 45000 始まりの HD DATA を想定。欠落した音声はゼロ埋めを試し、データ側には空の Mode 1 セクタを EDC/ECC 込みで生成する。特殊な INDEX、非標準の CUE、未登録のディスクでは変換できない場合がある。

## 確認済みの範囲

単一ファイル版では両タイトルのオフライン変換と DAT 照合を確認した。以下の実機再読の記録は分割版での結果。

- みずいろは GDI から Track 2 を −30 サンプル補正。全3 BIN と CUE が一致。
- サカつくは保存済みの Track 2 を使用した変換と実機再読（+562 サンプル）の両方を確認。Track 5 の前には Track 4 末尾75セクタと合成した Mode 1 の150セクタを追加。全5 BIN と CUE が一致。
- 新規 GDI の全工程と HD 側の不足分再取得は 単一ファイル版での実機試験未実施。
- 自動テストは `python -m unittest discover -s tests -b` で実行する。ドライブは不要。

