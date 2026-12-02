# zte-sms-mcp

MCP server that sends and reads SMS via ZTE CPEs on the LAN (the `goform` web API,
verified on the MC7010 5G CPE). Session-cookie auth with a salted SHA-256 password.

Set `SMS_MODEM_TYPE` to choose a modem client — currently only `zte` (the goform
API shared by ZTE CPEs such as the MC7010); other modem families can be added by
implementing the same `login` / `send` / `inbox` interface in `get_api()`.

## Tools

- `sms_send(phone, message)` — send an SMS (long messages split into concatenated UCS-2 parts)
- `sms_inbox(limit)` — read-only list of recent messages (from / body / time)

## Docker

Images are built on every push to `main`, on `v*.*.*` tags (GitHub Releases) and
weekly, and published to GHCR:

```sh
docker pull ghcr.io/lazzurs/zte-sms-mcp:latest      # or :v0.1.0, :0.1, :0
```

Run:

```sh
docker run -p 8000:8000 \
  -e SMS_MODEM_BASE=http://192.168.8.1 \
  -e SMS_MODEM_USER=user \
  -e SMS_MODEM_PASS='...' \
  ghcr.io/lazzurs/zte-sms-mcp:latest
```

## Run from source

```sh
docker build -t zte-sms-mcp .
docker run -p 8000:8000 \
  -e SMS_MODEM_BASE=http://192.168.8.1 \
  -e SMS_MODEM_USER=user \
  -e SMS_MODEM_PASS='...' \
  zte-sms-mcp
```

Env: `SMS_MODEM_TYPE` (default `zte`), `SMS_MODEM_BASE`, `SMS_MODEM_USER`,
`SMS_MODEM_PASS`, `SMS_MCP_HOST`, `SMS_MCP_PORT`.

`SMS_MODEM_BASE` may be a **hostname** (e.g. `http://mc7010.lan`) instead of an IP.
On a connection error the client drops its session and re-logins, which re-resolves
DNS — so if the modem's IP changes, the next tool call recovers automatically as
long as the name tracks the new IP (see "Tracking a modem whose IP changes" below).

### Tracking a modem whose IP changes

Point `SMS_MODEM_BASE` at a DNS name and keep that name synced to the modem's
current LAN IP. Example on a MikroTik that gets its WAN address from the modem
via DHCP (the lease's gateway *is* the modem's LAN IP):

```routeros
/ip dns static add name=mc7010.lan type=A address=<current-modem-ip> comment="ZTE MC7010"
/system script add name=sync-modem-dns source={
  :local gw [/ip dhcp-client get [find interface=<modem-facing-iface>] gateway];
  :local cur [/ip dns static get [find name=mc7010.lan] address];
  :if ($gw != "" && $gw != $cur) do={ /ip dns static set [find name=mc7010.lan] address=$gw }
}
/system scheduler add name=sync-modem-dns interval=1m on-event=sync-modem-dns
```

Make sure the Docker host's resolver uses that DNS (so containers resolve
`mc7010.lan`), then set `SMS_MODEM_BASE=http://mc7010.lan`. Belt and braces: also
pin the modem's LAN IP in its own LAN settings so it stops moving in the first
place.

Ringmaster wiring:

```toml
[[mcp_servers]]
name = "sms"
url  = "http://zte-sms-mcp:8000/mcp"
```

Notes (verified against the modem's own web UI):
- the LOGIN goform requires the `username` field — without it the modem drops the
  request (seen as HTTP 502 through a proxy);
- password is `SHA256_UPPER(SHA256_UPPER(password) + LD_salt)` (web UI mode 2);
- inbox listing must use the web UI's exact query
  `cmd=sms_data_total&page=0&data_per_page=500&mem_store=1&tags=10&order_by=order%20by%20id%20desc`
  (GET, `Referer` header, session cookie; `number`/`content` are UTF-16BE hex,
  `tag` 0/1 = received; session check is `cmd=loginfo&multi_data=1` -> `ok`;
  `cmd=logined` does not exist on this firmware);
- every POST goform except LOGIN needs the `AD` token
  (`md5(md5(wa_inner_version+cr_version)+RD)`, see `_ad()`) — without it SEND_SMS
  returns `{"result":"failure"}` and silently does not send; delivery is then
  confirmed via `cmd=sms_cmd_status_info&sms_cmd=4` (`"3"` = sent);
- the web login locks after 5 failed attempts; keep `SMS_MODEM_PASS` in `.env`,
  never commit it.

## License

GPL-3.0 — see [LICENSE](LICENSE).
