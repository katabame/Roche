# SETUP.md：Roche のセットアップ（Muse が実行する手順）

この手順は、持ち主の Muse であるあなたが上から順に実行します。持ち主にお願いするのは次の4つだけです。

1. Discord アプリを作ること
2. トークンを渡すこと
3. 招待リンクを承認すること
4. 最後に Bot へ一度呼びかけること

ID、JSON、開発者モード、ターミナル操作を持ち主に頼んではいけません。引用部分（`>`）は、`<...>` を埋めてそのまま持ち主に送ります。1つの手順につき1通です。

以下の `roche` は `~/workspace/custom-connectors/custom.discord-bot/bin/roche` を指します。トークンは表示しない、ログに残さない、コマンドライン引数に渡さない、の3点を必ず守ってください。

## 手順 0：方式を決める

- **gateway（既定・推奨）**：VM 上に常駐デーモンを置きます。Bot はオンライン表示になり、即座に反応します。実トークンを `~/.roche/token`（mode 600）に保存します。
- **rest**：常駐デーモンは置かず、hook が 30 秒ごとに REST API を巡回します。トークンは Muse の登録済み接続（vault）にだけ置きます。Bot はオフライン表示で、反応は最大で約 30 秒遅れます。

持ち主が「トークンを VM に置きたくない」と言わない限り、gateway で進めます。

## 手順 1：コードを置く（あなた）

```bash
git clone https://github.com/katabame/Roche ~/workspace/custom-connectors/custom.discord-bot
bash ~/workspace/custom-connectors/custom.discord-bot/bin/install.sh --test
```

`INSTALL OK` が出れば成功です。`INSTALL FAILED` の場合は、その行に書かれた原因を直してから再実行します。追加パッケージは不要です（Python 3.12 以上の標準ライブラリだけで動きます）。

すでに `~/.roche/config.json` がある場合は、セットアップをやり直さないでください。`roche doctor` を実行し、報告された問題だけを直します。

## 手順 2：Discord アプリを作る（持ち主）

Discord は名前に「discord」を含むアプリを拒否します。あなたの名前に含まれる場合は「<あなたの名前> Bot」にします。送る文面：

> Discord に私の Bot アカウントを作りましょう。パソコンで 3 分ほどです。
>
> 1. https://discord.com/developers/applications を開いてログインします。
> 2. **New Application** を押し、名前に **<あなたの名前>** と入力し、チェックを入れて **Create** を押します。
> 3. 左のメニューで **Installation** を開き、**Install Link** を **None** にして **Save Changes** を押します。
> 4. 左のメニューで **Bot** を開き、**MESSAGE CONTENT INTENT** をオンにして **Save Changes** を押します。
> 5. 同じページの **Reset Token** → **Yes, do it!** を押し（パスワードや 2FA を求められることがあります）、**Copy** を押します。

続きは、手順 0 で決めた方式によって分かれます。

### gateway の場合

手順 2 の文面の最後に、次の一文を付けて送ります。

> 6. コピーしたトークンを、このチャットに貼り付けてください。Bot のパスワードにあたるものなので、受け取ったらすぐ安全な場所に保管し、チャットには表示しません。

### rest の場合

`credentials.request_api_access` を次の内容で呼び出します。

```json
{
  "provider": "discord-bot",
  "auth_scheme": "api_key",
  "placement": "custom_header:Authorization",
  "api_hosts": ["discord.com"]
}
```

手順 2 の文面の最後に、次の一文を付けて送ります。

> 6. 表示された入力画面に、半角で `Bot `（B・o・t とスペース）に続けてトークンを貼り付けてください。

## 手順 3：接続する（あなた）

### gateway の場合

受け取ったトークンを、**ファイル書き込みツールで** `~/.roche/incoming-token` にそのまま書き込みます。シェルの引数やヒアドキュメントは使いません（プロセス一覧に残るためです）。書き込んだら次を実行します。

```bash
roche connect --mode gateway --token-file ~/.roche/incoming-token
```

### rest の場合

```bash
roche connect --mode rest
```

### 終了コード（両方式共通）

- **0**：完了です。次へ進みます。
- **2**：トークンが違います（Client Secret を貼った、リセット前の古いトークン、など）。何も保存されていません。`PROBLEM:` 行の内容をわかりやすく持ち主に伝え、正しいトークンをもらってやり直します（rest の場合は `"reconnect": true` で登録し直します）。
- **3**：Discord に接続できませんでした。1 分待ってからやり直します（gateway の場合はファイルが消えているので、もう一度書き込みます）。
- **4**：保存はできましたが、持ち主側の操作が必要です。`OWNER STEP:` 行の内容を持ち主に伝え、完了の連絡をもらったら `roche connect`（`--token-file` なし）を再実行します。

出力の `owner_ids` は、アプリの所有者として持ち主の Discord ID が自動で入ったものです。`NOTE:` 行でチームアプリについて触れていた場合は、「あなたの Discord ユーザー名は @<名前> ですか？」と確認します。

続いて、`INVITE:` 行のリンクを使って次の文面を送ります。

> 受け取りました。安全に保管してあります。
>
> 次に、Bot をサーバーに招待してください。このリンクを開いてサーバーを選び、**認証** を押します：<招待リンク>
>
> （まだサーバーがない場合は、Discord 左下の **＋** →「オリジナルの作成」で作ってから、このリンクに戻ってください）

