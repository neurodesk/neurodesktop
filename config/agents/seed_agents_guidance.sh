#!/bin/sh
# Seed a workspace copy of the image's agent guidance, or refresh one that is
# still an unedited copy of an earlier image revision.
#
# Usage: seed_agents_guidance.sh DESTINATION
#
# A destination whose SHA-256 is not listed in the previous-revisions file is
# a project edit (or unrelated content) and is never touched. Seeding is
# fail-open: an unwritable workspace or a missing image file must never stop
# the agent that calls this from starting.
#
# Nothing is ever replaced on the strength of an earlier look: a refresh first
# renames the destination aside, verifies what it actually moved, and only
# then publishes the new copy with an exclusive link, so a file the user saved
# or created meanwhile is restored or kept instead of being overwritten.

guidance=/opt/AGENTS.md
previous=/opt/neurodesktop/agents_previous_seeds.sha256
destination=${1:?usage: seed_agents_guidance.sh DESTINATION}

is_previous_seed() {
    # Symlinks and special files are deliberate user choices.
    [ -f "$1" ] && [ ! -L "$1" ] || return 1
    digest=$(sha256sum < "$1" 2>/dev/null) || return 1
    grep -qxF "${digest%% *}" "$previous" 2>/dev/null
}

# Move $1 to $2 only if $2 does not exist. A hard link is the exclusive,
# atomic publish; a filesystem without links falls back to a checked rename.
publish() {
    if ln -P "$1" "$2" 2>/dev/null; then
        rm -f "$1"
        return 0
    fi
    [ -e "$2" ] || [ -L "$2" ] || mv "$1" "$2" 2>/dev/null
}

[ -r "$guidance" ] || exit 0
if [ -e "$destination" ] || [ -L "$destination" ]; then
    is_previous_seed "$destination" || exit 0
    refresh=1
else
    refresh=
fi

temporary=$(mktemp "${destination}.XXXXXX" 2>/dev/null) || exit 0
if ! cp "$guidance" "$temporary" 2>/dev/null || ! chmod 0644 "$temporary" 2>/dev/null; then
    rm -f "$temporary"
    exit 0
fi

if [ -n "$refresh" ]; then
    aside=$(mktemp "${destination}.previous.XXXXXX" 2>/dev/null) || {
        rm -f "$temporary"
        exit 0
    }
    if ! mv -f "$destination" "$aside" 2>/dev/null; then
        rm -f "$temporary" "$aside"
        exit 0
    fi
    if ! is_previous_seed "$aside"; then
        # Changed after the first look: put the user's file back untouched.
        # If something new took its place, keep both rather than lose either.
        publish "$aside" "$destination" || true
        rm -f "$temporary"
        exit 0
    fi
    rm -f "$aside"
fi

# Someone may have created the destination meanwhile; theirs wins.
publish "$temporary" "$destination" || true
rm -f "$temporary" 2>/dev/null
exit 0
