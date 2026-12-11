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
and is the registration provider for `imessage-engine`.

- `registration-relay` (Beeper's open-source relay) listens on `:8000`.
  The iPhone connects to it over the LAN. Port 8000 is never forwarded.
- `relay-proxy` (`ghcr.io/azoff/imessage-relay-proxy`, from imessage-server's
  `relay-proxy/`) sits in front of the relay, rewrites the device
  identity Apple rejects since Oct 2026, and only serves codes in
  `OB_ALLOWED_CODES`. Validation Relay only answers `get-version-info` and
  `get-validation-data`; any other command (`sign-data`, `activate`) gets an
  instant 401 from the proxy, as on Beeper's hosted relay, instead of timing
  out and knocking the relay iPhone offline. It's only on the compose
  network: since 2026-12-10 nothing outside the NUC uses it (`ob.azof.fr`
  is retired).

### Setup

1. Add to `.env` on the NUC (generate the secret with `openssl rand -base64 32`):

   ```sh
   OB_RELAY_SECRET=<32-byte base64>
   OB_ALLOWED_CODES=            # fill in at step 4
   ```

2. Push to deploy. Check `docker compose logs -f registration-relay relay-proxy`.
3. On the iPhone, in Validation Relay set Relay to **Custom**:
   `ws://aznuc.local:8000/api/v1/provider` (use the NUC's LAN IP if `.local`
   doesn't resolve). Note the registration code it shows.
4. Put that code in `OB_ALLOWED_CODES` in `.env` and redeploy, so the proxy
   rejects any other code.
5. The engine signs in through `http://relay-proxy:8080` (below).

### Notes

- Back up `$SHARED_MOUNT_PATH/openbubbles/data/registry.json` (a copy from
  2026-12-10 is in `~/backups` on the NUC). Losing it means registering again.
  It's owned by uid 1000, relay-proxy's user.
- Keep the iPhone plugged in, on Wi-Fi, Auto-Lock off, signed out of Apple ID.
- If the self-hosted relay misbehaves, set relay-proxy's `UPSTREAM` to
  `https://registration-relay.beeper.com` and point the iPhone at Beeper's relay.
- The engine's registration keeps the relay URL it uses (`host` in
  `$SHARED_MOUNT_PATH/imessage/engine/session/hw_info.plist`, now
  `http://relay-proxy:8080`); `RELAY_HOST` only matters at sign-in. A backup
  of that file from before the 2026-12-10 move (when it was
  `https://ob.azof.fr`) is `$SHARED_MOUNT_PATH/imessage/engine/hw_info.plist.bak-20261210`.

## iMessage server

The NUC is the one registered iMessage device for the Apple ID, signed in
through the relay iPhone above. Clients (the BlueBubbles Android app on the
Pixel, KB, curl) use `https://bb.azof.fr` (Cloudflare CNAME to `nuc.azof.fr`,
DNS only). The code lives in
[azoff/imessage-server](https://github.com/azoff/imessage-server); its README
and `docs/api.md` cover how it works and the API.

- `imessage-server`: `ghcr.io/azoff/imessage-server:<version>`, published by
  that repo's CI.
- `imessage-engine`: built on the NUC from the same tag
  (`build: https://github.com/azoff/imessage-server.git#v<version>:engine`),
  because a published image would redistribute OpenBubbles' binaries. It
  reaches `relay-proxy` over the compose network.

### Setup (done 2026-12-09)

1. `.env` on the NUC: `BB_PASSWORD` (the clients' password),
   `IMESSAGE_ENGINE_TOKEN`, and `IMESSAGE_RELAY_CODE` (the iPhone's code, as in
   `OB_ALLOWED_CODES`). Compose refuses to start without all three.
2. Data dirs owned by uid 1000 under `$SHARED_MOUNT_PATH/imessage/`: `engine`,
   `server`, `attachments`, `firebase`.
3. Firebase project `imessage-server-5bb8b`: `google-services.json` and
   `service-account.json` in `$SHARED_MOUNT_PATH/imessage/firebase/`.
4. Phone number registered with the repo's phone-setup app (needs penguino's
   `make android` to build), then Apple ID and 2FA at
   `https://bb.azof.fr/setup?guid=<password>`.

### Upgrading

Bump both versions in `docker-compose.yml` to the new tag, then on the NUC:
`docker compose pull imessage-server && docker compose build imessage-engine
&& docker compose up -d --no-deps imessage-engine imessage-server`, then
`docker compose exec nginx nginx -s reload`: https-portal resolves upstreams
once, so a recreated imessage-server gets 502s until nginx reloads.

### Notes

- Never delete `$SHARED_MOUNT_PATH/imessage/engine/session`: it is the device
  registration. Restarts restore it without 2FA.
- The engine and the Pixel's OpenBubbles can't both be signed in: one relay
  iPhone backs one registered device.


## Photos (Immich + iCloud)

Your iCloud Photos library in the Immich apps, from
[azoff/icloud-photos-bridge](https://github.com/azoff/icloud-photos-bridge).
[icloud-photos-sync](https://github.com/steilerDev/icloud-photos-sync) mirrors
the whole library into `${PHOTOS_PATH}/icloud-library/library`; Immich
(`immich-*`) reads its `_All-Photos` folder as a read-only external library.
(icloudpd was replaced on 2026-12-11: Apple refuses its sign-in with a 503.)

- `.env`: `PHOTOS_PATH` (internal disk for now, not the Plex drive) and
  `IMMICH_DB_PASSWORD`.
- `${PHOTOS_PATH}/icloud-library` is a 40 GB ext4 image mounted from
  `/etc/fstab` (`icloud-library.img`, `loop,nofail`). The library is ~227 GB, so
  the full sync fills it and stops, by design, until the new drive replaces it:
  mount the drive (or a bigger image) at that path, copy `library/` across, and
  restart `icloud-photos-sync`.
- The Apple ID and password are files in `${PHOTOS_PATH}/state/icloud-photos-sync`
  (`user`, `password`, mode 600). The trust token lives in
  `library/.icloud-photos-sync` and lasts ~30 days; when it runs out, MFA again
  in the web UI: `ssh -L 8090:127.0.0.1:8090 azoff@nuc.azof.fr`, then
  http://localhost:8090 (also shows sync status and starts a sync by hand).
- Syncs every 6 hours (`SCHEDULE`).
- Immich admin without the proxy: `ssh -L 2283:127.0.0.1:2283 …`, then
  http://localhost:2283.
