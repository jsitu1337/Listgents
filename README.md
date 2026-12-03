# Real

An AI agent layer for realtors. Leads arrive from Zillow, Realtor.com, email
and text; the agent reads each one against the realtor's CRM, drafts a reply
in their voice, and the realtor approves it from their phone. It also answers
questions about their book of business ("who should I call today?").

**Every API key can stay blank.** Each missing key switches that part into a
dummy mode, so the whole system runs locally with fake data:

| Missing key | What happens instead |
| --- | --- |
| `ANTHROPIC_API_KEY` | A rule-based stand-in answers the same calls Claude would (crude, but every path works) |
| `POSTMARK_SERVER_TOKEN` | Emails are logged to the outbox on the Dev page, not sent |
| `TWILIO_ACCOUNT_SID` / `TWILIO_AUTH_TOKEN` | Texts are logged to the outbox, not sent |
| `POSTMARK_INBOUND_USER` / `PASSWORD` | Inbound email webhook is accepted without auth (dev mode only) |
| `TWILIO_AUTH_TOKEN` | Inbound text webhook is accepted without a signature (dev mode only) |
| `FOLLOWUPBOSS_SYSTEM` | Contacts come from Real's own database |

## Run it locally

```bash
pip install -e ".[dev]"
real-agent serve            # http://127.0.0.1:8000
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

Data lives in `.real_agent/real.db` (SQLite). Delete it, or use **Reset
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
| `src/real_agent/app/web.py` | FastAPI: webhooks (Postmark, Twilio with signature check), magic-link login, inbox, approve/edit/reject, settings, briefing, dev tools |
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

Fill in `.env` (see `.env.example`), then:

1. `DEV_MODE=false`, a long random `APP_SECRET`, `APP_BASE_URL` set to the
   public https URL, `DATABASE_URL` pointing at Postgres (Supabase works:
   `pip install -e ".[postgres]"`).
2. Run two processes from the Dockerfile image: the web service (default
   command) and `real-agent worker` with `RUN_WORKER_IN_PROCESS=false`.
3. Postmark: point the inbound stream's webhook at
   `https://USER:PASS@your-host/webhooks/postmark/inbound`. Each realtor
   forwards leads to `<inbound-address>+<their hash>@...` (shown in Settings).
4. Twilio: set the number's incoming-message webhook to
   `https://your-host/webhooks/twilio/sms`. Register A2P 10DLC first.
5. Each realtor sets their alert phone, sending address, text number and
   (optionally) Follow Up Boss key in Settings.

## Listing coordinator (branch `listing-coordinator`)

Prep work for a listing, from signed to live on MLS, planned and kept on schedule. The
coordinator drafts every vendor and seller message; the realtor sends or edits each one.

| Page | What the realtor does there |
| --- | --- |
| `/listings` | Every listing with its projected go-live, reserve days (late / tight / on track) and what's waiting |
| `/listings/new` | Address, seller, promised go-live, what the house needs → a dependency-aware plan + drafted quote requests |
| `/listings/{id}` | Status strip (promised vs projected go-live, reserve, spend), messages waiting, quotes to decide, timeline |
| `/listings/{id}/t/{task}` | Quotes side by side with their effect on the schedule, book one, ask more vendors, move the date |
| `/actions` | "Needs you": every drafted quote request, booking, decline, reschedule and seller update, grouped by listing |
| `/vendors` | The realtor's bench by trade; preferred vendors are asked first |
| `/rules` | Approval rules: auto-book quotes at or under a dollar limit (optionally only if go-live stays on time, only preferred vendors), and send quote requests without review |
| `/listings/{id}/checklist` | What this house needs: 18 optional items in 6 groups (inspections, repairs, paint and floors, cleaning, outside, staging and media), each with details sent to vendors |
| `/listings/{id}/costs` | Per-item cost summary (quotes, booked, final invoice), totals, CSV download, and a drafted summary email to the seller |

Booking a vendor whose earliest date is late, or moving a task, pushes everything that depends on it;
booked vendors downstream get a drafted reschedule note and the seller gets a drafted update if
go-live moves. In dev mode each task page has **Dev: simulate vendor replies**, which also runs the
auto-book rule on each reply.

Auto-booking sends only the booking and the declines that go with it. Seller updates, reschedules
and cost summaries always wait for the realtor. Each listing can override the limit (or turn it
off) from its plan page.

Code: `app/coordinator.py` (plan template, schedule, drafting), `app/web_listings.py` (routes),
`app/seed_listings.py` (four demo listings in different states), `tests/test_listings.py`.

## Command line

The original CLI still works on the bundled sample files:

```bash
real-agent --today 2026-12-01 brief | stale | pipeline
real-agent --today 2026-12-01 contact "Linda Park"
real-agent --today 2026-12-01 inbox [--mode auto_safe]
real-agent serve | worker | initdb | seed
```

## Tests

```bash
pytest     # 64 tests, no network, no keys
```
