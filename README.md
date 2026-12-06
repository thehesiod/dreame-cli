# dreame-cli

CLI and MCP server for Dreame robot vacuums on the DreameHome cloud, built on the protocol package of
[Tasshack/dreame-vacuum](https://github.com/Tasshack/dreame-vacuum) (git submodule, pinned tag). Verified on the
L40 Ultra and L10s Pro Ultra Heat. Adds what the Home Assistant integration lacks: schedule editing (decoded wire
format), room order/floor/rename/split, run-history coverage reports and a settings reverse-engineering loop.

## Install

```bash
git clone --recurse-submodules https://github.com/thehesiod/dreame-cli
cd dreame-cli
uv sync
uv run dreame login --country us   # prompts for DreameHome email + password; only the refresh token is kept (OS keyring)
```

## Use

All CLI output is JSON. Writes preview unless `--apply`. See [skills/dreame/SKILL.md](skills/dreame/SKILL.md) for
every command and the protocol notes.

```bash
uv run dreame devices
uv run dreame status
uv run dreame schedule list --device L40
```

## MCP server

`uv run --project <path> dreame-mcp` serves tools over stdio: reads (status, rooms, schedules, settings, floors,
cleaning order, history report, last_cleaned, raw property reads) plus start_cleaning, pause_cleaning,
stop_cleaning, return_to_dock and clean_rooms, each confirmed by reading the robot's status back. It has no tools
that change settings, schedules or maps.

## License

MIT. The vendored Tasshack package is MIT as well.
