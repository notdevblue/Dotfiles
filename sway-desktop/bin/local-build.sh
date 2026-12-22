# Shared by the build-* scripts in this directory (sourced, not executed).
#
# A builder tries the newest stable upstream release first and falls back to the
# last version that built successfully ("known good"). Exit status 0 means a
# fully checked binary was installed. Any other status leaves the previous one.
#
# The builder sets lb_name lb_binary lb_target lb_override, the initial known
# good version (lb_init_release lb_init_commit and, for Sway HDR,
# lb_init_wlr_release lb_init_wlr_commit), then defines
#   lb_resolve                       set new_release new_commit (new_wlr_*)
#   lb_build DIR RELEASE COMMIT WLR_RELEASE WLR_COMMIT   leave DIR/binary
# and calls lb_run with a mktemp template for its work directory.

# Build tools and the Python test modules come from the system packages, not
# from a virtualenv that happens to be first in the caller's PATH.
PATH=/usr/bin:$PATH
export PATH
# Never wait for a password prompt or a stalled transfer in an unattended run.
export GIT_TERMINAL_PROMPT=0 GIT_HTTP_LOW_SPEED_LIMIT=1000 GIT_HTTP_LOW_SPEED_TIME=60

lb_state=$HOME/.local/state/local-builds
lb_work= lb_staged= lb_record_tmp= lb_note=
lb_follow_head=0
lb_init_wlr_release= lb_init_wlr_commit=

lb_say() {
    printf '%s: %s\n' "$lb_name" "$*" >&2
}

lb_add_note() {
    lb_note="${lb_note:+$lb_note; }$*"
}

# Name the current build step, so a failure can be reported by name.
lb_step() {
    printf '%s\n' "$*" > "$lb_dir/step"
    lb_say "$*"
}

lb_cleanup() {
    [ -z "$lb_work" ] || rm -rf -- "$lb_work"
    [ -z "$lb_staged" ] || rm -f -- "$lb_staged"
    [ -z "$lb_record_tmp" ] || rm -f -- "$lb_record_tmp"
}

lb_is_version() {
    printf '%s\n' "$1" | grep -Eq '^v?[0-9]+(\.[0-9]+)*$'
}

