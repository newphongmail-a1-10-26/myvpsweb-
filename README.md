# Bot Panel — host Telegram bots on your VPS

## Install (Ubuntu/Debian)
1. Upload this folder to the VPS and unzip it.
2. `cd botpanel && sudo bash install.sh` — it asks for a panel password and (optionally) your domain, then sets up nginx + free HTTPS.
3. Open your domain (or `http://VPS_IP:8000` if you skipped the domain).

## Webhook mode
- Every bot gets its own public HTTPS link, shown on its card: `https://your-domain/b/<bot-id>`
- The panel passes it to the bot as `RAILWAY_URL`, `PUBLIC_URL` and `WEBHOOK_BASE_URL`.
- SMS forwarders can post to `https://your-domain/b/<bot-id>/sms`.
- Do NOT set `USE_POLLING` in a bot's environment variables.
- Use **Check webhook** on a bot's card to see what Telegram reports.
- Requires `PUBLIC_BASE_URL=https://your-domain` in the panel's `.env` (install.sh adds it).

## Updating an existing install
Replace `app.py`, `templates/` and `install.sh`; keep `data/` and `.env`. Add `PUBLIC_BASE_URL=https://your-domain` to `.env`, point nginx `proxy_pass` to `127.0.0.1:8000`, then `sudo systemctl restart botpanel`.

## Useful commands
- Status: `systemctl status botpanel`
- Logs: `journalctl -u botpanel -f`
- Restart: `sudo systemctl restart botpanel`

## Security
Logging in to this panel means running code on your VPS. Use a strong password and keep it behind HTTPS.
