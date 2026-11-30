# NyanChu

Buy Me a Coffee へのリダイレクトページです。

## 地震通知（USGS M4.5+）

[`.github/workflows/earthquake-detector.yml`](.github/workflows/earthquake-detector.yml) が 5 分ごと（`*/5 * * * *`）に、USGS の過去 1 時間・世界の M4.5 以上を取得します。まだ送っていない地震だけを Webhook へ POST します。同じ USGS id のマグニチュード訂正などは再送しません。

POST する JSON:

```json
{
  "source": "usgs",
  "id": "us7000abcd",
  "mag": 5.2,
  "place": "10 km E of Example",
  "time_utc": "2026-11-30T05:12:34.560Z",
  "url": "https://earthquake.usgs.gov/earthquakes/eventpage/us7000abcd",
  "tsunami": 0,
  "alert": null
}
```

`alert` は PAGER の段階（`green` / `yellow` / `orange` / `red`）か `null` です。`tsunami` は `0` または `1` です。

### リポジトリシークレット

Settings → Secrets and variables → Actions に、次の 2 つを追加します。値はログに出ません。どちらかが無いとワークフローは失敗します。

| 名前 | 内容 |
| --- | --- |
| `QUAKE_WEBHOOK_URL` | 通知先の URL（`https://…`） |
| `QUAKE_WEBHOOK_SECRET` | リクエストヘッダ `Authorization: Bearer <この値>` に載せる共有シークレット |

### 動き

- 初回実行は、その時点でフィードにある id を `data/quake-seen.json` に記録するだけです。過去分は送りません。
- 送信に失敗したときは 1 回だけすぐ再送します。それでも失敗した id は未通知のまま残り、次の実行で再試行します。
- 記録ファイルは中身が変わったときだけコミットされます。7 日より古い id は削除します。
- デフォルトブランチは GitHub Actions からの `data/quake-seen.json` の push を受け付ける必要があります。

### 動作確認

スケジュールは、このワークフローがデフォルトブランチに入ってから動きます。それまでは Actions から手動実行できます。

Actions → **Earthquake detector** → **Run workflow** を開きます。

- `test_event_id` に USGS のイベント id（例: `us7000n05d`）を入れると、通知済みかどうかに関係なく、その 1 件だけを詳細フィードから取得して送ります。
- 空のまま実行すると、通常どおり未通知分だけを送ります。
