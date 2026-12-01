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
weekly, and published to both registries:

```sh
docker pull ghcr.io/lazzurs/zte-sms-mcp:latest      # or :v0.1.0, :0.1, :0
docker pull docker.io/lazzurs/zte-sms-mcp:latest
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
- every POST goform except LOGIN needs the `AD` token
  (`md5(md5(wa_inner_version+cr_version)+RD)`, see `_ad()`) — without it SEND_SMS
  returns `{"result":"failure"}` and silently does not send; delivery is then
  confirmed via `cmd=sms_cmd_status_info&sms_cmd=4` (`"3"` = sent);
- the web login locks after 5 failed attempts; keep `SMS_MODEM_PASS` in `.env`,
  never commit it.

## License

GPL-3.0 — see [LICENSE](LICENSE).
