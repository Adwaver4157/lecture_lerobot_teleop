# 双腕 SO-101 を動かす（bimanual）

🇬🇧 English version: [bimanual.md](./bimanual.md)

リーダー 2 本・フォロワー 2 本の双腕構成を、単腕と同じ `pixi run ...` のコマンドで動かす手順です。
LeRobot 公式の双腕ロボット `bi_so_follower` と双腕テレオペ `bi_so_leader` をそのまま使います。
単腕の流れ（[README_ja.md](../README_ja.md) の 5〜6 章）を一度通してから読むことを想定しています。

> **検証状況（2026-12-06）**: このリポジトリのコマンドが組み立てる引数は、すべて LeRobot 0.7.0 の公式パーサに通して確認しています（`pixi run test`）。
> アーム 4 本をつないだ実機動作は**未確認**です。最初の 1 回は `--max-rel 5` を付けて、手を非常停止（電源）に置いて試してください。

## 0. 必要なもの

| もの | 数 | 補足 |
|---|---|---|
| SO-101 リーダー | 2 | 組み立て済み・モーター ID 設定済み |
| SO-101 フォロワー | 2 | 同上 |
| USB ポート | 4 以上 | アーム 1 本につき 1 本。カメラを足すならその分も |
| 電源 | 4 | アーム 1 本につき 1 つ |

各アームは別々のバス（USB）につながるので、モーター ID は 4 本とも単腕と同じ 1〜6 のままで構いません。

## 1. 考え方: 単腕の登録とは別に、左右を登録する

単腕は `leader` / `follower` として登録しました。双腕は同じコマンドに `--side left` / `--side right` を付けて登録します。
保存先は同じ `.so101_arms.json` ですが、単腕の登録（`leader` / `follower`）とは別の項目（`bi_leader` / `bi_follower`）に入るので、
**単腕の設定は消えません**。同じ机で単腕と双腕を行き来できます。

以降、双腕で動かすコマンドには `--bimanual` を付けます。付けなければ今までどおり単腕です。

**左右の決め方**: ロボットの後ろ（操作者側）から見て左にあるアームを `left` にします。リーダーとフォロワーで同じ向きにそろえてください。

## 2. ポートを登録する（4 回）

単腕と同じく、言われたアームの USB を抜いて Enter、挿し直して Enter です。

```bash
pixi run set-port follower --side left
pixi run set-port follower --side right
pixi run set-port leader   --side left
pixi run set-port leader   --side right
pixi run arms        # 4 本とも port が入っていることを確認
```

`pixi run arms` の出力例:

```
bi_follower id=bimanual_follower  type=bi_so_follower
            left  port=/dev/tty.usbmodemA1
            right port=/dev/tty.usbmodemA2
bi_leader   id=bimanual_leader  type=bi_so_leader
            left  port=/dev/tty.usbmodemB1
            right port=/dev/tty.usbmodemB2
```

## 3. 応答を確認する

```bash
pixi run check follower --side left
pixi run check follower --side right
pixi run check leader   --side left
pixi run check leader   --side right
```

6 個のモーターすべてが応答すれば次へ進めます。モーター ID を書き込む必要がある場合は
`pixi run setup-motors follower --side left` のように、こちらも `--side` を付けます（[motor_setup_ja.md](./motor_setup_ja.md)）。

## 4. キャリブレーション（4 回）

1 本ずつ、単腕と同じ手順（中央の姿勢 → 各関節を端から端まで）で行います。

```bash
pixi run calibrate follower --side left
pixi run calibrate follower --side right
pixi run calibrate leader   --side left
pixi run calibrate leader   --side right
```

- 結果は `bimanual_follower_left.json` のように「双腕の id + `_left` / `_right`」という名前で保存されます。
  LeRobot の双腕クラスが読みにいくのがこのファイル名です。
- **単腕で校正済みのアームでも、双腕用には別のファイルが必要です**（id が違うため）。取り直すか、
  同じアームであれば次のようにファイルをコピーしても同じ結果になります。

  ```bash
  cd ~/.cache/huggingface/lerobot/calibration
  cp robots/so_follower/my_awesome_follower_arm.json     robots/so_follower/bimanual_follower_left.json
  cp teleoperators/so_leader/my_awesome_leader_arm.json  teleoperators/so_leader/bimanual_leader_left.json
  ```

