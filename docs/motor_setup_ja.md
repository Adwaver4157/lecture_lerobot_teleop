# 講師向け　モータIDの初期設定・交換

設定済みのアームでは実行しません。組立記録や交換履歴から書き込みが必要と確認できた側だけを対象にします。下記は follower の例です。leader なら名前を置き換えます。

準備用 PC で `pixi install` を済ませ、対象のアームのポートを登録します（例：`pixi run set-port follower`）。SO-100 の場合は手順 5.1 のとおり機種を指定してください。

- 交換した1個だけを設定する例（ID 2、shoulder_lift）　`pixi run setup-motors follower --motor 2`
- 6個すべて未設定の場合のみ　`pixi run setup-motors follower`

表示された側・ポート・対象を確認し、確認文を入力します。指示されたモータだけを1個ずつ接続してください。完了後は配線を戻し、[実習の5.2](../README_ja.md)で両側を確認します。
