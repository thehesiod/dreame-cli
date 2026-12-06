# dreame-cli

CLI and read-only MCP server for Dreame robot vacuums on the DreameHome cloud, built on the protocol package of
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

`uv run --project <path> dreame-mcp` serves read-only tools over stdio (status, rooms, schedules, settings, floors,
cleaning order, history report, raw property reads). It has no tools that move a robot or change anything.

## License

MIT. The vendored Tasshack package is MIT as well.
