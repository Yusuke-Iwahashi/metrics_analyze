---
name: understand-review-prioritizer
user-invocable: true
description: Understand の関数メトリクスを根拠に C/C++ コードレビュー対象をスコアリングし、Lattix SARIF の指摘・関数候補を補足表示する。SARIF は順位に影響させない。
---

# Understand Review Prioritizer

Understand が解析した C/C++ プロジェクトの関数メトリクスから、レビューする順序の候補を作る。ランキングの根拠は Understand の実データに限定する。AI の推論だけで関数や数値を補完しない。

この Skill はコードの欠陥を検出・断定するものではない。スコアは同じ DB 内での相対的なレビュー優先度であり、正しさ、重要度、バグの有無を表さない。

## データの扱いと安全性

- 実行時にユーザーが指定した Understand の `.und` プロジェクトだけを開く。マシン全体やリポジトリを検索して DB を推測しない。
- Understand 公式 Python API の読み取りだけを行う。同梱スクリプトはエンティティとメトリクスを取得し、DB・ソース・Git・入力ファイルを変更しない。
- DB 内部ファイルを直接解析しない。DB の作成、更新、再解析、アノテーション変更、レポート保存を行わない。
- `und.exe` のあるディレクトリから `upython.exe` を解決する。見つからない場合は実行を中止し、Understand のインストールと PATH を確認するよう案内する。通常の Python や別 API へ自動で切り替えない。
- 入力 DB を開けない、Understand API が使えない、または関数へ対応付けられる Understand メトリクスが一つもない場合、順位を作らずエラー理由を伝える。
- 絶対パスやソースコード本文を最終レポートに出さない。パスはプロジェクト相対表記にする。

## 初期版の採点仕様

採点対象は、次のすべてを満たす関数エンティティ:

1. `Cyclomatic`（McCabe 循環的複雑度）、`CountLineCodeExe`（実行可能行数）、`MaxNesting`（最大ネスト深度）がすべて数値として取得できる。
2. `Begin`（なければ `Define`）と `End` の参照が同じファイルにあり、妥当な行範囲を形成する。

条件を満たさないエンティティは 0 点にせず順位対象から除外し、除外件数と理由を示す。採点対象が 0 件なら推薦を中止する。関数の実装範囲は `Begin`（なければ `Define`）と `End` の参照で得る。宣言位置や関数名だけから範囲を推測しない。

各メトリクスを採点対象内の midrank percentile（0–100）へ変換し、次の重みで合成する:

`score = Cyclomatic_percentile × 0.50 + CountLineCodeExe_percentile × 0.30 + MaxNesting_percentile × 0.20`

各指標の加点は `percentile × weight` で計算する。例えば Cyclomatic が percentile 90 の場合、`90 × 0.50 = 45点`（最大50点）となる。3指標の加点を足した値が100点満点の合成スコアである。レポートには各指標の percentile、重み、加点を個別に示す。

percentile は同値を平均順位として扱う。スコア降順で並べ、同点は相対パス、開始行、関数名の順で安定化する。正規化の対象母集団と採点対象件数をレポートに記載する。

mock/test 関数も、上記の条件を満たす限り採点対象に含める。ファイル／ディレクトリは、配下関数の最高スコアと高優先度関数数を表示する。高優先度は全採点対象の上位 20%（最低 1 件）とし、境界スコアが同じ関数はすべて含める。採点対象が 5 件未満の場合、高優先度関数数には「参考値」と注記する。

`CountInput` / `CountOutput` は呼び出し関係以外の情報も含むため fan-in / fan-out と解釈しない。初期版のスコアには含めない。

## 外部情報

スコアは Understand の上記 3 指標だけから計算する。GCOV・Git は読み込まない。オプション `--sarif` に明示指定された Lattix SARIF 2.1.0 は補足情報として読み込み、スコアや順位に反映しない。

- Lattix SARIF 中の不正な `\_` エスケープのみ、JSON 文字列内でメモリ上補正し、件数・警告を出す。元ファイルは変更しない。他の JSON エラーや非対応形式はエラーとして中止する。
- SARIF の位置に含まれる対象ルート内の各ファイルに、関連する指摘を1件ずつ数える。複数位置はそれぞれ関連として数えるため、ファイル別件数の合計は総指摘数と一致しない場合がある。関連ファイルを違反元と断定しない。ルート外や未解決の位置は除外し、ローカル位置を持たない指摘数を明記する。
- 位置が1つでメッセージが `Invoke : <関数名>` の場合のみ、Understand の `Callby` 参照から、同じファイル内の呼び出し元・行を候補として示す。これは実際の違反箇所を確定するものではない。一意の場合も加点しない。複数位置や他のメッセージは推測せず未対応とする。
- `--top` は関数・ファイル集計だけでなくSARIFの関連ファイルと先頭の指摘詳細にも適用する。指摘詳細の各候補は最大10呼び出し箇所とし、件数と省略を示す。全指摘を確認する場合は `--top 0` を指定する。

