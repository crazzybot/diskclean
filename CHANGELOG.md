# Changelog

## 0.1.0 — unreleased

First public version.

- Scan (default) and `--clean` modes, with `--yes`, `--only`, `--older-than` and `-v`.
- Cleaners for npm, Yarn, pnpm, uv, pip, Homebrew, conda, Gradle, Maven, Go, Coursier,
  puppeteer, cpptools, VS Code updates, Xcode DerivedData, iOS DeviceSupport, simulators,
  Docker, Android, project build folders, temp files and logs, Ollama, Claude desktop VM
  and Time Machine local snapshots.
- `review` cleaners print what you lose and what to check before they ask.
- `--hold` moves deleted files to `~/.diskclean/hold/` instead of deleting them;
  `--held` lists them and `--purge-held` deletes them.
- Each run is logged to `~/.diskclean.log`.