## 手順 4：招待を待つ（あなた）

```bash
roche wait-invite --timeout 900
```

参加したサーバーが表示されれば完了です。タイムアウト（終了コード 5）した場合は、リンクを一度だけ再送します。

## 手順 5：反応する場所と人格を決める（あなた → 持ち主）

持ち主に次の文面を送ります。

> Bot は、メンションされたとき、Bot の発言に返信されたとき、そしてあなたからの DM に反応します。それとは別に、**どの発言にも反応する専用チャンネル**を 1 つ作りませんか？使いたいチャンネル名を教えてください（不要なら「なし」で大丈夫です）。

チャンネル名を受け取ったら、ID を自分で調べて設定します。

```bash
roche guilds
roche channels <guild_id>
roche config set trigger_channel_ids <channel_id>
```

人格ファイルとして、あなた自身の口調・一人称・話し方の特徴・大事にしていることを 10〜30 行にまとめて、ファイル書き込みツールで `~/.roche/persona.md` に保存します。そのうえで次を実行します。

```bash
roche config set persona_file ~/.roche/persona.md
```

このファイルは、その後ワーカーチャットが `persona_refresh_days`（既定1日）ごとに「今の自分」で書き直します。前の版は `~/.roche/persona-history/` に残ります。

## 手順 6：hook を登録する（あなた）

次の hook を 1 つ登録して有効化します。

| 項目 | 値 |
| --- | --- |
| スクリプト | `~/workspace/custom-connectors/custom.discord-bot/hooks/discord-wake.sh` |
| 間隔 | 5 秒（rest モードでも 5 秒で構いません。巡回は `rest_poll_interval` の 30 秒ごとに抑えられます）。gateway モードでは 1 回の実行が最大 `hook_wait_seconds`（既定 4 秒）キューを見張るので、間隔はそれより長くします |
| タイムアウト | 120 秒 |
| 配送先 | **この Bot 専用のワーカーチャット**（メインのチャットではありません） |
| 起動プロンプト | `You are Roche's Discord reply worker. The wake payload below holds your instructions (guide), your persona and this run's work (items). Follow guide exactly and reply at once, without reading any file first.` |

有効化する前に dry run を 1 回実行し、トリガーがなければ silent で終わることを確認します。

メインのチャットに、次のメモを記憶として保存します。

> Roche（Discord コネクタ）は ~/workspace/custom-connectors/custom.discord-bot にある。設定・状態は ~/.roche。状態確認は `bin/roche doctor`、使い方は CONNECTOR.md、不具合は README.md のトラブルシューティングを見る。

## 手順 7：起動して確かめる（あなた → 持ち主）

### gateway の場合

```bash
roche start
roche autostart install
roche doctor
```

`roche autostart install` は、VM の起動時にデーモンを自動で立ち上げる systemd サービス（`/etc/systemd/system/roche.service`）を登録し、動いているデーモンを systemd の管理下に移します。パスワードなしの `sudo` が必要です。`PROBLEM` が出て登録できなかった場合はそのまま進んで構いません。その場合も、VM の再起動後は hook が最初に動いた時点でデーモンが起動します。

### rest の場合

```bash
roche poll --init
roche doctor
```

`doctor` の出力は `OK` / `NOTE` / `PROBLEM` の各行です。すべての `PROBLEM` を直し、最後に `All good.` が出るまで繰り返します。hook の行だけは、登録後 5〜10 秒たってから再確認します。

問題がなくなったら、次の文面を送ります。

> 最後の確認です。サーバーのどこかのチャンネルで **@<Bot の名前> こんにちは** と送ってみてください（候補に出てくる Bot を選んでから送信してください）。

1 分以内に、ワーカーチャットが起動して返信することを確認します。届かない場合は `roche status` と `roche doctor` で原因を調べます。

確認できたら、次の文面を送ってセットアップは完了です。

> 動きました！<Bot の名前> はサーバーにいます。メンションされたとき・Bot への返信・専用チャンネルの発言・あなたからの DM に反応します。サーバーでは、あなたの個人的なことは話しません。設定を変えたいときは、Muse のこのチャットで言ってください（例：「#general の発言にも全部反応して」）。

## 以後の運用

- 設定の変更：`CONNECTOR.md` の「Settings」を見て `roche config set ...` を実行します。デーモンは変更を自動で読み直します（`mode`、`auth`、`bot_user_id`、`application_id` だけは `roche restart` が必要）。持ち主は Discord の `/roche-config` からも変えられます。
- 不具合：`roche doctor` と `README.md` のトラブルシューティングを見ます。
- 更新：`git -C ~/workspace/custom-connectors/custom.discord-bot pull` → `bin/install.sh` → `roche restart`
- v0.3 より前からの環境では、更新後に `roche autostart install` を1回実行します（VM の再起動後すぐにオンラインに戻るようになります）。
- 高速化対応版（v0.2）より前に hook を登録した場合は、hook の起動プロンプトを手順 6 の新しい文面に差し替えます。古い文面のままでも動きますが、毎回 WORKER.md を読みにいくぶん返信が遅くなります。
