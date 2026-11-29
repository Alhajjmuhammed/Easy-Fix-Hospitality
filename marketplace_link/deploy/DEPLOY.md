# Deploying the EasyFix Marketplace add-on (marketplace_link)

Nothing changes for any restaurant until its owner switches "Sell on EasyFix Marketplace" on
(Admin panel -> EasyFix Marketplace).

1. Pull the branch, activate the venv (`/var/www/restaurant/venv`).
2. No new Python packages (stdlib `urllib` is used for HTTP).
3. `python manage.py migrate` - adds `marketplace_link.0001_initial` and
   `cashier.0002_payment_method_marketplace` (new "EasyFix Marketplace" payment method).
4. `python manage.py collectstatic --noinput` (no new static files, harmless) and restart the
   gunicorn / daphne services as usual.
5. Install the outbox timer (retries webhooks the web app could not send at once):

   ```sh
   sudo cp marketplace_link/deploy/marketplace-outbox.service /etc/systemd/system/
   sudo cp marketplace_link/deploy/marketplace-outbox.timer /etc/systemd/system/
   sudo systemctl daemon-reload
   sudo systemctl enable --now marketplace-outbox.timer
   systemctl list-timers marketplace-outbox.timer
   journalctl -u marketplace-outbox.service -n 20
   ```

   The service needs the same environment as the web app (`.env` in the project directory is
   read by python-decouple). Adjust paths / user if the VPS differs from `deploy.sh`.

Optional settings (defaults are fine in production):

| Setting | Default | Meaning |
|---|---|---|
| `MARKETPLACE_LINK_SITE_URL` | `https://hospitality.easyfixsoft.com` | Base for category image URLs in webhooks |
| `MARKETPLACE_LINK_HTTP_TIMEOUT` | `10` | Seconds per call to the marketplace |
| `MARKETPLACE_LINK_SEND_IMMEDIATELY` | `True` | Send webhooks in a short background thread after each commit |

Linking a restaurant: the owner switches it on and gives EasyFix the values shown on the page
(system `restaurant`, base URL, tenant id, location id). EasyFix creates the link and gives back
the link id, `outbound_api_key` and `inbound_secret`; the owner types them in, saves, and presses
**Test connection**.