# True when version $1 is older than version $2.
lb_older() {
    [ "${1#v}" != "${2#v}" ] &&
        [ "$(printf '%s\n' "${1#v}" "${2#v}" | sort -V | sed -n 1p)" = "${1#v}" ]
}

# Print "release commit" for each stable release tag, oldest first. Release
# candidates, betas and other suffixed tags are not releases.
lb_tags() {
    lb_refs=$(git ls-remote --tags "$1") || return 1
    printf '%s\n' "$lb_refs" | awk '
        { tag = $2; sub("^refs/tags/", "", tag); peeled = sub(/\^\{\}$/, "", tag)
          if (tag !~ /^v?[0-9]+(\.[0-9]+)*$/) next
          if (peeled || !(tag in commit)) commit[tag] = $1 }
        END { for (tag in commit) { key = tag; sub(/^v/, "", key); print key, tag, commit[tag] } }
    ' | sort -V -k1,1 | awk '{ print $2, $3 }'
}

# Fetch exactly COMMIT of URL into the new directory DEST.
lb_fetch() {
    git init -q "$3" &&
        git -C "$3" remote add origin "$1" &&
        git -C "$3" fetch -q --depth 1 origin "$2" &&
        git -C "$3" checkout -q --detach FETCH_HEAD &&
        [ "$(git -C "$3" rev-parse HEAD)" = "$2" ]
}

# True when commit $2 of URL was committed before commit $3.
lb_older_commit() {
    lb_fetch "$1" "$2" "$lb_work/date-a" && lb_fetch "$1" "$3" "$lb_work/date-b" &&
        [ "$(git -C "$lb_work/date-a" show -s --format=%ct HEAD)" -lt \
          "$(git -C "$lb_work/date-b" show -s --format=%ct HEAD)" ]
}

# lb_pick URL GOOD_RELEASE GOOD_COMMIT [MIN BELOW]
# Set pick_release/pick_commit to the newest stable release in [MIN, BELOW). It
# never goes back behind the known good version, and a known good tag that now
# names another commit is not trusted.
lb_pick() {
    pick_release=$2 pick_commit=$3
    lb_list=$(lb_tags "$1") || { lb_add_note "release lookup failed for $1"; return 1; }
    if [ "$#" -gt 3 ]; then
        lb_list=$(printf '%s\n' "$lb_list" | while read -r tag commit; do
            [ -n "$tag" ] || continue
            lb_older "$tag" "$4" || ! lb_older "$tag" "$5" || printf '%s %s\n' "$tag" "$commit"
        done)
    fi
    lb_latest=$(printf '%s\n' "$lb_list" | sed -n '$p')
    if [ -z "$lb_latest" ]; then
        if [ "$lb_follow_head" != 1 ]; then
            lb_add_note "no usable release tag in $1"
            return 1
        fi
        lb_head=$(git ls-remote "$1" HEAD | awk '$2 == "HEAD" { print $1 }')
        [ -n "$lb_head" ] || { lb_add_note "cannot read the default branch of $1"; return 1; }
        pick_release=HEAD pick_commit=$lb_head
        return 0
    fi
    latest_release=${lb_latest% *} latest_commit=${lb_latest#* }
    if lb_is_version "$2"; then
        lb_older "$latest_release" "$2" && return 0
        if [ "$latest_release" = "$2" ] && [ "$latest_commit" != "$3" ]; then
            lb_add_note "tag $2 moved from $3 to $latest_commit"
            return 0
        fi
    elif lb_older_commit "$1" "$latest_commit" "$3"; then
        return 0
    fi
    pick_release=$latest_release pick_commit=$latest_commit
}

# The last successful version, or the builder's initial one without a record.
lb_load_good() {
    good_release=$lb_init_release good_commit=$lb_init_commit
    good_wlr_release=$lb_init_wlr_release good_wlr_commit=$lb_init_wlr_commit
    [ -f "$lb_state/$lb_name.json" ] || return 0
    if lb_values=$(python3 -I - "$lb_state/$lb_name.json" "$lb_init_wlr_commit" <<'PY'
import json, re, sys
record = json.load(open(sys.argv[1]))
values = []
for prefix in [''] + (['wlroots_'] if sys.argv[2] else []):
    release, commit = record[prefix + 'release'], record[prefix + 'commit']
    if not re.fullmatch(r'v?\d+(\.\d+)*|HEAD', release) or not re.fullmatch(r'[0-9a-f]{40,64}', commit):
        sys.exit(1)
    values += [release, commit]
print(*values)
PY
    ); then
        read -r good_release good_commit good_wlr_release good_wlr_commit <<EOF_GOOD
$lb_values
EOF_GOOD
    else
        lb_say "ignoring the unreadable record $lb_state/$lb_name.json"
    fi
}

lb_describe() {
    printf '%s (%.7s)' "$1" "$2"
    [ -z "$3" ] || printf ' with wlroots %s (%.7s)' "$3" "$4"
}

# One run per builder: runs share the record, the target and the build caches.
# The lock stays in the cache so that an output override never touches the state.
lb_lock() {
    mkdir -p "$HOME/.cache/local-builds"
    exec 9> "$HOME/.cache/local-builds/$lb_name.lock"
    flock -n 9 && return 0
    lb_say "waiting for another $lb_name build to finish"
    flock 9
}

# Run one complete build in a subshell that stops at the first failed command.
# Call this as a plain command: inside "if" or "||" the shell ignores set -e.
lb_attempt() {
    lb_dir=$lb_work/$1
    shift
    mkdir "$lb_dir"
    set +e
    (
        set -e
        lb_build "$lb_dir" "$@"
    ) 9>&- # A process left behind by a build must not keep the lock.
    lb_status=$?
    set -e
}

lb_install() {
    if [ -z "$lb_override" ]; then
        # Write the record first: a full disk must fail before the binary moves.
        mkdir -p "$lb_state"
        lb_record_tmp=$(mktemp "$lb_state/.$lb_name.XXXXXX")
        python3 -I - "$lb_record_tmp" "$(sha256sum < "$1" | cut -d ' ' -f 1)" \
            "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$lb_fallback" "$lb_reason" \
            "$built_release" "$built_commit" "$built_wlr_release" "$built_wlr_commit" <<'PY'
import json, sys
path, digest, built_at, fallback, reason, release, commit, wlr_release, wlr_commit = sys.argv[1:]
record = {'release': release, 'commit': commit}
if wlr_commit:
    record.update(wlroots_release=wlr_release, wlroots_commit=wlr_commit)
record.update(binary_sha256=digest, built_at=built_at,
              fallback=fallback == 'true', fallback_reason=reason)
with open(path, 'w') as output:
    json.dump(record, output, indent=2)
    output.write('\n')
PY
    fi
    mkdir -p "$lb_target"
    lb_staged=$(mktemp "$lb_target/.$lb_binary.XXXXXX")
    install -m755 "$1" "$lb_staged"
    mv -f "$lb_staged" "$lb_target/$lb_binary"
    # The checked binary is in place now, so a record failure is only a warning.
    [ -z "$lb_record_tmp" ] || mv -f "$lb_record_tmp" "$lb_state/$lb_name.json" ||
        lb_say "warning: could not update $lb_state/$lb_name.json"
}

lb_run() {
    trap lb_cleanup EXIT
    trap 'exit 130' INT
    trap 'exit 143' HUP TERM
    lb_lock
    mkdir -p "$(dirname -- "$1")"
    lb_work=$(mktemp -d "$1")
    lb_load_good
    lb_fallback=false lb_reason= built_release=
    new_release=$good_release new_commit=$good_commit
    new_wlr_release=$good_wlr_release new_wlr_commit=$good_wlr_commit
    if ! lb_resolve; then
        new_release=$good_release new_commit=$good_commit
        new_wlr_release=$good_wlr_release new_wlr_commit=$good_wlr_commit
        [ -n "$lb_note" ] || lb_note='release lookup failed'
    fi
    if [ -n "$lb_note" ]; then
        lb_fallback=true lb_reason=$lb_note
        lb_say "$lb_note"
    fi
    if [ "$new_commit $new_wlr_commit" != "$good_commit $good_wlr_commit" ]; then
        lb_say "trying $(lb_describe "$new_release" "$new_commit" "$new_wlr_release" "$new_wlr_commit")"
        lb_attempt latest "$new_release" "$new_commit" "$new_wlr_release" "$new_wlr_commit"
        if [ "$lb_status" -eq 0 ]; then
            built_release=$new_release built_commit=$new_commit
            built_wlr_release=$new_wlr_release built_wlr_commit=$new_wlr_commit
        else
            lb_fallback=true
            lb_reason="${lb_reason:+$lb_reason; }$(lb_describe "$new_release" "$new_commit" \
                "$new_wlr_release" "$new_wlr_commit") failed at: $(cat "$lb_dir/step" 2>/dev/null || echo start) (exit $lb_status)"
            lb_say "$lb_reason"
        fi
    fi
    if [ -z "$built_release" ]; then
        lb_say "building the known good $(lb_describe "$good_release" "$good_commit" "$good_wlr_release" "$good_wlr_commit")"
        lb_attempt good "$good_release" "$good_commit" "$good_wlr_release" "$good_wlr_commit"
        if [ "$lb_status" -ne 0 ]; then
            lb_say "failed at: $(cat "$lb_dir/step" 2>/dev/null || echo start) (exit $lb_status); $lb_target/$lb_binary was not changed"
            exit 1
        fi
        built_release=$good_release built_commit=$good_commit
        built_wlr_release=$good_wlr_release built_wlr_commit=$good_wlr_commit
    fi
    lb_install "$lb_dir/binary"
    printf '%s: installed %s at %s (fallback=%s%s)\n' "$lb_name" \
        "$(lb_describe "$built_release" "$built_commit" "$built_wlr_release" "$built_wlr_commit")" \
        "$lb_target/$lb_binary" "$lb_fallback" "${lb_reason:+: $lb_reason}"
}

# First DRM render node driven by NVIDIA. Node numbers change between boots.
lb_nvidia_node() {
    for lb_sys in "${1:-/sys/class/drm}"/renderD*; do
        [ -e "$lb_sys/device/driver" ] || continue
        if [ "$(basename -- "$(readlink -f -- "$lb_sys/device/driver")")" = nvidia ]; then
            printf '/dev/dri/%s\n' "${lb_sys##*/}"
            return 0
        fi
    done
    return 1
}
