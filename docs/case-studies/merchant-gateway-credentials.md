# Accessing merchants' payment gateways: credentials and compliance

> Prior-art research for the hosted drop engine. Buyers pay through the **merchant's own** Razorpay or Stripe account, so we need delegated access to that account. Researched 2026-11-29 from vendor and PCI SSC docs. Facts carry a citation [n]. Anything marked **(inference)** is our own reasoning, not a vendor claim. This is not legal or QSA advice; confirm PCI scope with an acquirer or QSA.

## TL;DR

- **Yes, platforms routinely act on merchants' gateway accounts, but the norm is delegated access, not raw secret keys.** Stripe and Razorpay both offer OAuth-style partner flows built for this, so the platform never sees the merchant's secret [1][3][11][12].
- **Stripe: use Connect.** The platform calls the API with **its own** key plus a `Stripe-Account: acct_...` header [1]. In OAuth responses, Stripe marks the per-merchant `access_token` as deprecated in favour of this header [3]. **Direct charges** put the payment, refunds and disputes on the merchant's balance, so the merchant is the merchant of record [2][5].
- **Razorpay: become a Technology Partner and use OAuth.** You get a per-merchant `access_token` (about 90 days), a `refresh_token` (180 days) and a `public_token` for Checkout [12]. Partner status is requested through Razorpay support [11].
- **Platforms that store raw credentials do exist** (Spreedly, older WooCommerce setups). The direction of travel is away from it. WooCommerce made Stripe merchants re-authenticate via OAuth, citing fraud and card-testing risk from API keys [27]. Spreedly recommends Stripe *restricted* keys or Connect OAuth over secret keys [25].
- **Stripe restricted keys (`rk_`)** are Stripe's preferred key type. Its comparison table rates them safer than secret keys for third-party sharing [7]. Stripe Apps can mint one at install time [9]. They are still bearer secrets, so treat them like secret keys [7].
- **PCI: gateway API keys are not cardholder data** by the PCI SSC definitions (inference from [30]). What keeps us near SAQ A territory is that **no PAN, CVV or other card data ever touches our pages, servers or logs**: we use only gateway-hosted pages or iframes [28][29][31].
- **Our hosted checkout page still matters for PCI.** If it embeds a gateway iframe, the page itself must be protected against script attacks (SAQ A, v4.0.1, from 31 Mar 2025) [32][33]. A full redirect to a gateway-hosted page avoids that specific criterion [33].
- **Whatever tokens we do hold** (Razorpay OAuth tokens, any fallback keys) go in envelope encryption under a KMS key, with per-merchant encryption context, audited decrypts, and nothing in logs [34][35][36][38].

## Option ladder (best → worst)

### 1. Gateway-sanctioned delegated access: platform key plus an account header (best)

**Stripe Connect.** Server-side, the platform authenticates with its own secret or restricted key and adds `Stripe-Account: {acct_id}` to act on a connected account. This works for PaymentIntents, refunds and other resources [1].

- **Linking an existing merchant account.** Connect OAuth (`connect.stripe.com/oauth/authorize`, then `POST /oauth/token`) returns `stripe_user_id`. Platforms must request `read_write`; `read_only` is reserved for extensions [3]. The response's `access_token`, `refresh_token` and `stripe_publishable_key` are all marked deprecated, and Stripe points you to the `Stripe-Account` header instead [3].
- **Revoking access.** `POST /oauth/deauthorize` revokes access [3], and an `account.application.deauthorized` event notifies the platform [5].
- **Account models.** Standard, Express and Custom are now labelled legacy. New platforms are steered to Accounts v2 or v1 controller properties [4]. In the legacy table, Standard accounts support direct charges only, and the connected account carries fraud and dispute liability on direct charges [4].
- **Charge types** [2]:
  - **Direct charge.** The charge lives on the connected account. Refunds and chargebacks debit the connected account, funds settle in its country, and the platform can take an `application_fee`. Stripe says this suits SaaS-style platforms whose merchants' customers often don't know the platform exists.
  - **Destination charges and separate charges & transfers.** The charge lives on the **platform** balance. Refunds and disputes debit the platform. `on_behalf_of` makes the connected account the business of record for descriptor and settlement purposes.
