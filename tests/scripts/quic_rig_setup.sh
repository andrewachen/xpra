#!/bin/sh
# Recreate the aioquic-1.9.3 scratch rig: venv with system site-packages (for gi),
# xpra master-achen tree on the import path, isolated display/ports.
#
# The worktree MUST win over the system-installed xpra: a .pth file in the
# venv's site-packages puts the absolute worktree path on sys.path (ahead of
# the system dist-packages), so "$R/venv/bin/python" resolves the worktree
# xpra even with no environment sourcing. rig-env.sh additionally exports WT
# and R for scripts that reference them:
#
#   . /tmp/quic-rig/rig-env.sh
#   "$R/venv/bin/python" "$WT/xpra/scripts/main.py" start ...
#
# The worktree must have its Cython extensions built in-place
# (`python3 setup.py build_ext --inplace`), since the worktree shadows the
# system xpra entirely - mixed system/worktree imports would be worse.
#
# Usage: tests/scripts/quic_rig_setup.sh [worktree-path]
set -e
WT="$(cd "${1:?worktree path required}" && pwd)"
R=/tmp/quic-rig; rm -rf "$R"; mkdir -p "$R"
/usr/bin/python3 -m venv --system-site-packages "$R/venv"
"$R/venv/bin/pip" install -q "aioquic==1.9.3" "cryptography>=48"
SITE="$("$R/venv/bin/python" -c "import sysconfig; print(sysconfig.get_paths()['purelib'])")"
printf '%s\n' "$WT" > "$SITE/xpra-worktree.pth"
{
    echo "export WT='$WT'"
    echo "export R='$R'"
} > "$R/rig-env.sh"
echo "rig ready: $R (worktree $WT on the venv import path via xpra-worktree.pth)"
