# PixAI / MuMu reward automation

MuMu Android 12 instance `0`でPixAIの日次ログインボーナスと報酬広告を処理する、ローカル専用の初版です。

このプロジェクトはMuMuのインストール管理外（`C:\Users\staka\Projects\pixai-mumu-daily\pixai_auto`）に置き、MuMu本体（`C:\Program Files\Netease\MuMuPlayerGlobal-12.0\nx_main`）の`adb.exe`と`mumu-cli.exe`は`config.json`の`mumu_root`から参照します。

## 安全設計

- PixAI、Google Ads、ByteDance、AppLovin、Google PlayをActivity名で区別します。
- インストールボタンは押しません。
- 未知のActivity、回数を読めない画面、報酬未反映では停止します。
- 広告画面ではUIの「広告を閉じる」/「Close」と画像形状の×を優先し、MuMu上部のスピーカー・ミュートアイコンは除外します。
- 広告SDKが開始判定後に遅れて表示された場合も、既知の広告Activityとして回収を試みます。
- 実行ごとの画面とログを`logs`以下に保存します。
- ログ整理は、成功実行の高頻度`*-poll.png`を実行直後に削除し、その他の成功画像を7日、失敗・安全停止画像を30日保持します。`run.log`とXMLログは保持します。
- 広告間はマイページへ戻り、既定で120秒待ちます。
- 実行終了時（成功・安全停止・例外）に、MuMu VMを`mumu-cli control ... shutdown`で正式終了し、状態とADB接続を最大120秒ポーリングします。その後`mumu-cli main close`で本体を閉じ、設定済みMuMuのADBサーバーを停止し、MuMuインストール配下に残ったプロセスだけをパス確認付きで限定的に終了します。終了確認に失敗した場合は成功扱いにせず、終了コード2で通知します。HKCUの自動起動登録、Cookie、PixAIプロファイル、既存ログは変更・削除しません。
- 広告処理が安全停止しても、報酬回数が10/10未満ならMuMuを再起動して現在の回数から再開します。再開は既定で最大10回、各試行の間隔は5秒です。上限に達した場合は最後の回数と原因を通知します。

## 明日のテスト

まず依存関係だけを確認します。

```powershell
.\run_pixai_auto.ps1 --check
```

問題がなければ、監視しながら実行します。

```powershell
.\run_pixai_auto.ps1
```

初版なので、明日のテスト中はMuMu画面を見える状態にしてください。未知形式で停止した場合は、最新の`logs\<日時>`を確認します。

## 注意

広告視聴の自動化は、PixAIや広告配信事業者の規約・判定により、報酬無効化やアカウント制限の対象になる可能性があります。