- `pixi run calibrate follower --bimanual` とすると、LeRobot 公式の流れで左 → 右を続けて校正します（保存されるファイルは同じです）。

## 5. テレオペ

```bash
pixi run teleop --bimanual --max-rel 5
```

- `--max-rel 5` は 1 ステップあたりの移動量を 5 度までに抑えます（左右両方に効きます）。動きを確認できたら外して構いません。
- **最初に左右の対応を確かめてください。** 左のリーダーだけを少し動かして、左のフォロワーが動けば正しい登録です。
  右が動いたら、どちらかの登録が逆なので、該当する `set-port ... --side ...` をやり直します。
- 止め方は単腕と同じで `Ctrl+C` です。

## 6. カメラ

双腕では、カメラの付け先が 2 通りあります。

```bash
# 全体を写す共有カメラ（名前はそのまま `top`）
pixi run set-camera top --bimanual --index 0

# 片方の腕に付けたカメラ（データセット上の名前は `left_wrist` / `right_wrist` になる）
pixi run set-camera wrist --side left  --index 1
pixi run set-camera wrist --side right --index 2
```

`--side` で付けたカメラには LeRobot が `left_` / `right_` を自動で前置します。左右で同じ名前（`wrist`）を付けておくと対称になって扱いやすくなります。
RealSense を使う場合は `--type intelrealsense --serial <番号>` を足します（[advanced_ja.md](./advanced_ja.md) の 1 章）。
外すときは同じ指定に `--remove` を付けます。

カメラ 3 台以上を 1 つの USB ハブにまとめると帯域が足りず、fps が落ちたり開けなくなったりします。
その場合は PC 本体のポートに分散させるか、`--width 320 --height 240` や `--fourcc MJPG` を試してください。

## 7. 記録・学習・評価

記録と評価、再生に `--bimanual` を付けるだけで、残りは単腕と同じです。

```bash
pixi run record --bimanual --task "Fold the towel" --repo-id bi-test --episodes 5
pixi run replay --bimanual --repo-id bi-test --episode 0
pixi run train  --repo-id bi-test                       # 学習はデータセットだけを見るので --bimanual は不要
pixi run eval   --bimanual --policy outputs/train/act_bi-test/checkpoints/last/pretrained_model \
                --task "Fold the towel" --repo-id rollout_bi-test --max-rel 5
```

- データセットの状態と行動は 12 次元になります（`left_shoulder_pan.pos` … `right_gripper.pos`）。
- 単腕で集めたデータセット（6 次元）と双腕のデータセット（12 次元）は、同じポリシーには混ぜられません。
- GPU マシンで推論して手元の PC でロボットを動かす構成（policy server）も `--bimanual` に対応しています（[advanced_ja.md](./advanced_ja.md) の 4 章）。

## 8. 公式オプションを保存する

LeRobot の双腕設定にある項目は、`set-option` で保存しておけば毎回のコマンドに自動で付きます。

```bash
pixi run set-option follower --side left  max_relative_target=5     # → --robot.left_arm_config.max_relative_target=5
pixi run set-option follower --side right position_p_coefficient=12
pixi run set-option follower --side left  --unset max_relative_target
```

項目名は LeRobot のものをそのまま使います（`pixi run lerobot-teleoperate --robot.type=bi_so_follower --help` で一覧できます）。
その場かぎりの指定は、今までどおりコマンドの後ろにフラグを足せば LeRobot にそのまま渡ります。

## 制約とつまずきやすい点

| 症状・制約 | 対処 |
|---|---|
| `bimanual follower (right) is not registered yet` | その腕の `set-port follower --side right` がまだです |
| 左のリーダーで右のフォロワーが動く | 左右の登録が逆です。該当する `set-port ... --side ...` をやり直します |
| `--ee`（手先座標）と `--bimanual` を同時に指定するとエラー | LeRobot の SO 用運動学ステップが 1 本の腕しか扱えないためで、未対応です |
| 起動時にキャリブレーションを求められる | `bimanual_*_left/right.json` がありません（4 章） |
| 片腕だけ動きが遅い・止まる | その腕の電源と USB を確認し、`pixi run check follower --side ...` で応答を見ます |
