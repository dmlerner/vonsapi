# Checkout API (slot, tip, CVV, place order)

Written 2026-10-29. Code: `vons/checkout.py` (`venv/bin/python -m vons checkout`).

How the endpoints were found: by reading the vons.com checkout app's JavaScript, fetched as
static files with the session cookies: `/erums/checkout` (page shell), its `main.*.js`
(endpoint config), and the lazy chunks listed in `runtime.*.js`. Chunk 5 is `CheckoutService`,
chunk 595 is the checkout page (slot picker, `placeOrder()`), and chunk 66 is the React payments
module (wallet, "Confirm CVV"). No app capture and no browser automation were needed.

**Status.** Only the GETs have been called live (three reads, spaced 10 s apart, plus one dry
run of `vons checkout`). None of the POSTs has been sent. Their paths, headers and bodies are
copied from the site's JS and are **unverified until the first `vons checkout --place`**.

## Endpoints

Base `https://www.vons.com`. Auth is always `Authorization: Bearer <SWY_SHOP_TOKEN>` (from
`userinfo`, as for the cart). The apim keys are public (they ship in the site's JS) but can rotate.

| what | call | apim key | live? |
|---|---|---|---|
| checkout summary | `GET /abs/pub/xapi/erums/checkoutservice/api/v1/checkout` | `0550188475…` (checkout xapi) | yes, 200 |
| slots for one day | `GET …/checkout/slots?slotPlan=STANDARD&slotDate=YYYY-MM-DD&deliveryType=ATTENDED&serviceType=DELIVERY&sort=START-TIME&premium=false` | same | yes, 200 |
| reserve slot | `POST …/checkout/slot/booking/{cartId}/{slotId}?deliveryType=ATTENDED`, header `X-API-VERSION: 2`, body `{slotInfoRequestId}` | same | no |
| driver tip | `POST …/checkout/updateDriverTip/{cartId}`, body `{tipPercentage: "Other", tipAmount}` | same | no |
| confirm CVV | `POST /abs/int/ospg/tokenvault/wallet/card/tokenize`, headers `issuer: chase`, `card_verification: true`, `gid`, `x-swy-*`, body below | `0fa1435d…` (wallet) | no |
| place order | `POST /abs/pub/erums/orderservice/api/v2/orders/placeOrder`, headers `Ocp-Apim-Trace: true`, `x-fds-id` (Signifyd session id) | `095d5468…` (order service) | no |
| saved cards | `GET /abs/int/ospg/tokenvault/v4/wallet/customers/{gid}/payment-methods?paymentMethodContext=SHOP` | `0fa1435d…` | 404 (see below) |

Other calls the site has that the script doesn't use: `GET …/checkout/prebookedSlot`,
`GET …/checkout/eliteSlots`, `POST …/checkout/promotion`, `PUT …/checkout/orderInfo`,
`PUT …/checkout/cart` (service/delivery type), `POST …/checkout/updatebagpreference`,
`PUT …/checkout/apply-funds`, `POST …/checkout/tenderEligibility`.

### What the summary holds

- `cartId`, `isSCPEnabled`, `gift`, `orderDeliveryInformation` (name, phone, address).
- `wysiwygOrderSummary`: `estimatedSubTotal`, `tax.total`, `serviceFee.currentFee`,
  `deliveryFee` (empty until a slot is reserved), `tipAmount`, `totalEstimatedPrice`
  (= subtotal + tax + fees + tip), `isCheckoutAllowed`, `totalSavings`.
- `customerPreferences.fundsAllocation`: `tenderAllocationSummary[0]` is the saved card already
  allocated to the order (`paymentType: CREDITCARD`, `paymentSubType: VISA`, `tokenNumber`,
  `expiryDate`, `displayCVV`, `cardExpired`), and `unallocatedAmount` (0 = fully covered).
- `slots.reservedSlot` once a slot is reserved (empty before).
- `isDriverTippingEnabled`. It can be **false** (e.g. depending on the store or a delivery membership), so Vons may not take a tip at all. The script then skips the tip call and
  says so in the review.
- `cartItems` has names only. Quantities and prices come from the cart call (`Vons.cart()`).

The browser sends the summary GET with `isAutoallocate: true` and `refreshCart=true`. The script
leaves both out so the call stays a plain read; it still returned the allocated card.

### Slots

The slot call fills only the requested date (the other 13 dates come back as empty keys), so the
script makes one GET per day, 2 s apart. Each slot has `slotId`
(`<store_id>SAT20261031REGULARDELIVERY600700-2026-10-31`), `slotType` (`ONEHR`, `TWOHR`, `FOURHR`),
`displayStartTS`/`displayEndTS` (local Pacific time; `slotStartTS` is UTC), `deliveryCharge`,
`deliveryFeeWaived` (true for some accounts with a delivery membership), `minimumBasketSize` (150). The response's
`slotInfoRequestId` goes into the reserve body. On 2026-10-29 Saturday had 16 one-hour windows,
06:00 to 22:00.

There is no "release slot" call in the site's code. An unused reservation expires
(`RESERVATION_EXPIRED` in the site's messages).

### Payment and the CVV

The order body carries no payment. Payment is whatever the checkout wallet has allocated, which
was already the saved card for the whole total. Vons asks to re-confirm a saved card's CVV only
sometimes (`displayCVV: true` on the tender, shown as "click here to Confirm CVV"). It was
`false` on 2026-10-29. When it is true, the site posts the CVV to the tokenize endpoint:

```json
{"billingZip": "...", "saveCardFlag": false, "cardHolderName": "...", "uid": "<UUID>",
 "customerId": "<gid>", "module": "Checkout", "banner": "vons", "tenderId": "<tender id>",
 "paymentInstrument": {"card": {"cardBrand": "visa", "ccAccountNum": "<tokenNumber>", "ccExp": "<expiryDate>"}},
 "cardholderVerification": {"ccCardVerifyNum": "<CVV>"}}
```

The script only does this when `displayCVV` is true. It reads the CVV from
`~/.config/vons/secrets.yaml` (`card_cvv`) at that moment and sends it only in that request.
It never prints or logs it, and doesn't include the response in errors. One gap: `tenderId`.
The site takes it from the wallet's payment-methods list, and that call returned 404 here (the
site's checkout uses a POST variant of it with fulfillment data, which was not tried). The
tender summary has no id. So the CVV step is the least certain one. If it fails, confirm the
CVV once in the app or site and rerun.

### Wallet (list, add a card, default) - verified live 2026-11-04

- **List:** `POST /abs/int/ospg/tokenvault/v4/wallet/customers/{gid}/payment-methods?paymentMethodContext=SHOP&fulfillmentDate=MM/DD/YYYY`,
  body `{fulfillmentType: "DELIVERY", orderTotal, address: {zipCode}}`, the wallet headers of the CVV
  call (Bearer, `Accept: application/vnd.safeway.v1+json`, `x-swy-*`, `storeId`, apim key `0fa1435d...`,
  `platform: web-portal`). The plain `GET` the JS also defines answers apim 404. Each method has
  `id`, `maskedNumber`, `cardType`, `expiryDate`, `defaultAccount`, `displayCVV`, `primaryPurposes`.
  A date format other than `MM/DD/YYYY` gives 412 `OSPG0025 fulfillment date is invalid`.
- **Add a credit/debit card:** not VGS (that is only for benefit cards). The wallet form encrypts the
  PAN and CVV with Chase Paymentech PIE (`getkey.js` + `encryption.js` from
  `safetechpageencryption.chasepaymentech.com/pie/v1/`, `ProtectPANandCVV`) and posts to the same
  tokenize endpoint as the CVV confirm: `{pageEncryption:{pieSubscriberID:"100000000309",pieFormatID:"64",pieIntegrityCheck,pieMode:"EFPE"},
  cardholderVerification:{ccCardVerifyNum}, paymentInstrument:{card:{cardBrand,ccAccountNum,ccExp:"MM/YY"}},
  billingZip, cardHolderName, saveCardFlag:"true", uid, customerId, module:"SHOP", banner:"vons"}`
  with headers `issuer: chase` and `gid`. Over HTTP/2 without the session cookies Imperva answers 403
  (HTML block page); over `requests` with the browser-session cookies it reaches the backend and saves
  the card. `vons/wallet.py` runs the PIE scripts under node.
- **Default:** a newly saved card becomes `defaultAccount: true` (the old one loses it) and is what the
  checkout summary allocates. The checkout bundle has no setter; the wallet page
  (`/customer-account/payment`) is behind an Imperva challenge for scripts, so a separate set-default
  call, if any, is unknown. The old card cannot be deleted while it backs the forU+ subscription.
- On 2026-11-04 the new tender had `displayCVV: false` at checkout, so the dry run does not exercise
  the CVV-confirm step; the add call itself did send the CVV (encrypted) to tokenize and succeeded.

### Place order

`PromoPaymentV2Component.placeOrder()` sends:

```json
{"cartId": "...", "targetPreferences": {"isSCPEnabled": true, "isTargetSCPEnabled": true},
 "customerPreferences": {"textOption": true},
 "deliveryInfo": {"slotInfo": {"slotId": "<reserved slotId>"}, "gift": {"isGift": false}}}
```

`termsChecked`/`termsCheckedVersionId` are added when the summary has
`customerPreferences.currentTermsAndCondition` (it didn't). A response whose `errorCode`
contains `ORD-PMT` is a payment failure. `x-fds-id` is the Signifyd fraud session id from the
`signifyd_sessionId` cookie. The browser makes it with Signifyd's script, and the script sends
a random UUID when the cookie is missing. **Signifyd is the most likely reason a scripted
place-order gets rejected or flagged.** If that happens, the fallback is to do only the final
"Place order" tap by hand (cart, slot and tip are already set by the script), or drive that
one step in the emulator (`vons/emu.py`).

## Flow (`vons checkout`)

1. GET the summary and the cart. GET slots for `days` days starting today, `slot_type` windows.
2. Pick a slot with `vons.calendar_slots.rank_windows` (earliest window you are free or a `home_helpers` person is home; theirs win on the same day). If that
   isn't set up, fall back to the earliest window from 9:00. `--slot N` overrides.
3. Print the review: items, slot and why, address, card, subtotal, tax, service, delivery, tip,
   total, plus every reason not to place (tip unset, unavailable items, card expired, money not
   covered, `max_total`).
4. Dry run stops here. With `--place`: refuse if anything is flagged, otherwise ask for `place`
   (unless `--yes`). Then reserve, tip (if Vons offers it), re-GET, confirm the CVV if asked,
   re-GET. Print the final review. Refuse if the total rose more than $2, the reserved slot
   differs, or anything is flagged. Then place.

Each state-changing step is appended to `~/.config/vons/checkout.jsonl` (no CVV, no card data).

> Updated 2026-10-29: the flow below is superseded by the last section ("Implemented in
> vons/checkout.py"). In short: the pre-order payment call is now made and the CVV step is skipped
> unless `displayCVV` is true.

## First live attempt (2026-10-29 night)

- **Reserve works.** `POST …/slot/booking` returns the slot with `reservedByCurrentUser: true`,
  `slots.reservedSlot` (our cartId) and a top-level `orderId`/`orderVersion`. But the summary
  GET (with or without `isAutoallocate`/`refreshCart`) still shows `slots: {}`, so the
  "reserved slot differs" check in `run()` passes only because it allows `None`; it can't
  verify the reservation from the summary.
- **placeOrder reaches payment and is refused:** HTTP 412,
  `ORD-PMT-002` / `PaymentService /v1/processPayment 412` / `OSPG_PROCESS_PAYMENT_ERR_030`
  "Payment unsuccessful". Sent without a `signifyd_sessionId` cookie (random `x-fds-id`), and
  without a CVV confirmation because the summary's tender had `displayCVV` false.
- **Confirm CVV (tokenize) is refused:** HTTP 412 when called anyway. Either the CVV in
  secrets.yaml is wrong or the body/headers copied from chunk 66 are off. Stopped there (two
  payment refusals; more retries risk a card flag).
- Slots carry `minimumBasketSize: 150` (subtotal was $148.71); the account may have
  `orderMinimumWaiverEnabled` set and the error was payment-side, so probably not the cause.
- Next: capture one real "Place order" from the app or site (Signifyd session + whatever the
  payment call needs), then compare.

## Root cause and the app's flow (2026-10-29, later that night)

- **Web is walled for payment.** In the real automation Chrome, the checkout page's
  `POST /abs/int/ospg/tokenvault/v4/wallet/customers/{gid}/payment-methods` returns an
  **Imperva/Incapsula 403 block page** (same wall as web search), so the site shows "No Payment
  methods found" and can't pay. Signifyd's `script-tag.js` is also blocked by that Chrome
  (ERR_BLOCKED_BY_CLIENT). The web route can't place orders from home.
- **The Android app placed the order** (order confirmed; verified live with a real order, driven via
  uiautomator in the "Vons Emulator" VM with a mitmproxy capture; everything reverted after).
  Redacted capture: `docs/captures/app-checkout-2026-10-29.redacted.json`.
- **What the script was missing:** the app calls
  `POST /abs/int/ospg/payments/preorder/createPreOrderPayment` (no bearer; apim key + `banner`,
  `platform`, `storeid` headers; body = cartId, customerId, orderTotal, fulfillmentDate/Type,
  storeId, `source: "shop"`, `environment: "PROD"`, `data` (cobrand/EBT/banner-cash fields from
  the summary) and `tenderAllocationSummary` [{amount, paymentType, paymentSubType, tokenNumber,
  expiryDate, email}]) before placing, and again after the tip changes the total. Response
  `{status: success, preOrderReferenceId}`. Without it, PaymentService answers 412.
- The app's placeOrder is `POST …/orders/placeOrder?storeId=<store_id>&deliveryZipCode=<zip>` with
  the app header set (`x-swy_api_key`, `swy_timestamp`, `appversion`, `x-d-token`,
  `driver-tip-enabled`, `x-enable-new-slots`, `x-fds-id`, …) and a body of cartId,
  `deliveryInfo.slotInfo.slotId` (other deliveryInfo fields empty strings) and
  `targetPreferences.isSCPEnabled`. The app never called the wallet tokenize/CVV endpoint.
- The app offers a driver tip (default $10) even though the summary says
  `isDriverTippingEnabled: false`; `updateDriverTip` worked from the app.

## Implemented in vons/checkout.py (VONS-emag0v, 2026-10-29) - verified live 2026-11-04

First real `--place` worked (verified live with a real order) with the web
bearer over requests, no emulator. The tip needed one fix: the app sends `driver-tip-enabled: true` (and
`drivertiprounding: true`) on every checkout call. Without that header the summary reports
`isDriverTippingEnabled: false` and `updateDriverTip` answers 412 `OSMS-CHECKOUT-0000` "Driver Tipping is not
enabled"; with it the summary says true and the tip is accepted. `Api._h` now always sends both.

Written from the capture without calling the POSTs (a real order had just been placed; the cart
was empty). It stays unverified until the next real `--place`. Flow after the confirmation prompt:

1. `reserve` the slot.
2. `updateDriverTip` with the configured tip (config tip is $4, the app UI defaults to $10), even
   when the summary's `isDriverTippingEnabled` is false. The response is logged and printed.
   Tip 0 sends no call.
3. Re-GET the summary; (only if `displayCVV`) tokenize the CVV and re-GET again.
4. Review again: refuse if the total rose by more than $2 or anything is flagged.
5. `POST /abs/int/ospg/payments/preorder/createPreOrderPayment` with the app's body built from the
   summary: `orderTotal` and the single tender `amount` are the current total (2 decimals),
   `fulfillmentDate` is the slot's date as MM/DD/YYYY, `fulfillmentType` is the upper-cased
   `serviceType`, `data` is the 12 cobrand / EBT / banner-cash fields of
   `fundsAllocation.data`, the tender is `fundsAllocation.tenderAllocationSummary[0]` plus the
   order email, `customerId` is the logged-in GID. Headers: apim key `d0a399bb...`, `banner`,
   `platform: android`, `storeid`, `content-type: application/vnd.safeway.v1+json`; no bearer.
   The run stops unless `status == "success"`.
6. `POST placeOrder?storeId=&deliveryZipCode=` with the app's body (cartId, `deliveryInfo` with
   the empty-string fields and `slotInfo.slotId`, `targetPreferences.isSCPEnabled`).

Header choice for placeOrder: the web-style headers (Bearer + web apim key) stay. They got through
Imperva to PaymentService (412) on the first live attempt, so `/abs/pub/erums` is not walled the
way the wallet's `/abs/int/ospg/tokenvault` is in a browser. The app's set needs `x-d-token`, a
bot-detection token the script can't make. If placeOrder is blocked or refused for headers, switch
to HTTP/2 with the app set as in `vons/direct.py`. Unknowns: whether `isSCPEnabled` should follow
the summary (we do) or be false (the app sent false), and (now moot: createPreOrderPayment goes over HTTP/2) whether HTTP/1.1 reaches
`createPreOrderPayment` (tokenize on the same prefix did reach its backend).

### Header sets, tokens, and what works without the emulator (from the raw app capture)

Checked against the raw mitmproxy capture of the app's checkout (314 requests, all HTTP/2,
okhttp/4.12.0, appversion 2026.38.0). Nothing from it is committed; values below are named, not
quoted.

| call | headers the app sent | script now |
|---|---|---|
| `createPreOrderPayment` | apim key `d0a399bb...`, `banner`, `platform: android`, `storeid`, `content-type: application/vnd.safeway.v1+json`. **No bearer, no cookies, no x-d-token.** | same, over HTTP/2 (httpx). Fully reproducible without the emulator. |
| `updateDriverTip` | full app set: `authorization: Bearer <Okta access token>`, `x-swyconsumerdirectorypro` (JWT), `x-d-token`, `swy_api_key`, `x-swy_api_key`, `swy_timestamp` (ms), `appversion`, apim key `fcb81c90...` (= checkout key, not the web `0550...` one), `x-swy-client-id: mobile-android-shop`, `driver-tip-enabled`, ... | web-style (requests, HTTP/1.1, web bearer). It worked live from the script's reserve step, so not walled. |
| `placeOrder` | same app set, apim key `e9bb51c6...` (the web key in the script is `095d5468...`), `x-swy-client-id: mobile-android-portal`, `clientid: CC`, `x-fds-id` | web-style (as above). Reached PaymentService on the first live try, so not walled at the edge. |

Token facts:

- **Per-install constants** (same in every app request): `swy_api_key` / `x-swy_api_key`
  (`...j4u.android`), `appversion`, the apim keys, `x-swy-client-id`. They may rotate with an app
  release.
- **`x-d-token`**: one value for the whole capture (51 requests). It looks like the app's bot-defense
  SDK device token, so per install/device, not per call. The script has none. `vons/direct.py`
  search works without it, and the app's createPreOrderPayment never sends it. It is sent on
  updateDriverTip and placeOrder, so it is the first suspect if those get refused.
- **Bearer**: the app's is an Okta access token for the mobile client (`cid` 0oa9txac..., scope
  `partner`, ~45 min). The web `SWY_SHOP_TOKEN` the script can get is an access token from the same
  issuer/audience but a different client (`cid` 0oap6ku..., scopes `used_credentials`...). The
  script can only get the web one without the emulator. Whether `/abs/pub` accepts it for
  placeOrder is unproven (it passed the gateway on the first try; PaymentService was what refused).
  Getting the app's token would need the app's Okta refresh token (emulator login), which isn't
  automated.
- `swy_timestamp` is just the current time in ms; `x-fds-id` is a Signifyd session id
  (`<digits>-<uuid>`) the app makes itself; a random UUID is what the script sends.

Fallback if a live placeOrder fails on auth/headers: add the app header set over HTTP/2 (as
`vons/direct.py` does) with the web bearer first; if that is refused, the missing pieces are
`x-d-token` and the mobile-client bearer, i.e. the emulator.
Not tested: the cart is empty, so the summary GET (needed to try the app header set read-only)
answers 500.

## Reservation check (VONS-w97ifc)

The summary GET never shows `slots.reservedSlot`, so `run()` now verifies the reservation from the
reserve POST response (`slots.reservedSlot.slotId` must equal the chosen slot) and stops before the
tip and payment if it doesn't. `orderId` and `orderVersion` from that response are printed and
logged to `checkout.jsonl`. Unverified live beyond the response shape seen on 2026-10-29.

## Unavailable items (VONS-t0nnub)

`run()` no longer refuses on unavailable cart lines. It asks `vons/oos.py` (`out_of_stock`,
`candidates` with remembered `subs.json` picks first, `swap_qty`, `swap`) for the top in-stock
substitute of each. The dry run prints the proposed swaps and changes nothing. With `--place`, the
swaps are applied only after the confirmation prompt (or with `--yes`), then the summary and cart
are re-read and re-reviewed (refuses if the total rose more than $2 or anything is still
flagged). A line with no in-stock candidate is removed, and the output says so. If the substitute
search fails (search wall), it refuses and points at `vons oos`. The mealprep side
(`mealprep/mealprep/shop.py` `_swap_oos`) is separate and untouched. Unit-tested with a fake
`oos`; the swap path has not been run live.
