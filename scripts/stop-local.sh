#!/bin/sh
# Stop this checkout's local multi_app or console: `stop-local.sh run|webui`.
#
# Only processes whose working directory is this checkout are stopped, so a
# second clone's agents (or any other multi_app.py / webui.py) keep running.
# The script takes "run" / "webui" rather than the file name, because its own
# command line would otherwise match the pattern it searches for.
set -u
PATH="/usr/sbin:/sbin:/opt/homebrew/bin:/usr/local/bin:$PATH"

case "${1:-}" in
  run) script=multi_app.py; label=multi_app ;;
  webui) script=webui.py; label=webui ;;
  *) echo "usage: $0 run|webui" >&2; exit 2 ;;
esac

here=$(cd "$(dirname "$0")/.." && pwd -P)

cwd_of() {
  if [ -r "/proc/$1/cwd" ]; then
    readlink "/proc/$1/cwd"
  else
    lsof -a -p "$1" -d cwd -Fn 2>/dev/null | sed -n 's/^n//p'
  fi
}

mine_sysctl_fallback() {
  python3 - "$here" "$script" "$$" <<'PY' 2>/dev/null
import ctypes, os, subprocess, sys

here, script, self_pid = sys.argv[1], sys.argv[2], int(sys.argv[3])
proc = subprocess.run(
    ["lsof", "-a", "-d", "cwd", "-Fpn"],
    capture_output=True,
    text=True,
    check=False,
)
candidates = []
cur_pid = None
for line in proc.stdout.splitlines():
    if line.startswith("p") and line[1:].isdigit():
        cur_pid = int(line[1:])
    elif line.startswith("n") and cur_pid is not None:
        if os.path.realpath(line[1:]) == here and cur_pid != self_pid:
            candidates.append(cur_pid)
        cur_pid = None

if not candidates or sys.platform != "darwin":
    raise SystemExit(0)

libc = ctypes.CDLL("/usr/lib/libc.dylib")
for pid in candidates:
    mib = (ctypes.c_int * 3)(1, 49, pid)  # CTL_KERN, KERN_PROCARGS2
    size = ctypes.c_size_t(0)
    if libc.sysctl(mib, 3, None, ctypes.byref(size), None, 0) != 0 or size.value < 4:
        continue
    buf = ctypes.create_string_buffer(size.value)
    if libc.sysctl(mib, 3, buf, ctypes.byref(size), None, 0) != 0:
        continue
    raw = buf.raw[: size.value]
    argc = int.from_bytes(raw[:4], "little")
    # KERN_PROCARGS2 layout: int argc, exec_path\0, padding \0s, argv[0]\0..argv[argc-1]\0
    rest = raw[4:]
    first_nul = rest.find(b"\x00")
    if first_nul < 0:
        continue
    pos = first_nul
    while pos < len(rest) and rest[pos] == 0:
        pos += 1
    args = []
    for chunk in rest[pos:].split(b"\x00"):
        if len(args) >= argc:
            break
        args.append(chunk.decode("utf-8", "replace"))
    cmdline = " ".join(args)
    if cmdline.endswith(script) or cmdline.endswith("/" + script):
        print(pid)
PY
}

mine() {
  pgrep_out=$(pgrep -f "${script%.py}\\.py\$" 2>/dev/null)
  pgrep_rc=$?
  if [ "$pgrep_rc" -gt 1 ]; then
    mine_sysctl_fallback
    return
  fi
  for pid in $pgrep_out; do
    [ "$pid" = "$$" ] && continue
    [ "$(cwd_of "$pid")" = "$here" ] && echo "$pid"
  done
}

pids=$(mine)
if [ -z "$pids" ]; then
  echo "$label was not running"
  exit 0
fi
# SIGTERM: multi_app cancels running turns and reaps their codex / claude
# children before it exits; the console shuts down gracefully.
kill $pids 2>/dev/null
i=0
while [ $i -lt 20 ] && [ -n "$(mine)" ]; do
  sleep 0.5
  i=$((i + 1))
done
if [ -n "$(mine)" ]; then
  echo "$label is still shutting down (pid $(mine | tr '\n' ' '))"
else
  echo "stopped $label"
fi
