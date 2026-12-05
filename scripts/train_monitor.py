#!/usr/bin/env python3
"""Capture LeRobot MetricsTracker records and console output for local training."""
import csv, datetime, json, logging, os, subprocess, sys, time
from pathlib import Path

def worker():
    if "--policy.device=mps" in sys.argv:
        import torch
        if not torch.backends.mps.is_available():
            raise SystemExit("MPS unavailable. Stopping without CPU fallback.")
        torch.ones(1, device="mps").sum().item()
    from lerobot.scripts.lerobot_train import main, MetricsTracker
    original = logging.getLogRecordFactory()
    with open(Path(os.environ["ACT_LOG_DIR"]) / "metrics.csv", "x", buffering=1) as f:
        writer = None
        def capture(*args, **kwargs):
            nonlocal writer
            record = original(*args, **kwargs)
            if isinstance(record.msg, MetricsTracker) and "loss" in record.msg.metrics:
                row = dict(elapsed_s=time.monotonic()-float(os.environ["ACT_START"]), **record.msg.to_dict())
                if writer is None:
                    writer = csv.DictWriter(f, fieldnames=list(row))
                    writer.writeheader()
                writer.writerow(row)
            f.flush()
            return record
        logging.setLogRecordFactory(capture)
        main()

def forecast(run, model):
    with (run/"metrics.csv").open() as f:
        rows = list(csv.DictReader(f))
    if [int(r["steps"]) for r in rows] != list(range(1,101)):
        return
    cfg = model/"checkpoints/last/pretrained_model/train_config.json"
    if not cfg.exists():
        return
    device = json.loads(cfg.read_text())["policy"]["device"]
    total = float((run/"train.log").read_text().split("elapsed_s=")[-1].strip())
    rate = (float(rows[-1]["elapsed_s"])-float(rows[9]["elapsed_s"]))/90
    lines = [f"{device} | steps 11–100: {rate:.3f} s/step", "steps   epochs   time (h:mm:ss)"]
    for n in (100,150,1000,5000,10000):
        seconds = round(total + (n-100)*rate)
        epochs = n*float(rows[-1]["epochs"])/100
        lines.append(f"{n:5}   {epochs:6.2f}   {datetime.timedelta(seconds=seconds)}  " +
                     ("measured" if n==100 else "estimated"))
    report = chr(10).join(lines)
    print(report)
    (run/"forecast.txt").write_text(report)

def launch(cmd):
    """Keep logs separate so LeRobot can validate/create its own output_dir."""
    from monitor import RUNS
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    run = RUNS / stamp
    run.mkdir(parents=True, mode=0o700)
    args = cmd[1:]
    if not any(arg.split("=")[0] == "--log_freq" for arg in args):
        args.append("--log_freq=1")
    start = time.monotonic()
    env = dict(os.environ, ACT_LOG_DIR=str(run), ACT_START=str(start), PYTHONUNBUFFERED="1")
    print(f"Logs: {run} | pixi run dashboard", flush=True)
    with (run/"train.log").open("x", buffering=1, encoding="utf-8") as log:
        print(datetime.datetime.now().astimezone().isoformat(), json.dumps([cmd[0], *args]), file=log)
        code = 1
        try:
            with subprocess.Popen([sys.executable, __file__, *args], env=env,
                                  stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                  text=True, errors="replace") as process:
                try:
                    for line in process.stdout:
                        log.write(line)
                        print(line, end="", flush=True)
                    code = process.wait()
                except BaseException:
                    process.terminate()
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        process.kill()
                    raise
        except KeyboardInterrupt:
            code = 130
        finally:
            print(f"\nexit_code={code} elapsed_s={time.monotonic()-start:.3f}", file=log)
    if code == 0 and (run/"metrics.csv").exists():
        try:
            from dashboard import build
            model = next((Path(a.split("=",1)[1]) for a in reversed(args)
                          if a.startswith("--output_dir=")), run/"model")
            build(run, model)
            forecast(run, model)
        except Exception as exc:
            print("Report generation failed:", exc, file=sys.stderr)
    return code

if __name__ == "__main__":
    worker()
