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
# Publication is always an exclusive hard link (`ln -PT`), which never
# replaces anything; where hard links are unsupported nothing is seeded or
# refreshed. A refresh renames the old file aside and verifies what it
# actually moved, so a file saved, created or swapped in meanwhile is restored
# or kept. The aside copy is deleted only once the new guidance is published
# and the copy is still unedited; otherwise it stays beside the destination as
# DESTINATION.previous.XXXXXX. This recovers edits made through an editor's
# open file up to that final check; a write landing between that check and the
# unlink can still be lost, since closing that window needs cooperative locking.

guidance=/opt/AGENTS.md
previous=/opt/neurodesktop/agents_previous_seeds.sha256
destination=${1:?usage: seed_agents_guidance.sh DESTINATION}

is_previous_seed() {
    # Symlinks and special files are deliberate user choices.
    [ -f "$1" ] && [ ! -L "$1" ] || return 1
    digest=$(sha256sum < "$1" 2>/dev/null) || return 1
    grep -qxF "${digest%% *}" "$previous" 2>/dev/null
}

# Move $1 to $2 only if nothing exists at $2; -T never descends into a
# directory found there.
publish() {
    ln -PT "$1" "$2" 2>/dev/null && rm -f "$1"
}

[ -r "$guidance" ] || exit 0
if [ -e "$destination" ] || [ -L "$destination" ]; then
    is_previous_seed "$destination" || exit 0
    refresh=1
else
    refresh=
fi

temporary=$(mktemp "${destination}.XXXXXX" 2>/dev/null) || exit 0
if ! cp "$guidance" "$temporary" 2>/dev/null || ! chmod 0644 "$temporary" 2>/dev/null ||
    ! ln -PT "$temporary" "$temporary.link" 2>/dev/null; then
    # Unwritable, or no hard links: nothing can be published exclusively.
    # A pre-existing .link path is not ours, so leave it alone.
    rm -f "$temporary"
    exit 0
fi
rm -f "$temporary.link"

if [ -z "$refresh" ]; then
    publish "$temporary" "$destination" || rm -f "$temporary"
    exit 0
fi

aside=$(mktemp "${destination}.previous.XXXXXX" 2>/dev/null) || {
    rm -f "$temporary"
    exit 0
}
if ! mv -f "$destination" "$aside" 2>/dev/null; then
    rm -f "$temporary" "$aside"
    exit 0
fi
if ! is_previous_seed "$aside"; then
    # Changed after the first look: put the user's file back. If something
    # new took its place, the aside copy stays for recovery.
    publish "$aside" "$destination" || true
    rm -f "$temporary"
    exit 0
fi

if publish "$temporary" "$destination" || [ -e "$destination" ] || [ -L "$destination" ]; then
    # Published, or someone else's file now stands there. Drop the old seed
    # only while it is still unedited.
    if is_previous_seed "$aside"; then
        rm -f "$aside"
    fi
else
    # Publication failed with nothing in place: put the old seed back.
    publish "$aside" "$destination" || true
fi
rm -f "$temporary"
exit 0
