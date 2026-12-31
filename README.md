# vonsapi

Unofficial client for vons.com (Albertsons) for one account (`account_email` in config.yaml, e.g. you@example.com): read past
purchases, fill the cart, search products. Checkout (`vons checkout`) is a dry run by default:
it shows the slot, fees, tip and total it would use. It places an order only with `--place` and a
typed confirmation. Otherwise you place the order yourself in the app or on the site, where the
cart shows up as normal.

## Setup

This is an unofficial client of vons.com. It can break whenever the site changes, and using it may
violate Vons' terms of service. Use it on your own account at your own risk.

```bash
git clone https://github.com/dmlerner/vonsapi.git && cd vonsapi
python3 -m venv venv && venv/bin/pip install -e '.[mealprep,dev]'   # or `-e .` for the vons client only
mkdir -p ~/.config/vons
cp config.example.yaml   ~/.config/vons/config.yaml     # account email, store id, ZIP, ...
cp delivery.example.yaml ~/.config/vons/delivery.yaml   # delivery preferences, tip, home_helpers
cp secrets.example.yaml  ~/.config/vons/secrets.yaml && chmod 600 ~/.config/vons/secrets.yaml
```

Edit the three files (they are commented; everything personal lives in `~/.config/vons/`, never in
the repo). Then sign in to vons.com once in an automation Chrome:

```bash
google-chrome --remote-debugging-port=9333 --user-data-dir="$HOME/.config/chrome-automation"
```

Sign in to vons.com in that window, or run `venv/bin/python -m vons login`, which types your email
and asks you for the emailed code (unless `mail_command` is set in config.yaml, then it reads the
code itself). Check that it works with the read-only `venv/bin/python -m vons cart` (or `orders`).

Tests: `venv/bin/python -m pytest tests` and `cd mealprep && ../venv/bin/python -m pytest`.

Optional parts:
- Android emulator search (`vons search` / `pick`): a Genymotion VM with the Vons app installed;
  set the `GMTOOL` env var to your `gmtool` and see `scripts/start_emulator.sh`. Without it, use the
  no-app search (`python -m vons.direct`, `vons oos`).
- Google Calendar slot picking (`vons slots --pick`, `calendar-sync`, calendar-aware `checkout`):
  set `google_oauth_client` in config.yaml to your own OAuth desktop-client JSON. Unset, checkout
  takes the earliest slot.

```bash
venv/bin/python -m vons orders            # online orders, last ~90 days
venv/bin/python -m vons order 100000001   # items (bpn, qty, name)
venv/bin/python -m vons receipts -n 20    # itemized receipts with prices, from Gmail (older history)
venv/bin/python -m vons export            # all order history (Gmail order emails + order API) → ~/.config/vons/history
venv/bin/python -m vons usual             # what you usually buy (≥20% of the last year's orders), with product ids
venv/bin/python -m vons usual --add       # ...and put it in the cart (no emulator)
venv/bin/python -m vons cart
venv/bin/python -m vons oos               # out-of-stock cart items, 5 in-stock substitutes each (no emulator)
venv/bin/python -m vons oos --swap        # ...and replace each with substitute 1
venv/bin/python -m vons swap 137700460 2  # replace that out-of-stock item with candidate 2 of the last `oos`
venv/bin/python -m vons add 136010146 2   # sets the quantity (a second `add` doesn't add more)
venv/bin/python -m vons remove 136010146
venv/bin/python -m vons reorder 100000001 # every item of a past order into the cart
venv/bin/python -m vons search lucerne milk -n 10   # through the Vons app in an Android emulator (~45 s)
venv/bin/python -m vons pick 2 3          # result 2 of the last search → cart, qty 3; prints its product id
venv/bin/python -m vons.direct fage 2% greek yogurt --add 1   # proof of concept: search with no app (~1 s), result 1 → cart
venv/bin/python -m vons doctor            # connectivity check; logs to ~/.config/vons/doctor.jsonl
venv/bin/python -m vons checkout          # dry run: slots, picked slot, full review (items, fees, tip, total)
venv/bin/python -m vons checkout --slot 3 # same with slot 3 of the list
venv/bin/python -m vons checkout --place  # reserve, tip, review again, type 'place' to order (--yes skips the prompt)
venv/bin/python -m vons calendar-sync    # put every upcoming Vons delivery on Google Calendar (--dry-run to preview)
venv/bin/python -m vons login             # only needed if the session expires (see below)
venv/bin/python -m vons app-login         # same, for the app in the emulator
```

