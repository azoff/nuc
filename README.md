## Getting Started

First time setting up, make sure you have a
mount at `SHARED_MOUNT_PATH` for storing media.

```sh
vim /etc/fstab
echo $SHARED_MOUNT_PATH
```

Install `docker` and `make`, let the `Makefile` do the rest:

```sh
sudo apt install make
make
```

## Deployment

Make a deployment key and add it to github. The following command will only make one, and will check if the key is added after every run.

```sh
make deploy-key
```

Checkout the `production` branch with the deployment key, and then you can add your deployment host as a remote (see `make origin`).

If you'd like to trigger deployments when the server receives refs, you'll need to install the post-update hook on the server:

```sh
make hooks
```

Then, the next time you `git push` some refs to the server, it will run `make sync` on the server.

## VPN

TODO

## iMessage (OpenBubbles relay)

The spare iPhone 7 runs JJTech's Validation Relay (installed via TrollStore)
and acts as the registration provider for OpenBubbles on the Pixel.

- `registration-relay` (Beeper's open-source relay) listens on `:8000`.
  The iPhone connects to it over the LAN. Port 8000 is never forwarded.
- `ob-profile-proxy` ([OpenBubblesProxy](https://github.com/mkitchingh/OpenBubblesProxy),
  built from GitHub, with `openbubbles/proxy.py` mounted over it) sits in front
  of the relay, rewrites the device identity Apple rejects since Oct 2026, and
  only serves codes in `OB_ALLOWED_CODES`. The local patch gives each code its
  own serial and device ID (registry key `<iPhone UDID>|<code>`). nginx publishes it at `https://ob.azof.fr`, a
  Cloudflare CNAME to `nuc.azof.fr` (DNS only) like the other subdomains.

### Setup

1. Add to `.env` on the NUC (generate the secret with `openssl rand -base64 32`):

   ```sh
   OB_RELAY_SECRET=<32-byte base64>
   OB_ALLOWED_CODES=            # fill in at step 4
   ```

2. Push to deploy. Check `docker compose logs -f registration-relay ob-profile-proxy`.
3. On the iPhone, in Validation Relay set Relay to **Custom**:
   `ws://aznuc.local:8000/api/v1/provider` (use the NUC's LAN IP if `.local`
   doesn't resolve). Note the registration code it shows.
4. Put that code in `OB_ALLOWED_CODES` in `.env` and redeploy, so the proxy
   rejects any other code.
5. In OpenBubbles on the Pixel, choose the self-hosted relay, enter
   `https://ob.azof.fr`, then the code.

### Notes

- Back up `$SHARED_MOUNT_PATH/openbubbles/data/registry.json`. Losing it
  means registering again.
- More clients on the same iPhone: registration-relay only routes the one
  code the iPhone registered, so give each extra client its own made-up code
  (same `XXXX-XXXX-XXXX-XXXX` format), add it to `OB_ALLOWED_CODES`, and map it
  in `OB_CODE_ALIASES=<new code>=<iPhone's code>` (comma-separated pairs).
  The proxy forwards it as the iPhone's code but issues it a separate identity.
  Recreate only the proxy: `docker compose up -d --no-deps ob-profile-proxy`.
- `ob-relay-filter` sits between the proxy and the relay. Validation Relay only
  answers `get-version-info` and `get-validation-data`; any other command
  (`sign-data`, `activate`) gets an instant 401 there, as on Beeper's hosted
  relay, so the app falls back instead of timing out and knocking the relay
  iPhone offline.
- Keep the iPhone plugged in, on Wi-Fi, Auto-Lock off, signed out of Apple ID.
- If the self-hosted relay misbehaves, set `UPSTREAM` back to
  `https://registration-relay.beeper.com` and point the iPhone at Beeper's relay.
