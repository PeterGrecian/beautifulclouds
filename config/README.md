# Config notes

All runtime configuration is via environment variables — see
[`../.env.example`](../.env.example) for the full list, and the `*.service`
units in `capture/` and `processing/` for how they're set in production.

## tmpfs capture buffer

The capture daemon writes frames into a small tmpfs so the hot path never
waits on disk. Add to `/etc/fstab` on the capture host:

```
tmpfs  /var/lib/skycam-buffer  tmpfs  size=128M,uid=<user>,gid=<group>,mode=0755  0  0
```

128 MB is plenty: the uploader drains it every few seconds, and a frame is
~150 KB, so the buffer only ever holds a handful.

## Frames directory

The uploader's `SKYCAM_DEST_DIR` and the processor's `SKYCAM_INCOMING_DIR`
must point at the same place:

- **Separate hosts:** NFS-export `~/skycam-frames` from the processing host
  and mount it on the capture host. Direct write (no SCP) keeps capture
  cadence smooth.
- **Same host:** point both at a local `~/skycam-frames`.

## AWS credentials

`boto3` uses the standard credential chain — `~/.aws/credentials`, an instance
role, or `AWS_*` env vars. This repo never stores keys.