From Python: `from vons.client import Vons; v = Vons(); v.orders(); v.set_qty(bpn, 2); v.cart()`.

## mealprep

Weekly meal-prep plan and Vons cart built on this client; design in `mealprep/docs/design.md`,
package conventions in `mealprep/README.md`.

```bash
scripts/mealprep fdc-load           # download USDA FDC (Foundation + SR Legacy) into ~/.config/mealprep/fdc.sqlite
scripts/mealprep fdc-search onion   # find an FDC id for an ingredient
scripts/mealprep fdc-show 170000    # per-100 g nutrients and portions
cd mealprep && ../venv/bin/pytest   # tests (tmp MEALPREP_HOME, no network)
```

## How it works

- **Auth.** The automation Chrome (CDP :9333, `chrome_cdp` in config.yaml) stays signed in to vons.com. The client
  copies that Chrome's vons.com cookies over raw CDP into `~/.config/vons/cookies.json` (mode 600),
  then makes plain `requests` calls. `GET /bin/safeway/unified/userinfo` turns those cookies into
  `SWY_SHOP_TOKEN`, a bearer token that lasts about an hour. The Okta (ciam.albertsons.com) session
  lasts about 90 days; re-run `vons login` when it expires.
- **Login** (`vons login`, also run automatically when the cookies stop working) uses the
  passwordless flow: it enters the email in the automation Chrome, reads the 6-digit code from
  the mailbox via `mail_command` (or asks you to type it), and types it in. No password is stored.
- **Imperva** (the CDN/bot wall) has let plain `requests` through so far, as long as the cookies are
  the browser's. The one exception is product search, which it drops for everything but a real
  mobile client (see below).
- **Search** runs the real Vons Android app in a Genymotion VM ("Vons Emulator", started headlessly
  on an Xvfb display by `scripts/start_emulator.sh`, auto-started on first use, ~2 min) and parses
  `uiautomator dump` (the accessibility tree, no screenshots or OCR). The VM screen is pinned to
  540x4000 so one dump holds ~10 results. Product ids are not in the app UI; `pick N` taps
  "Add to cart" and reads the id from the API cart, then caches name → id in
  `~/.config/vons/products.json`. The VM is a Genymotion VM with the Play
  Store installed; it stays signed in to the app for weeks.

- **The usual order** (`vons/history.py`). `export` saves every vons.com order email (placed,
  confirmation, delivered, receipt; two layouts, 2022-23 and 2024 on) and the API's recent
  orders. That's 129 orders since May 2022. `usual` keeps one email per order (receipts and
  "delivered" over the rest), takes the items in at least `--min` of the orders in the last
  `--days`, and uses the median quantity. Names become product ids from the order API when an
  API order had that name, otherwise through the no-app search (exact name, else the closest name).
  The lookups are cached in `history/products.json`; edit that file to pin a different product.
  In-store purchases are missing because `/order-account/api/instore` answers 400.

- **Out of stock** (`vons/oos.py`). The cart flags lines it can't deliver (`isOOS`,
  `unavailableReason: "catalog out of stock"`). `oos` searches with no app for each one (name
  without size, name without its brand word, the shelf name), keeps what's in stock for delivery
  (`channelInventory.delivery == "1"`), and ranks by same shelf/aisle, name overlap, brand, size
  and past purchase. Swaps keep the amount (quantity scaled by package size) and are remembered in
  `~/.config/vons/subs.json`, ranked first next time; edit it to pin a substitute. `usual --add`
  prints the out-of-stock report at the end.

