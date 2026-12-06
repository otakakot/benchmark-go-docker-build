# PR ビルドキャッシュ戦略ベンチマーク結果

対象リポジトリ: `otakakot/benchmark-go-docker-build`
計測日: 2026-12-06
ワークフロー: `.github/workflows/build.yaml`（5 ジョブ）

## TL;DR

- **PR の通常フィードバック（main.go 変更あり）は `copy-build` が最速**（ジョブ中央値 33s）。
- **変更なし PR** は `gha-cache`（27s）と `copy-build`（28s）がほぼ同等で最速。
- **`gha-cache` はソース変更 PR に弱い**（62s）。layer cache が効かず、コンテナ内でフルビルド + cache export が発生するため、キャッシュなしの `build`（59s）より遅くなる。
- **コールド PR** では `copy-build`（49s）が最も速く、キャッシュ系は restore/save のオーバーヘッドで `build`（56s）より遅い。特に `cache-dance` は 86s。
- マルチステージビルドを維持するなら、**`cache-from`（ホストの Go キャッシュを build context 化）が最も安定**（warm 40–45s、ソース変更でも 45s）。
- cache mount 方式（`cache-dance`）は warm では健闘するが、コールド時の抽出・保存コストが大きい。

> `copy-build` はホストで Go build を行うため、`Build Docker image` ステップだけを見ると 4–6s と極端に速く見える。比較は **ジョブ全体（ホスト build を含む）** で見る必要がある。

---

## 1. 計測対象とワークフロー修正

最終的な 5 ジョブ:

| job | 方式 |
|---|---|
| `copy-build` | ホストで `go build` → `docker/copy/Dockerfile` でバイナリを COPY |
| `build` | マルチステージ・キャッシュなし（対照） |
| `gha-cache` | BuildKit `type=gha` の layer cache のみ |
| `cache-dance` | `actions/cache` + `RUN --mount=type=cache` の注入のみ（gha layer cache は使わない） |
| `cache-from` | `actions/cache` の Go キャッシュを build context としてコンテナへ渡す |

計測前に修正した問題:

1. `cache-from` の `actions/cache` restore/save で `path` の順序が逆で、version ハッシュが一致せず **常に restore ミス**していた。
2. `cache-dance` の `cache-mount` がリポジトリ直下にあり、build context に約 **149.71MB** 含まれていた。`.cache/cache-mount` に移して **13.0kB** に削減。
3. `gha-cache` と `cache-dance` が同じ `type=gha` スコープへ同時 export して上書きしていた。scope を分離し、cache-dance は gha layer cache を使わない構成に変更。
4. `cache-dance` の save を main ステップに分離すると、save が post の cache 抽出より先に走り、空のキャッシュ（199B）を保存してしまう。cache-dance は単一の `actions/cache`（post-save）に戻した。
5. `hashFiles` に `go.sum` を追加。`cache-from` のキーを `cache-from-go-` に namespace 化。
6. 過去履歴から `copy-build` を復活。`compose.yaml` は削除。

---

## 2. 方法

### 条件

| ID | 内容 | n |
|---|---|---:|
| F-C-main | 全キャッシュ削除後の main（コールド基準） | 1 |
| F-M-warm | main の warm 状態（rerun） | 5 |
| F-P1 | main warm 状態の fresh PR・build 対象の変更なし | 5 |
| F-P3 | main warm 状態の fresh PR・`main.go` 変更 | 5 |
| F-C-pr | 全キャッシュ削除後の fresh PR（コールド） | 3 |

- PR はすべて同一リポジトリ内ブランチから作成（fork ではない）。
- `F-P1` の変更は README へのコメント追記のみ。README は `.dockerignore` の `*.md` で除外されるため build context に影響しない。
- `F-P3` は `main.go` の health レスポンス文字列を変更。`go.mod` / Dockerfile は変更しない。
- コールド条件は `gh cache delete --all` 後に実行。
- main の rerun は `gh run rerun`（同じ run / 同じ SHA を使用）。

### 指標

1. `Build Docker image` ステップ秒数
2. ジョブ全体秒数（checkout / cache restore / ホスト Go build / post 処理を含む）
3. BuildKit の `DONE` / `CACHED`、`actions/cache` の hit/miss

ステップ時刻は GitHub Actions API の 1 秒精度。n=5 の中央値と min–max を報告する。

### 環境

- `ubuntu-latest`（GitHub-hosted、linux/amd64）
- Docker Engine 29.x / BuildKit v0.35.1 / buildx v0.39.1
- Go 1.27.4
- 各 run は 5 ジョブ並列（それぞれ別ランナー）

---

## 3. 結果

