# hype-funding

Hyperliquid の HYPE 無期限先物（HYPE-PERP）のファンディングレートを、公開APIから1時間ごとに記録するだけのリポジトリ。

- 口座・アドレス・鍵は一切使わない（市場データのみ）
- `collect.py` が `https://api.hyperliquid.xyz/info` を叩いて `data/` に保存
- GitHub Actions（`.github/workflows/collect.yml`）が毎時 :07 UTC に実行し、変更があればコミット

## data/

| ファイル | 内容 |
|---|---|
| `funding_HYPE.csv` | 1時間ごとのファンディングレート（`funding_rate` は小数。0.0000125 = 0.00125%/h） |
| `mark_HYPE.csv` | 実行ごとのマーク価格・現在のファンディング・OI |
| `summary.json` | 現在値と、24h / 3d / 7d / 30d の累計・平均・年率換算 |

ショート N 枚が受け取るファンディングの概算 = Σ（各時間の rate × N × その時のマーク価格）。プラスのレートはロングがショートに支払う。

## 市場全体のスナップショット（機会スキャン用）

`market_collect.py` が同じジョブで、公開の市場データだけを集めて、毎朝の「クリプト 機会スキャン」が読む材料を作る。口座・アドレス・鍵は使わない。どれかの取得に失敗しても残りは保存し、失敗は `errors` に残す。

- Hyperliquid：全銘柄のファンディング（現在値と7日平均）、建玉、現物と無期限先物の価格差、Binance・Bybit の予想ファンディング（Hyperliquid の API が返す値）
- 国内取引所（bitbank・bitFlyer・コインチェック・GMOコイン）の円建て価格と、ドル建て価格×ドル円との差
- ステーブルコインの1ドルからの乖離（DefiLlama）、Deribit の期日つき先物の年率ベーシス、WBTC・cbBTC・stETH の乖離

| ファイル | 内容 |
|---|---|
| `market_latest.json` | 直近1回分の全データと、基準に届いた項目（`flags`）。基準値は `thresholds` |
| `market_history.csv` | 実行ごとの要約1行（BTCのファンディング、国内価格の差、ベーシスなど。約400日分） |
| `market_fr_snapshots.csv` | 注目銘柄の取引所別ファンディング年率（14日分。続いているかの確認用） |

年率は小数（0.20 = 年20%）。`flags` は基準を機械的に当てはめただけで、手数料・スプレッド・送金時間・上限は見ていない。

GitHub の定時実行（毎時 :07）は実際には1日2〜3回しか動かないことが多い。新しいデータが要るときは Actions の「Run workflow」（workflow_dispatch）で手動実行する。

## Assistance Fund（AF）の記録

`af_collect.py` が同じ毎時ジョブで、プロトコルのシステムアドレス AF（`0xfefe…fe`、公開アドレス）だけを見て記録する。個人の口座は使わない。

- 手数料は台帳に記録されずに AF へ直接入り、AF はすぐに HYPE/USDC（`@107`）で HYPE を買う
- **買い戻し** = AF の約定（HYPE 枚数・使った USDC・平均単価）
- **AF に入った手数料** = 使った USDC ＋ AF の USDC 残高の増減 − 台帳上の USDC 入金
- **USDC 利回り（AQAv2）** = `0x5000…0000` からの USDC 送金（約30日ごと。2026/10/4 $14.58M、11/3 $15.92M）
- Hypurrscan の累計手数料（総額）は参考値として保存し、AF 着金との比率（普段 0.9 前後）で異常を検知する

| ファイル | 内容 |
|---|---|
| `af_buys_hourly.csv` | AF の買い戻し（UTC 1時間ごと） |
| `af_inflows.csv` | AF への台帳入金（利回り・ステーブル・HYPE・$1k 以上） |
| `af_snapshots.csv` | 実行ごとの AF 残高と Hypurrscan 累計手数料 |
| `af_daily.csv` | 日本時間の日ごとの集計（`bal_basis=no_snapshot` の日は残高変化を 0 と仮定した概算） |
| `af_summary.json` | 前日・直近7日・30日の集計、年換算、前回の利回り着金 |
