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

ProtonVPN and Tailscale must not be connected at the same time on this Mac:
with both on, outbound connections time out (verified 2027-01-02). Before
running the pipeline, also make sure Tailscale is disconnected:

```bash
scutil --nc list | grep -i tailscale
# should show: * (Disconnected) ... "Tailscale"
```

If ProtonVPN is connected and Tailscale is also connected, ask the user to turn
Tailscale off before running.

Local-only commands that never talk to Soulseek (`status`, `import-csv`,
`sync-artwork`, `fetch-lyrics`, `tidy-library`, `backfill-artwork`,
`fix-artwork`) do not require the VPN.
