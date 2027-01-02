# Verimend（ベリメンド）

> Verify reality, mend the docs.

Spirrow各プロダクトの実態（コード・設定・稼働サービス）とドキュメントの乖離を夜間クロールで検出し、PRとして修正案を提出するツール。

[English README](README.md)

## 名前の由来

verify + mend。検証と修正を毎晩回すことで、ドキュメントが実態に漸近していく螺旋を描く。

## 動作概要

旧来の夜間パイプライン（collector / extractor / reconciler / mender / decide）の実行経路は G3 で撤去しました。残っているパッケージは G3 の後続 PR で削除します。代わりに常駐の見回り [`src/verimend/patrol/`](src/verimend/patrol/) が動きます（スレッド `T-verimend-simple-llm-patrol`）。

## 設計原則

- **出口は検証可能性でルーティング**: 決定的チェックで裏が取れる修正のみ自動適用可、LLM判定によるものはすべてPR止まり（人間がマージ）
- **長コンテキストに頼らない**: 見回りは文書を 1 節ずつ確かめ、その節について LLM が挙げ、プログラムがリポジトリから取り出したコードだけと突き合わせる
- **周辺は既存プラットフォームに委譲**: LLM推論=Lexora / ドキュメント取得=Prismind / GitHub操作=Magickit / エスカレーション=Conclair chatroom

## ステータス

常駐の見回り（`uv run verimend patrol`）は [`src/verimend/patrol/`](src/verimend/patrol/) にあります。スイッチは両方 off で、まだ deploy していません。[deploy/README.md](deploy/README.md) は旧来の `verimend run --precision-gate` の unit を説明したままです。G3 以降のリビジョンは、activation でその unit と `deploy/apply.py` を置き換えるまで deploy できません。
