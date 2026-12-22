#!/bin/sh
# Runs inside the greeter Sway. regreet exits after a successful login, and
# this Sway then exits so greetd can start the user session on the same VT.
i=0
while [ "$i" -lt 50 ]; do
    /usr/bin/swaymsg -t get_outputs >/dev/null 2>&1 && break
    i=$((i + 1))
    sleep 0.05
done

outputs=$(/usr/bin/swaymsg -t get_outputs -r 2>/dev/null || true)
if printf '%s' "$outputs" | grep -q '"name": *"DP-5"'; then
    /usr/bin/swaymsg 'output "DP-6" disable' >/dev/null 2>&1 || true
    /usr/bin/swaymsg 'focus output "DP-5"' >/dev/null 2>&1 || true
else
    /usr/bin/swaymsg 'output "DP-6" enable' >/dev/null 2>&1 || true
fi

# A system update can leave the local ReGreet build unable to load. The packaged
# one reads the same /etc/greetd files, so the login screen still comes up.
custom=/usr/local/lib/regreet-yuru/regreet
stock=/usr/bin/regreet

note() {
    printf 'greeter: %s\n' "$1" >&2
    logger -t regreet-greeter -- "$1" >/dev/null 2>&1 || :
}

# Same check as start-sway: missing libraries or symbol versions, and files that
# ldd refuses (empty or truncated) while it works on a system binary.
problem=
if [ ! -x "$custom" ]; then
    problem="$custom is missing"
elif [ -x /usr/bin/ldd ]; then
    if report=$(/usr/bin/ldd "$custom" 2>&1); then loads=1; else loads=0; fi
    problem=$(printf '%s\n' "$report" | /usr/bin/grep -m 1 'not found' | /usr/bin/tr -d '\t')
    if [ -n "$problem" ]; then
        problem="$custom: $problem"
    elif [ "$loads" = 0 ] && [ "$(/usr/bin/head -c 2 "$custom" 2>/dev/null)" != '#!' ] &&
        /usr/bin/ldd /usr/bin/setpriv >/dev/null 2>&1; then
        problem="$custom is not a loadable executable"
    fi
fi

if [ -n "$problem" ]; then
    note "using $stock because $problem"
    "$stock"
    status=$?
else
    "$custom"
    status=$?
    # 127 is the dynamic loader giving up. Other failures and a finished login
    # must not bring up a second greeter.
    if [ "$status" = 127 ]; then
        note "using $stock because $custom failed to load (exit 127)"
        "$stock"
        status=$?
    fi
fi
/usr/bin/swaymsg exit >/dev/null 2>&1 || true
exit "$status"