- **Webhooks.** One Connect-scoped endpoint, with `connect=true` when created via the API, receives connected-account events. Each event carries a top-level `account` field. Direct-charge payment, refund and dispute events arrive in this scope [5]. The signing secret is per endpoint, not per merchant [5][6].
- **Pros:** no per-merchant secret to store, only `acct_...` IDs (inference from [1][3]); the merchant can revoke access; Stripe handles onboarding and KYC on Stripe-dashboard accounts [4].
- **Cons:** you must register and operate as a Connect platform; behaviour differs by account configuration [4].

**PayPal (brief).** Sellers grant permission during partner onboarding, and the Partner Referrals API can prefill that onboarding [21]. The partner then calls APIs with its own credentials plus a `PayPal-Auth-Assertion` JWT identifying the merchant (`iss` = partner client ID, plus `payer_id`). This needs the merchant's prior consent [22].

**Adyen for Platforms (brief).** It onboards a platform's users and processes and splits payments for them [23]. The overview page doesn't say who is merchant of record. It is a platform-owned model, closer to Stripe destination charges than to bring-your-own-account (inference).

### 2. Gateway-sanctioned OAuth with per-merchant tokens

**Razorpay OAuth (Technology Partners).**

- **Why it exists.** It lets a partner act on a business's account without needing the key secret, or in Razorpay's words, "without them having to compromise their API key secret" [11].
- **Who can use it.** Razorpay has Service Partners and Technology Partners. Everyone starts as a Service Partner and requests a switch [14]; Technology Partner sign-up goes through Razorpay support [11]. Only an Owner can create the OAuth app. Each app gets a development and a production `client_id`/`client_secret` [12].
- **Flow** [12]:
  - Redirect the merchant to `auth.razorpay.com/authorize` with scope `read_only` or `read_write` (`rx_*` scopes exist for RazorpayX) and a CSRF `state`.
  - Exchange the code at `auth.razorpay.com/token` for `access_token`, `refresh_token`, `public_token` and `razorpay_account_id`.
  - The access token expires about every 90 days. The refresh token lasts 180 days and rotates on use (the old one dies immediately). Revoke via `auth.razorpay.com/revoke`.
- **Usage** [12]:
  - Server calls use `Authorization: Bearer <access_token>` instead of key_id/secret.
  - Checkout uses `public_token` as its `key`.
  - Payment signatures are verified with the app's `client_secret`.
- **Webhooks.** `account.app.authorization_revoked` fires when the merchant revokes access, and its payload carries `account_id` [12][13].
  - The Razorpay SDK documents an account-scoped webhook-create call taking `url`, `secret` and `events` (e.g. `payment.captured`, `refund.created`) for a sub-merchant `accountId` [17]. **Uncertain:** that doc does not say which credential authorises the call. The OAuth "subscribe to webhooks" page returned 404, and the partner webhook pages we could read cover only onboarding events [13]. Confirm with Razorpay before relying on payment webhooks for OAuth merchants.
- **Razorpay Route** is a different model. The platform collects payments and splits them to Linked Accounts, with turnover eligibility thresholds [19]. Money passes through the platform's account (inference from [19]), which contradicts our "never through us" goal.

**Stripe Apps OAuth.** This is a separate flow for third-party apps. Access tokens last 1 hour, refresh tokens last 1 year and roll on use, and the refresh token must be stored securely server-side [10]. It is relevant only if we build a Stripe App rather than a Connect platform (inference).

### 3. Scoped keys handed over by the merchant

**Stripe restricted keys (`rk_live_...`).**