## Endpoints (reverse-engineered 2026-10-29)

| what | call | auth |
|---|---|---|
| user / token | `GET /bin/safeway/unified/userinfo?banner=vons` | cookies |
| orders (~90 d) | `POST /order-account/api/order` `{customerGuid, includeSpecialHandoffOrders, includeWineOrders, pageNo}` | header `token: Bearer <SWY_SHOP_TOKEN>` |
| order detail | `GET /order-account/api/order/{n}?version=v2` (older orders → 509 SVSS-ORDERDETAIL-ERROR-0013) | same |
| in-store receipts | `POST /order-account/api/instore` `{params:{clubcard, client-section:"purchase"}, token}` | same |
| cart | `POST /abs/pub/erums/cartservice/api/v2/cart/customer/{gid}?storeId&serviceType&zipCode&cartCategoryList` | Bearer + apim key `c645e938…` |
| add / set qty | `POST …/v2/cart/items` same query, body `{preferenceList, cartItemsList:[{itemId, qty}], cartCategory:"abs"}` | same |
| remove | `DELETE …/v2/cart/items` body `{…, cartItemsList:[{itemId}]}` | same |
| search | `GET /abs/pub/xapi/pgmsearch/v1/search/products?q&storeid&rows&start&…` | apim key `5e790236…` |
| search, as the app | same path over **HTTP/2** with the app's headers and query (`vons/direct.py`) | app apim key `a3a9feae…`, `user-agent: okhttp/4.12.0` |
| autosuggest | `GET /abs/pub/xapi/search/autosuggest?q&storeId&banner` | apim key `e914eec9…` |
| checkout summary / slots | `GET /abs/pub/xapi/erums/checkoutservice/api/v1/checkout[/slots?slotDate…]` | Bearer + apim key `05501884…` |
| does Vons deliver to a ZIP? | `GET /abs/pub/xapi/storeresolver/v2/delivery?zipcode=` (`SR-0003` "No stores found" = no); nearest pickup stores: `…/storeresolver/pickup?zipcode=&radius=30&size=10` | apim key `7bad9afb…` (`wcax.xapi.apim.key` in the page source) |
| wallet: list / add card | `POST /abs/int/ospg/tokenvault/v4/wallet/customers/{gid}/payment-methods?paymentMethodContext=SHOP&fulfillmentDate=MM/DD/YYYY` (list); `POST /abs/int/ospg/tokenvault/wallet/card/tokenize` (add) | wallet apim key `0fa1435d…`; see `docs/checkout-api.md` "Wallet" |
| reserve slot, tip, place order, CVV | see `docs/checkout-api.md` (all verified live) | various |

The `ocp-apim-subscription-key` values are public (they're in the site's JS) but can rotate. If
calls start returning 401, read the new ones from `window.SWY.CONFIGSERVICE` or the page bundle.

## Calendar (`vons calendar-sync`)

Every upcoming delivery is an event "Vons delivery (#order)" on the primary calendar
(`vons/calendar_events.py`). `vons checkout --place` adds its event right after the order is
placed (failure there only prints a note); `calendar-sync` covers orders placed anywhere else.
It reads the order API (`Vons.orders()`), and keys each event on a private extendedProperty
(`vons_order`), so reruns never duplicate: a moved slot moves the event, a cancelled order (or an
upcoming one that vanished from the list, after a 30 min grace) removes it. Past events are never
touched. The description has item count, total, card last 4 and the order link; never the card
number or CVV. Events are `transparent` (show as free), so slot ranking
(`calendar_slots.py`) doesn't count the delivery as you being busy. Auth: the one token in
`~/.config/vons/calendar_token.json` (0600) has `calendar.readonly` + `calendar.events`; renew with
`vons calendar-sync --auth-url` / `--exchange URL` (consent done 2026-11-04 via the automation Chrome).

