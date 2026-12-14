"""
Step 060: MCPServerManager.stop() waits until the port is really free.

Job 873: a restart (LLM config changed) probed the port while the old python
server under `conda run` was still shutting down, saw it as "ready", and the
first tool call failed with "All connection attempts failed". The fake server
here ignores SIGTERM for ~2 s while still listening, like that slow child.
"""

import os
import socket
import subprocess
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from mcp_client import MCPServerManager  # noqa: E402

_SLOW_SERVER = r"""
import signal, socket, sys, time
s = socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
s.bind(("127.0.0.1", int(sys.argv[1]))); s.listen(8)
def term(*_):
    time.sleep(2.0); sys.exit(0)        # keeps listening for 2 s after SIGTERM
signal.signal(signal.SIGTERM, term)
while True:
    c, _ = s.accept(); c.close()
"""


def _free_port():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close(); return p


def _listening(port):
    try:
        socket.create_connection(("127.0.0.1", port), timeout=0.5).close()
        return True
    except OSError:
        return False


class TestStopWaitsForPort(unittest.TestCase):
    def _start_fake(self, mgr, port):
        # Same shape as start(): bash wrapper in its own session, python child.
        mgr._process = subprocess.Popen(
            ["bash", "-c", f"{sys.executable} -c '{_SLOW_SERVER}' {port}; true"],
            preexec_fn=os.setsid)
        deadline = time.time() + 10
        while not _listening(port):
            self.assertLess(time.time(), deadline, "fake server did not start")
            time.sleep(0.05)

    def test_stop_returns_only_after_port_is_free(self):
        port = _free_port()
        mgr = MCPServerManager("/nonexistent", host="127.0.0.1", port=port)
        self._start_fake(mgr, port)
        t0 = time.time()
        mgr.stop()
        self.assertFalse(_listening(port), "port still accepting connections after stop()")
        self.assertIsNone(mgr._process)
        self.assertLess(time.time() - t0, 16)

    def test_wait_port_free_true_when_nothing_listens(self):
        mgr = MCPServerManager("/nonexistent", host="127.0.0.1", port=_free_port())
        self.assertTrue(mgr._wait_port_free(1.0))


if __name__ == "__main__":
    unittest.main()
