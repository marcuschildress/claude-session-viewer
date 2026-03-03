# claude-session-viewer

A lightweight local web viewer for [Claude Code](https://claude.ai/code) CLI session history.

Parses the JSONL session files from `~/.claude/projects/` and serves a dark-themed chat UI at `http://localhost:8765` — no dependencies, no files written to disk.

![screenshot placeholder]

## Features

- Browse all past Claude Code sessions in a sidebar
- Full-text search across sessions
- Expandable tool-use blocks (file reads, shell commands, etc.)
- Live-updates every 5s while Claude is running
- Pure stdlib — no `pip install` needed

## Usage

```bash
python3 claude-viewer.py
```

Opens your browser automatically. Press `Ctrl+C` to stop.

## Requirements

- Python 3.7+
- Linux or macOS
- Claude Code CLI (session files at `~/.claude/projects/**/*.jsonl`)

## Notes

- Read-only — never writes or modifies your session files
- Binds to `localhost` only; not accessible from other machines
- Port 8765 (hardcoded, edit `PORT` at the top to change)
