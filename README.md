# actions-runner-upgrade

GitHub Actions のセルフホストランナーが **2.337.0** のまま自動更新されない場合に、設定とログを確認し、登録情報を保ったまま手動更新するための非公式ツールです。ダウンロードと動作確認をサービス停止前に済ませられます。

## 対象環境

| 項目 | 対応範囲 |
| --- | --- |
| 更新元 | 2.337.0 |
| 更新先 | [2.339.1](https://github.com/actions/runner/releases/tag/v2.339.1) または [2.338.2](https://github.com/actions/runner/releases/tag/v2.338.2) |
| OS と CPU | Linux x64 / ARM64 |
| 起動方式 | 公式 `svc.sh` で systemd に登録した常設ランナー |
| 必要なもの | Python 3.9 以降、curl、GNU tar、サービスを停止・起動できる権限 |

このツールは対象バージョンを限定しています。GitHub の段階配信とサポート期限を考慮し、**利用時点で対象組織のダウンロード画面にあるバージョン**を確認してください。両方ともサポート対象外になっている場合は、現行の公式配布版で別のランナーを構築してください。

コンテナ、ARC、一時ランナー、独自サービスは対象外です。起動時にマシンイメージから再作成される場合は、イメージや初期化処理も更新してください。既存の `bin`、`externals`、配布スクリプトに独自変更がある場合は、先に差分と復元手段を確認してください。

## 1. 現状を調べる

`runner-upgrade.py` をサービス実行ユーザーのホームに保存し、内容を確認します。以下はインストール先が `~/actions-runner` の例です。Python はサービスと同じ一般ユーザーで実行します。

```bash
cd ~/actions-runner
python3 -I ~/runner-upgrade.py check
```

設定ファイルの更新フラグ、ログに残っている最後の更新通知と処理の場所、systemd の状態、ディスク上のバージョンが表示されます。サービスは停止しません。`--version` の実行時に通常の診断ログが増えることがあります。

| 結果 | 次に確認すること |
| --- | --- |
| `disableUpdate` が省略、または `false` | その設定では自動更新が有効です。`.runner_migrated` があれば両方を確認します。 |
| `disableUpdate=true` | 登録手順で `--disableupdate` が使われていないか確認します。今回の手動更新ではフラグは変わりません。 |
| 更新通知の記録がない | 稼働中サービスの設置先、ログの保管期間、接続時間帯を確認します。通知を受け取れなかった原因はログの欠落だけでは特定できません。 |
| 通知や `SelfUpdater` の記録がある | 表示されたログ付近でダウンロード、プロキシ、TLS、書き込み権限、空き容量、再起動の失敗を確認します。 |

ログや設定全体には接続先や機密情報が含まれる場合があります。公開 Issue への貼り付けは避けてください。

## 2. サービスを動かしたまま準備する

GitHub の **Settings → Actions → Runners → New self-hosted runner** で Linux と CPU を選び、配布バージョンを確認します。新規登録の操作は不要です。以下は 2.339.1 の例です。2.338.2 の場合は `prepare` と `apply` の両方を読み替えてください。

```bash
python3 -I ~/runner-upgrade.py prepare 2.339.1
```

公式アーカイブを取得し、リリースページに記載された SHA-256 と照合します。一時ディレクトリで Runner.Listener と同梱の Node.js 24 が起動できるかを確認します。独自の `runsvc.sh` を検出した場合は止まります。

外部通信を制限している場合は、別途取得した公式 tar.gz を元のファイル名のままランナー直下の `.runner-upgrade/` に置けます。ディレクトリの所有者はサービス実行ユーザー、権限は `700` とします。保存済みのファイルも同じハッシュで検証します。検証に失敗した場合は、サービスを停止する前に原因を確認してください。

## 3. メンテナンス中に切り替える

事前に復旧可能なバックアップを用意します。ジョブが新規に割り当てられない時間を確保し、対象が **Idle** で、実行中のジョブも自動更新処理もないことを確認します。操作は対象ランナーのジョブ外から実行します。

```bash
sudo ./svc.sh stop &&
  python3 -I ~/runner-upgrade.py apply 2.339.1 &&
  sudo ./svc.sh start
```

`apply` は停止状態と SHA-256 を再確認し、旧ファイルを `.runner-upgrade/previous/` に移してから新版に切り替えます。サービスが参照するルートの `runsvc.sh` も更新します。`.runner`、`.credentials*`、`.env`、`.path`、`.service`、`_work` は引き継ぎます。サービスの再登録やトークンの入力は不要です。

**途中で失敗するとサービスは停止したままになります。** エラーと現状のバージョンを確認してください。ファイルの切り替え中に通常の例外が発生すると、移動済みのファイルを戻す処理を試みます。電源断などで処理自体が止まった場合は、ディレクトリの整合性を確認してから復旧してください。

## 4. 受信と実行を確認する

```bash
./bin/Runner.Listener --version
sudo ./svc.sh status
sudo journalctl -u "$(cat .service)" -n 30 --no-pager
```

起動後のログで `Listening for Jobs` を確認します。デプロイを伴わないテストジョブを実行し、**Set up job** で対象ランナー名とバージョンの両方を確認してください。複数台で同じラベルを使っていると、別のランナーがジョブを実行することがあります。

### 起動に失敗して旧版に戻す場合

旧版が実行期限を過ぎていると、戻してもジョブは再開しません。切り替え直後の復旧に限って使用し、その後に別の更新が入った場合は使わないでください。既存のバージョン別ディレクトリと退避先は、復旧が不要になるまで残してください。

```bash
sudo ./svc.sh stop &&
  python3 -I ~/runner-upgrade.py rollback &&
  sudo ./svc.sh start
```

## 再発防止

組織管理者が認証済みの GitHub CLI から実行する例です。`ORG` は組織名に置き換えます。

```bash
gh api --paginate /orgs/ORG/actions/runners --jq '.runners[] | [.name, .version, .status] | @tsv'
gh api /orgs/ORG/actions/runners/deprecations/2.337.0 --jq '.runtime_deprecates_at'
```

既存ランナーのジョブ受信期限は `runtime_deprecates_at` です。`null` は現時点で期限未定を意味します。対象ランナーが停止中でも動く場所から定期的にチェックし、例えば期限の14日前に通知します。

## テスト

一般ユーザーでリポジトリのルートから実行します。模擬サービスとローカルのテスト用アーカイブを使います。実機サービスや外部ネットワークには接続しません。

```bash
python3 -I -m unittest discover -s tests -v
```

## 参考資料

- [GitHub Docs — セルフホストランナーの通信と更新](https://docs.github.com/en/actions/reference/runners/self-hosted-runners)
- [GitHub Docs — ログの確認](https://docs.github.com/en/actions/how-tos/manage-runners/self-hosted-runners/monitor-and-troubleshoot?platform=linux)
- [GitHub Docs — systemd サービスの操作](https://docs.github.com/en/actions/how-tos/manage-runners/self-hosted-runners/configure-the-application?platform=linux)
- [GitHub Docs — ランナーの REST API](https://docs.github.com/en/rest/actions/self-hosted-runners)
- [actions/runner v2.338.0 — 内部処理での Node.js 24 採用](https://github.com/actions/runner/releases/tag/v2.338.0)
- [actions/runner v2.337.0 — 更新通知を処理する実装](https://github.com/actions/runner/blob/v2.337.0/src/Runner.Listener/Runner.cs)
