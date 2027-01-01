# Verimend 設計ドキュメント

ステータス: 実装着手可能 / 最終更新: 2026-10-23

## 1. 目的とスコープ

Spirrow各プロダクトの実態（コード・MCPツール定義・設定・稼働サービス）とドキュメントの乖離を夜間バッチで検出し、修正案をPRとして提出する。

**スコープ内 (v1)**
- 対象: GitHub 上の Spirrow リポジトリ群の Markdown ドキュメント（README, docs/, CLAUDE.md）
  - 初期対象: `spirrow-magickit`, `spirrow-voxelworld`（順次追加前提。追加時は implementer PAT の Selected Repositories 登録がセット）
- 実態ソース: リポジトリ内のコード/設定、MCPツールスキーマ、service_health
- 出口: 対象リポジトリへのPR、Conclair chatroom へのエスカレーション

**スコープ外 (v1)**
- Prismind/Drive 上ドキュメント（v2 で擬似PRフローを検討。方針としては正本をリポジトリ側へ寄せていく）
- コードコメント/docstring の乖離検出
- ドキュメントの新規生成（既存記述の修正のみを扱う）

## 2. アーキテクチャ

```
                    systemd timer (夜間)
                          │
                          ▼
  ┌────────────── Verimend (:8118) ─────────────┐
  │                                                  │
  │  collector → extractor → reconciler → mender    │
  │      │           │            │           │      │
  └─────┼───────────┼────────────┼───────────┼──────┘
        │           │            │           │
     Magickit     Lexora       Lexora     Magickit
     (github)  (Light tier) (Light/Heavy) (github PR /
                                           chatroom)
```

- **collector**: 対象リポジトリを shallow clone / API 取得し、実態ファクト（ツールスキーマ、ポート、env変数、CLIエントリポイント等）を構造化抽出。LLM不使用
- **extractor**: ドキュメントを原子的クレームに分解（LLM）。出典アンカー（ファイルパス＋行範囲）付き
- **reconciler**: クレームごとに検索で絞ったファクトと照合。まず決定的チェッカー、次にLLM判定
- **mender**: stale クレームのパッチ草案生成、ブランチ作成、PR組み立て、エスカレーション投稿

## 3. 技術スタック（決定）

- **Python 3.11+ / FastAPI / httpx / Pydantic v2** — プラットフォーム他サービスと完全に同一構成。アダプタ層（Lexora/Prismind/Magickit クライアント）を既存実装から流用できることを最優先した。.NET/C# 案は却下（アダプタ再実装のコストが利点を上回る）
- **SQLite** — クロール実行履歴・クレーム・判定結果の永続化。単一ノード・夜陙3バッチに RDB サーバーは過剰
- **ポート :8118** — プラットフォームの連番に続く
- **systemd timer** — スケジューリング。プロセス内 cron より運用が既存ユニット群と揃う。二重起動防止の flock 付き

## 4. データモデル

```
crawl_run(id, started_at, finished_at, status, pr_url, thread_id, stats_json)
fact(id, run_id, source_kind, source_ref, content, content_hash)
  source_kind: file | tool_schema | service_health | config
claim(id, run_id, doc_repo, doc_path, anchor_start, anchor_end,
      text, claim_type, extraction_model, subject_json)
  claim_type: link | version | command | parameter | port | path |
              behavior | architecture
verdict(id, claim_id, result, method, evidence_json, patch_draft)
  result: verified | stale | unverifiable
  method: deterministic | llm
metric(run_id, prs_opened, prs_merged, prs_edited_before_merge, ...)
```

`crawl_run.pr_url` は 1 列で 1 つの URL しか持てず、1 つの run が複数のリポジトリに PR を立てる形を表せないため、v1 では書き込まず NULL のままとする。run の PR の正本は `stats_json.mend.prs`（`doc_repo` をキーにした辞書、5.4）。

同一ドキュメントのクレームは content_hash で前回実行と突合し、未変更なら抽出をスキップ（増分クロール）。