- **Scope.** Per-resource None/Read/Write permissions, including a permission for acting on connected accounts [7]. Stripe recommends them over secret keys, especially for third parties and AI agents, but says to protect them like secret keys [6][7]. Access policies (IP, ASN or country) can limit where a key works [6].
- **Stripe Apps "RAK authentication"** generates a restricted key with exactly the app's declared permissions when the merchant installs. Stripe positions it as a replacement for integrations that used to ask users for their secret key. The merchant still copies the key to the partner [9].
- **In practice.** Spreedly accepts a secret key, a restricted key (recommended) or a Connect OAuth `access_token` as the Stripe gateway `login` [25].

**Razorpay.** We found **no documented scoped or restricted key type**. The authentication page says only one key set is valid at a time, and rolling it requires updating every integration that uses it [15]. So a merchant handing over keys gives full API access, and rotating the key breaks their other integrations (inference from [15]).

### 4. Raw full-power secret keys (worst)

The merchant pastes `sk_live_...`, or Razorpay `key_id`/`key_secret`, into our dashboard.

- **What vendors say.** Stripe calls secret keys account credentials that can make charges and read customer data. It discourages using them for new use cases and rates handing one to a third party as giving that party full control [7][8]. Razorpay says not to share the secret with anyone [15].
- **WooCommerce's history.** Manual keys historically lived in the merchant's own DB (`woocommerce_stripe_settings` option). WooCommerce now requires OAuth re-authentication and tells merchants to remove or roll leftover keys [27].

## How credential-storing platforms protect secrets

- **Spreedly (orchestration).**
  - Gateways are created once via `POST /v1/gateways` with gateway-specific credentials, and transactions afterwards reference only a gateway **token** [24].
  - Its Trust Center describes AES-256 encryption of vault records, a separate random key per record, each record key wrapped by an RSA-2048 key, MFA and RBAC, logging with alerting, PCI DSS Level 1, and SOC 2 Type 2 [26]. It does **not** say whether gateway credentials specifically use this vault, or where the RSA key lives [26].
- **Primer.** Its connections overview says processors are connected in the Primer Dashboard but doesn't describe credential handling, so we found no claim to report.
- **Juspay.** Not researched.
- **Stripe's guidance for anyone holding Stripe keys** [6][8]:
  - Use a secrets vault (AWS Secrets Manager, GCP Secret Manager, Azure Key Vault, HashiCorp Vault), with audit logs, rotation and instant revocation.
  - Least privilege, using restricted keys per service.
  - Access policies on live keys.
  - Periodic rotation, with a 7-day grace period on dashboard rotation.
  - Secret scanning and pre-commit hooks.
  - Never put keys in code, email or chat.
- **Envelope encryption** (general pattern):
  - Encrypt data with a data key (DEK), wrap the DEK with a KMS key that never leaves the HSM, and store the wrapped DEK next to the ciphertext [34][36].
  - GCP recommends a fresh DEK per write, never sharing a DEK across users, AES-256-GCM, and regular rotation of the key-encryption key (KEK) [36].
  - AWS **encryption context** is non-secret AAD that is cryptographically bound to the ciphertext, logged in CloudTrail, and usable in key-policy conditions. It must not contain secrets [35].
- **HashiCorp Vault Transit** is encryption-as-a-service: Vault does not store the data [37].
  - Keys are versioned, and `rewrap` re-encrypts without exposing plaintext.
  - Derived keys take a caller-supplied context; per-tenant context is our suggested use (inference).
  - The datakey endpoint supports envelope encryption, and Vault lists it as Enterprise.
- **OWASP** [38]:
  - Centralise secrets and grant least-privilege access per secret.
  - Rotate and revoke secrets, with expiry where possible.
  - Log who accessed which secret, with tamper-resistant audit logs.
  - Never log secret values, and avoid environment variables for secrets where possible.
