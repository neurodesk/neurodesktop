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

guidance=/opt/AGENTS.md
previous=/opt/neurodesktop/agents_previous_seeds.sha256
destination=${1:?usage: seed_agents_guidance.sh DESTINATION}

[ -r "$guidance" ] || exit 0
if [ -e "$destination" ] || [ -L "$destination" ]; then
    # Symlinks and special files are deliberate user choices.
    { [ -f "$destination" ] && [ ! -L "$destination" ]; } || exit 0
    digest=$(sha256sum < "$destination" 2>/dev/null) || exit 0
    grep -qxF "${digest%% *}" "$previous" 2>/dev/null || exit 0
fi

temporary=$(mktemp "${destination}.XXXXXX" 2>/dev/null) || exit 0
if cp "$guidance" "$temporary" 2>/dev/null && chmod 0644 "$temporary" 2>/dev/null &&
    mv -f "$temporary" "$destination" 2>/dev/null; then
    exit 0
fi
rm -f "$temporary" 2>/dev/null
exit 0