No cron: only orders placed through `vons checkout --place` go on the
calendar, automatically. `calendar-sync` is a manual tool for anything else.

## Payment methods (`vons payment`)

    venv/bin/python -m vons payment list             # saved cards (last 4, expiry, DEFAULT flag)
    venv/bin/python -m vons payment add              # save the card in the `card_file` from config.yaml (skips if its last 4 is already saved)
    venv/bin/python -m vons payment default 1234     # confirm that card is the default

`add` encrypts the number and security code with Chase Paymentech's page-encryption script (the
one vons.com loads; needs `node`) and posts them to the wallet tokenize endpoint with
`saveCardFlag`. Vons makes a newly saved card the default (`defaultAccount: true`) and checkout
allocates that card. No separate set-default endpoint was found, so `default` only verifies.
The old card stays: it is tied to the forU+ subscription and Vons refuses to delete it. Nothing
prints the number or code; update `card_cvv` in `~/.config/vons/secrets.yaml` yourself when the
card changes. Example: a credit card (....1234) added and made the default.

## walmart (`python -m walmart`)

A sibling CLI for walmart.com grocery delivery, built to compare against Vons. Package `walmart/`, tests in
`tests/walmart/`, API notes in `docs/walmart-api.md`.

```
venv/bin/python -m walmart doctor
venv/bin/python -m walmart search fage greek yogurt -n 5
venv/bin/python -m walmart add 44390948 2        # usItemId, qty
venv/bin/python -m walmart cart
venv/bin/python -m walmart usual                 # Vons usual list mapped to Walmart items
venv/bin/python -m walmart compare usual         # or: vons-cart, vons-order N; --json, --refresh
```

Also: `remove`, `pick N`, `orders`, `order N`, `reorder N`, `oos [--swap]`, `swap`, `map [BPN USITEMID|none]`
(pin a mapping, or pin "no Walmart equivalent"), `refresh-ops`. `checkout` is a stub ("not yet").

How it works. walmart.com is behind PerimeterX, which flags any replay of browser cookies from outside the
browser. So every call is a `fetch()` run inside our own walmart.com tab of the logged-in automation Chrome
(CDP :9333). The tab id is kept in `~/.config/walmart/tab.json` and reused; other tabs are never touched. No
cookie ever leaves the browser. Calls are paced at 2 s or more, 9 s or more for page loads such as search (also across runs). A 412/403/429 or a
"Robot or human" page stops the CLI and starts a 30 minute cooldown (`~/.config/walmart/cooldown`) during
which every call is refused.

Mapping and compare. Walmart has no purchase history for this account, so "usual" is the Vons usual list,
mapped by a deterministic name/brand/size score (cached and pinnable in `~/.config/walmart/map.json`).
Quantities scale by package size; a loose Vons item (3 x "Lemon Large") prefers Walmart's "each" item and,
if only a bag fits, becomes one bag. Store-brand words (Lucerne, Signature SELECT, Great Value, ...) don't
count as name words; the brand bonus needs the Walmart name to start with the Vons brand. Being out of stock
today costs only a little (-0.3), so the same product out of stock beats a different one: the map is cached
and stock changes, and `compare` flags it. Entries mapped by an older scoring (`mapping.VERSION`) are
re-mapped on next use; pinned ones never are. Stouffer's Swedish Meatballs is pinned "none" (Walmart only
had other Stouffer's meals); out of season, yellow peaches have no match.

`compare` prices each line live at both stores (delivery availability included), scales quantities by
package size, and totals the lines both can deliver, plus fees, with the Walmart+ total alongside. Walmart's
delivery fee is read live; Vons fees come from `~/.config/walmart/fees.json` (the Vons service fee is not
measured). An empty Vons cart prints "nothing to compare". Takes about 15 s a line on first mapping (searches
are paced 9 s apart), a few seconds a line once mapped. Live 2026-11-16: the usual list, Walmart $88 vs Vons
$110 in items on the 17 lines both deliver ($98 with the $9.95 non-member delivery fee); the 39-line order of
2026-11-05, Walmart $92 vs Vons $112 on 30 lines ($102 with delivery).

