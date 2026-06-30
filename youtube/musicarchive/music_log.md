# Music usage log

`select_music.py` records each backing track it stages here so it doesn't
repeat a track until every track in `$MUSIC_DIR` has been used once, then
cycles. Drop your own royalty-free `*.mp3` files (e.g. from the
[YouTube Audio Library](https://studio.youtube.com/audio-library)) into
`$MUSIC_DIR` (default `~/Downloads`). The mp3s themselves are git-ignored;
only this log is tracked.

| Date | Video | Track | Artist | Filename |
|------|-------|-------|--------|----------|
