# MolmoAct2（SO-100/101 用）を実機で動かす手順

🇬🇧 English version: [molmoact2_so101.md](./molmoact2_so101.md)

学習済みの VLA「MolmoAct2」を、自分でデータを集めずにそのまま SO-101 で動かす（ゼロショット）ための手順です。
使うチェックポイントは [`lerobot/MolmoAct2-SO100_101-LeRobot`](https://huggingface.co/lerobot/MolmoAct2-SO100_101-LeRobot) です。

> **検証状況（2026-11-28）**: 環境の構築、ポリシーの import、`eval` コマンドの引数解釈までは macOS で確認済みです。
> NVIDIA GPU と実機が要るモデルの読み込みと実機動作は**未確認**です。最初の1回は運営が試してください。

## 0. 必要なもの

| 項目 | 条件 | 根拠 |
|---|---|---|
| PC | Linux + NVIDIA GPU | LeRobot 公式ドキュメントが NVIDIA GPU 必須としている |
| GPU メモリ | `bfloat16` で 16GB 未満、`float32` で約 24〜26GB | 元モデルのモデルカードの記載 |
| ディスク | 空き 50GB 以上 | 重みを2つ（各 21.8GB）ダウンロードするため |
| カメラ | 2台（視点が違うもの。例: 俯瞰と横） | チェックポイントが画像2枚を前提にしている |
| アーム | follower のみ（leader は不要） | ポリシーが follower を直接動かす |

ダウンロードが2つになるのは、LeRobot 版の重みに加えて、元の `allenai/MolmoAct2-SO100_101` も丸ごと取得する実装になっているためです。

## 1. アームを準備する

README の §5 のとおり、ポート登録・モーター確認・校正まで済ませます。

```bash
pixi run set-port follower
pixi run check follower
pixi run calibrate follower
```

**校正は丁寧に行ってください。** このモデルは関節角の絶対値（度）を入力と出力に使います。
校正の最初の「全関節を可動域の真ん中にする」がずれると、その分だけ指令もずれます。
真ん中の姿勢の見本は[公式の校正動画](https://huggingface.co/docs/lerobot/main/en/so101#calibration-video)で確認してください。
関節ごとの姿勢、とくに横からの図では分からない `wrist_roll` の向きは、README §5.3 の表にあります。

## 2. MolmoAct2 用の環境を入れる

通常のハンズオン環境とは別の環境 `molmoact2` を用意してあります。既定の環境は変わりません。

```bash
pixi install -e molmoact2
pixi run -e molmoact2 python -c "import torch; print(torch.cuda.is_available())"   # True になること
```

以降のコマンドは `pixi run -e molmoact2 ...` の形で実行します。

## 3. 重みを先にダウンロードする（約 44GB）

当日の回線で落とすと時間がかかるので、事前に済ませます。

```bash
pixi run -e molmoact2 hf download lerobot/MolmoAct2-SO100_101-LeRobot
pixi run -e molmoact2 hf download allenai/MolmoAct2-SO100_101
```

## 4. カメラを2台登録する

チェックポイントはカメラ名 `cam0` と `cam1` を期待します。モデルカードによると、2台の順番はどちらでも構いません。

```bash
pixi run find-cameras opencv          # 番号を調べる
pixi run set-camera cam0 --index 0
pixi run set-camera cam1 --index 2
pixi run arms                         # 登録内容を確認
```

すでに `front` などの名前で登録してある場合は、登録を変えずに実行時に読み替えることもできます（手順5のコマンドに追加）。

```bash
--rename_map='{"observation.images.front": "observation.images.cam0", "observation.images.wrist": "observation.images.cam1"}'
```

名前が合っていないと、起動時に `Visual feature mismatch between policy and robot hardware.` で止まります。

## 5. 実機で動かす

```bash
pixi run -e molmoact2 eval \
  --policy lerobot/MolmoAct2-SO100_101-LeRobot \
  --task "pick up the red cube" \
  --repo-id rollout_molmoact2 \
  --episodes 3 \
  --max-rel 5 \
  --policy.dtype=bfloat16
```

- `--task`: 英語の指示文です。やらせたい動作を具体的に書きます。
- `--repo-id`: 実行の様子を保存するデータセット名で、`rollout_` 始まりが必須です。
- `--max-rel 5`: 1ステップで動ける角度の上限です。最初は必ず付けます。
- `--policy.dtype=bfloat16`: GPU メモリを抑えます。24GB 以上ある GPU なら省略できます（`float32`）。
- 推論デバイスは自動で選ばれます（GPU があれば `cuda`）。明示するなら `--device cuda` です。
- 1エピソードの長さを変えるには `--dataset.episode_time_s=30` のように足します。

初回は重みの読み込みに時間がかかります。モデルカードによると、最初の数回の推論はウォームアップで遅くなります。

## 6. 安全のために

- 最初の実行は、アームの周りに物を置かず、片手を電源か Esc キーに置いて始めます。
- `--max-rel 5` を外すのは、動きが妥当だと確かめてからにします。
- **肩と肘が逆方向に動く場合はすぐ止めてください。** このチェックポイントは古い関節の取り決めで学習されており、
  LeRobot 版には符号と 90 度のずれを直す補正（`joint_signs` / `joint_offsets`）が入っています。
  逆に動くなら、補正が効いていないか、校正がずれています。

## 7. うまく動かないとき

| 症状 | 見るところ |
|---|---|
| `Visual feature mismatch ...` | カメラ名が `cam0` / `cam1` になっているか、`--rename_map` を付けたか |
| `transformers` が無いというエラー | `-e molmoact2` を付け忘れている |
| CUDA のメモリ不足 | `--policy.dtype=bfloat16` を付ける。他のプロセスが GPU を使っていないか確認 |
| 動きがとても遅い・固まる | ログの `device=` が `cpu` になっていないか（`--device cuda` を明示） |
| 的外れな動きをする | 指示文を具体的にする、カメラの視点を俯瞰と横にする、照明と背景を単純にする |

ゼロショットの成功率は環境に強く左右されます。自分の環境で安定させたい場合は、同じタスクのデモを集めてファインチューニングします。
その手順はこのリポジトリでは未検証なので、[LeRobot の MolmoAct2 ドキュメント](https://huggingface.co/docs/lerobot/main/en/molmoact2)を参照してください。
学習には推論よりずっと大きい GPU メモリが必要です。

## 参考

- [LeRobot: MolmoAct2 Policy](https://huggingface.co/docs/lerobot/main/en/molmoact2)（インストール、`lerobot-rollout` での実機実行、関節の補正）
- [allenai/MolmoAct2-SO100_101](https://huggingface.co/allenai/MolmoAct2-SO100_101)（元のモデルカード。GPU メモリ、カメラ順、安全上の注意）
- [MolmoAct2 のブログ記事](https://allenai.org/blog/molmoact2)
