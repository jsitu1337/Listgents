# Listgents

An AI agent layer for realtors. Leads arrive from Zillow, Realtor.com, email
and text; the agent reads each one against the realtor's CRM, drafts a reply
in their voice, and the realtor approves it from their phone. It also answers
questions about their book of business ("who should I call today?").

**Every API key can stay blank.** Each missing key switches that part into a
dummy mode, so the whole system runs locally with fake data:

| Missing key | What happens instead |
| --- | --- |
| `ANTHROPIC_API_KEY` | A rule-based stand-in answers the same calls Claude would (crude, but every path works) |
| `RESEND_API_KEY` (or `POSTMARK_SERVER_TOKEN`) | Emails are logged to the outbox on the Dev page, not sent |
| `TWILIO_ACCOUNT_SID` / `TWILIO_AUTH_TOKEN` | Texts are logged to the outbox, not sent |
| `RESEND_WEBHOOK_SECRET` | Resend's inbound webhook is accepted unsigned (dev mode only; refused in production) |
| `POSTMARK_INBOUND_USER` / `PASSWORD` | Postmark's inbound webhook is accepted without auth (dev mode only) |
| `NOTIFY_EMAIL` | Early-access requests are saved but nobody is emailed |
| `TWILIO_AUTH_TOKEN` | Inbound text webhook is accepted without a signature (dev mode only) |
| `FOLLOWUPBOSS_SYSTEM` | Contacts come from Listgents' own database |

## Run it locally

```bash
pip install -e ".[dev]"
listgents serve            # http://127.0.0.1:8000
```

1. Open `/dev` and click **Send all 6 sample leads**. They go through the same
   code the Postmark and Twilio webhooks use.
2. Open `/login` and click **Sign in as Alex** (dev mode only; normally a
   one-time sign-in link is emailed, and in test mode it lands in the outbox).
3. The inbox lists what's waiting, most urgent first. Open one, edit the
   draft, press **Send**, and see it in the Dev page's outbox.
4. In **Settings**, switch to *Auto-send safe replies* and send a showing
   request from `/dev`: it goes out on its own.

You can also hit the real webhook URLs with curl:

```bash
curl -X POST localhost:8000/webhooks/postmark/inbound -H 'Content-Type: application/json' \
  -d '{"From":"leads@premieragent.zillow.com","Subject":"New Zillow lead","MailboxHash":"alex-demo",
       "MessageID":"t1","TextBody":"Name: Pat\nEmail: pat@example.com\nMessage: Can I tour it Saturday?"}'
curl -X POST localhost:8000/webhooks/twilio/sms \
  -d To=+15105550199 -d From=+15105550101 -d Body='Can we see 1812 Grand St Saturday?' -d MessageSid=SM1
```

Data lives in `.listgents/listgents.db` (SQLite). Delete it, or use **Reset
database** on the Dev page, to start over.

## How it fits together

```
Lead email ─► Postmark inbound ─┐
                                ├─► Web service ─► raw message + job ─► Worker ─► Claude (or mock)
Lead text  ─► Twilio number ────┘   (answers fast)                        │
                                                                          ├─ auto-send (safe only) ─► Postmark / Twilio
                                                       Realtor's phone ◄──┴─ review alert ─► approve / edit / reject
```

| Path | Job |
| --- | --- |
| `src/listgents/app/web.py` | FastAPI: webhooks (Postmark, Twilio with signature check), magic-link login, inbox, approve/edit/reject, settings, briefing, dev tools |
| `app/ingest.py` | Webhook payload → raw message + inquiry + job. Unwraps hand-forwarded emails, handles STOP / START / HELP |
| `app/worker.py` | Claims jobs from the `jobs` table (Postgres `SKIP LOCKED`), retries 3 times with backoff |
| `app/service.py` | Per-inquiry work: match, triage, draft, guardrails, then auto-send, alert the realtor, or ignore |
| `app/senders.py` | Postmark and Twilio clients, or dry run; every message is recorded in `messages_out` |
| `app/db.py` | Tables: realtors, channels, crm_connections, contacts, activities, listings, deals, raw_messages, inquiries, messages_out, consents, events, jobs |
| `app/mock_llm.py` | The rule-based stand-in for Claude |
| `connectors/followupboss.py` | Follow Up Boss: read people, notes, calls, deals; write notes. **Not yet tested against a live account** |
| `inbox/` | Parsers, triage and draft prompts, guardrail rules (shared by the CLI and the service) |
| `agent.py`, `tools.py` | The read-and-summarize agent behind the Briefing page |