- **Webhook secrets** are separate from API keys [6].
  - Stripe uses one signing secret per endpoint [6].
  - Razorpay signs with HMAC-SHA256 using the webhook secret over the **raw** body, sends a unique `x-razorpay-event-id` for de-duplication, and expects duplicate deliveries [16].

## PCI DSS: what's in scope, what keeps us out of scope

- **Definitions** [30]:
  - **Cardholder data (CHD):** the PAN, optionally with name, expiry and service code.
  - **Sensitive authentication data (SAD):** e.g. CVV, track data, PIN.
  - **Account data:** CHD and/or SAD.
  - **CDE:** the people, processes and systems that store, process or transmit CHD or SAD, plus anything with unrestricted connectivity to them.
  - **(inference)** Gateway API keys and OAuth tokens are none of these, so storing them does not by itself put us in the CDE. They are still high-value credentials that can move merchants' money [8], and our auditors may treat systems holding them as security-relevant. We have no PCI SSC statement on this point.
- **Data Stripe calls safe to store.** Card brand, last 4 digits, expiry, and anything returned by Stripe's API are outside PCI scope [28].
- **SAQ A eligibility (e-commerce)** [31][32]:
  - All account-data functions are outsourced to PCI DSS-validated third parties.
  - No electronic storage, processing or transmission of account data on the merchant's systems.
  - **All** elements of the payment page come from the validated provider. If any element originates from the merchant's site, the merchant is not SAQ A eligible [31].
  - Stripe says Checkout and Elements host card inputs in iframes on Stripe's domain and qualify for SAQ A [29].
  - Razorpay holds PCI DSS Level 1 [20]. The Checkout docs we read say payment details are sent to Razorpay [18] but don't spell out the iframe or SAQ mapping. **Verify before relying on it.**
- **SAQ A v4.0.1 change (effective 31 Mar 2025)** [32][33]:
  - Requirements 6.4.3, 11.6.1 and 12.3.1 were removed from SAQ A.
  - A new eligibility criterion was added: the site must not be susceptible to script attacks that could affect the e-commerce system.
  - The criterion applies when the page **embeds** a provider's iframe or form. It does not apply to full **redirects** or fully outsourced flows such as emailed payment links [33].
  - It can be met with 6.4.3/11.6.1-style controls, or with written confirmation from the provider [33].
  - The underlying PCI DSS requirements are unchanged [32].
- **Our position (inference).** Merchants redirect buyers to *our* hosted checkout, so our page is effectively the merchant's e-commerce page. Its integrity affects the merchant's SAQ eligibility, and we likely act as a third-party service provider to them. Confirm with a QSA.
- **Never touch:**
  - PAN or CVV in any form (no custom card inputs, proxying, logging, or analytics/session-replay on payment frames).
  - Any self-built card form.
  - Third-party scripts on the payment page beyond the gateway's own.

## Implications for our design

1. **Stripe → Connect platform, direct charges, existing merchant accounts linked by OAuth** (inference from [1][2][3][5]).
   - Store only `stripe_account_id` and connection status.
   - Call Stripe with **our own restricted key** (PaymentIntents and Refunds write, Connect OAuth write) plus `Stripe-Account` [1][3][7].
   - Use one Connect webhook endpoint and route events by `event.account` [5].
   - The merchant is merchant of record, and refunds and disputes hit their balance [2].
   - Check whether Accounts v2 changes the onboarding path for new platforms [4].
