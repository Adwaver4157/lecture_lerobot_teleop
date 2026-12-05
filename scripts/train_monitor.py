#!/usr/bin/env python3
"""Capture LeRobot MetricsTracker records and console output for local training."""
import csv, datetime, json, logging, os, subprocess, sys, time
from pathlib import Path

def worker():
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
    return code

if __name__ == "__main__":
    worker()
