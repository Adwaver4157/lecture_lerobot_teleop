# 追加機能: RealSense・Diffusion / VLA・手先座標・policy server

🇬🇧 English version: [advanced.md](./advanced.md)

基本の流れ（[README_ja.md](../README_ja.md)）に載せていない LeRobot の機能を、同じ `pixi run ...` から使う手順です。
双腕は [bimanual_ja.md](./bimanual_ja.md) に分けています。

| 章 | 機能 | 使う環境 | 検証状況（2026-12-06, macOS） |
|---|---|---|---|
| 1 | RealSense カメラ | 既定 | 引数は公式パーサで確認。カメラ検出コマンドの起動まで確認。**実カメラは未確認** |
| 2 | Diffusion Policy | 既定 | 手元のデータセットで 2 ステップ学習し、チェックポイント保存まで確認 |
| 2 | SmolVLA / π0 / π0.5 / GR00T | `-e vla` | 学習コマンドを公式の設定検証に通すところまで確認。**モデルの読み込みと学習は未確認**（GPU が必要） |
| 3 | 手先座標（`--ee`） | 既定 | 順運動学・逆運動学の往復と、記録されるデータの形を計算で確認。**実機は未確認**（テレオペ・記録・再生・評価のいずれも） |
| 4 | policy server | 既定 | 実際の ACT / Diffusion チェックポイントでサーバを起動し、ロボット側の接続が受理されるところまで確認。**実機での推論ループは未確認** |

どの機能も、このリポジトリのコマンドは LeRobot の公式コマンドに引数を組み立てて渡すだけです。
実行時に表示される `$ lerobot-...` の行が実際に走るコマンドで、そのままシェルに貼っても動きます。
コマンドの後ろに足したフラグは LeRobot にそのまま渡ります。

## 1. RealSense カメラ

シリアル番号を調べて登録します。

```bash
pixi run find-cameras realsense          # 接続中の RealSense とシリアル番号を表示
pixi run set-camera wrist --type intelrealsense --serial 0123456789
pixi run teleop                          # 以降は OpenCV カメラと同じく自動で付きます
```

- 解像度と fps は `--width 640 --height 480 --fps 30`（既定値）で指定します。RealSense が対応していない組み合わせは接続時にエラーになります。
- 深度も取る場合は `--depth` を付けます。
- それ以外の公式オプションは `--opt 名前=値` で保存できます（複数可）。

  ```bash
  pixi run set-camera wrist --type intelrealsense --serial 0123456789 \
      --opt rotation=90 --opt exposure=120 --opt white_balance=4600
  ```

  名前は LeRobot の `RealSenseCameraConfig` の項目名です（`rotation`, `exposure`, `gain`, `white_balance`, `warmup_s`, `color_mode` など）。
  OpenCV カメラでも同じ `--opt` が使えます。
- 外すときは `pixi run set-camera wrist --remove` です。

macOS では RealSense を USB 3 のケーブルとポートに直結してください。USB 2 接続やハブ経由では、検出されても高解像度のストリームが開けないことがあります。
macOS で `find-cameras realsense` が権限エラーになる場合は、`sudo` を付けて実行する必要があることがあります（librealsense 側の制約）。

## 2. Diffusion Policy と VLA（SmolVLA / π0 / π0.5 / GR00T）

学習は `--policy` を変えるだけです。評価は ACT と同じ `pixi run eval --policy <チェックポイント> ...` です。

| ポリシー | 学習コマンド | 出発点 | 目安 |
|---|---|---|---|
| Diffusion Policy | `pixi run train --repo-id X --policy diffusion` | ランダム初期化 | ACT と同程度の GPU で学習可能 |
| SmolVLA | `pixi run -e vla train --repo-id X --policy smolvla` | `lerobot/smolvla_base` | GPU メモリ 8 GB 程度〜 |
| π0 | `pixi run -e vla train --repo-id X --policy pi0` | `lerobot/pi0_base` | 大容量 GPU（24 GB 以上を推奨） |
| π0.5 | `pixi run -e vla train --repo-id X --policy pi05` | `lerobot/pi05_base` | 同上 |
| GR00T N1.7 | `pixi run -e vla train --repo-id X --policy groot` | `nvidia/GR00T-N1.7-3B`（自動取得） | NVIDIA GPU 必須 |

