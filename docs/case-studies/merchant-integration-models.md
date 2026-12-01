# Merchant integration models: who does what

> Prior-art note for our **Model 2** idea: the merchant keeps its store, its "Buy" button sends buyers to our hosted waiting room and checkout, we hold drop inventory, payment runs on the **merchant's own** Razorpay/Stripe account, and we send the merchant an `OrderPlaced` webhook and redirect the buyer back.
> Facts come from the sources at the bottom, cited as [n]. Anything marked *(inference)* is our own reasoning. Researched 2026-11-29.

## TL;DR

- **The dominant pattern for hype drops is the opposite of Model 2.** Shopify drop apps (Fanfare, Droppable, Drop Control Room, EQL's Shopify app, CrowdHandler's app) leave checkout, payment and inventory on Shopify. They only *gate* it: a signed token from the queue, enforced by a Shopify Cart and Checkout Validation Function [1][2][3][5][11][31].
- **Waiting-room vendors are traffic gates only.** Queue-it redirects to its queue and returns the visitor with a signed token that the merchant-side connector validates. Its docs describe no checkout or payment role [14].
- **The closest match to Model 2 for hype drops is EQL's original (non-Shopify-app) flow.** EQL runs the draw and executes the winners' transactions. The retailer charges for the product, EQL is not merchant of record, and EQL orders link to Shopify products, with an optional Shopify inventory decrement [8][32]. EQL's help centre returned 403 to our fetches, so some of these facts come only from search-result excerpts (flagged below).
- **The closest match on mechanics is ticketing.** Tito and Ticket Tailor host the checkout, embed it on the organiser's site, hold the inventory, pay into the organiser's own Stripe (or PayPal/Square) account, and push orders out via signed, retried webhooks [19][20][21][22].
- **The closest match on "third-party checkout + merchant's own gateway + write the order back" is Razorpay Magic Checkout.** It replaces Shopify checkout with a Razorpay pop-up, takes payment into the merchant's Razorpay account, then creates the order in Shopify. It has an explicit "payment taken but order not placed" state, with an optional auto-refund when stock ran out [23][24].
- **We found no product where the merchant vouches for its logged-in buyer with a signed token sent *to* the drop platform.** Signed tokens in every source we read flow the other way, from queue to merchant [3][13][14] *(inference from absence in the sources read)*.
- **Ideas from the prior art that Model 2 does not cover yet:** authorise-then-capture, post-order validation with auto-cancel, an "orphan payment" refund path, at-least-once webhooks with retry, disable and replay, one-admission-one-purchase session teardown, and OAuth instead of holding merchant API secrets [11][12][20][24][25][29].

## Comparison table