- `subject_json`（M2a で追加）: extractor が文脈を読んだうえで出力する、クレームの構造化 subject。NULL 可。スキーマの正本は `verimend/claims.py`（Pydantic、strict・未知キー禁止）。extractor の出力スキーマと T05 の正解ラベルはこれに揃える
  - 共通: `polarity` = `current`（現在の事実として主張）| `negated`（「8080 は使わない」）| `historical`（「8080 から 9000 に変更」の 8080 側）
  - `port`: `{port: int(1-65535), service: str|null}` / `parameter`: `{tool, param}` または `{env}` / `command`: `{command}`
  - 他の claim_type の subject モデルは、それを照合するチェッカーと同じ PR で追加する
- `verdict.claim_id` は UNIQUE（1 クレーム 1 判定）。claim / verdict は `crawl_run` の削除に CASCADE で追従する
- `verdict.method` と `evidence_json` の形:
  - `deterministic`（M2a）: `{"checker","fact_ids","reason"[,"match"]}`。subject のスキーマ違反は `{"checker","error":"subject_schema_violation","detail"}`
  - `llm`（M2c）: `{"judge":"llm","tier","fact_ids","reason"[,"downgraded":true]}`。候補ファクトが 0 件で LLM を呼ばなかったものは `{"judge":"llm","reason":"no_candidate_facts"}`（result は `unverifiable`）
- ドキュメント単位の増分抽出は実装済み（M2b、migration 0003）:
  - `document(run_id, doc_repo, doc_path, content_hash, extractor_key, chunk_hash, status)`。`status` = `extracted` | `cached` | `failed`
  - `content_hash` = 文書本文の SHA-256。`extractor_key` = プロンプトファイル・ティア・出力スキーマ版の SHA-256。`chunk_hash` = 計算したチャンク境界の SHA-256（境界の規則を変えて境界が動けば、版番号を上げなくてもキャッシュが外れる）
  - 前回までの run で、この 5 つ（`doc_repo` / `doc_path` を含む）がすべて一致し、`status` が `extracted` か `cached` の文書があれば、LLM を呼ばずにその run の claim を verdict 無しで複製する
  - キャッシュの参照元にしないもの: 失敗または打ち切りのチャンクを 1 件でも含む文書（`status = failed`）、`failed` の run、実行中の run

## 5. パイプライン詳細

旧来の collector → extractor → reconciler → mender を順に走らせる実行経路（`verimend run` / `collect` / `publish` と `pipeline.py`）は G3 で撤去した。各段のパッケージはまだ残っており、G3 の後続 PR で、使う側が無くなった順に削除する。現在の処理は常駐の見回り `src/verimend/patrol/` にある（スレッド `T-verimend-simple-llm-patrol`）。

## 6. LLM 運用

- 推論はすべて **Lexora 経由（OpenAI互換 API 直接呼び出し）**。Magickit は経由しない（MCP はエージェント向けの層であり、バッチ推論のパスに挿む利点がない）
- モデル名ではなく **ティア名（Light / Heavy）で指定**。Qwen3.8-27B は両ティアとして稼働済み。モデル差し替えは Lexora 側の関心事で、Verimend は追従するだけ
- ステージ別ティア割当（config で変更可）:
  - extractor: **Light**（高頻度・定型抽出）
  - reconciler: **Light**、根拠が拮抗する場合のみ **Heavy** で再判定
    - M2c では Heavy での再判定は未実装（Light のみ、`VERIMEND_RECONCILER_TIER`）。「拮抗」を決定的に定める材料がまだ無いので、Light での final 層の誤判定を見てから条件を決める
    - final 層の誤判定を分類した結果（T-verimend-stale-precision-to-90 の計測 1、dev 23 件 × 3 回）でも未実装のまま。fp 3 件はどれも根拠が拮抗した例ではなく（開いたシグネチャの欠落を反証にした 2 件は 5.3 の決定的なガードで直し、残る 1 件は extractor の型の選び方）、「拮抗」の条件を作れる実例がまだ無い
  - mender（パッチ草案）: **Heavy**（件数少・品質優先）
- vLLM の直接運用・スロット管理は Verimend の関心事から除外（Lexora の責務）