GPU メモリの目安は一般的な値で、このリポジトリでは測っていません。

- **`-e vla` が要る理由**: VLA は `transformers` などを必要とし、既定の環境には入れていません（講義用の環境を軽く保つため）。
  既定の環境で `--policy smolvla` を実行すると、`pixi run -e vla ...` を使うよう案内して止まります。
  初回の `pixi run -e vla ...` で追加の環境がインストールされます。
- **出発点**: SmolVLA / π0 / π0.5 は公式のベースモデルからの微調整が既定です。別のモデルから始めるなら `--pretrained <Hub ID か チェックポイント>`、
  ランダム初期化から学習するなら `--scratch` を付けます。
- **学習に使う GPU マシンでの評価**: VLA の評価も同じ環境で行います（`pixi run -e vla eval ...`）。
  ロボットをつないだ PC に GPU が無い場合は、4 章の policy server を使います。
- π0 系の公式ドキュメントが勧める省メモリ設定は、後ろにそのまま足せます。

  ```bash
  pixi run -e vla train --repo-id X --policy pi05 --batch-size 8 --steps 3000 \
      --policy.dtype=bfloat16 --policy.gradient_checkpointing=true
  ```

- SmolVLA のベースモデルはカメラ名を `camera1` などと想定しています。自分のデータセットのカメラ名と合わない場合は
  `--rename_map='{"observation.images.front": "observation.images.camera1"}'` のように対応を渡します。
- ベースモデルの中には Hugging Face 上で利用規約への同意が必要なものがあります（π0 系が使う PaliGemma など）。`pixi run hf-login` 済みのアカウントで同意してください。

## 3. 手先座標（end-effector）で操作・記録する: `--ee`

関節角ではなく、手先の位置と向きでデータを記録し、ポリシーを学習・実行するモードです。単腕のみ対応しています。

```bash
pixi run ee-setup                 # 一度だけ: SO-101 の URDF を LeRobot 公式のバケットから取得
pixi run teleop --ee              # リーダー → 手先姿勢 → 逆運動学 → フォロワー
pixi run record --ee --task "Grab the cube" --repo-id ee-test --episodes 5
pixi run replay --ee --repo-id ee-test --episode 0
pixi run train  --repo-id ee-test
pixi run eval   --ee --policy outputs/train/act_ee-test/checkpoints/last/pretrained_model \
                --task "Grab the cube" --repo-id rollout_ee-test
```

**何が起きているか**

```
リーダーの関節角 ─順運動学→ 手先姿勢（これが記録される action）
手先姿勢 ─範囲と移動量の制限→ ─逆運動学→ フォロワーの関節角（モーターへ送る値）
フォロワーの関節角 ─順運動学→ 手先姿勢（これが記録される observation.state）
```

- データセットの `action` と `observation.state` は 7 次元になります: `ee.x, ee.y, ee.z`（ロボット土台基準、メートル）、
  `ee.wx, ee.wy, ee.wz`（回転ベクトル）、`ee.gripper_pos`。
- **`--ee` で記録したデータセットは、再生・評価も `--ee` で行います。** 付け忘れると、手先姿勢の数値を関節への指令として扱えず、正しく動きません。
  関節角で記録したデータセットと `--ee` のデータセットは混ぜられません。
- 学習（`train`）はデータセットを見るだけなので `--ee` は不要です。
- `--ee` のポリシーは、ロボットをつないだ PC 上で推論します（`eval --ee --policy ...`）。4 章の policy server とは併用できません
  （LeRobot のリモート推論が「サーバの行動名＝ロボットの関節名」を要求するため）。
- LeRobot の公式コマンドには手先座標を選ぶフラグが無く、公式の方法は用途ごとに Python スクリプトを書くことです。
  ここでは `scripts/ee_launch.py` が公式コマンドの既定の処理（恒等変換）を SO 用の運動学ステップに差し替えてから、公式コマンドをそのまま起動します。
  そのため `--dataset.*` などの公式フラグはすべて今までどおり使えます。

**安全のための設定**

