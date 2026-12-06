# CI ビルドキャッシュ戦略ベンチマーク計画（改訂版）

対象: `.github/workflows/build.yaml` の 5 ジョブ

- `copy-build`: ホストで Go build → `docker/copy/Dockerfile` でバイナリを COPY
- `build`: マルチステージ・キャッシュなし（対照）
- `gha-cache`: BuildKit `type=gha` のみ（scope 分離済み）
- `cache-dance`: `actions/cache` + `RUN --mount=type=cache` の注入のみ（gha layer cache は使わない）
- `cache-from`: `actions/cache` の Go キャッシュをビルドコンテナへ渡す

## 目的

**PR を作成したときの開発者体感**を測る。main が warm な通常状態で、PR 初回・ソース変更・rerun がどれだけ速いか。
キャッシュ戦略の純粋な比較ではなく、現行 5 ジョブ構成の実測を優先する。

## 2026-12-06 に修正したワークフローの不具合

1. `cache-from` の restore/save で `actions/cache` の `path` 順が逆だった
   → restore が常にミス。順序を統一（gocache → gomodcache）。
2. `cache-dance` の `cache-mount` がリポジトリ直下にあり、build context に約 150MB 含まれていた
   → `.cache/cache-mount` に移動（`.dockerignore` の `.cache/` で除外）。
3. `gha-cache` と `cache-dance` が同じ `type=gha` スコープへ同時 export して上書きしていた
   → `gha-cache` は `scope=gha-cache`、cache-dance は gha layer cache 自体を使わない構成に変更。
4. `hashFiles` に `go.sum` を追加。`cache-from` のキーは `cache-from-go-` に namespace 化。
5. `copy-build` を履歴から復活。`compose.yaml` は削除。

## 計測条件（4条件）

| ID | 内容 | n |
|---|---|---:|
| F-C-main | 全キャッシュ削除後の main（コールド基準） | 1 |
| F-M-warm | main の warm 状態 | 5 |
| F-P1 | main warm 状態の fresh PR・build 対象の変更なし | 5 |
| F-P3 | main warm 状態の fresh PR・`main.go` 変更 | 5 |
| F-C-pr | 全キャッシュ削除後の fresh PR（コールド） | 3 |

- 主要条件（main warm / PR 初回 / ソース変更 PR）は n=5。
- コールド条件は n=3（main は 1）。
- PR の rerun は今回の 4 条件には含めない（必要なら追加）。

## 指標

1. `Build Docker image` ステップ秒数（主指標）
2. ジョブ全体秒数
3. run 全体秒数
4. 内訳: cache restore / save / buildx setup / host Go build / cache mount 注入・抽出
5. BuildKit の各ステップ `DONE` / `CACHED`

## 変更の作り方

- `noop`: README.md にコメントを追記（`.dockerignore` の `*.md` 対象なので build context に影響しない）
- `source`: `main.go` の health レスポンス文字列を変更（build 層のみ無効化）

## 実行順

1. `cache-dance` 分離版を main に push（warm-up run を確認）
2. `gh cache delete --all` → main rerun 1 回（F-C-main）
3. main rerun 5 回（F-M-warm）
4. fresh PR ×5（F-P1）
5. fresh PR ×5（F-P3）
6. `gh cache delete --all` → fresh PR ×3（F-C-pr）
7. 集計・レポート作成
8. PR/branch の後片付け、`bench/` を main にコミット（`.dockerignore` に `bench/` を追加）

## データ

- `bench/results/data/<condition>/<run_id>-a<attempt>.json`
- `bench/results/logs/<run_id>-a<attempt>.log.gz`
- `bench/results/summary.csv`, `bench/results/summary.md`
