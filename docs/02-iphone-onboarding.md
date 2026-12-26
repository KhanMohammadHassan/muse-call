# 02 — iPhone Onboarding Guide (Client Handover Sheet)

Send this page directly to your client **before** your setup call so their iPhone is ready in ~5 minutes.

## 1. Create Two Free `sip.linphone.org` Accounts
Open <https://subscribe.linphone.org/register/email> (no phone number or credit card required):
- **Account A (Your iPhone):** `<OWNER_SIP_USER>@sip.linphone.org`
- **Account B (Your AI Agent):** `<AGENT_SIP_USER>@sip.linphone.org`

> Keep both passwords private. Each user/client owns their own accounts (BYOA).

## 2. Install 4 Free iPhone Apps
- **Linphone** (App Store, free)
- **Bark** ([App Store](https://apps.apple.com/app/bark-custom-notifications/id1403753865), free)
- **Telegram** (App Store, free)
- **Tailscale** (App Store, free — sign in to your tailnet)

## 3. Configure Linphone on iPhone
| Setting | Required Value | Why |
|---|---|---|
| Account | `<OWNER_SIP_USER>@sip.linphone.org` | Receives CallKit calls & calls your agent back |
| Transport | **TLS** | Encrypted SIP signaling (port 5061) |
| Push Notifications | **ON** | Wakes locked / force-killed iPhone via Apple PushKit |
| CallKit | **ON** | Full-screen native iPhone call UI |
| Settings → Call → Media Encryption | **`SRTP`** *(NOT ZRTP, NOT None)* | Matches `baresip` `srtp-mand` (prevents `488 Not Acceptable Here`) |

> **Tip for repo maintainers:** Place redacted screenshots with red numbered callouts in `docs/media/iphone-linphone-1.png` and `docs/media/iphone-bark.png` and embed them here for zero-ticket client handovers.

## 4. Configure Focus / Do Not Disturb
- iOS **Settings → Focus** → (Work / Sleep / DND) → **Allowed Apps** → add **Linphone** and **Bark**.

## 5. Configure Bark (Backup Critical Alert)
- Open **Bark** → allow **Notifications** and **Critical Alerts** → copy your personal device key (`<BARK_KEY>`).

## 6. Create Your Private Telegram Bot
1. Message **`@BotFather`** → send `/newbot`.
2. Copy your `<TELEGRAM_BOT_TOKEN>`.
3. Open your new bot and send `hi` once so the installer can auto-detect your `TELEGRAM_CHAT_ID`.

## 7. Inbound Calling (Call Your AI Anytime)
Save `<AGENT_SIP_USER>@sip.linphone.org` as a favorite contact in **Linphone** (e.g., *"My AI"*). Tap to call anytime, speak your instruction, and say **`"hang up"`** when finished — your transcript goes straight to your agent webhook and Telegram!