## 7. 運用

- systemd: `spirrow-verimend.service`（oneshot）+ `spirrow-verimend.timer`（夜間）
- service_health の監視対象に追加（:8118 の /health）
- Magickit に薄いツール追加: `run_reconciliation`（手動トリガー）/ `get_reconciliation_status`（直近 run の結果照会）。実体は :8118 への委譲
- ログは journald。run 単位の統計は SQLite + status API
- M4 (a) の実装メモ（`deploy/README.md`）:
  - unit は 2 本: `spirrow-verimend-api.service`（`verimend serve` の常駐。/health と status API）と `spirrow-verimend.service`（oneshot の `verimend run`）。oneshot だけでは /health を返し続けられないため
  - run を起動する入口は systemd の oneshot だけ（timer と `systemctl start`）。status API は GET のみ（`/health`、`/runs/latest`、`/runs/{id}`）で、run を起動しない。`run_reconciliation` は起動の呼び出し元を限定する方法を決めてから入れる（deploy の後）
  - §3 の flock は Python 側で取る。ロックのパスは DB から導く（`<DB の実パスの親>/verimend.lock`）。`collect` / `run` / `publish` は最初にこれを取り、取れなければ exit 3 で crawl_run を作らない
  - crawl_run の登録と同じトランザクションで、登録したプロセスの `(boot_id, pid, pid_starttime)` を `crawl_run_process` に記録する。status API は DB の status をそのまま返し、別項目の `liveness`（`n/a` / `alive` / `dead` / `unknown`）を読むときに導く。`abandoned` は status=running かつ liveness=dead のときだけ。判定表は `verimend/ops/liveness.py`
  - 実行ユーザは `verimend`、DB は `/var/lib/spirrow-verimend/verimend.sqlite3`。timer は置くが enable しない（§8 の稼働基準）
- M4 (b2-v) の実装メモ（`deploy/install_state.py`）:
  - Magickit の deploy runner のユーザだけを group `verimend-lock` に入れ、deploy のあいだ `verimend.lock` の排他ロックを取らせる（人の判断 msg-431）。state ディレクトリは `verimend:verimend-lock` 0710、lock は 0640、DB・`-wal`・`-shm` は 0600（group は変えない）
  - unit から `StateDirectory=` を外し（systemd が所有者を戻さないように）、`UMask=0077` を足す。所有者と mode を変えるのは `install_state.py` だけで、lock を置き換えない（inode を保つので、run が持つ排他は崩れない）。パスは `O_NOFOLLOW` で開き、検査がすべて通ってから記述子に対してだけ `fchown`/`fchmod` する
- M4 (c1) の実装メモ（`verimend/mender/escalation.py`）: エスカレーションの本文を作り、ローカルに保存し、status に出すところまで。**投稿はしない**。chatroom への配送（T06 の findings の付け替えを含む）は (c2) としてスレッド `T-verimend-m4-nightly-operation` で続け、投稿権限について人の判断を得てから実装する。(c1) の merge で M4 のエスカレーションは完了しない
  - `VERIMEND_ESCALATE` = `off`（既定。ファイルも `stats_json.escalation` も書かない）| `file`。知らない値は起動時に弾く
  - 条件（run が終わった後に 1 回）: run が `failed` / `partial`（`run_status`）、`stats_json.mend.findings_only` が空でない（`findings_only`）、PR 草案のあるリポジトリ（`stats_json.mend.prs[*].applied` が空でない）が `VERIMEND_ESCALATE_MAX_PRS`（既定 3）を超える（`too_many_prs`）
  - 出力: `<VERIMEND_MEND_ARTEFACT_DIR>/run-<id>/run-<id>__escalation.md`（一時ファイルに書いて rename）。中身は run_id、status、失敗の箇所（stats のキーだけ。detail の文字列は入れない）、リポジトリごとの件数と PR の URL、findings_only のクレーム本文（1 件 200 文字、全体 20,000 文字で切る）。設定値・error の detail・patch は入れない。同じ run で保存し直しても同じ内容になる
  - `stats_json.escalation = {needed, reasons, path, error}`。status API（`/runs/latest`、`/runs/{id}`）は `escalation` としてそのまま返す
  - 保存に失敗したら `error` を記録し、`succeeded` の run だけを `partial` にする。`failed` と `partial` は変えない。PR と findings.md は取り消さない
