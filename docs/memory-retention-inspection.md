# Inspect mock memory retention without exporting it

After stopping the viewer and all other processes writing this data directory,
run on Linux:

```sh
live-ai-viewer inspect-memory-retention --data-dir /path/to/private-viewer-data --room-id demo_room
```

The command reads only the fixed, existing `memory.sqlite` in a current-user
private directory on a supported local filesystem. It does not create the
directory, open the normal writing store, or migrate the file. It rejects
symlinks, WAL format (even with no sidecars after a clean close), rollback
journals, busy databases, and unfamiliar table shapes. It does not detect every
running viewer process; turn off writers first and do not replace the directory
or file while the command runs. No network service or credential is involved.

The report gives counts of room-level notes, session-level notes, sessions
with notes, and retained session archives, plus whether this room has an
archive retirement watermark. It reports only the exact requested mock room.
The output includes no note body, room or session ID, timestamp, or watermark
value. The command neither changes retention nor infers configured caps, and
does not clean existing files. File access timestamps may be updated by the
Linux filesystem as with other read-only tools. Windows is not supported by
this diagnostic.
