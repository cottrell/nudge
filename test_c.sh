#!/usr/bin/env bash
set -e
SOCK=/tmp/test-monitor-c.sock
rm -f "$SOCK"

PYTHON="$(command -v python3 || command -v python)"
query_sock() {
  "$PYTHON" - "$SOCK" "$1" <<'PY'
import socket, sys
sock_path, cmd = sys.argv[1], sys.argv[2]
with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
    s.settimeout(2.0)
    s.connect(sock_path)
    s.sendall(cmd.encode())
    chunks = []
    while True:
        chunk = s.recv(4096)
        if not chunk:
            break
        chunks.append(chunk)
sys.stdout.buffer.write(b"".join(chunks))
PY
}

# feed a working line then keep stdin open
{ echo "⠙ Thinking…"; sleep 5; } | ./monitor-bin --agent claude --socket "$SOCK" &
PID=$!
trap 'kill $PID 2>/dev/null || true; rm -f "$SOCK"' EXIT
sleep 0.3

echo -n "status: "
query_sock status

echo -n "tail:   "
query_sock tail

echo "done"