| Product | Integration style | Who runs checkout | Whose payment account | How the order reaches the merchant | Buyer identity / limits | Inventory owner |
|---|---|---|---|---|---|---|
| Fanfare [1] | Shopify app: theme block + checkout rule | Shopify | Merchant's Shopify checkout | Native Shopify order | Access by audience or code. Only admitted fans can buy | Shopify |
| Droppable [2] | Shopify app + checkout extension | Shopify | Merchant's Shopify checkout | Native Shopify order | Discord roles, Shopify tags, join date. Cart validation | Shopify |
| Drop Control Room [3] | Shopify app | Shopify | Merchant's Shopify checkout | Native Shopify order | Claim of one item, sent as a signed token, checked at cart and checkout | Shopify |
| Panagora Raffle [4] | Shopify app (raffle) | Shopify (sign-up via Shopify Checkout) | Shopify Payments pre-authorisation | Native Shopify order | "Order limits" option (not detailed) | Shopify |
| EQL, Shopify app [5][6] | Shopify app on the product page | Shopify (winners invited to Shopify checkout [8]) | Merchant's Shopify checkout | Native Shopify order | Entry verification, tags, loyalty, location (method undocumented) | Shopify |
| EQL, original flow [8][32] | EQL-run draw (EQL app for fans [9]) | EQL executes the transactions | Retailer charges the product. EQL charges a separate fee [8] | EQL orders linked to Shopify products [32] | EQL accounts. $0 card check at entry [8] | Retailer's Shopify, optionally decremented by EQL [32] |
| CrowdHandler [10][11][12] | Shopify app + JS (or edge) + checkout rule | Shopify | Merchant's Shopify checkout | Native Shopify order, validated afterwards | Signed queue pass. Orders it didn't clear are cancelled | Shopify (synced to CrowdHandler) |
| Queue-it [14] | Redirect + connector (JS, edge, server) | Merchant site | n/a | n/a | Signed token returned to the merchant | Merchant |
| Eventbrite [16][17] | JS widget, iframe inline or popup | Eventbrite | Eventbrite Payment Processing | Stays in Eventbrite dashboard | Eventbrite | Eventbrite |
| Tito [19][20] | JS widget (HTML, not iframe) + webhooks + API | Tito | Organiser's own Stripe/PayPal | Signed webhooks (`order.completed` etc.) | Tito | Tito |
| Ticket Tailor [21][22] | Embed widget + API + webhooks | Ticket Tailor | Organiser's own Stripe/Square/PayPal | API / webhooks | Ticket Tailor | Ticket Tailor |
| Razorpay Magic Checkout [23][24] | Shopify app + checkout button on PDP | Razorpay pop-up | Merchant's own Razorpay account | Razorpay creates the Shopify order | Magic SSO login. Phone/email used in rules | Shopify (stock checked; mismatch → refund option) |
| Stripe Checkout + Connect [26][27][28] | Server creates Session → redirect → `success_url` | Stripe-hosted page | Connected (merchant) account, direct charge | `checkout.session.completed` webhook | Up to the integrator | Integrator (expire Session to release) |
| **Our Model 2** | Redirect from merchant's Buy button | **Us** | **Merchant's own gateway** | **Our `OrderPlaced` webhook** | **Merchant-signed customer token + OTP** | **Us (drop allocation)** |

## Shopify drop apps: Fanfare, Droppable, Drop Control Room, Panagora

- **Fanfare** runs the drop on the merchant's existing product page. The merchant adds a theme block and turns on a checkout rule, so only admitted fans can buy. Checkout remains Shopify's [1]. Formats: queue (admit rate per minute, pausable), draw, auction, timed release. Access is open, by audience, or by code [1]. It asks for Shopify Functions permissions (cart transforms, cart/checkout validations) and for orders and inventory [1]. Pricing is a plan plus a per-order percentage fee [1]. The listing does not describe payment, order creation, or inventory handling [1].
- **Droppable** puts customers in a per-drop queue. It gates access by Discord role, Shopify tag, join date and Whop, and uses Cart Validation through a checkout extension to stop unauthorised checkouts [2]. In a review, a customer asked for blocking the same customer across multiple accounts. The developer said this is under investigation, so it is not a confirmed feature [2].
- **Drop Control Room** states the token mechanism most plainly. An admitted shopper claims one item. The claim travels to the cart as a signed token, and a cart validation Function blocks checkout without one [3]. The listing does not say whether the unit is held during checkout [3].
- **Panagora Raffle** collects sign-ups and pre-authorised payments through Shopify Checkout and Shopify Payments, then draws winners at random. Merchants then fulfil orders as usual [4].
- **The enforcement point all of them rely on** is Shopify's Cart and Checkout Validation Function. It can read cart attributes, buyer identity (including customer tags and order count) and metafields. Any error it returns blocks checkout, including express wallets. Checkout continues if the function fails, unless `blockOnFailure` is set [31].

## EQL (Run Fair launches)