Every query is scoped to the signed-in realtor. Texts are only sent to people
who texted first or opted in, and STOP is honored. All forms carry a CSRF
token. CRM API keys are stored encrypted with `APP_SECRET`.

## Going live

### Database

The schema is managed with Alembic migrations in `src/listgents/migrations/versions/`.

- `listgents migrate` applies pending migrations. The web service and worker also do this on
  start (`AUTO_MIGRATE`, on by default); a Postgres advisory lock makes sure only one process
  migrates at a time. Set `AUTO_MIGRATE=false` to run migrations yourself as a release step;
  the app then refuses to start on an out-of-date schema.
- `listgents makemigration "add foo"` writes a new migration from model changes in `app/db.py`.
  Read it before committing. **Any new table needs `ENABLE ROW LEVEL SECURITY`** (see 0002).
- An old local database made before migrations existed is adopted automatically.

Migration `0002` turns on row-level security for every table and revokes access from Supabase's
`anon` and `authenticated` roles. The app connects as the table owner, so it's unaffected, but
Supabase's auto-generated REST and GraphQL APIs can't read anything, even with the public key.

**Supabase:** create a project, open **Connect > ORMs**, copy the Session pooler URL (port 5432)
into `DATABASE_URL`, and start the app. Use the database password, not the anon or service key.

**Local Postgres:** `docker compose up --build` runs Postgres, the web service and the worker.

### Everything else

1. `DEV_MODE=false`, a long random `APP_SECRET`, `APP_BASE_URL` set to the public https URL,
   `DATABASE_URL` as above.
2. Run two processes from the Dockerfile image: the web service (default command) and
   `listgents worker` with `RUN_WORKER_IN_PROCESS=false`.
3. Email, with Resend (preferred) or Postmark. Resend: verify your domain, set
   `RESEND_API_KEY` and `DEFAULT_FROM_EMAIL` (an address on that domain), add a webhook for
   `email.received` pointing at `https://your-host/webhooks/resend`, and set
   `RESEND_WEBHOOK_SECRET` (the webhook's `whsec_...` signing secret) and
   `RESEND_INBOUND_ADDRESS` (e.g. `reply@<id>.resend.app`). An agent's own address on another
   domain is sent as "Name via Listgents <DEFAULT_FROM_EMAIL>" with Reply-To set, since Resend
   only sends from verified domains. Postmark instead: point the inbound stream's webhook at
   `https://USER:PASS@your-host/webhooks/postmark/inbound` and set `POSTMARK_INBOUND_ADDRESS`.
   Each realtor forwards leads to `<inbound-address>+<their hash>@...` (shown in Settings).
   Emails to vendors carry a Reply-To of `<inbound-address>+<hash>--q<quote>@...`, so vendor
   replies come back already matched to their quote.
4. Twilio: set the number's incoming-message webhook to
   `https://your-host/webhooks/twilio/sms`. Register A2P 10DLC first. Texts from a number on a
   realtor's vendor list are read as vendor replies, everything else as leads.
5. Each realtor sets their alert phone, sending address, text number and
   (optionally) Follow Up Boss key in Settings.

## Vendor replies

Vendor emails and texts go to a vendor inbox, not the lead pipeline (`app/vendor_inbox.py`):

1. **Match** the reply to an open request or booking: the tagged Reply-To address, else the
   vendor's only open request, else a listing address in the message, else Claude's pick
   (always sent for review).
2. **Read** it with Claude's `record_vendor_reply` tool: intent (quote, pass, confirm,
   reschedule, question), price, earliest date, days, what's included, confidence.
3. **Apply** when it's safe: a clear single price is recorded and the auto-book rule runs; a
   pass marks the quote and asks other vendors if nobody is left; a booked vendor's confirmation
   is logged; a question drafts a reply for the realtor to finish.