### 3.1 warm main（F-M-warm, n=5）

| job | ジョブ全体 (s) | Build Docker image (s) |
|---|---:|---:|
| `gha-cache` | **25 (16–29)** | 7 (5–10) |
| `copy-build` | 32 (26–33) | 5 (4–7) |
| `cache-dance` | 39 (35–49) | 10 (8–10) |
| `cache-from` | 45 (37–46) | 19 (15–21) |
| `build` | 58 (54–62) | 42 (37–44) |

### 3.2 warm PR・変更なし（F-P1, n=5）

| job | ジョブ全体 (s) | Build Docker image (s) |
|---|---:|---:|
| `gha-cache` | **27 (17–28)** | 9 (5–9) |
| `copy-build` | **28 (20–42)** | 5 (4–6) |
| `cache-from` | 40 (34–51) | 16 (15–22) |
| `cache-dance` | 45 (34–47) | 10 (9–11) |
| `build` | 58 (56–64) | 41 (38–44) |

### 3.3 warm PR・main.go 変更（F-P3, n=5）

| job | ジョブ全体 (s) | Build Docker image (s) |
|---|---:|---:|
| `copy-build` | **33 (23–34)** | 6 (4–6) |
| `cache-dance` | 41 (37–54) | 9 (6–11) |
| `cache-from` | 45 (35–52) | 19 (15–21) |
| `build` | 59 (51–60) | 41 (32–44) |
| `gha-cache` | **62 (52–74)** | 40 (32–51) |

### 3.4 コールド PR（F-C-pr, n=3）

| job | ジョブ全体 (s) | Build Docker image (s) |
|---|---:|---:|
| `copy-build` | **49 (44–56)** | 5 (4–5) |
| `build` | 56 (51–58) | 42 (33–42) |
| `gha-cache` | 63 (62–72) | 48 (45–50) |
| `cache-from` | 69 (60–71) | 15 (12–20) |
| `cache-dance` | 86 (81–93) | 39 (37–40) |

### 3.5 コールド main（F-C-main, n=1、参考）

| job | ジョブ全体 (s) | Build Docker image (s) |
|---|---:|---:|
| `copy-build` | 54 | 4 |
| `build` | 56 | 38 |
| `gha-cache` | 59 | 46 |
| `cache-from` | 63 | 19 |
| `cache-dance` | 89 | 43 |

---

## 4. 分析

### `gha-cache`

- 変更なし PR では main の layer cache が効き、**ジョブ 17–28s / build 5–9s** と最速。
- `main.go` 変更 PR では build 層が無効化され、コンテナ内で Go のフルビルドが走る。さらに `cache-to: mode=max` の export が加わり、**52–74s** と `build`（51–60s）より遅くなる。
- `go mod download` 層のヒットは run によってばらついた（`gomod_cached=True/False` が混在）。layer cache は「変更がないとき」に強い戦略で、ソース変更の主力には向かない。

### `copy-build`

- ホストの Go build が支配的。main の Go キャッシュを `actions/cache` で復元するため、warm ではインクリメンタルビルドになり **20–34s**。
- Docker 側は `COPY server` のみで 4–6s。マルチステージのようなコンテナ内ビルド・cache export がない。
- ソース変更でもホストの Go build cache が効くため、**最も安定して速い**（中央値 33s、min 23s）。
- コールドでも 44–56s で、`build`（51–58s）と同等以上。
- 注意: 「Docker build ステップ」だけを比較すると copy-build が不当に有利に見える。ジョブ全体で評価すること。

### `cache-dance`（cache mount 単体）

- warm では cache mount が効き、build 8–11s。ジョブ全体は restore（約 100MB の download）と inject のオーバーヘッドで **35–49s**。
- ソース変更でも Go の build cache が効くため **37–54s** と安定。`gha-cache` より速い。
- コールド時は cache mount の抽出 + actions/cache 保存が加わり **81–93s**。空キャッシュ時のコストが大きい。
- 修正前は save が post 抽出より先に走り、199B の空キャッシュを保存していた。単一 `actions/cache` に戻すことで機能するようになった。

### `cache-from`

- actions/cache の restore がヒットするとホストの warm build をスキップし、build 15–21s / ジョブ **37–46s**。
- ソース変更でも host Go cache が効き、**35–52s** と安定。
- コールド時はホストの `go build`（約 30s）が加わり **60–71s**。restore ミス時のコストが高い。
- 修正前は path 順の不一致で常に restore ミスしていた。修正後は warm main / fresh PR でヒットすることを確認。

### `build`（対照）

