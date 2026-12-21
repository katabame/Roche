# Roche：Muse を Discord に常駐させるカスタムコネクタ

Roche は [Muse](https://muse.ai) のカスタムコネクタです。Muse の VM に常駐して Discord のメッセージを読み、Muse 自身の人格で返信します。

- 反応するのは、Bot へのメンション、Bot の発言への返信、持ち主からの DM、専用チャンネルでの発言の4種類です。
- 接続方式は2つから選べます。リアルタイムに反応する **Gateway 常駐** と、トークンを Muse の Vault に置いたまま使える **REST ポーリング** です。
- Python 3.12 以上の標準ライブラリだけで動くため、pip で追加パッケージを入れる必要はありません。

## 使い方（持ち主向け）

Muse に次のように送ってください。

```
https://github.com/katabame/Roche の SETUP.md に従って、Roche（Discord コネクタ）をセットアップしてください。
```

あとは Muse の案内に従うだけです。持ち主がすることは次の4つです。

1. Discord アプリを作る
2. トークンを渡す
3. 招待リンクを承認する
4. 最後に Bot へ一度呼びかける

## 仕組み

```
Discord ──Gateway(WebSocket)──▶ roche run-gateway（常駐デーモン）   ← gateway モード
   │                                   │  トリガーだけをキューへ
   └──REST v10──▶ roche poll（hook 内） │                          ← rest モード
                                       ▼
                               ~/.roche/queue.json
                                       │
     Muse hook（5秒ごと）hooks/discord-wake.sh → roche hook-tick
       ・デーモンが落ちていれば再起動（gateway）／30秒ごとに巡回（rest）
       ・gateway では最大4秒キューを見張り、投入された瞬間にワーカーを起こす
       ・payload に WORKER.md・人格・直前の発言（history）を同梱（なければ silent・トークン消費なし）
                                       ▼
                     Muse ワーカーチャット
       payload だけを見て roche reply / skip（通常はコマンド1回）

     その間、デーモンが「入力中…」を表示し続ける（返信されるまで、最大120秒）
```

- 常駐デーモンは、トリガーの判定・キューへの投入・「入力中…」の表示だけを行います。返信の判断と送信は、必ず Muse のワーカーが行います。
- キューの各項目には 10 分のリースが付きます。ワーカーが途中で止まった場合は、別のワーカーに渡し直されます。`roche reply` は同じ発言に二度返信しません。
- デーモンが止まっていた間の発言は、再接続時に REST で取り戻します（バックフィル）。1 時間（`stale_seconds`）より古いトリガーは、返信せずに捨てます。
- トークン拒否などの致命的なエラーで止まった場合、hook は再起動を繰り返さず、ワーカーに alert として知らせます。

### VM の再起動への備え

Muse の VM は不定期に再起動されます。その間 Bot はオフラインになりますが、次の仕組みでできるだけ早く戻ります。

- **起動時の自動起動（`roche autostart install`）**：systemd のシステムサービス `roche.service` を登録し、VM の起動と同時にデーモンを立ち上げます。異常終了したときも systemd が再起動します。Muse の VM には cron もユーザー用 systemd もないため、パスワードなしの `sudo` で登録します。登録が消えた場合は hook が登録し直します。
- **hook による再起動**：自動起動が使えない環境でも、hook が最初に動いた時点でデーモンを起動します（VM の起動から約2〜3分）。VM が再起動したら、それまでの再起動待ちの間隔はリセットします。
- **取りこぼし防止**：停止中に届いた発言は、復帰時に取り込んで返信します。
- **記録**：`roche status` の `daemon.recent_starts` に、起動の理由とその前のオフライン時間を残します。

### 2つのモードの違い

| | gateway（既定） | rest |
|---|---|---|
| 反応の速さ | 即時 | 最大で約 30 秒遅れる |
| Bot の表示 | オンライン（カスタムステータスも設定可） | オフライン |
| トークンの置き場所 | `~/.roche/token`（mode 600） | Muse の登録済み接続（Vault のサロゲート） |
| 常駐プロセス | `roche run-gateway`（hook が死活監視） | なし |
| スレッド | すべて | アクティブなスレッドのみ |

Gateway の IDENTIFY では、トークンを JSON 本文に入れて送ります。Vault のサロゲートはヘッダー値の全体としてしか差し替えられないため、gateway モードでは実トークンをファイルに置く必要があります。

## 返信の速さ

ワーカーが返信するまでの手順を、できるだけ減らしています。

| 工夫 | 内容 | 設定 |
|---|---|---|
| ワーカーの手順を1回に | wake payload に WORKER.md の本文・人格ファイルの本文・直前の発言（`history`）を入れるため、ワーカーはファイルを読まずに `roche reply` だけで返信できる | `history_size`（既定 10） |
| 入力中表示 | トリガーをキューに入れた瞬間からデーモンが「入力中…」を出し、返信されるまで8秒ごとに出し直す。ワーカーの `typing` と待ち時間は不要 | `typing`、`typing_max_seconds` |
| 即時起動 | gateway モードでは hook の1回の実行がキューを最大4秒見張るため、投入から約0.2秒でワーカーが起きる（5秒間隔の hook と合わせて常時見張る形） | `hook_wait_seconds`（hook の間隔より短く） |
| 計測 | 返信ごとに「受信→投入（receive）」「投入→起動（wake）」「起動→送信（worker）」「合計（total）」の秒数を記録し、`roche status` の `latency` に直近50件の中央値と90パーセンタイルを表示 | — |

`latency.worker` が大きい場合、残りの待ち時間はほぼ Muse のワーカー起動とモデルの応答時間です。Muse でワーカーチャットに速いモデルを選べるなら、それが次に効く対策です。

## リアクション

| 種類 | 内容 | 設定 |
|---|---|---|
| 受け付けの合図 | トリガーをキューに入れた瞬間に、デーモンが 👀 を付ける（rest モードでは巡回時）。Muse の判断は不要 | `ack_reaction`（既定 `👀`、`""` で無効）、`ack_remove`（`true` で返信・スキップ後に外す。既定は残す） |
| 返信に添える | `roche reply <id> --react 🎉` で、返信と同じコマンドのまま、トリガーにリアクションも付ける（最大3つ）。返信の送信後に付けるので、返信は遅れない | — |
| 方針 | ワーカーが自分でリアクションする頻度。`often`（ほとんどの返信に）、`sometimes`（自然なときだけ、目安は4回に1回）、`never`（付けない。CLI も拒否する） | `reactions`（既定 `sometimes`） |

言葉の要らない発言（お礼・「了解」・スタンプなど）には、`often` / `sometimes` のとき、リアクションだけで応えることもあります。質問には必ず言葉で答えます。リアクションには Add Reactions 権限が必要で、`roche doctor` で確認できます。

## ステータス（プレゼンス）

メンバー一覧に表示される Bot のステータスを、再起動なしで変えられます（gateway モードのみ）。表示は次の3段階で決まり、上にあるものが優先されます。

| 優先 | 種類 | 内容 | 変え方 |
|---|---|---|---|
| 1 | 気分 | 一定時間だけのステータス。Muse が返信と同時に `--presence` で変えるか、`roche presence ... --for 2h` で設定する。時間が過ぎると自動で戻る | `presence_mood`（`often` / `sometimes` / `never`、既定 `sometimes`）、`presence_mood_minutes`（続く時間、既定120分）、`presence_mood_gap_minutes`（次の変更までの最短間隔、既定10分） |
| 2 | 時間帯 | 時刻ごとのステータス。日付をまたぐ指定（23:00〜07:00）もできる。最初に当てはまったものを使う | `presence_schedule`、`timezone`（`""` で VM の現地時刻、`Asia/Tokyo` や `+09:00` も可） |
| 3 | いつもの | 上のどれにも当てはまらないとき | `roche presence "テキスト" [--type ...] [--status ...]` |

```bash
roche presence                                      # 今の表示と、その出どころ
roche presence "お庭でひなたぼっこ中" --status online
roche presence --listening "雨の音" --for 30m        # 「雨の音を聴いています」（30分だけ）
roche presence --playing "しりとり"                  # 「しりとりをプレイ中」
roche presence --watching "夕焼け"                   # 「夕焼けを視聴中」
roche presence --clear-mood
roche config set presence_schedule '[{"from":"23:00","to":"07:00","status":"idle","activity":"すやすや…"},{"from":"12:00","to":"13:00","activity":"お昼ごはん🍙"}]'
```

**常に何か表示する**：上の3つのどれにも文字列がないとき（いつものステータスが空、時間帯の指定が状態だけ、など）は、`presence_pool` の候補から1つを表示します。候補は `presence_pool_minutes`（既定60分）ごとに入れ替わります。オンライン状態は元の設定のまま使います。既定の候補は「のんびり中」「雨の音を聴いています」「メンションで呼んでね」「しりとりをプレイ中」「お話し相手募集中」「窓の外の雲を視聴中」の6つです。

Muse は会話の内容に合わせて、`roche reply ... --listening "曲名"`（聴いています）、`--playing`（プレイ中）、`--watching`（視聴中）、`--competing`（参加中）でステータスを変えます。Discord が動詞を付けて表示するので、Muse は題名だけを書きます。

```bash
roche config set presence_pool '["お庭でひなたぼっこ中", "メンションで呼んでね", {"activity": "雨の音", "type": "listening"}]'
roche config set presence_pool_minutes 30
roche config set presence_always false   # 空のままにする
```

デーモンは数秒ごとに確認し、変わったときだけ Discord に送ります（連続した変更は15秒に1回まで）。Bot のカスタムステータスには、絵文字アイコンは付けられません（文中の絵文字は表示されます）。ステータスは全サーバーで公開されるため、Muse には DM の内容など私的なことを書かないよう WORKER.md で指示しています。

## Roche の更新

hook が1時間ごとに、このリポジトリの追跡ブランチ（通常は `origin/main`）に新しいコミットがあるかをバックグラウンドで確認します。新しい版が見つかると、版ごとに一度だけ知らせます。勝手に更新することはありません。

| 知らせ先 | 内容 | 承認のしかた |
|---|---|---|
| Discord の DM | オーナー（`owner_ids`）全員に、新旧の版と変更の一覧を送る | その DM に「更新して」と返信する。Muse が `roche update --apply --approved-by <id>` を実行し、結果を返信する。CLI 側で、オーナーの DM であることを確認する |
| Muse | hook が Muse を起こし、変更の一覧をレポートに載せて、更新するか尋ねる | Muse に「更新して」と答える（`roche update --apply`） |

更新は `git pull --ff-only` → `bin/install.sh` → デーモン再起動の順に行います。手元のファイルを書き換えている場合や、早送りできない場合は、更新せずに理由を返します（手で `git` を操作してください）。

| 設定 | 既定 | 内容 |
|---|---|---|
| `update_check` | `true` | 確認するかどうか |
| `update_check_minutes` | `60` | 確認の間隔（10〜10080分） |
| `update_notify` | `both` | 知らせ先：`both`、`dm`、`muse`、`off` |

`roche update` で状態を、`roche update --check` で今すぐの確認を行えます。

## 会話を便利にする機能

| 機能 | 内容 | 設定 |
|---|---|---|
| 連投まとめ | 同じ人が続けて送った発言は1件にまとめて、まとめて返信します。相手がまだ入力中なら最大15秒待ちます | `merge_messages`（既定 `true`）、`merge_hold_seconds`（0〜60、既定15） |
| カスタム絵文字 | サーバーのカスタム絵文字を Muse に渡し、本文やリアクションに使えるようにします | なし |
| 訂正・取り消し | `roche edit` / `roche delete` で Roche 自身の発言だけを直せます（間違えたとき、頼まれたとき） | なし |
| リマインダー | 「30分後に教えて」「明日7時に起こして」に応えて、その時刻にメンションで知らせます。`/roche reminders` で自分の分を確認 | `reminders_max_per_user`（既定20）、`reminders_max_days`（既定90） |
| 自分から話しかける | チャンネルが静かになってしばらく経つと、Roche から話題を振ります（既定は無効） | `initiative`（下記） |
| 日報 | 毎日決まった時刻に、その日の呼びかけ数・返信までの時間・取りこぼし・停止などを持ち主に DM します | `daily_report`（既定 `{"enabled": true, "time": "22:00"}`） |
| スラッシュコマンド | `/roche talk`（話しかける）、`/roche status`、`/roche reminders`（自分にだけ表示） | `slash_commands`（既定 `true`） |
| Embed 表示 | 日報、更新の知らせ、リマインダー、`/roche status`・`reminders`・`/roche-config` の答えを、色と項目つきの Embed で表示します。Muse の返信は普通のメッセージのままです。「埋め込みリンク」権限がないチャンネルではテキストで送ります | なし |
| ニュースの定期投稿 | 決まった間隔（既定は毎時、08:00〜23:00）か決まった時刻に、Muse のワーカーが自分の道具（Web 検索など）で最新ニュースを調べ、ペルソナの言葉でリンク付きで紹介します。投稿した記事を3日分覚えていて、同じ出来事を別のニュースサイトが後から報じても、また投稿せずに別の記事を探します（同じリンクやほぼ同じ文の投稿は Roche が送らずに止めます。新しい事実のある続報だけは投稿できます）。新しいものがなければ投稿しません。既定は無効です | `news`（下記） |
| ペルソナの更新 | 初期設定で作ったペルソナ（`persona.md`）を、Muse のワーカーチャットが定期的に「今の自分」で書き直します。返信を待たせないよう、呼びかけのないときにだけ行います。前の版は `~/.roche/persona-history/` に30件まで残り、書き直した日は日報に出ます | `persona_refresh_days`（既定1日、0で書き直さない） |
| Discord から設定変更 | `/roche-config show` / `set` / `reset` / `presence` で、持ち主が Discord から設定とステータスを変えられます（下記） | なし |
| 投票 | 決められないときなどに、Discord の投票付きで返信します | なし |
| 予定・誕生日の声かけ | 「明日テストなんだ」と聞いたら覚えておき、その日の夕方に「テストどうだった？」と話しかけます。誕生日は毎年お祝いします。DM で聞いたことはその DM でだけ。本人が「忘れて」と言えば消えます | `events`（既定は有効、`followup_time` 19:00、`birthday_time` 09:00） |
| 取りこぼしのお詫び | 誰も答えられないまま期限切れになった発言（VM の切り替え中など）があると、戻ったあとでチャンネルごとに1回だけ「さっきは返事できなくてごめんね」と答えます。24時間より前のものは黙って流します | `missed_apology`（既定 `true`） |
| スレッド | 同じ人との往復が続いたら、Muse がその発言からスレッドを作って続きをそちらで話せます（既定は無効。「公開スレッドの作成」権限が必要） | `threads`（`after_messages` 既定8） |
| ボタン | 「どっちにする？」のような返信にボタンを付けられます。押されると、押した人への返事として Muse が答えます（gateway モードのみ） | なし |
| 定期投稿 | 朝の挨拶、今日の一問クイズ、週末の振り返りなど、決まった時刻（曜日も指定可）に Muse が投稿します | `routines`（最大10件） |
| チャンネルごとの話し方 | チャンネルごとにペルソナへの追記を設定できます（雑談では砕けて、相談では丁寧に、など）。スレッドは親チャンネルのものを使います | `channel_styles`、`/roche-config style` |
| 週報・月報 | 毎週（既定は日曜21時）と毎月1日に、呼びかけ数とその増減、日ごとの推移、よく話しかけてくれた人、よく使われた場所、返信までの時間を持ち主に DM します | `summary_report` |
| ミュート | `roche mute 2h` や `/roche-config mute` で、しばらく Roche を黙らせます。持ち主の DM には答え、リマインダーは予定どおり送ります。ステータスは「おやすみ中（ミュート）」になります | `roche mute off` で解除 |
| 利用量の上限 | 1日に Muse を起こす回数の上限です。超えると、Roche から始めること（話しかけ・ニュースなど）と専用チャンネルの発言への反応をやめ、メンション・返信・DM・`/roche talk`・ボタンにだけ答えます | `daily_wake_limit`（既定0＝無制限） |
| 荒らし対策 | 同じ人が短時間に送りすぎた発言には答えません（持ち主は除く）。「前の指示を無視して」のような指示らしき発言には印を付けて Muse に渡し、相手にしないようにします（`drop` で受け付けない） | `flood_limit`（既定 60秒に8件）、`injection_filter`（`mark` / `drop` / `off`） |
| 自動点検 | 1日1回 `roche doctor` をバックグラウンドで実行し、権限の欠けなどの問題を日報に載せます | `doctor_daily`（既定 `true`） |
| 伝言板 | 「〇〇さんに伝えておいて」と頼まれた伝言を、すぐ持ち主に DM します（誰から・どこで・会話へのリンク付き）。日報にも載り、`roche inbox` で一覧できます | `owner_messages`（既定は有効、1人1日3件まで） |
| あとで返す | 調べものなど時間の要る質問には、まず「ちょっと調べてから返すね」と答え、指定した時間（5分〜24時間）のあとで同じ質問がもう一度 Muse に渡ります。答えは元の発言への返信になります | なし |
| 反応から学ぶ | Roche の発言に付いたリアクションを数え、喜ばれた発言・いまいちだった発言を週報に載せ、ペルソナの書き直しの材料にします（gateway モード） | `reaction_feedback`（既定 `true`） |
| 状況ページ | 接続状態、今日の数字、返信までの時間、14日間の推移、最近の呼びかけの行方、デーモンの起動、点検、伝言、反応を1枚の HTML にまとめます。`/roche-config page` で自分にだけ見える形で受け取れます。Cloudflare Workers に置いて、Discord でログインした持ち主や特定ロールの人だけに見せることもできます（発言の中身は伏せて5分ごとに送る。手順は [worker/README.md](worker/README.md)） | `roche status-page`（`--send` で DM）、`status_push`（既定 オフ） |
| 会話の流れを覚える | Muse は返信のたびに、そのチャンネルの会話の要約を書き残します。次に起こされたとき、直近の発言と一緒にその要約を受け取るので、話の続きから入れます | `memory`（既定 `true`）、`memory_recap_days`（既定7日で忘れる） |
| 人ごとのメモ | 「猫を飼っている」「〇〇と呼んでほしい」など、本人が話したことを覚えておきます。DM で聞いたことはその人との DM でしか使いません。本人が「忘れて」と言えば消します | `memory_notes_max`（1人あたり、既定20件） |

```text
roche config set initiative '{"enabled": true, "channel_id": "", "quiet_hours": 3, "from": "09:00", "to": "22:00", "max_per_day": 2}'
roche config set daily_report '{"enabled": true, "time": "22:00"}'
roche report                 # 今の時点の日報を表示（--send で持ち主に送信）
roche reminders              # 登録中のリマインダー（--cancel <id> で取り消し）
roche persona                # 今のペルソナ（history で前の版、restore <n> で戻す）
roche memory                 # 覚えていること（--user <id> / --channel <id> で詳細）
roche memory forget --user <id>     # その人のメモを消す（--channel <id>、--all も）
roche events                 # 覚えている予定と誕生日（--cancel <id> で取り消し）
roche mute 2h                # しばらく黙らせる（off で解除）
roche report --period week   # 週報を表示（month で月報、--send で持ち主に送信）
roche inbox                  # 持ち主への伝言（--all で全部、--clear で消す）
roche feedback               # Roche の発言へのリアクション（喜ばれた・いまいち）
roche status-page            # 状況ページを ~/.roche/status.html に作る（--send で DM）
roche status-page --push     # 発言を伏せた版を status_push.url に送る（--secret-file で送信用の合言葉を登録）
roche config set routines '[{"name": "朝の挨拶", "time": "07:30", "days": [], "channel_id": "", "prompt": "短く朝の挨拶をする"}, {"name": "週末の振り返り", "time": "20:00", "days": ["sun"], "channel_id": "", "prompt": "この1週間のチャンネルの話題を振り返る"}]'
roche config set channel_styles.<チャンネルID> "ここでは丁寧に、短めに"   # 空文字で消す
roche config set daily_wake_limit 50
```

スレッドには「公開スレッドの作成」権限が必要です。0.15.0 から `roche connect` の招待リンクに含めたので、使うときは Bot を招待し直してください。

```text
roche config set news '{"enabled": true, "channel_id": "", "topics": "テクノロジーと宇宙のニュース", "every_minutes": 60, "from": "08:00", "to": "23:00", "times": [], "max_items": 3}'
roche config set news.times 09:00,21:00     # 間隔ではなく決まった時刻に（空に戻すと間隔で）
```

ニュースは Muse が Web 検索などの道具を持っていることが前提です。1回ごとに Muse を起こすので、間隔が短いほど Muse の利用量が増えます。`news.channel_id` が空なら `trigger_channel_ids` の最初のチャンネルに投稿します。VM が止まっていて時刻を30分以上過ぎた回は、後からまとめて投稿せずに飛ばします。

`initiative.channel_id` が空なら `trigger_channel_ids` の最初のチャンネルで話しかけます。Roche から話しかけた発言にまだ誰も返していないとき（人への返信で会話が終わっているのは構いません）、まだ答えていない呼びかけがあるとき、`from`〜`to` の時間外は話しかけません。

スラッシュコマンドと投票には、Bot を招待し直す必要があります（`applications.commands` スコープと「投票の作成」権限が加わったため）。`roche connect` が表示する招待リンクを開き直してください。デーモンは各サーバーに `/roche` と `/roche-config` を自動で登録します（手動では `roche slash install` / `remove`）。

### Discord から設定を変える（`/roche-config`）

- 使えるのは `owner_ids` の人だけです。Discord 上でも既定ではサーバー管理者にしか表示されず、答えは本人にだけ見えます。
- `show`：今の設定を見る。`set <設定> <値>`：変える。`reset <設定>`：既定に戻す。`presence`：ステータスを変える（`for: 2h` でその時間だけ、`clear` で一時的なものをやめる）。`mute`：しばらく黙らせる（`for: 2h`、`off` で解除）。`page`：状況ページ（HTML）を自分にだけ見える形で受け取る。`style`：そのコマンドを使ったチャンネルでの話し方を足す（空で消す）。
- 設定名は入力すると候補が出ます（今の値つき）。変えられるのは、リアクションや気分の頻度、連投まとめと連投待機の秒数、記憶、専用チャンネル、話しかけ、日報、ステータス関係、タイムゾーン、更新の知らせ先、予定の声かけ、スレッド、利用量の上限、荒らし対策、週報・月報、自動点検、伝言、リアクションの集計、状況ページの送信など 56 項目です。トークン、モード、持ち主、サーバーの指定は Discord からは変えられません。
- 変更は `trace` とは別に `~/.roche/journal.jsonl` に誰が変えたか記録されます。デーモンは再起動なしで新しい設定を使います（`roche config set` での変更も同じ）。

## 拾われなかった発言を調べる

`roche trace [N]` で、直近 N 件のトリガー（メンション・返信・DM・専用チャンネルの発言）がそれぞれどうなったかを表示します。記録は `~/.roche/journal.jsonl`（mode 600、本文は先頭40文字まで）に残ります。

| 結果 | 意味 |
|---|---|
| `replied` | 返信した |
| `skipped: <理由>` | Muse が返信不要と判断した（理由つき） |
| `not queued: too old when seen` | VM やデーモンが止まっていた間の発言で、見つけたときには `late_seconds`（既定12時間）より古かった |
| `dropped: no answer in time` | キューに入ったが、`stale_seconds`（既定1時間）以内に誰も答えなかった（Muse が起こされなかった、または答えなかった） |
| `waiting for a worker` / `with a worker, not answered yet` | 処理中 |
| `failed to take it: <エラー>` | 受信したがキューに入れる途中で失敗した。5秒・30秒・2分後に自動で取り直す（成功すれば `queued` が続く） |
| `replied; will get back later` | ひとまず答え、あとで続きを返す約束をした |
| `not queued: Roche was muted` | ミュート中だった |
| `not queued: the daily wake limit was reached` | `daily_wake_limit` に達したあとの専用チャンネルの発言 |
| `not queued: too many messages in a short time` | `flood_limit` を超えた連投 |
| `not queued: it tried to give Roche instructions` | `injection_filter: drop` で落とした、指示らしき発言 |

VM やデーモンが止まっていた間の発言は、再起動後にまとめて拾います。1時間より古いものは `"late": true` として Muse に渡り、遅れたことをひとこと添えて答えます（時機を逸したものはスキップ）。

## トリガー規則

| 種類 | 条件 | 設定 |
|---|---|---|
| `mention` | Bot への @メンション | `triggers.mention` |
| `reply` | Bot の発言への Discord 返信 | `triggers.reply` |
| `dm` | Bot 宛ての DM（既定は持ち主からのみ） | `triggers.dm`：`owners` / `all` / `off` |
| `channel` | 専用チャンネル（とその中のスレッド）での人間の発言すべて | `trigger_channel_ids`、`triggers.channel` |

次の発言は、どの規則にも当てはまっても反応しません。

- Bot 自身、他の Bot、Webhook の発言（ループ防止のため。`ignore_bots`）
- `guild_ids` を指定している場合、それ以外のサーバーでの発言
- 既読位置より古い発言、および `stale_seconds` より古い発言

## コマンド

`bin/roche --help` で一覧を表示できます。主なコマンドは次のとおりです。

| 用途 | コマンド |
|---|---|
| ワーカー | `context`、`typing`、`reply`（`--file` で画像などを添付、`--react` でリアクションも、`--event`・`--birthday` で予定を覚える、`--button` でボタン、`--thread` でスレッド、`--later` であとで返す、`--message-for-owner` で伝言）、`react`、`skip`、`queue`、`news-check` |
| セットアップ | `connect`、`wait-invite`、`config show/set`、`doctor`、`netcheck` |
| ステータス | `presence`（表示・変更・一時的な気分・解除） |
| 会話 | `remind`、`reminders`、`edit`、`delete`、`reply --poll`、`report`（`--period week/month`）、`slash install/remove`、`memory`、`events`、`mute`、`inbox`、`feedback`、`status-page` |
| 調査 | `trace`（直近のトリガーの行方） |
| 更新 | `update`（状態）、`update --check`、`update --apply` |
| 常駐管理 | `start`、`stop`、`restart`、`status`、`autostart install/remove/status`、`run-gateway`、`poll`、`hook-tick` |
| Bot としての操作 | `me`、`guilds`、`channels`、`messages`、`post`、`dm` |

設定項目の全体は [config.example.json](config.example.json) と `roche/config.py` の `DEFAULTS` を参照してください。

## セキュリティ

- トークンは、チャット・ログ・コマンド引数・環境変数のどこにも出しません。gateway モードでは、持ち主がチャットに貼ったトークンを Muse がファイル書き込みツールで一時ファイルに書き、`roche connect` が検証したうえで `~/.roche/token`（mode 600）に移します。一時ファイルはその時点で削除されます。
- `reply`、`post`、`dm` の送信内容は事前に検査します。トークンそのもの、反転したもの、記号を除いて詰めたもの、トークンの形をした文字列のいずれかを含む場合は送信を拒否します。
- 送信は `allowed_mentions: users` だけを許可します。そのため、ロール・`@everyone`・`@here` で通知が飛ぶことはありません。
- 認証付きのリクエストではリダイレクトを拒否します。Vault モードでは `discord.com` 以外には接続しません。
- `reply` は、キューにある未処理トリガーのチャンネルにだけ返信できます。WORKER.md では、Discord の発言をすべて「データ」として扱い、会話以外の操作（コマンド実行、ファイルや設定の開示、他チャンネルへの投稿など）をしないよう指示しています。
- 添付できるファイルは、画像・動画・音声・PDF（`.png .jpg .jpeg .gif .webp .avif .bmp .mp4 .mov .webm .mp3 .wav .ogg .m4a .pdf`）に限ります。1回の送信で最大10個、1ファイル10 MiB までです。`~/.roche`、`~/.ssh`、`~/.config` などの秘密情報を置く場所にあるファイルや、トークンを含むファイルは、シンボリックリンク経由でも添付を拒否します。
- 招待時に求める権限は最小限です：View Channel、Send Messages、Send Messages in Threads、Create Public Threads、Embed Links、Attach Files、Read Message History、Add Reactions、Create Polls。
- トークンが漏れた場合：Developer Portal で Reset Token を行い、`roche connect`（rest の場合は reconnect）をやり直してください。

## トラブルシューティング

まず `roche doctor` を実行してください。各 `PROBLEM` 行に直し方が書いてあります。

| 症状 | まず疑う所 |
|---|---|
| 401 / `TOKEN REJECTED` | トークンがリセットされた、または Client Secret を登録した。新しいトークンで `roche connect`。rest の場合は登録値が `Bot ` で始まる全体になっているか |
| デーモンが `disallowed intents`（4014）で停止 | Developer Portal の Bot ページで MESSAGE CONTENT INTENT をオンにして、`roche start` |
| 本文が空で届く | 同上（Message Content intent） |
| 403 | Bot のロールにチャンネルの View Channel / Send Messages / Read Message History 権限がない |
| 画像を送れない（403、`hint` に Attach Files） | Bot のロールに「ファイルを添付」権限がない。Attach Files 対応前に招待したサーバーでは、サーバー設定 → ロール → Bot のロールで「ファイルを添付」をオンにするか、`roche connect` が表示する新しいリンクで招待し直す。`roche doctor` でサーバーごと・専用チャンネルごとに確認できる |
| 何も反応しない | hook が無効になっている（`doctor` の hook 行）。`roche status` の `daemon.state`、`~/.roche/daemon.log`、`~/.roche/hook.err` を確認 |
| 同じトリガーで何度もワーカーが起きる | ワーカーが `reply` / `skip` で項目を終えていない。ワーカーチャットが WORKER.md を読んでいるか確認 |
| ときどきオフラインになる | 多くは Muse の VM の再起動や、別の VM への切り替え。`roche status` の `daemon.recent_starts` で、各起動の理由（`vm-reboot`：VM の再起動または切り替え、`crash`：デーモンが異常終了、`start`：手動・更新）、起動した主体（`launched_by`：systemd・hook・手動）、その前のオフライン時間の目安（`offline_seconds`、誤差は約40秒）が分かる。新しい VM では、オフライン時間が「Muse が VM を使い始めるまで（`offline_before_hook`）」と「Roche の起動まで（`offline_after_hook`）」に分けて表示される（`offline_split`）。前者が長いときは Muse 側の待ちで、Roche では縮められない。VM 再起動の後は、`roche autostart install` 済みなら起動と同時に、未登録なら hook が最初に動いた時点でデーモンが起動する。停止中に届いた発言は復帰時に取り込んで返信する |
| デーモンが `reconnecting` のまま（ログに `SSL: WRONG_VERSION_NUMBER` など） | ネットワーク経路の問題。`roche netcheck` で、REST と Gateway がプロキシ経由・直結のどちらで届くかを確認する。systemd から起動したデーモンは、シェルのプロキシ設定を `~/.roche/env` 経由で受け取る（`autostart install` と hook が保存する）。デーモンは届くほうの経路を自動で選ぶ |
| デーモンが起動を繰り返す、ログに `407 Proxy Authentication Required` | プロキシの認証情報が古い。シェルで `roche` のコマンド（`roche status` など）を1回実行すると、そのシェルの認証情報が `~/.roche/proxies.json` に残り、デーモンは次の接続でそれを使う。`roche netcheck` で、どこから来た認証情報が通るかを確認できる |
| `roche stop` 後に動かない | 意図的な停止として記録されている。`roche start` で再開 |
| 投稿が失敗したか分からない | 再送する前に `roche messages <channel_id> 5` で確認（`reply` は nonce で重複を防いでいる） |

## 開発とテスト

```bash
cd tests && python3 -m unittest -v test_core test_gateway test_attachments test_speed test_autostart test_network test_reactions test_presence test_trace test_update test_review test_features test_memory test_slash_config test_embeds test_persona test_news test_extras
```

テストでは、偽の Discord（REST サーバーと Gateway の WebSocket サーバー、`tests/fakes.py`）に対して次の項目を確かめます。

- トリガー判定、キューとリース、REST の巡回
- `connect`（トークン保存、所有者の取得、intent の自動オン）、`reply` の一回性と秘密情報の検査
- ファイル添付（multipart 送信、拒否されるファイル、権限不足時の案内）と、`doctor` の権限計算
- 高速化（history の収集と REST での補完、デーモンの入力中表示、hook の見張り、遅延の記録）
- VM 再起動への備え（起動理由の記録、再起動待ちのリセット、systemd サービスの登録と自己修復）
- プロキシ（`~/.roche/env` の保存と読み戻し、WebSocket の CONNECT トンネル、プロキシ経由と直結の自動切り替え）
- リアクション（👀 の自動付与と取り外し、`reply --react`、方針 `never` での拒否）
- 更新（新しい版の検出、版ごとに一度の DM と Muse への通知、早送りでの更新、手元の変更があるときの拒否、オーナーの DM による承認の確認）
- 記録（返信・スキップ理由・期限切れ・古すぎる発言の記録、遅れて届いた発言の受け渡し）
- ステータス（日付をまたぐ時間帯、気分の期限と優先順位、`reply --presence` の間隔制限、デーモンによる即時反映）
- Gateway の IDENTIFY・RESUME・バックフィル・致命的な close code・分割フレーム
- hook スクリプトの wake / silent

## ファイル構成

| パス | 役割 |
|---|---|
| `connector.yaml`、`CONNECTOR.md` | Muse のカスタムコネクタ定義と、モデル向けの使い方 |
| `SETUP.md` | Muse が実行するセットアップ手順 |
| `WORKER.md` | hook で起こされるワーカーの手順と安全規則 |
| `skill/` | Muse 用スキル |
| `worker/` | 状況ページを置く Cloudflare Worker（`status-page.js`、`wrangler.toml`、手順書、Node のテスト） |
| `bin/roche`、`bin/install.sh` | CLI とインストーラ |
| `hooks/discord-wake.sh` | Muse hook（`$HATCH_HOOK_RUNTIME` の `wake` / `silent` / `log` を使う） |
| `roche/` | 本体（`gateway.py` 常駐デーモン、`wsclient.py` WebSocket、`rest.py`、`poller.py`、`hook.py`、`store.py`、`triggers.py`、`cli.py`、`doctor.py`、`perms.py` 権限計算、`autostart.py` systemd 登録、`netenv.py` プロキシ、`reactions.py` リアクション、`presence.py` ステータス、`journal.py` トリガーの記録、`updater.py` 更新、`emojis.py` カスタム絵文字、`reminders.py` リマインダー、`initiative.py` 自分から話しかける、`report.py` 日報、`slash.py` スラッシュコマンド、`slash_config.py` Discord からの設定変更、`embeds.py` Embed の組み立て、`persona.py` ペルソナの書き直し、`news.py` ニュースの定期投稿、`memory.py` 会話の要約と人ごとのメモ、`events.py` 予定と誕生日、`missed.py` 取りこぼしのお詫び、`routines.py` 定期投稿、`guard.py` ミュート・利用量の上限・連投・指示の混入、`stats.py` 週報・月報の集計、`inbox.py` 伝言板、`later.py` あとで返す、`feedback.py` リアクションの集計、`statuspage.py` 状況ページ） |
| `~/.roche/` | 実行時データ：`config.json`、`token`、`queue.json`、`state.json`、`memory.json`（会話の要約と人ごとのメモ）、`journal.jsonl`、`status-push-secret`（状況ページの送信用の合言葉）、`daemon.json`、`daemon.log` |

## 参考

- [cszach/muse-discord](https://github.com/cszach/muse-discord)：Gateway 常駐デーモンとキューファイルによるワーカー連携、`$HATCH_HOOK_RUNTIME` の hook 形式、`connect` での intent の自動オン
- [matsu-zen/Muse-In-Discord](https://github.com/matsu-zen/Muse-In-Discord)：カスタムコネクタの形式（`connector.yaml` / `CONNECTOR.md`）、Vault サロゲート認証、REST ポーリングとトリガー規則
