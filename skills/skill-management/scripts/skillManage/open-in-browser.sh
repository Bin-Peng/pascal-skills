#!/usr/bin/env bash
# open-in-browser.sh — browser variant of skillManage, no native shell at all.
#
# What it does:
#   1. pick a python3 (/opt/homebrew/bin → /usr/local/bin → /usr/bin)
#   2. locate .../scripts/skill-browser.py
#   3. bind-probe 127.0.0.1:8765..8799 for a free port
#   4. start `python3 <script> --port <port> --no-open`, log to
#      ~/Library/Logs/skillManage/skill-manage.log
#   5. poll until HTTP 200, then `open http://127.0.0.1:<port>/` in the default browser
#   6. stop that one python (its own PID) when this script exits (Ctrl-C)
#
# Usage:  ./open-in-browser.sh          # start + open browser, stay in foreground
#         ./open-in-browser.sh --stop   # stop the python started by a previous run
#
# Keeps ~/.agents free of __pycache__ via PYTHONPYCACHEPREFIX=/tmp/pmc.

set -euo pipefail

SCRIPT_PATH="$HOME/.agents/skills/general/skill-management/scripts/skill-browser.py"
LOG_DIR="$HOME/Library/Logs/skillManage"
LOG_FILE="$LOG_DIR/skill-manage.log"
PID_FILE="$LOG_DIR/python.pid"

if [[ "${1:-}" == "--stop" ]]; then
	if [[ -f "${PID_FILE}" ]]; then
		pid="$(cat "${PID_FILE}")"
		# Only ever signal the exact PID we recorded, and only if it is our script.
		if ps -o command= -p "${pid}" 2>/dev/null | grep -q "skill-browser.py"; then
			kill "${pid}" && echo "stopped pid ${pid}"
		else
			echo "pid ${pid} is not skill-browser.py, nothing killed"
		fi
		rm -f "${PID_FILE}"
	else
		echo "no pid file at ${PID_FILE}"
	fi
	exit 0
fi

PYTHON=""
for candidate in /opt/homebrew/bin/python3 /usr/local/bin/python3 /usr/bin/python3; do
	if [[ -x "${candidate}" ]] && "${candidate}" --version 2>&1 | grep -q "Python 3"; then
		PYTHON="${candidate}"
		break
	fi
done
if [[ -z "${PYTHON}" ]]; then
	echo "没有找到可用的 Python 3（试过 /opt/homebrew/bin、/usr/local/bin、/usr/bin）" >&2
	exit 1
fi

if [[ ! -f "${SCRIPT_PATH}" ]]; then
	echo "找不到 ${SCRIPT_PATH}" >&2
	echo "确认一下：ls -l ~/.agents/skills/general/skill-management/scripts/skill-browser.py" >&2
	exit 1
fi

PORT="$("${PYTHON}" - <<'PY'
import socket

for port in range(8765, 8800):
    sock = socket.socket()
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.bind(("127.0.0.1", port))
    except OSError:
        continue
    finally:
        sock.close()
    print(port)
    break
PY
)"
if [[ -z "${PORT}" ]]; then
	echo "127.0.0.1 上 8765–8799 全部被占用；先看看：lsof -nP -iTCP:8765-8799 -sTCP:LISTEN" >&2
	exit 1
fi

mkdir -p "${LOG_DIR}"
: > "${LOG_FILE}"

export PYTHONPYCACHEPREFIX=/tmp/pmc
export PYTHONUNBUFFERED=1

echo "python: ${PYTHON}"
echo "port:   ${PORT}"
echo "log:    ${LOG_FILE}"

"${PYTHON}" "${SCRIPT_PATH}" --port "${PORT}" --no-open >>"${LOG_FILE}" 2>&1 &
CHILD_PID=$!
echo "${CHILD_PID}" > "${PID_FILE}"
trap 'kill "${CHILD_PID}" 2>/dev/null || true; rm -f "${PID_FILE}"' EXIT INT TERM HUP

for _ in $(seq 1 60); do
	if curl -fsS -o /dev/null "http://127.0.0.1:${PORT}/" 2>/dev/null; then
		open "http://127.0.0.1:${PORT}/"
		echo "opened http://127.0.0.1:${PORT}/  (Ctrl-C 结束并停止 python pid ${CHILD_PID})"
		wait "${CHILD_PID}"
		exit $?
	fi
	if ! kill -0 "${CHILD_PID}" 2>/dev/null; then
		echo "python 启动后立即退出，日志最后 15 行：" >&2
		tail -15 "${LOG_FILE}" >&2
		exit 1
	fi
	sleep 0.25
done

echo "15 秒内 http://127.0.0.1:${PORT}/ 没有返回 200，日志最后 15 行：" >&2
tail -15 "${LOG_FILE}" >&2
exit 1