## 実行手順

1. Understand の解析済み `.und` パスをユーザーから受け取る。過去の会話のパスを自動で使い回さない。
2. Windows PowerShell で `und.exe` と隣接 `upython.exe` を確認する:

   ```powershell
   $undCommand = Get-Command und.exe -ErrorAction SilentlyContinue
   if (-not $undCommand) {
       throw "und.exe が PATH にありません。Understand のインストールと PATH を確認してください。"
   }
   $upython = Join-Path (Split-Path -Parent $undCommand.Source) "upython.exe"
   if (-not (Test-Path -LiteralPath $upython -PathType Leaf)) {
       throw "und.exe と同じディレクトリに upython.exe がありません。Understand の公式 Python API を利用できません。"
   }
   ```

3. ワークスペースルートから、ユーザー指定の DB パスでスクリプトを実行する。`--source-root` には対象ソースのルートを指定する。省略時は DB の親ディレクトリを使う。例:

   ```powershell
   & $upython -B .\.github\skills\understand-review-prioritizer\analyze_understand.py --db "C:\path\to\project.und" --source-root "C:\path\to\source" --top 25
   if ($LASTEXITCODE -ne 0) {
       throw "Understand メトリクスの取得に失敗しました。上のエラーを確認してください。"
   }
   ```

   `.und` がディレクトリ形式でも、そのパスをそのまま `--db` に渡す。DB の親とソースルートが異なる場合は必ず `--source-root` を指定する。デフォルトは上位 25 件。全候補を出力する必要がある場合だけ `--top 0` を指定する。

   Lattix SARIF を補足する場合は `--sarif "C:\path\to\report.sarif"` を追加する。未指定のときは従来どおり Understand のみを使う。

4. 標準出力の JSON を読み、`schema_version`、件数、`ranked_functions`、ファイル／ディレクトリ集約を確認する。エラー終了や不正な JSON を成功扱いしない。出力サイズが大きい場合は `--top` を小さくして再実行する。
5. JSON の値をそのまま使い、Markdown で関数順位と集約を報告する。数値の再計算や欠損値の推定をしない。各候補には実測値、スコア、順位、プロジェクト相対パス、行範囲を添える。
6. メトリクスから分かるレビュー観点（分岐の多さ、実行可能行の多さ、ネストの深さ）を「確認のきっかけ」として説明する。ソースを確認していないのに具体的な欠陥を主張しない。コード内容のレビューも依頼されている場合は、順位を確定してから別途ソースを調査し、メトリクス順位とは区別する。

## 出力形式

最低限、次を Markdown で提示する:

- DB のプロジェクト名（フルパスではない）、Understand が返す言語、総関数数、採点対象数、除外数と理由
- 採点式、重み、percentile の母集団、高優先度の定義
- 関数の順位、合成スコア、関数名、相対パス、行範囲、3 指標の実測値と percentile
- 各指標の重みと加点（percentile × weight）
- ファイル／ディレクトリの最高スコア、高優先度関数数
- スコア解釈上の注意（相対順位であり、欠陥の検出ではない）
- SARIF 指定時は修復警告、総指摘数、ファイル別関連件数、候補の曖昧さと省略状況。GCOV・Git・SARIF を読み込んでいないこと（該当する場合）

## エラー時の対応

- `E_DB_NOT_FOUND`: ユーザー指定パスを確認する。DB を探索・新規作成しない。
- `E_UPYTHON_NOT_FOUND`: `und.exe` と同じインストール先の `upython.exe` を確認してもらう。通常の Python に切り替えない。
- `E_UNDERSTAND_OPEN`: Understand の対応バージョン、ライセンス、DB の解析状態を確認してもらう。DB の更新や再解析はユーザーが明示的に依頼しない限り行わない。
- `E_NO_SCORABLE_FUNCTIONS`: API から取得した指標と参照が順位条件を満たす関数を形成しなかったことを伝え、DB の設定・解析内容の確認を依頼する。AI の推測や外部情報だけで順位を作らない。
- `E_SARIF_INVALID`: JSON、バージョン、Lattix の出力形式を確認する。`\_` 以外の不正な JSON を推測で修復しない。
- その他のエラーは元のメッセージを要約して提示し、成功形の空順位を返さない。