Loose produce ("Garlic", "Green Zucchini Squash", "Red Grapefruit Large") prefers Walmart's "each" item and
is kept off processed forms: a form word the Vons name lacks (powder, sliced, canned, spread, ...) costs 1.0,
and for loose items a can, jar, pouch or frozen pack costs 0.5 more; organic only when Vons is organic.

Limits. Automating walmart.com is against its terms and can get the account blocked; the risk is accepted.
Persisted-query hashes rotate with site deploys (`refresh-ops` re-learns them). Never checks out.

## Limits and known problems

- **Order history via the API only goes back about 90 days.** `pageNo` > 1 returns nothing, and
  older order numbers return 509. Older history comes from Gmail: "Your receipt" emails have the
  final itemized receipt with prices (`vons receipts`). Order numbers only, no `bpn`, so reordering
  an old receipt needs a search first.
- **The web search API (`pgmsearch`) is silently dropped** by the bot wall in front of it for
  curl/requests from anywhere, for desktop browsers on the home connection, and for mobile
  browsers at home; only the Android app (anywhere) and the mobile browser on cellular get through.
  It is not an outage; the bot wall can flag a home IP (investigation notes not included). Hence the emulator. `search --api` still tries the web
  API (20 s timeout) in case it comes back. Autosuggest works everywhere.
- **Search with no app (proof of concept, 2026-10-29).** The app calls the same search endpoint,
  but over HTTP/2 with its own key and headers. Replaying that from Python (`vons/direct.py`,
  httpx with HTTP/2) got through every time in a 12-minute test with the app stopped. Not yet
  proven over days. Details: `docs/no-app-search-direct-api.md`.
- **Checkout** (`vons/checkout.py`, details in `docs/checkout-api.md`). Lists one-hour slots for
  the next few days (from today) and picks one with `vons/calendar_slots.py`: the earliest window
  you are free, or one inside a `home_helpers` visit (e.g. a housekeeper: they can put the
  groceries away, so on the earliest available day the helper window wins); 9:00-20:00 unless a helper is there
  (earliest from 9:00 if the calendar isn't set up). Paid "premium" slots (2-hour only, $4 on the
  plan) and flash delivery are not offered by the script. It reviews the order against the checkout summary and pays with the
  saved card already on the order. The CVV (`~/.config/vons/secrets.yaml`) is sent only if Vons
  asks to confirm it, and is never printed. Settings are the `checkout:` block of
  `~/.config/vons/delivery.yaml`. `tip` defaults to $4 (0 = no tip), and
  `max_total` is optional. The first live `--place` (2026-10-29) was refused (412) because the
  script skipped `createPreOrderPayment`. The script now follows the real Android app's checkout:
  reserve, `updateDriverTip` (sent even though the summary says tipping is disabled; the app does
  too), re-GET the summary, `createPreOrderPayment` (must answer `success`), then `placeOrder`.
  Unavailable cart items get the top `vons/oos.py` substitute (dry run only proposes; `--place` swaps after you confirm; no candidate means the line is removed). **Verified live with a real order** (every checkout call needs the app's `driver-tip-enabled: true` header or Vons refuses the tip with 412). The CVV tokenize step only runs if
  the summary sets `displayCVV`.
- The automation Chrome runs an ad blocker, which seems to break vons.com's own search page in
  that browser. That doesn't affect the API.

## "vons doesn't load on home internet"

The home connection is fine at the network level (DNS, TLS, every other endpoint fast). What fails is product
search in a browser, because the bot wall drops that one path for desktop browsers at home and
for mobile browsers at home (but not on cellular). The Vons app works at home. `vons doctor`
records DNS, TLS and per-endpoint timings with the public IP; "product search" timing out while
the rest is fast is the known state, not a network problem. The bot wall can flag a home IP (investigation notes not included).