- **The Shopify app** (announced Aug 2025) runs launches on the merchant's product page. Formats are Draw, Exclusive Access and first-come-first-served, with built-in entry verification and bot mitigation [5][7]. Usage fees are a percentage of EQL order revenue [5]. For Shopify-app draws, winners get an invite to buy through the retailer's Shopify checkout. They are not charged automatically. *(Source: search-result excerpt of [8]. The page returned 403.)*
- **The original flow** is closer to Model 2. A Dec 2023 product post says EQL selects winners and executes the transactions, with retry strategies for declines. With variant details, EQL orders now link correctly to Shopify products. A Portal setting lets EQL decrement Shopify inventory automatically during payment processing [32]. Per help-centre excerpts (403 to our fetch, so unverified): entry places a $0 card authorisation; standard-flow winners are charged automatically after the draw; the retailer charges for the product and EQL separately charges a Run Fair fee; EQL is not merchant of record [8]. Which gateway the retailer uses was not stated in anything we could read.

## CrowdHandler (waiting room with a Shopify app)

- **Integration.** JavaScript (also via GTM), DNS reverse proxy, Cloudflare Worker and other edges, SDKs, or the Shopify app. In the Shopify app the JS integration is required, and a cart-checkout-validation rule is added in checkout settings [10]. *(Search-result excerpt of [13]: the Checkout Validator refuses add-to-cart or checkout without a valid CrowdHandler signature, and needs Shopify Plus or Enterprise.)*
- **Anti-cheat.** It blocks add-to-cart for queue-bypassers, then inspects created orders and cancels orders with products it didn't clear. With manual capture it voids the authorisation of a failing order, and it captures passing orders itself. With automatic capture it refunds. Orders are tagged `ch-validated`, `ch-flagged` or `ch-attention`. BNPL payments are skipped and sent to manual review [11].
- **Stock sync** pushes Shopify inventory of protected products to CrowdHandler, so the waiting room can show stock and pace throughput [10][11].
- **Destroy session on checkout.** A pixel on `checkout_completed` calls CrowdHandler's API to end the queue session, so the next page view goes back through the waiting room [12].

## Queue-it (pure traffic gate)

- A connector (JavaScript, CDN/proxy/edge, or in-app) 302-redirects a visitor without a valid token to Queue-it. When it is their turn, the visitor returns with a signed token, which the connector validates [14]. A "simple link" mode sends visitors straight to the waiting room [14]. Client-side connectors are described as skippable, while edge and server connectors are described as unskippable [14].
- Queue-it says no sensitive data is exposed to it, and it is not a reverse proxy [14]. Checkout, payment and inventory stay with the merchant. It sells a Shopify waiting room and criticises Shopify's native checkout throttle for offering no control over activation and no fair-access mechanism (vendor claim) [15].

## Ticketing embeds: Eventbrite, Tito, Ticket Tailor

