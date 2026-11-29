"""Verify setup receipts at a real gateway and client when only control is forwarded."""
import csv
import json
import os
from pathlib import Path
import select
import socket
import socketserver
import subprocess
import tempfile
import threading
import unittest
import zipfile


ROOT = Path(__file__).resolve().parents[2]
CLI = ROOT / "edgewalker"


class ControlRelay(socketserver.ThreadingTCPServer):
    address_family = socket.AF_INET6
    daemon_threads = True


class RelayHandler(socketserver.BaseRequestHandler):
    def handle(self):
        with socket.create_connection(self.server.upstream, timeout=3) as upstream:
            peers = (self.request, upstream)
            while True:
                readable, _, _ = select.select(peers, [], [], 10)
                if not readable:
                    return
                for source in readable:
                    data = source.recv(65536)
                    if not data:
                        return
                    dest = upstream if source is self.request else self.request
                    dest.sendall(data)


class SetupDiagnostics(unittest.TestCase):
    def test_refused_data_port_retries_share_control_attempt_ids(self):
        # The real gateway listens on IPv4. Relay its authenticated control
        # channel on IPv6 and leave the negotiated IPv6 data port closed.
        # A real connect() to that address gets ECONNREFUSED on each attempt.
        with tempfile.TemporaryDirectory() as temp, socket.socket(socket.AF_INET6) as reserved:
            work = Path(temp)
            reserved.bind(("::1", 0))
            port = reserved.getsockname()[1]
            reserved.close()
            env = dict(os.environ, EDGEWALKER_CONFIG=str(work / "config"),
                       EDGEWALKER_ENGINE=str(ROOT / "target/debug/edgewalker-native"))
            subprocess.run([CLI, "keygen", "--output", env["EDGEWALKER_CONFIG"]], env=env, check=True)
            out = work / "records"
            journal = work / "gateway.log"
            with journal.open("w") as log:
                gateway = subprocess.Popen([CLI, "server", "--listen", "127.0.0.1:0",
                    "--capacity", "1M", "--data-ports", f"{port}-{port}"],
                    env=env, stdout=subprocess.PIPE, stderr=log, text=True)
                try:
                    listening = json.loads(gateway.stdout.readline())["listening"]
                    host, gateway_port = listening.rsplit(":", 1)
                    with ControlRelay(("::1", 0), RelayHandler) as relay:
                        relay.upstream = (host, int(gateway_port))
                        thread = threading.Thread(target=relay.serve_forever)
                        thread.start()
                        try:
                            run = subprocess.run([CLI, "run", "--connect", f"[::1]:{relay.server_address[1]}",
                                "--mode", "tcp", "--forward-max", "100k", "--flows", "1", "--flow-limit", "1",
                                "--window-ms", "500", "--duration", "3", "--output", out],
                                env=env, capture_output=True, text=True, timeout=10)
                        finally:
                            relay.shutdown()
                            thread.join()
                finally:
                    gateway.terminate()
                    gateway.wait(timeout=4)
                    gateway.stdout.close()
            self.assertNotEqual(run.returncode, 0)
            attempts = [json.loads(line) for line in (out / "setup-attempts.jsonl").read_text().splitlines()]
            failures = [r for r in attempts if r.get("stage") == "tcp_connect" and r.get("cause") == "refused"]
            self.assertGreaterEqual(len(failures), 2, attempts)
            ids = {r["attempt_id"] for r in failures}
            self.assertEqual(len(ids), len(failures))
            server_lines = journal.read_text().splitlines()
            for ident in ids:
                self.assertRegex(ident, r"^[0-9a-f]{32}$")
                matched = [line for line in server_lines if ident in line]
                self.assertTrue(any("join_control" in line for line in matched), matched)
            with (out / "events.csv").open() as fp:
                gaps = [r for r in csv.DictReader(fp) if r["event"] == "coverage_gap"]
            self.assertTrue(any("refused" in r["detail"] for r in gaps))
            review = subprocess.run(["sh", ROOT / "validation/field.sh", "review", out],
                                    env=env, cwd=work, text=True, capture_output=True)
            self.assertNotEqual(review.returncode, 0)  # No measured windows.
            bundle, = work.glob("field-review-*.zip")
            with zipfile.ZipFile(bundle) as archive:
                exported = b"\n".join(archive.read(name) for name in archive.namelist())
            for ident in ids:
                self.assertIn(ident.encode(), exported)
            self.assertNotIn(json.loads((work / "config").read_text())["key"].encode(), exported)


if __name__ == "__main__":
    unittest.main()