2. **Razorpay → apply for Technology Partner and use OAuth `read_write`** [11][12][14].
   - Store per merchant: `razorpay_account_id`, plus `access_token` and `refresh_token`, both envelope-encrypted.
   - `public_token` goes to Checkout and is not secret (inference from [12]).
   - Run a background refresher well before 90 and 180 days, with single-flight refresh, because the old refresh token dies immediately [12].
   - Handle `account.app.authorization_revoked` [13].
   - **Open question:** how OAuth partners receive `payment.captured`/`refund.*` for sub-merchants [17]. Until confirmed, reconcile by polling the Orders/Payments APIs, which Razorpay suggests when a webhook is late (https://razorpay.com/docs/webhooks/).
3. **Fallback if partner approval stalls: merchant-provided keys, clearly labelled higher-risk.**
   - **Stripe:** accept only `rk_` keys with a published minimal permission list (Spreedly's list is a reference [25]).
   - **Razorpay:** full key_id/key_secret is the only documented option [15]. Warn merchants that rotation affects their other integrations.
4. **Secret storage.**
   - Use a `merchant_credentials` table with: ciphertext, wrapped DEK, KMS key ID, `key_version`, `created_at`, `last_used_at`, `revoked_at`.
   - Generate a fresh DEK per write and bind encryption context `{merchant_id, gateway, purpose}` [35][36]. Alternatively use Vault Transit with a per-merchant derived context [37].
   - Only the payment worker's IAM role may call Decrypt.
   - Log every decrypt (CloudTrail or Vault audit) and alert on anomalies [35][38].
   - Never return secrets via our API, and never log them or put them in env vars or traces [38].
   - Rotate the KEK regularly and rewrap [36][37].
5. **Webhooks.**
   - Stripe: one endpoint secret [5].
   - Razorpay: if we create per-merchant webhooks, generate a **unique secret per merchant** and store it encrypted (inference; the `secret` parameter exists per [17]).
   - Verify signatures over the raw body and de-duplicate on event ID [16].
6. **Checkout page.**
   - Prefer a **redirect to the gateway-hosted page**: Stripe Checkout, or Razorpay hosted options if suitable.
   - If we embed Elements or Razorpay Checkout, implement a strict CSP, a script inventory and tamper detection on that page (6.4.3/11.6.1-style), or get the provider's written confirmation [33].
   - Verify payments server-side: Razorpay signature [12][18], Stripe webhooks [5].

## Sources

1. https://docs.stripe.com/connect/authentication — Stripe-Account header with the platform key for connected-account API calls.
2. https://docs.stripe.com/connect/charges — direct vs destination vs separate charges; fees, refunds, disputes, `on_behalf_of`.
3. https://docs.stripe.com/connect/oauth-reference — Connect OAuth endpoints; read_write requirement; deprecated access_token; deauthorize.
4. https://docs.stripe.com/connect/accounts — legacy Standard/Express/Custom types, liability table, controller-properties recommendation.
5. https://docs.stripe.com/connect/webhooks.md?accounts-namespace=v1 — Connect webhook scopes, `account` field, events per charge type.
6. https://docs.stripe.com/keys — key types, restricted-key recommendation, access policies, rotation, webhook secrets separate.
7. https://docs.stripe.com/keys/restricted-api-keys — RAK permissions, third-party sharing comparison, one key per service.
8. https://docs.stripe.com/keys-best-practices — secrets vault, least privilege, rotation, scanning, compromised keys.
9. https://docs.stripe.com/stripe-apps/api-authentication/rak — Stripe Apps that mint a permissioned restricted key on install.
10. https://docs.stripe.com/stripe-apps/api-authentication/oauth — Stripe Apps OAuth; 1-hour access and 1-year rolling refresh tokens.
11. https://razorpay.com/docs/partners/technology-partners/onboard-businesses/integrate-oauth.md — Razorpay OAuth purpose; Technology Partner sign-up.
12. https://razorpay.com/docs/partners/technology-partners/onboard-businesses/integrate-oauth/integration-steps.md — scopes, token exchange, lifetimes, refresh, revoke, public_token, revocation webhook.
13. https://razorpay.com/docs/webhooks/partners/oauth.md — `account.app.authorization_revoked` payload.
14. https://razorpay.com/docs/partners/ — Service vs Technology Partner types.
15. https://razorpay.com/docs/api/authentication/ — Basic auth with key_id/key_secret; one valid key set; regenerate/roll.
16. https://razorpay.com/docs/webhooks/validate-test.md — HMAC-SHA256 webhook signature, raw body, event-id de-duplication.
17. https://github.com/razorpay/razorpay-php/blob/master/documents/webhook.md — SDK call to create webhooks on a sub-merchant account (url, secret, events).
18. https://razorpay.com/docs/payments/payment-gateway/web-integration/standard/integration-steps/ — orders, Checkout, server-side signature verification.
19. https://razorpay.com/docs/payments/route/ — Route split-payment model and eligibility.
20. https://razorpay.com/docs/security/ — Razorpay PCI DSS Level 1; merchant must secure keys.
21. https://developer.paypal.com/docs/multiparty/seller-onboarding/ — PayPal seller onboarding and permission grant.
22. https://developer.paypal.com/api/rest/requests/ — `PayPal-Auth-Assertion` header.
23. https://docs.adyen.com/platforms/ — Adyen for Platforms overview.
24. https://developer.spreedly.com/docs/create-gateways-and-receivers — Spreedly gateway creation and gateway tokens.
25. https://developer.spreedly.com/docs/stripe-gateway-guide — Spreedly accepts Stripe secret, restricted (recommended) or OAuth token.
26. https://www.spreedly.com/trust-center — Spreedly encryption (AES-256, per-record keys, RSA wrap), access control, PCI L1.
27. https://woocommerce.com/document/stripe/admin-experience/updated-requirements-for-stripe-plugin-mid-2025/ — WooCommerce OAuth re-auth requirement; leftover stored keys.
28. https://docs.stripe.com/security/guide — Stripe PCI shared responsibility; out-of-scope data; TLS; CSP; webhook verification.
29. https://stripe.com/guides/pci-compliance — Checkout/Elements map to SAQ A; Stripe.js v2 form maps to SAQ A-EP.
30. https://www.pcisecuritystandards.org/glossary/ — definitions of account data, CHD, SAD, CDE.
31. https://www.pcisecuritystandards.org/faqs/1292/ — SAQ A vs A-EP for redirect, iframe, direct post, JS forms.
32. https://blog.pcisecuritystandards.org/important-updates-announced-for-merchants-validating-to-self-assessment-questionnaire-a — SAQ A v4.0.1 changes and eligibility.
33. https://blog.pcisecuritystandards.org/faq-clarifies-new-saq-a-eligibility-criteria-for-e-commerce-merchants — script-attack criterion: iframe vs redirect; how to meet it.
34. https://docs.aws.amazon.com/kms/latest/developerguide/kms-cryptography.html — envelope encryption; KMS keys stay in HSMs.
35. https://docs.aws.amazon.com/kms/latest/developerguide/encrypt_context.html — encryption context as AAD, CloudTrail logging, policy conditions.
36. https://docs.cloud.google.com/kms/docs/envelope-encryption — DEK/KEK best practices.
37. https://developer.hashicorp.com/vault/docs/secrets/transit — Vault Transit: versioning, rewrap, derived keys, datakey.
38. https://cheatsheetseries.owasp.org/cheatsheets/Secrets_Management_Cheat_Sheet.html — OWASP secrets lifecycle, audit, no logging.

Also read, no relevant content: https://primer.io/docs/connections/payment-methods/overview (no credential-storage details); https://razorpay.com/docs/payments/payment-gateway/web-integration/standard/ (no PCI statement); https://razorpay.com/docs/webhooks/ (no signature details; does suggest fetch APIs as a fallback for late webhooks); https://razorpay.com/docs/webhooks/partners.md and https://razorpay.com/docs/api/partners/webhooks.md (onboarding events only).
**Could not fetch:** Razorpay OAuth "subscribe-to-webhooks" page (404); PCI SSC SAQ A v4.0.1 PDF (403); PCI SSC "Best Practices for Securing E-commerce" PDF (unreadable binary); docs.spreedly.com gateway reference (redirected to the developer portal home).
