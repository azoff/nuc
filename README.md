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
  built straight from GitHub) sits in front of the relay, rewrites the device
  identity Apple rejects since Oct 2026, and only serves codes in
  `OB_ALLOWED_CODES`. nginx publishes it at `https://ob.azof.fr`, a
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
- `ob-relay-filter` sits between the proxy and the relay. Validation Relay only
  answers `get-version-info` and `get-validation-data`; any other command
  (`sign-data`, `activate`) gets an instant 401 there, as on Beeper's hosted
  relay, so the app falls back instead of timing out and knocking the relay
  iPhone offline.
- Keep the iPhone plugged in, on Wi-Fi, Auto-Lock off, signed out of Apple ID.
- If the self-hosted relay misbehaves, set `UPSTREAM` back to
  `https://registration-relay.beeper.com` and point the iPhone at Beeper's relay.

## iMessage server

The NUC is the one registered iMessage device for the Apple ID, signed in
through the relay iPhone above. Clients (the BlueBubbles Android app on the
Pixel, KB, curl) talk to it at `https://bb.azof.fr`, a BlueBubbles-compatible
API (Cloudflare CNAME to `nuc.azof.fr`, DNS only).

- `imessage-engine` (`imessage/engine`) runs the OpenBubbles desktop backend
  headless: the official Linux release, pinned by sha256, plus `Engine.kt`.
  It registers once (phone number + Apple ID handles) through
  `https://ob.azof.fr` with `IMESSAGE_RELAY_CODE`, then only ever restores
  that session. It has no published port.
- `imessage-server` (`imessage/server`, Node) keeps history in SQLite, serves
  the BlueBubbles REST API and socket.io events, runs scheduled messages, and
  pushes events through Firebase when credentials are present.

### Setup

1. Add to `.env` on the NUC (secrets with `openssl rand -base64 33`; the relay
   code is the iPhone's, as in `OB_ALLOWED_CODES`):

   ```sh
   BB_PASSWORD=<the clients' password>
   IMESSAGE_ENGINE_TOKEN=<engine <-> server secret>
   IMESSAGE_RELAY_CODE=<relay code>
   ```

2. Make the data dirs, owned by uid 1000 (both images run as it):
   `mkdir -p $SHARED_MOUNT_PATH/imessage/{engine,server,attachments,firebase}`.
3. Firebase (push to the BlueBubbles app while it is closed): in a Firebase
   project, add an Android app with package `com.bluebubbles.messaging`.
   Put its `google-services.json` and a service account key (Project settings,
   Service accounts, Generate new private key) saved as
   `service-account.json` in `$SHARED_MOUNT_PATH/imessage/firebase/`.
   Without them the server runs socket-only.
4. Deploy, then register the phone number from the Pixel with the phone-setup
   app (below), and finish at `https://bb.azof.fr/setup?guid=<password>`:
   Apple ID, then the 2FA code. That happens once.
5. In the BlueBubbles app: server URL `https://bb.azof.fr`, the password.

### Phone number (`imessage/phone-setup`)

Apple registers a phone number by SMS: the phone texts a `REG-REQ` (carrying
the engine's push token) to Apple's gateway for its carrier, and Apple replies
with a signed `REG-RESP`. T-Mobile sends that reply as a hidden data SMS that no
messaging app shows, so a small Android app on the Pixel does the exchange:

1. Build it (needs penguino's `make android`): `imessage/phone-setup/build.sh`.
2. Install it: `adb install -r imessage/phone-setup/build/phone-setup.apk`
   (USB, or wireless debugging: `adb pair`, then `adb connect`).
3. Open **iMessage Phone Setup**, enter the server URL and password, and tap
   **Register this phone number**. It reads the carrier from the SIM, gets the
   gateway and REG-REQ from the server, sends the text, and posts Apple's reply
   back. The setup page then moves on to the Apple ID.

It needs SMS send/receive and notification permissions. Keep it installed:
the same exchange is how the number gets re-validated.

### Notes

- Never delete `$SHARED_MOUNT_PATH/imessage/engine/session`: it is the device
  registration. Restarts restore it without 2FA. Signing in from scratch
  (stop the engine, move `session` aside) registers a new device.
- Every route needs the password (`?guid=`, `?password=`, `X-BB-Password` or
  a Bearer token), `/api/v1/ping` included. 10 wrong tries in 10 minutes
  block an IP for 15 minutes.
- Attachments are files under `$SHARED_MOUNT_PATH/imessage/attachments`.
- Tests: `docker run --rm -v $PWD/imessage/server:/app -w /app node:22-bookworm-slim sh -c 'npm ci && npm test'`.

### TODO

- Once the iMessage server works end to end, move `imessage/` into its own
  azoff-owned repo that publishes `azoff/imessage-engine` and
  `azoff/imessage-server` images, and have this compose file reference those
  images instead of `build:` dirs.
- The engine doesn't yet notice when Apple wants the phone number validated
  again. When it does, have it ask through the server, and the phone-setup app
  answer by itself (poll or push) instead of needing a tap.
