"""Standalone Linux test. Run inside a fresh, isolated network namespace as root."""
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import time


ROOT = Path(__file__).resolve().parents[2]
CLI = ROOT / "edgewalker"


def tc(*args):
    subprocess.run(["tc", *args], check=True)


def rows(path):
    if not path.exists():
        return []
    # The launcher may still be writing the final line as we poll.
    lines = path.read_bytes().split(b"\n")[:-1]
    return [json.loads(line) for line in lines if line]


def main(dest):
    active = {name for _, name in socket.if_nameindex()
              if int((Path("/sys/class/net") / name / "flags").read_text(), 16) & 1}
    if active != {"lo"}:
        raise SystemExit("Use a fresh network namespace with only loopback up.")
    queues = json.loads(subprocess.check_output(["tc", "-j", "qdisc", "show", "dev", "lo"]))
    if any(q["kind"] != "noqueue" for q in queues):
        raise SystemExit("Loopback already has a configured queue.")
    dest.mkdir(mode=0o700)
    config = dest / "temporary-key.json"
    subprocess.run([CLI, "keygen", "--output", config], check=True)
    env = dict(os.environ, EDGEWALKER_CONFIG=str(config))
    try:
        tc("qdisc", "add", "dev", "lo", "root", "handle", "1:", "prio", "bands", "2",
           "priomap", *(["0"] * 16))
        try:
            exercise(dest, env)
        finally:
            try:
                with (dest / "queues.txt").open("w") as log:
                    subprocess.run(["tc", "-s", "qdisc", "show", "dev", "lo"], stdout=log, check=True)
            finally:
                tc("qdisc", "del", "dev", "lo", "root")
    finally:
        config.unlink(missing_ok=True)


def exercise(dest, env):
    tc("qdisc", "add", "dev", "lo", "parent", "1:1", "handle", "10:", "netem", "delay", "320ms")
    tc("qdisc", "add", "dev", "lo", "parent", "1:2", "handle", "20:", "netem", "loss", "100%")
    tc("filter", "add", "dev", "lo", "parent", "1:", "protocol", "ip", "prio", "1", "u32",
       "match", "ip", "protocol", "6", "0xff", "match", "ip", "dport", "62001", "0xffff", "flowid", "1:2")
    with (dest / "ping.txt").open("w") as log:
        subprocess.run(["ping", "-c", "2", "127.0.0.1"], stdout=log, check=True)
    journal = dest / "gateway.log"
    out = dest / "trial"
    with journal.open("w") as log, (dest / "client.log").open("w") as client_log:
        server = subprocess.Popen([CLI, "server", "--listen", "127.0.0.1:0", "--data-ports", "62001-62001",
                                   "--capacity", "1M"], env=env, stdout=subprocess.PIPE, stderr=log, text=True)
        try:
            addr = json.loads(server.stdout.readline())["listening"]
            client = subprocess.Popen([CLI, "run", "--connect", addr, "--mode", "tcp", "--forward-max", "1M",
                                       "--return-max", "1M", "--flows", "1", "--flow-limit", "1", "--window-ms",
                                       "3000", "--duration", "32", "--output", out], env=env,
                                      stdout=client_log, stderr=client_log)
            try:
                deadline = time.monotonic() + 18
                while time.monotonic() < deadline and client.poll() is None:
                    attempts = rows(out / "setup-attempts.jsonl")
                    if any(r["stage"] == "tcp_connect" and r["cause"] == "timeout" for r in attempts):
                        break
                    time.sleep(0.05)
                else:
                    raise AssertionError("Missing client data-connect timeout")
                tc("filter", "del", "dev", "lo", "parent", "1:", "prio", "1")
                if client.wait(timeout=36) != 0:
                    raise AssertionError("Client did not recover")
            finally:
                if client.poll() is None:
                    client.kill()
                client.wait()
        finally:
            server.terminate()
            server.wait(timeout=5)
            server.stdout.close()
    attempts = rows(out / "setup-attempts.jsonl")
    assert attempts[-1]["status"] == "ready"
    assert len({r["attempt_id"] for r in attempts}) == len(attempts)
    assert any(attempts[0]["attempt_id"] in line and "join_control" in line for line in journal.read_text().splitlines())
    manifest = json.loads((out / "session.json").read_text())
    assert manifest["status"] == "completed_with_gaps" and manifest["stop_acknowledged"]
    receipt, = rows(out / "tcp-final.jsonl")
    assert receipt["status"] == "complete"
    for direction in ("forward", "return"):
        flow, = receipt["directions"][direction]
        assert flow["received_records"] == flow["sent_records"] > 0
    print("PASS: blocked TCP data port, correlated gateway failure, fresh retry, both directions reconciled")


if __name__ == "__main__":
    if len(sys.argv) != 2 or not shutil.which("tc") or not shutil.which("ping"):
        raise SystemExit("Requires tc, ping and one new evidence directory argument")
    main(Path(sys.argv[1]).resolve())