4. **Review** everything else in **Needs you > Vendor replies to check**: price ranges, unclear
   wording, a new price from a booked vendor, a booked vendor backing out, date changes, and
   anything the worker failed to read after 3 tries. Nothing a vendor sends is ever dropped.

Each task page shows the full conversation with each vendor. In dev mode, **Dev: send a vendor
reply through the real inbox** on a task page pushes a typed message through the real webhook
code and worker.

## Proactive loop and prompts

The worker runs a check every 15 minutes (`SWEEP_MINUTES`; `listgents sweep` runs it once, and
`--at` pretends it's another time). It follows up with vendors who haven't answered (twice, then
asks the next vendor), checks in the day before a booked visit, raises heads-ups in Needs you
(late, tight, should have finished, starting soon with nobody booked) that clear themselves when
fixed, and sends the agent a morning summary. Each check fires once (`nudges` table). Messages to
vendors respect the agent's quiet hours. Details: `src/listgents/prompts/playbook.md`, code in
`app/proactive.py`.

What the agent writes is driven by markdown prompts in `src/listgents/prompts/` (see its README).
Without `ANTHROPIC_API_KEY` a rule-based stand-in answers with templates; with the key, the same
prompts go to Claude. Either way, `app/writer.py` rejects any draft with a price or date that isn't
in the facts, falls back to the template, and adds the signature itself.

In dev mode, **Needs you > Dev: run the proactive check** runs it now or as if hours or days later.

## Phone links and urgent alerts

Urgent problems text the agent right away (held during their quiet hours): a booked vendor backs
out, a booked vendor changes their price, a listing is going to miss its go-live. Each text links
to a small page where they can act without signing in, for example "Cancel their booking and ask
others". The morning summary links to a page listing everything waiting, and each item opens a page
to read, edit and send (or not send) that one message.

Links are short signed tokens (`secrets.short_sign`) scoped to one message, one heads-up or the
agent's queue, and they expire (7 days, 3 days, 36 hours). Code: `app/alerts.py`, `app/web_mobile.py`.

## Landing page

`/` is the public landing page (`templates/landing.html`, `app/web_landing.py`). Visitors see it with
**Sign in** at top right (to `/login`); signed-in agents go straight to `/listings`. Its early-access
form saves to the `pilot_requests` table (one row per email; a hidden field turns bots away). The page's
screenshots live in `app/static/landing/` and are served from `/static`.

## Account

`/account` holds the realtor's own settings, in five tabs:

- **Profile**: name, cell, brokerage, license, signature, time zone. Changing the sign-in email sends
  a confirmation link to the new address and a heads-up to the old one. "Sign out of all devices"
  bumps `realtors.session_epoch`, which every session cookie carries.
- **Notifications**: urgent alerts and where they go (text or email), the morning summary, quiet
  hours. Each realtor's time zone drives the sweep and alerts (falls back to `APP_TIMEZONE`).
- **Connections**: the older `/settings` page (lead channels, CRM, reply mode).
- **Plan and billing**: the plan (free pilot for now), this month's usage, and where Stripe
  checkout plugs in once billing opens. No card details ever touch Listgents.
- **Legal and your data**: accept the current terms, download everything as JSON, or delete the
  account. Deleting stops every message for the account at once (`senders.ACCOUNT_PURPOSES` are the
  only exceptions), signs out everywhere, and leaves 30 days to change your mind.

`/terms` and `/privacy` are public, since Twilio's A2P review asks for them. They're drafts: have a
lawyer review them before launch, and set `LEGAL_NAME`, `SUPPORT_EMAIL` and `GOVERNING_STATE`. Bump
`account.TERMS_VERSION` when they change materially; signed-in realtors then see a banner asking them
to accept again. Code: `app/account.py`, `app/web_account.py`.

## Command line

The original CLI still works on the bundled sample files:

```bash
listgents --today 2026-12-01 brief | stale | pipeline
listgents --today 2026-12-01 contact "Linda Park"
listgents --today 2026-12-01 inbox [--mode auto_safe]
listgents serve | worker | sweep [--at TIME] | migrate | makemigration "msg" | seed
```

## Tests

```bash
pytest     # 120 tests, no network, no keys
TEST_DATABASE_URL=postgresql://...  pytest tests/test_migrations.py   # also on a throwaway Postgres
```