- **Eventbrite.** The organiser pastes an HTML snippet. Buyers purchase without leaving the organiser's domain, and sales sync to the Eventbrite dashboard [16]. Eventbrite says "All transactions through the widget are handled by Eventbrite Payment Processing" [16]. A third-party WordPress plugin documents the mechanics: `eb_widgets.js` renders Eventbrite's checkout in an iframe, inline or as a popup. The site never sees buyer data, HTTPS is required, and orders stay in Eventbrite [17]. Eventbrite's own developer page and help article did not load for us [18].
- **Tito.** Two lines of code embed the full checkout as injected HTML (not an iframe) that can be styled with CSS. Purchases complete in an overlay [19]. Organisers connect their own Stripe or PayPal account (per search summary of Tito's site; the payment page itself was not fetched). Webhooks are signed per endpoint, at-least-once, and retried with backoff up to six times over about 10.5 hours. Ten consecutive failures disable the endpoint and email the organiser, and events that happen while it is off are not recorded. A "Send again" button means receivers must dedupe. Events distinguish `order.created` from `order.completed` (sent once, when paid) [20].
- **Ticket Tailor.** Money goes straight from buyers into the organiser's Stripe account, and Ticket Tailor says it never touches it [21]. It offers embed widgets, white-label and custom domains, and an open API with webhooks [22]. Its API docs site returned only a title to our fetch.

## Razorpay Magic Checkout on Shopify (third-party checkout, merchant's gateway)

- On the custom-app setup it replaces Shopify checkout with a Razorpay pop-up, launched from a button on the product page. The pop-up takes the payment and creates the order in Shopify. Orders show in both Shopify and the Razorpay Dashboard [23]. Setup writes the merchant's Live API key into the store, and one store maps to one Razorpay account [23]. If a requirement fails (non-INR, out of stock, unpublished product), the buyer falls back to Shopify checkout [23].
- **Failure mode that matters for us.** If payment completes but the Shopify order can't be created (out of stock, invalid email or phone, amount mismatch), the order is marked "not placed" and can be refunded from a dedicated view. Merchants choose whether to place the order anyway or auto-refund when stock changed between payment and order placement [24].
- **Credentials.** Razorpay requires technology partners to use OAuth to access merchants' accounts, so the merchant doesn't share its API key secret. The partner exchanges a `code` for an `access_token` [25].

## Hosted-checkout reference: Stripe Checkout (+ Connect direct charges)

- The server creates a Checkout Session and redirects the buyer to its URL. The buyer pays on the Stripe-hosted page and returns via `success_url`. Fulfilment runs off the `checkout.session.completed` webhook, not the redirect [26][28].
- **Holds.** `expires_at` must be 30 min to 24 h out (24 h by default). Shorter holds need the manual `expire` endpoint. `checkout.session.expired` is the signal to return reserved items to inventory [27].
- **Merchant's money.** With the `Stripe-Account` header, a direct charge lands on the connected account and uses its branding. The platform takes an `application_fee_amount`. Refunds don't reverse the application fee unless asked [28].

## Shopify's own high-demand tooling

- The help centre's flash-sale guide covers preparation, not a queue. Suggestions: consider manual payment capture; don't rely on hiding Add to cart, because published, in-stock products can still be bought; turn off external payment options that can cause overselling; check app capacity; use private mode to stop new checkouts [29].
- **Bot protection** is for Shopify Plus only and is activated by Plus Support. Events last up to 60 minutes and cover all products or up to 500. It uses a reCAPTCHA or hCaptcha checkpoint and works on the Online Store channel only. Shopify says it limits auto-checkout bots and is not a fraud tool [30]. We found no Shopify help article documenting a checkout queue.

## Patterns and gaps

1. **Gate-only, platform-native** (Fanfare, Droppable, Drop Control Room, CrowdHandler app, EQL app). The merchant keeps checkout, payment, inventory and orders. The vendor issues a signed admission and Shopify enforces it [1][3][11][31]. Integration is cheap, but it only exists where the commerce platform has an enforcement hook *(inference)*.
2. **Traffic gate, platform-agnostic** (Queue-it, CrowdHandler JS/edge). These have no commerce role at all [14][10].
3. **Hosted checkout and inventory, organiser's money** (Tito, Ticket Tailor). Structurally this is Model 2, but for tickets, where the platform is the system of record and webhooks are a notification feed [19][20][21].
4. **Hosted draw, retailer's money, order written back** (EQL original). This is the closest hype-drop analogue to Model 2. It is draw-based, not first-come-first-served, and buyers use EQL accounts [8][9][32].
5. **Third-party checkout writing into the merchant platform** (Razorpay Magic Checkout). Closest on gateway and order write-back [23][24].

**Does anyone do exactly Model 2?** Not in what we read *(inference)*. The pieces exist separately. Hosted checkout with the merchant's own gateway exists in Tito, Ticket Tailor and Razorpay. Platform-held drop inventory with write-back to the merchant exists in EQL [32]. Merchant-vouched buyer identity flowing *to* the platform did not appear anywhere. Identity was always either the platform's own accounts (EQL, Eventbrite) or the merchant platform's customer, read in place (Shopify Functions read customer tags [31]).

**What they do that we haven't considered:**
- **Authorise, then capture.** This shows up as Shopify's manual-capture advice [29], CrowdHandler capturing or voiding by validation outcome [11], Panagora's pre-auth [4], and EQL's $0 check at entry [8].
- **Post-order validation and auto-cancel**, as a second line behind the admission token [11].
- **A "paid but not placed" state with a refund path** [24]. For us, this is payment captured but `OrderPlaced` never acknowledged, or allocation lost *(inference)*.
- **Webhook operations.** Signing-secret rotation, at-least-once delivery, retries with backoff, auto-disable, manual replay, and separate created and completed events [20].
- **One admission, one purchase.** Tear down the queue session at order completion [12]. Hide express-pay buttons that skip the gate [11].
- **The fee model.** Options include an application fee on a direct charge [28], a separate platform charge to the buyer [8], and a percentage of order revenue billed to the merchant [1][5].
- **Not holding merchant secrets.** OAuth tokens (Razorpay partners [25]) or Connect accounts (Stripe [28]), instead of pasting live keys as Magic Checkout's setup does [23].

## Implications for our design

- *(inference)* **Position against the gate-only apps.** Model 2 makes sense where the merchant's platform has no checkout-validation hook (custom stores, non-Shopify), or where the merchant wants inventory isolated from its main store. On Shopify, a gate-only app is the incumbent pattern [1][31].
- *(inference)* **Payments.** Use Razorpay partner OAuth and Stripe Connect direct charges (`Stripe-Account`) rather than storing merchants' live secrets [25][28]. Then the merchant is plainly the seller and our fee is an explicit application fee.
- *(inference)* **Holds.** Our reservation TTL is likely shorter than Stripe Checkout's 30-minute minimum `expires_at`. We must call `expire` ourselves and treat `checkout.session.expired` as a release event [27]. Razorpay needs the equivalent check.
- *(inference)* **Add an `ORPHANED_PAYMENT` / `NOT_PLACED` state.** Pair it with an auto-refund policy, modelled on Magic Checkout [24]. Settle on gateway webhooks, never on the buyer's redirect back [26][28].
- *(inference)* **Make `OrderPlaced` a product.** It needs per-merchant signing secrets with rotation, at-least-once delivery, retry with backoff, an idempotency key, auto-disable plus alerting, and manual replay. Split `order.created` from `order.paid`, as Tito does [20].
- *(inference)* **Make the merchant-signed buyer token our analogue of Queue-it's token, in reverse.** Keep it short-lived, signed (HMAC per merchant or JWT), bound to drop and customer IDs, and verified without a call back to the merchant. Enforce per-customer limits on the merchant's customer ID, with OTP phone as a secondary key against multi-account abuse (a gap Droppable's reviewers raised [2]).
- *(inference)* **Optional order validation webhook back to us.** This lets merchants who also sell the same SKU on their own store cancel duplicates, as CrowdHandler does [11].

## Sources

1. https://apps.shopify.com/fanfare — Fanfare listing: formats, theme block + checkout rule, permissions, pricing.
2. https://apps.shopify.com/droppable — Droppable listing: queue, access conditions, cart validation, plan limits, review reply.
3. https://apps.shopify.com/drop-control-room — Drop Control Room listing: claim → signed token → cart validation Function.
4. https://apps.shopify.com/panagora-raffle — Panagora Raffle listing: Shopify Checkout sign-up, Shopify Payments pre-auth.
5. https://apps.shopify.com/eql-launches — EQL Shopify app listing: formats, verification, permissions, usage fees.
6. https://www.eql.com/shopify — EQL Shopify page: access controls, pay upfront or after selection.
7. https://www.eql.com/media/eqls-shopify-app-is-here — EQL Shopify app announcement.
8. https://support.eql.com/hc/en-us/articles/58557504549273-New-payment-flow-on-select-draws-through-EQL-s-Shopify-App and https://support.eql.com/hc/en-us/articles/56820000967449-Why-Did-I-See-a-Charge-for-a-Launch-I-Didn-t-Win — **returned 403**. Facts used come only from search-result excerpts and are unverified. (www.eql.com/faqs redirects to the same blocked help centre.)
9. https://www.eql.com — EQL homepage: Run Fair, EQL App for fans, Shopify the only platform named.
10. https://www.crowdhandler.com/docs/integrations/shopify/crowdhandler-shopify-app-overview — CrowdHandler Shopify app overview (plus search summary of its integration docs).
11. https://www.crowdhandler.com/docs/integrations/shopify/crowdhandler-shopify-app-configure-anti-cheat-stock-syncing — anti-cheat, capture modes, order tags, stock sync.
12. https://www.crowdhandler.com/docs/integrations/shopify/crowdhandler-shopify-app-enabling-destroy-session-on-checkout — destroy session on checkout.
13. https://www.crowdhandler.com/docs/80001141240-shopify-anti-cheat-checkout-validator — fetch returned only a nav index. Signature facts come from a search-result excerpt.
14. https://queue-it.com/developers/how-queue-it-works — Queue-it redirect/token flow and integration types.
15. https://queue-it.com/traffic-control-shopify/ — Queue-it for Shopify, comparison against Shopify's throttle (vendor claims).
16. https://www.eventbrite.com/features/ticket-widget/ — Eventbrite widget: snippet, no redirect, Eventbrite Payment Processing.
17. https://wordpress.org/plugins/wp-eventbrite-embedded-checkout/ — third-party plugin documenting the iframe/popup mechanics.
18. https://www.eventbrite.com/platform/docs/embedded-checkout and support.eventbrite.com embedded-checkout article — returned a title only or 403. Not used.
19. https://ti.to/developers — Tito widget, Admin API, webhooks overview.
20. https://go.tito.io/docs/account/webhooks — Tito webhook events, signing, retries, auto-disable.
21. https://www.tickettailor.com/sell-tickets-with-stripe/ — Ticket Tailor: payments go directly to the organiser's Stripe.
22. https://www.tickettailor.com/en-us/developers — Ticket Tailor embed, API and webhooks overview (developers.tickettailor.com returned a title only).
23. https://razorpay.com/docs/payments/magic-checkout/shopify.md — Magic Checkout for Shopify: replaces checkout, creates Shopify order, Live key, fallbacks.
24. https://razorpay.com/docs/payments/magic-checkout/shopify/features.md — "not placed" orders, stock-mismatch refund option, Magic SSO.
25. https://razorpay.com/docs/partners/technology-partners/onboard-businesses/integrate-oauth/ — Razorpay partner OAuth.
26. https://docs.stripe.com/payments/checkout/how-checkout-works.md?payment-ui=stripe-hosted — Checkout lifecycle, expiry, webhooks.
27. https://docs.stripe.com/payments/checkout/managing-limited-inventory.md?ui=full-page — `expires_at` 30 min to 24 h, manual expire, `checkout.session.expired`.
28. https://docs.stripe.com/connect/direct-charges.md?platform=web&ui=stripe-hosted — direct charges, `Stripe-Account`, application fees, refunds.
29. https://help.shopify.com/manual/sell-online/frenzy — Shopify flash-sale preparation guide.
30. https://help.shopify.com/en/manual/checkout-settings/bot-protection — Shopify Plus bot protection.
31. https://shopify.dev/docs/api/functions/latest/cart-and-checkout-validation — Cart and Checkout Validation Function API.
32. https://eql.com/media/fresh-features-this-month-november — EQL product post (Dec 2023): winner transactions, Shopify variant linking, inventory decrement.
- Not available: https://apps.shopify.com/raffle-publique (DROP. by Lighthouse) — the listing says the app is not currently available, so it gave no integration details.
