#!/bin/sh
# Run a Reliable C/C++ hook with the first working Python 3.10+ interpreter.
#
# Hosts start hooks through a shell, and a bare "python3" is not portable: on
# Windows it is usually missing or the Microsoft Store placeholder, which exits
# 9009 and turns every turn into a failed-hook notice. Each candidate is probed
# before use, so a placeholder or an old interpreter is skipped, not executed.
#
# Order: $RELIABLE_CC_INTERPRETER, python3, python, "py -3", then a
# uv-managed interpreter. When none works the hook fails open: SessionStart
# reports the problem once, Stop stays silent.
#
# Only shell builtins are used here, so the launcher works under a minimal PATH
# and under Git Bash on Windows. Keep this file LF-only (see .gitattributes).

hook=$1
case $hook in
    session_start|stop_quality_gate) ;;
    *)
        echo "reliable-cc: unknown hook '$hook'" >&2
        exit 0
        ;;
esac

[ "${RELIABLE_CC_MODE-}" = auto ] || exit 0

hooks_dir=${0%[/\\]*}
[ "$hooks_dir" = "$0" ] && hooks_dir=.
script=$hooks_dir/$hook.py
probe='import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)'

works() {
    "$@" -c "$probe" </dev/null >/dev/null 2>&1
}

if [ -n "${RELIABLE_CC_INTERPRETER:-}" ] && works "$RELIABLE_CC_INTERPRETER"; then
    exec "$RELIABLE_CC_INTERPRETER" "$script"
fi
for name in python3 python; do
    if command -v "$name" >/dev/null 2>&1 && works "$name"; then
        exec "$name" "$script"
    fi
done
if command -v py >/dev/null 2>&1 && works py -3; then
    exec py -3 "$script"
fi
if command -v uv >/dev/null 2>&1; then
    found=$(uv python find '>=3.10' 2>/dev/null </dev/null)
    if [ -n "$found" ] && works "$found"; then
        exec "$found" "$script"
    fi
fi

if [ "$hook" = session_start ]; then
    printf '%s\n' '{"systemMessage": "reliable-cc hooks are inactive: no Python 3.10+ interpreter was found (tried python3, python, py -3, and uv). Install Python 3.10 or newer, or set RELIABLE_CC_INTERPRETER to its path, then start a new session."}'
fi
exit 0
