"""A failed test peer must not leave its test-only service behind."""

import os
import socket
import subprocess
import sys
import time

import pytest
from opencode_peer_process import peer_process

_PEER = """
import subprocess, sys, time
sys.stdin.readline()
child = subprocess.Popen(
    [sys.executable, "-B", "-u", "-c", '''import socket, time
with socket.socket() as hold:
    hold.bind(("127.0.0.1", 0))
    hold.listen()
    print(hold.getsockname()[1])
    time.sleep(15)
'''],
    stdin=subprocess.DEVNULL,
)
if sys.argv[1] == "crash":
    sys.exit(3)
time.sleep(15)
"""


@pytest.mark.parametrize(
    ("scenario", "error"),
    [("crash", AssertionError), ("hang", subprocess.TimeoutExpired)],
)
def test_termination_reclaims_peer_descendants(tmp_path, scenario, error):
    args = [sys.executable, "-B", "-u", "-c", _PEER, scenario]
    with (
        pytest.raises(error),
        peer_process(args, cwd=tmp_path, env=os.environ.copy(), timeout=0.5) as peer,
    ):
        peer.stdin.write("ready\n")
        peer.stdin.flush()
        port = int(peer.stdout.readline())
    # The test never needs to address or kill a process by PID.
    deadline = time.monotonic() + 3
    while True:
        try:
            with socket.socket() as probe:
                probe.bind(("127.0.0.1", port))
                return
        except OSError:
            if time.monotonic() > deadline:
                raise
            time.sleep(0.05)
