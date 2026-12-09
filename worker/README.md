# 状況ページを Web に置く（Cloudflare Workers）

Roche の状況ページを Cloudflare Workers に置き、Discord でログインした人だけが見られるようにします。

```
Muse VM（Roche）── 5分ごとに署名付きで送る ──▶ Worker（KV に保存）◀── Discord でログインして見る
```

- Muse VM には外から入れないので、Roche の側から送ります。送るのは hook の裏の処理なので、返信は遅れません。
- **送る版には発言の中身を載せません**。伏せるのは呼びかけの内容、伝言の中身、反応が付いた Roche の発言です。名前・場所・結果・数字は載ります。発言まで見たいときは、今までどおり `/roche-config page` を使ってください（持ち主にだけファイルで届きます）。
- 見られるのは `ALLOWED_USER_IDS` に書いた人と、`ALLOWED_GUILD_ID` のサーバーで `ALLOWED_ROLE_IDS` のロールを持つ人です。この一覧は Worker 側だけに置き、Roche からは変えられません。
- ロールはログインのときに確かめ、6時間でログインし直しになります。ロールを外された人も、遅くとも6時間で見られなくなります。
- Discord のアクセストークンは確認が済んだらすぐ取り消し、保存しません。
- Cloudflare の無料プランで足ります。5分ごとだと KV への書き込みは1日288回です。

## 1. 秘密の値を2つ作る

手元の端末で作り、メモしておきます（どこにも貼り出さないでください）。

```bash
openssl rand -hex 32   # PUSH_SECRET：Roche と Worker で同じ値
openssl rand -hex 32   # SESSION_SECRET：Worker だけが使う
```

## 2. Discord Developer Portal

Roche の Bot と同じアプリケーションを使います。

1. **OAuth2** を開き、**Client ID** を控えます。**Client Secret** は Reset して控えます（Bot のトークンには影響しません）。
2. **Redirects** に `https://<Worker のアドレス>/callback` を足します。例：`https://roche-status.<あなたのサブドメイン>.workers.dev/callback`。Worker のアドレスは手順3の deploy で分かるので、分かってから足してもかまいません。

## 3. Worker を作る

Node が入った手元の端末で、このフォルダ（`worker/`）に移って実行します。

```bash
npx wrangler login
npx wrangler kv namespace create STATUS        # 表示された id を wrangler.toml の kv_namespaces に
```

`wrangler.toml` の `[vars]` を埋めます。

| 項目 | 中身 |
|---|---|
| `DISCORD_CLIENT_ID` | 手順2の Client ID |
| `ALLOWED_USER_IDS` | いつでも見られる人の Discord ID（カンマ区切り。持ち主の ID を入れておくのがおすすめ） |
| `ALLOWED_GUILD_ID` | ロールで判定するサーバーの ID |
| `ALLOWED_ROLE_IDS` | 見てよいロールの ID（カンマ区切り） |

ID は Discord の「開発者モード」を有効にすると、右クリックで「ID をコピー」できます。

秘密の値を登録して deploy します。

```bash
npx wrangler secret put DISCORD_CLIENT_SECRET   # 手順2の Client Secret
npx wrangler secret put PUSH_SECRET             # 手順1の1つ目
npx wrangler secret put SESSION_SECRET          # 手順1の2つ目
npx wrangler deploy
```

## 4. Roche に送り先を教える（Muse VM で）

Muse に次のように頼みます。秘密の値は**ファイル経由**で渡し、コマンドラインには書きません。

1. `PUSH_SECRET` と同じ値をファイル（例：`~/push-secret.txt`）に書く。
2. `roche status-page --secret-file ~/push-secret.txt` を実行する。ファイルは Roche の中に移され、元のファイルは消されます。
3. `~/.roche/config.json` の `status_push` を設定する。

   ```json
   "status_push": {"enabled": true, "url": "https://roche-status.<あなたのサブドメイン>.workers.dev", "every_minutes": 5}
   ```
4. `roche status-page --push` で一度送ってみる。`"ok": true` が出れば届いています。

あとは hook が5分ごとに送ります。送れなくなると、毎日の点検（`roche doctor`）と日報に出ます。

## 困ったとき

| 症状 | 見るところ |
|---|---|
| `HTTP 401` | Roche と Worker の `PUSH_SECRET` が違うか、VM の時計が5分以上ずれている |
| `network error` | Worker のアドレスの書き間違い。または Muse VM のプロキシがそのアドレスへの通信を通していない |
| 「Roche から N 分間届いていません」 | VM の切り替え中か、Roche が止まっている。`roche status` で確かめる |
| ログインで「権限がありません」 | その人の ID かロールが `wrangler.toml` に入っているか。変えたら `npx wrangler deploy` |
| Discord で「redirect_uri が不正」 | 手順2の Redirects と Worker のアドレスが一致しているか |

## テスト

```bash
node --test worker/status-page.test.mjs
```

Node 20 以降で動き、パッケージもネットワークも使いません。Roche（Python）の署名が Worker で通ることも確かめています。