- M4 (c2) の実装メモ（`verimend/ops/attention.py`、スレッド `T-verimend-m4-nightly-operation` msg-500/502/504/506）: 人の判断 msg-491 により**投稿しない**（D 案）。Magickit がやること board のために `GET /attention` を読む。verimend に書き込み権限は足さない
  - run の開始時（`start_run` と同じ INSERT）に `stats_json.escalation_mode` / `escalation_max_prs` を書く。無い既存の run は `unrecorded` とし、今の設定を当てはめない
  - `escalate` 自体が例外を出したら、最小の記録 `{needed: true, reasons: ["escalation_error"], path: null, error: <クラス名>}` を 1 回だけ書く。それも失敗したら記録は無く、`escalation_missing` で拾う
  - 判定は全履歴に対して行う（窓・ページング・打ち切りなし）。理由ごと・run ごとに 陽性 / 陰性 / 判定不能。区間（episode）は陽性で開き、陰性を確認した run でだけ閉じる。`episode_id = <reason>:<start_run_id>`。開いている区間はすべて、閉じた区間は `closed_at >= closed_since` のものを返す
  - `stuck`（running・今の liveness が unknown・起動から `VERIMEND_STATUS_STUCK_AFTER_H` 時間超）と `stale`（全 run の最新の `started_at`。既定は無効）は notice だけで、区間にしない

## 8. テスト戦略

