# Product search without the app: talking to the API the way the Android app does

Written 2026-10-29. Status: **proof of concept works**, reliability not yet established.
Code: `vons/direct.py`. The emulator route (`vons search`) is unchanged and still the default.

## Result

A plain Python script on a second machine, with no app and no emulator involved, searched
"fage 2% greek yogurt" and got the real results (18 products, ids and prices). It then put
**FAGE Total 2% Milkfat Plain Greek Yogurt, 32 oz, $7.49 (id 960050144), qty 1** in the cart
through the existing cart API.

```bash
venv/bin/python -m vons.direct fage 2% greek yogurt            # list results
venv/bin/python -m vons.direct fage 2% greek yogurt --add 1    # result 1 into the cart, qty 1
```

## How it was found

1. **Rooted the emulator temporarily.** The "Vons Emulator" VM is a Play Store image (user build,
   no `su`), but the shell can still run `setprop persist.sys.root_access 3`. After that,
   `adb root` works. That property was set back to 0 afterwards, and adbd runs as shell again.
2. **Trusted mitmproxy's CA.** Its CA cert went into `/system/etc/security/cacerts/` as
   `c8750f0d.0`. The cert ended up on the real (remountable) system partition rather than only
   in a tmpfs overlay. It has been removed again; the store is back to 129 certs.
3. **Proxied the VM.** `settings put global http_proxy 10.0.3.2:8099`, where 10.0.3.2 is the
   host as seen from a Genymotion VM. Port 8080 is taken on the host. The proxy has been
   cleared since (`http_proxy :0`).
4. **Ran one app search** and read the flows. **The app does not pin certificates**, so its
   traffic decrypts cleanly.

Gotcha found on the way: after a cold start, the app showed a "1 of 3" coach-mark tour popup.
It eats every tap and **does not appear in `uiautomator dump`**, so `vons search` failed with
"search field did not open". Tapping its X (about 430,295 on the 540x4000 screen) cleared it.
If `vons search` ever fails like that again, look for a popup window
(`dumpsys window windows | grep Pop-Up`).

## What the app sends

The app calls **the same endpoint that hangs for scripts**:
`GET https://www.vons.com/abs/pub/xapi/pgmsearch/v1/search/products?...`. The differences:

| | web client (hangs) | Android app (works) |
|---|---|---|
| protocol | HTTP/1.1 (`requests`) | **HTTP/2** (OkHttp) |
| apim key | `5e790236…` (web) | `a3a9feaeeaef49f0bf5c191f95c74093` (app) |
| user-agent | Chrome | `okhttp/4.12.0` |
| other headers | — | `swy_api_key`, `x-swy_api_key`, `x-swy_banner`, `swy_timestamp`, `platform: android`, `appversion: 2026.38.0`, `x-sid`, `enablenewflexuma`, `accept-encoding: gzip` |
| bot token | — | `x-d-token` (Imperva mobile SDK token) |
| login | — | `x-access-token` (Okta JWT, ~45 min) |
| query | ~12 params | ~32 params (`dvid=app`, `search-uid`, `visitorId`, `pgm`, `variant`, …) |

`direct.py` replays the app's full header set and query string, refreshing the timestamps, with
**neither token**. The `swy_api_key` values are the app's public keys; the visitor and user ids come
from `config.yaml` (`app_user_id`, `app_visitor_id`, `app_uuid`, `app_sid`; random per run if unset).

## What matters, as far as tested

- **HTTP/2 is required.** HTTP/1.1 hung every time, including the app's exact headers with a fresh
  `x-d-token`, and including moments when HTTP/2 worked seconds before and after.
- **Neither token is required.** The full app header set without `x-d-token` and `x-access-token`
  returned 200 many times, including with no app activity for 15 minutes (below).
- **Trimming the headers is unreliable.** Removing single headers one at a time all still worked.
  But the three-header minimum (key + okhttp UA + `accept-encoding: gzip`) passed in one burst and
  then hung for 8+ minutes straight (15:09–15:17). At 15:20 the full set passed and the minimum
  hung side by side. Dropping `user-agent` or `accept-encoding` hung even when other requests
  worked. So `direct.py` keeps every header the app sends.
- **The web key or a Chrome UA, even over HTTP/2, hung.** These were only tested during a bad
  stretch, so that result is weak.
- **Not the app "warming" the IP.** That was a hypothesis, because successes clustered after app
  searches. The final test argues against it. The app was force-stopped (last app search 15:18),
  then `direct.search` ran once every 2 minutes with the full header set:

  | time | result |
  |---|---|
  | 15:21 → 15:33 (7 probes) | 200, 18 results, every time |

  The probe was stopped at that point.

## Open questions and caveats

- **Seven probes over 12 minutes, one IP, one afternoon.** The bot wall has flapped before
  ("sometimes everything works from home"). Re-test after the app has been idle for a day, and
  with other queries.
- **Why the trimmed headers failed** is not understood. It may be an Imperva header-fingerprint
  rule, or the flapping happened to line up with the tests.
- **Things that can rotate**: the app's apim key, `appversion`, `swy_api_key`, `variant`
  (A/B flags). If `direct.py` starts returning 401 or hanging, capture a fresh app search
  (steps above) and copy the new values.
- `direct.search()` retries up to 6 times, 30 s apart, then raises `SearchBlocked`. It is not
  wired into `vons search`. If it holds up, it could become the default, with the emulator as
  the fallback.
- Imperva's `x-d-token` is the obvious next lever if the token-free request stops working.
  Captured tokens did not help once they were about 20 minutes old.
