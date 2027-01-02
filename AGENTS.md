# Project instructions for AI agents

## Music pipeline runs require the VPN

**NEVER run the music pipeline while ProtonVPN is disconnected.**
Before running `pipeline`, `fetch`, `retry`, or any Soulseek search/enqueue
through slskd, verify that ProtonVPN is connected:

```bash
scutil --nc list | grep -i protonvpn
# must show: * (Connected) ... "ProtonVPN"
```

If ProtonVPN is not connected, do not start the run - ask the user to turn the
VPN on first. (The kill switch must stay enabled; the pipeline has only ever
been run with the VPN on and kill switch enabled.)

Local-only commands that never talk to Soulseek (`status`, `import-csv`,
`sync-artwork`, `fetch-lyrics`, `tidy-library`, `backfill-artwork`,
`fix-artwork`) do not require the VPN.
