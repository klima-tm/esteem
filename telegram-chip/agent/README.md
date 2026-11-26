# Esteem Telegram reply worker

`bridge.py` uses the Telegram Chip localhost API and Codex CLI. Copy `config.example.json` to private `config.json`, set your sender/owner IDs and approved contacts, and authenticate Codex separately. Full instructions are in the project README.

Private transcripts, reply jobs and delivery checkpoints live in `state/conversations.sqlite3`. Summaries remain per conversation. Shared instructions are read from AGENT.md. Owner text is passed to the authenticated control broker; customer text has no sending permissions.

Run `python3 -m unittest test_bridge` for fake-client regression checks.

Set `product_videos_enabled` to `true` to enable Dropbox product videos in Telegram. The worker uses Dropbox tags to find candidates and sends one clip after the model checks sampled frames against the customer request. The visual review uses frames throughout the clip. Supported files are H.264 MP4 clips up to 24 MiB and 90 seconds. The worker requires `ffprobe` and `ffmpeg` on its `PATH`.