- 51–64s。base image（golang alpine + syft scanner + chainguard static）の pull と Go のフルビルドが支配的。
- ランナー/ネットワークのばらつきが最も見えやすい（build 32–44s）。

---

## 5. 推奨

1. **PR の標準フィードバックは `copy-build` を第一候補にする。**
   - 変更なし・ソース変更・コールドのすべてで安定して速い（warm 28–33s、cold 49s）。
   - コンテナ内ビルドの再現性を重視する場合は次項。

2. **マルチステージビルドを維持するなら `cache-from`。**
   - warm 40–45s、ソース変更 45s。`gha-cache` のようにソース変更で大きく劣化しない。
   - コールド時のホスト build（約 30s）は許容するか、キャッシュがある場合だけ有効化する。

3. **`gha-cache` は「変更なし / rerun」専用と割り切る。**
   - no-change PR では最速（27s）。
   - ソース変更 PR では `build` より遅くなるため、単独で全 PR に適用するのは得策ではない。
   - 併用するなら、Go の build cache（cache mount または cache-from）と組み合わせる。

4. **`cache-dance` は warm 専用。**
   - warm では 39–41s で健闘するが、コールド 86s は重い。
   - コールドが想定される場面では restore/save をスキップする、あるいは初回のみ `build` を使うなどの gate が必要。

5. **コールド時はキャッシュ系を使わない方が速い。**
   - コールド PR では `copy-build`（49s）と `build`（56s）がキャッシュ系（63–86s）より速い。
   - キャッシュが空と分かっている場合は、restore/save を省略する設計が有効。

---

## 6. 制約・注意

- n は 5（コールド 3、コールド main 1）。ランナー性能・Docker Hub / cgr.dev / proxy.golang.org の応答によるばらつきを含む。
- ステップ時刻は 1 秒精度。20–50s の計測では 2–5% 程度の誤差。
- 対象は単一の小規模 Go アプリ（gin）。依存数・ビルド時間・レイヤ構成が異なるリポジトリでは結果が変わる。
- `linux/amd64` のみ。マルチアーキテクチャでは QEMU エミュレーションの影響が加わる。
- GitHub Actions のキャッシュスコープ・同時実行・キャッシュサービスの状態に依存する。特に gha layer cache のヒットは run によってばらついた。
- `copy-build` はホスト build を含むため、`Build Docker image` ステップ単体では他ジョブと比較できない。
- PR の再実行（rerun）は今回の 4 条件には含めていない。no-change PR の 2 回目は `gha-cache` がさらに有利になる可能性が高い。

---

## 7. 再現方法

```sh
# 条件別に PR を作成して計測（例）
python3 bench/scripts/bench.py create --condition F-P3 --index 1 --batch <batch>

# main の rerun を n 回計測
python3 bench/scripts/bench.py main --condition F-M-warm --run-id <run_id> --count 5

# 結果の集計
python3 bench/scripts/bench.py summary
```

データ:

- `bench/results/data/<condition>/<run_id>-a<attempt>.json`
- `bench/results/logs/<run_id>-a<attempt>.log.gz`
- `bench/results/summary.csv`
- `bench/results/summary.md`

---

## 8. 実行一覧

### 最終条件

| 条件 | run | attempt | PR |
|---|---|---:|---|
| F-C-main | 47619352195 | 1 | - |
| F-M-warm | 47619352195 | 2–6 | - |
| F-P1 | 47620018917 | 1 | #17 |
| F-P1 | 47620120502 | 1 | #18 |
| F-P1 | 47620229112 | 1 | #19 |
| F-P1 | 47620341848 | 1 | #20 |
| F-P1 | 47620438461 | 1 | #21 |
| F-P3 | 47620531697 | 1 | #22 |
| F-P3 | 47620649819 | 1 | #23 |
| F-P3 | 47620776543 | 1 | #24 |
| F-P3 | 47620896642 | 1 | #25 |
| F-P3 | 47621018821 | 1 | #26 |
| F-C-pr | 47621186444 | 1 | #27 |
| F-C-pr | 47621341512 | 1 | #28 |
| F-C-pr | 47621482942 | 1 | #29 |

### 修正前・ウォームアップ（参考）

| 条件 | run | 内容 |
|---|---|---|
| M-initial | 47615977311 a1 | 修正前 main（コールド寄り） |
| P0 / P0-warm | 47616893699 a1/a2 | 修正前 PR / rerun |
| C-pr-pre | 47617448165 | 修正前コールド PR |
| F-C-main-pre-copy | 47617620464 | 修正後・copy 追加前のコールド main |
| F-warmup | 47617860704 | copy 追加後の warm-up |
| F-warmup-2 | 47618022886 a1 | 全キャッシュヒットの warm-up |
