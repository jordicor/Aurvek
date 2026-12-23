---
id: limitations_file_types
title: "添付できるファイルの数と対応形式"
category: limitations
keywords:
- ファイル
- 添付
- アップロード
- 画像
- PDF
- 形式
- サイズ
- 制限
- テキスト
- コード
- "添付数"
- "添付ファイル"
- "何個"
- "何件"
- "上限"
- "最大"
- "テキストファイル"
- "TXT"
- "ページ数"
required_role: public
tool_visible: true
approval_status: approved
last_reviewed: 2026-12-23
locale: ja
base_source_hash: 0149629119749ffba4bb82df20fd4d76a3db4b6916fcd18c57ea87980e7179aa
---

## 要点

1メッセージに添付できるのは**合計16件まで**です。その範囲内で、**テキストとコードは内容の異なるものを合わせて10件まで、画像は10枚まで、PDFは3件まで**です。例えばTXT 10件、画像3枚、PDF 3件で合計16件になります。

## 注意事項

- **テキストとコード**は各2 MiBまでです。TXT、Markdown、CSV、JSON、XML、HTML、Python、JavaScript、TypeScript、CSS、SQL、YAML、設定ファイル、ログ、シェルスクリプトなどに対応しています。一度に5,000文字以上を貼り付けるとTXTになり、テキストと添付全体の両方に数えられます。同じ下書きで内容が同一なら1件と数えます。
- **画像**は処理前の各ファイルが20 MiB以下、5,000万画素以下です。直接貼り付けることもできます。プロバイダーの上限まで縮小できない画像は受け付けられません。
- **PDF**は各25 MiBまでです。過去のPDFのうち現在の文脈に含まれる分と合わせて1,000ページまでです。必要に応じてページ範囲を選択してください。プロバイダーによっては上限が低くなります。
- Word文書、表計算ソフトのファイル、音声、動画、圧縮ファイルには対応していません。
- xAI（Grok）ではWebPがJPEGに変換されます。GPTやxAIでPDFを処理する場合はOpenRouterを経由します。
- アカウントとチャットで添付が許可され、モデルがファイル形式に対応している必要があります。ボタンが見当たらない場合は管理者にご相談ください。Multi-AIとGranSabioはテキスト専用です。

## 関連項目

- limitations_unsupported_features
- limitations_free_models
- file_uploads
