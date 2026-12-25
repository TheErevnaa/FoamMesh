"""How ``foamMeshToFluent`` is run in WSL (DP-8985).

The converter ends every line with ``std::endl``, which hands each point and
each face to the system by itself. On a Windows disk every one of those is a
call out of WSL: MEASURED at about 85 kB/s, 15 minutes for a million cells.

Here it writes into a named pipe on the Linux side, and ``dd`` puts what comes
out on the Windows disk in blocks of 1 MB. The bytes are the converter's own;
nothing is kept twice. The converter names its file after the case and knows
no other place, so it is given a folder of links to the case.
"""
from __future__ import annotations

import shlex

UTILITY = 'foamMeshToFluent'

# $1 is the name of the case. The folder of the run (``wsl_wrapper``) is used
# when there is one: it is swept when the whole run was killed.
_SCRIPT = r'''
t=$(mktemp -d -p "${OMPI_MCA_btl_vader_backing_directory:-/tmp}" fluent.XXXXXX) || exec UTILITY
trap 'rm -rf "$t"' EXIT
c="$t/case"; p="$c/fluentInterface/case.msh"; out="fluentInterface/$1.msh"
mkdir -p "$c/fluentInterface" && mkfifo "$p" || exec UTILITY
for f in "$PWD"/*; do
  [ "${f##*/}" = fluentInterface ] || ln -s "$f" "$c/" || exit 1
done
mkdir -p fluentInterface || exit 1
dd if="$p" of="$out" bs=1M iflag=fullblock status=none &
d=$!
(cd "$c" && exec UTILITY); rc=$?
exec 3<>"$p"; exec 3>&-
wait "$d"; w=$?
[ "$rc" -ne 0 ] || rc=$w
[ "$rc" -eq 0 ] || rm -f "$out"
exit "$rc"
'''.replace('UTILITY', UTILITY)


def command_line(case_name: str) -> str:
    """The shell command for the case in the current folder.

    A converter that ends before it opens its file leaves ``dd`` waiting; the
    pipe is opened and closed once more for that. A disk that is full ends
    ``dd`` and with it the converter, which looks at no write itself.
    """
    return shlex.join(('bash', '-c', _SCRIPT, UTILITY, case_name))