- SO-101 は 5 自由度なので、手先の向きは完全には再現されません（位置が優先されます）。リーダーと少し違う姿勢になるのは仕様です。
- 1 ステップで手先が 10 cm を超えて動く指令は、10 cm に抑えて警告を出します。初回は `--max-rel 5` も併用してください。
- 作業範囲を絞る場合は、ランチャーを直接呼んで範囲を指定します（単位はメートル）。

  ```bash
  pixi run python scripts/ee_launch.py --urdf ~/.cache/huggingface/lerobot/robot-urdfs/so101/so101_new_calib.urdf \
      --bounds-min 0.05,-0.25,0.02 --bounds-max 0.40,0.25,0.35 --max-ee-step 0.05 \
      lerobot-teleoperate --robot.type=so101_follower --robot.port=... --teleop.type=so101_leader --teleop.port=...
  ```

- 起動時に `... collides with ...` という行が並びますが、URDF 読み込み時に運動学ライブラリ（placo）が出す情報で、エラーではありません。

## 4. policy server: GPU マシンで推論し、手元の PC でロボットを動かす

ロボットをつないだ PC（例: Mac）に GPU が無くても、学習に使った GPU マシンにポリシーを置いたまま実機で動かせます。
LeRobot の `lerobot-policy-server` と `lerobot-rollout --inference.type=remote` を使います。

**GPU マシン側**（チェックポイントがある側）

```bash
pixi run policy-server --policy outputs/train/act_record-test/checkpoints/last/pretrained_model
# VLA の場合:  pixi run -e vla policy-server --policy <チェックポイント>
```

`Policy server ready: ... awaiting one client` と出たら待ち受け中です。

**ロボット側**（アームとカメラがつながっている側）

```bash
pixi run eval --server gpu-box.local --task "Grab the cube" --repo-id rollout_remote --max-rel 5
```

`--server` にはホスト名か IP を渡します（ポートを変えた場合は `host:7500`）。`--policy` と `--device` は付けません（サーバ側が持つため）。

**知っておくこと**

- LeRobot の policy server は、観測と行動の形（カメラ名・解像度・関節名）を起動時にすべて明示するよう求めます。
  `pixi run policy-server` はこれをチェックポイントから読み取り、`outputs/policy_server/<名前>.json` に書いてから起動します。
- サーバとロボットで次の 3 点が一致している必要があります。違うと接続時に理由付きで拒否されます。

  | 項目 | サーバ側 | ロボット側 |
  |---|---|---|
  | 名前 | `--deployment`（既定 `so101`） | `--deployment`（既定 `so101`） |
  | カメラ名と解像度 | 学習データのもの | `set-camera` で登録したもの |
  | 制御周期 | `--fps`（既定 30） | `--fps`（既定 30） |

- 1 つのサーバが相手にするロボットは同時に 1 台です。
- 関節角で学習したポリシー専用です。`--ee` のポリシーは配信できません（3 章）。
- 通信は暗号化も認証もされていません。**研究室内など信頼できるネットワークでだけ使ってください。** GPU マシンの TCP 7447 番（`--port` で変更可）をロボット側から到達できるようにします。
  外から直接つなげない場合は SSH のポート転送を使えます。

  ```bash
  ssh -N -L 7447:localhost:7447 gpu-box        # ロボット側の PC で実行したまま
  pixi run eval --server localhost --task ... --repo-id rollout_remote
  ```

- カメラ画像は既定で無圧縮で送ります。回線が細い場合は `--inference.encoding=jpeg` を足すと帯域を減らせます（画質は落ちます）。
- 双腕は両側に `--bimanual` 相当の指定が必要です。ロボット側は `pixi run eval --bimanual --server ...`、サーバ側は 12 次元のチェックポイントを渡せば自動で左右の関節名になります。

## 5. 公式オプションを保存する: `set-option`

LeRobot のロボット・テレオペ設定にある項目は、何でも保存しておけます。保存した項目は毎回のコマンドに `--robot.<名前>` / `--teleop.<名前>` として付きます。

```bash
pixi run set-option follower max_relative_target=5 position_p_coefficient=12
pixi run set-option leader use_degrees=true
pixi run set-option follower --unset max_relative_target
pixi run arms                                  # 保存内容を確認
```

項目名は `pixi run lerobot-teleoperate --robot.type=so101_follower --help` で確認できます。
`.so101_arms.json` の中身は LeRobot の設定と同じ形（項目名がそのままフラグ名）なので、直接編集しても構いません。