- 決定的チェッカー・ゴールデンセット・precision gate による旧来の評価手順は、G3 で実行経路（`verimend run --precision-gate`）を撤去したため使われていない。評価のパッケージと正解集は G3 の後続 PR で削除する（見回りの試験は `tests/test_patrol_*.py`）。以下は旧来の仕組みの計測記録で、置き換えの根拠として残す。
- 旧稼働基準（廃止）: stale 判定の precision 90% 以上
  - 計測結果（T-verimend-stale-precision-to-90 P4、2026-12-11、main `df8e10a`、Lexora light / Qwen3.8-27B）: holdout round 5（F1 の実装前に凍結し、この計測まで未使用）を `--repeat 3` で 1 回だけ走らせ、`final` の stale は 3 run とも tp 17 / fp 1 / fn 3、precision 94.4%（17/18）。run ごとに floor（tp ≥ 15）と precision ≥ 90% を満たした。先に走らせた dev set は dev-c2 と比べて tp を 1 件も失っていない。予測は `eval/runs/holdout5-df8e10a.json.gz` と `eval/runs/dev-p4-df8e10a.json.gz`
  - 限界 1: 向上分はすべて F1（subject-tie guard、`subject_untied`）による。F1 の downgrade 5 件／run を戻すと 17/6/3 = 73.9%。round 5 は F1 が狙う形（subject 名の罠、`holdout5-07`）を含むので、F1 がその形の未見ケースに効くことは示すが、広い標本での 90% は示さない
  - 限界 2: extractor が claim の種別を取り違えると、F1 が本物の stale を隠す。`holdout5-05` では `path` の 3 claim が `parameter`（doc が書いた設定フィールド名 `export_dir` などを、置き場所が無いため env subject に入れた）として抽出され、LLM は正しい証拠で `stale` と判定したが、F1 が `content.env`（`HARTMOSS_EXPORT_DIR`）と完全一致しないとして `unverifiable` にした。採点上は種別違いの extra なので fp が消えるだけだが、実運用では本物の指摘 3 件が消える（recall 側、このスレッドの範囲外）。downgrade ごとの帰属は `eval/runs/holdout5-df8e10a.downgrades.json`
    - 対処（T-verimend-extractor-path-env-typing）: `parameter` の subject に `{setting}`（doc が書いた設定フィールド名・設定キー）を加え、F1 は `settings_field` ファクトの `field` との完全一致で結び付ける。`tool`・`env` の比較は変えていない。予測には `subject_json` と `downgrade_reason` を記録する
  - 限界 3: `setting` subject はフィールド名だけを持ち、クラスを持たない。候補ファクトの中に同名フィールドの `settings_field` ファクトが内容の異なるものとして複数あるとき（クラス名が同じでも、別モジュールで env の接頭辞や既定値が違えば別のファクト）、F1 はどれの話か決められないので stale を `unverifiable`（`downgrade_reason: "subject_ambiguous"`）に落とす（`tests/test_reconciler_llm.py::test_subject_tie_guard_downgrades_a_setting_stale_whose_field_has_two_owners`、`::test_subject_tie_guard_downgrades_a_setting_stale_whose_owners_share_a_class_name`、既定値だけが違う場合は `::test_subject_tie_guard_downgrades_a_setting_stale_whose_owners_differ_only_in_default`）。候補に一方のクラスしか入っていなければ衝突は見えず、別クラスのファクトを根拠とする stale が残りうる。この衝突は dev set では計測していない。クラスを持つ subject と collector 側の作業は T-verimend-extractor-path-env-typing の範囲外
  - 限界 4: env subject は値について `value_stated`（`none` / `single` / `other`）と `value` を持ち、`_check_env` は `single` の値を `config_keys` の既定値と比べる（T-verimend-env-checker-value-blind msg-858/860）。比較は extractor が外側の区切りだけを外した文字列との完全一致で、checker は何も外さない。同じ env の hit（`env_read`・`settings_field`）すべての既定値が文字列リテラル（または bool でない数値リテラル）として値と一致したときだけ決定的に `verified`（`match="value"`）とし、それ以外は judge に回す。`other`（選択肢・範囲・形式）も judge に回し、`none`（名前や役割だけを述べる主張、および値の key を持たない旧来の行）は従来どおり読まれていることだけで `verified` とする。残る限界: (a) extractor が値を伴う主張で `value_stated` を `none` のままにすると、名前だけで `verified` になる（dev `dev-03-env-values` で計測）。(b) 値の不一致は決定的な `stale` にはならず、毎回 judge の呼び出しになる。subject は「既定値が Y」と「Y に設定する」を区別できないので、既定値と違うことだけでは矛盾にならない。(c) 比べるのはリテラルの既定値だけで、`None`（必須の読み取り）・式・bool・key の欠けた既定値は不明として judge に回す。経路ごとの結果は `tests/test_reconciler_env_dispatch.py`。env 名を一字一句写す要求は命名規則 2 に加えたが、名前を `env` に分類する規則（シェル形式・全大文字・見出しからの継承・規則 3c）は加えていない
- メトリクス: PR マージ率・マージ前修正率を run ごとに記録し、自動化範囲拡大の判断材料とする

## 9. マイルストーン

- **M1**: collector + データモデル。対象1リポジトリ（spirrow-magickit）でファクト抽出が動く
- **M2**: extractor + reconciler。ゴールデンセットで precision/recall 計測できる。対象に spirrow-voxelworld を追加
- **M3**: mender。手動トリガーで end-to-end に PR が立つ
- **M4**: systemd 定期実行 + エスカレーション + service_health 組込み + Magickit 薄ツール
  - T06 の findings 報告（`stats_json.mend.findings_only` と `<repo>__findings.md`）を M4 のエスカレーションに付け替えることは、スレッド `T-decide-drift-score` で追跡する

## 10. リスクと対策

| リスク | 対策 |
|---|---|
| Lexora ティアのモデル差し替え・障害 | ティア抽象に依存し特定モデルに依存しない。ステージ別割当は config のみで変更可 |
| stale 判定の幽霊（実態の読み違い） | 根拠ファクト必須 + 提示なしは unverifiable 降格 |
| PR 過多によるレビュー破産 | 1クロール1PR + 増分クロール + 閾値でまとめエスカレーション |
| 規範的記述（方針・計画）への誤検出 | extractor の除外ルール + claim_type 分類でフィルタ |
