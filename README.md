# Real

An AI agent layer for realtors. It reads the data in a realtor's CRM and
turns it into short, usable summaries: who needs a call today, where each
deal stands, which leads have gone quiet, and everything about one client.

The goal is to fit inside the workflows and CRMs realtors already use rather
than ask them to adopt a new system. This first version is **read-only**.

## How it works

```
question ──► RealtorAgent (Claude) ──► tools ──► CRMConnector ──► CRM data
                    ▲                     │
                    └──── tool results ◄──┘
```

- **`connectors/`**: one adapter per CRM, all mapping onto a shared data
  model (`models.py`: Contact, Activity, Listing, Deal). For now there is
  `JsonCRMConnector`, which reads fictional sample data from
  `data/sample_crm.json`. Real CRMs plug in by subclassing `CRMConnector`.
- **`tools.py`**: read-only tools Claude can call: `search_contacts`,
  `get_contact_details`, `list_recent_activity`, `list_listings`, `list_deals`.
- **`agent.py`**: the agent loop, system prompt and ready-made requests
  (`brief`, `pipeline`, `stale`). It keeps conversation history, so
  follow-up questions work.
- **`cli.py`**: command line interface.

## Inbound inquiries (`inbox/`)

Every lead message, whether a Zillow or Realtor.com notification email, a
direct email or a text, goes through the same steps:

1. **Parse** (`parsers.py`): turn the raw email or SMS into an `Inquiry`
   (source, name, email, phone, property, message). Zillow and Realtor.com
   are recognized by sender domain. *Email layouts are approximations;
   swap in real lead emails as test fixtures before going live.*
2. **Match** (`context.py`): find the person in the CRM (email, then
   phone, then an exact unique name) and check whether the property is one
   of the realtor's own listings. Their history becomes context.
3. **Triage** (`triage.py`, Claude): summary, intent, urgency, lead
   temperature, the questions asked, and whether the realtor must handle it.
4. **Draft** (`replies.py`, Claude): a reply in the realtor's voice that
   only uses known facts, never talks price, and points fair-housing
   questions to objective sources.
5. **Guardrails + policy** (`policy.py`, plain code, no AI): flags fair
   housing topics, price or terms talk, missing SMS consent and long
   texts, then decides **auto-send**, **needs approval** or **no reply**.
   - `draft_only` (default): everything waits for the realtor.
   - `auto_safe`: a showing request with no flags and no open questions
     goes out right away, with a short "sent by Alex's assistant" note.
6. **Send or queue** (`queue.py`): everything is logged in one queue file.
   Sending is a dry run until a Twilio / email sender is connected.

```bash
real-agent --today 2026-12-01 inbox                   # draft_only
real-agent --today 2026-12-01 inbox --mode auto_safe
real-agent queue                                      # most urgent first
real-agent approve <id> --body "optional edited text"
real-agent reject <id>
```

The realtor's name, availability, tone and signature live in
`data/realtor_profile.json`.

## Quick start

```bash
pip install -e ".[dev]"
cp .env.example .env        # add your ANTHROPIC_API_KEY

# The sample data is dated late Nov 2026; pin "today" so the dates line up.
real-agent --today 2026-12-01 brief
real-agent --today 2026-12-01 stale
real-agent --today 2026-12-01 contact "Linda Park"
real-agent --today 2026-12-01 ask "Who is looking in Alameda under 1.2M?"
real-agent --today 2026-12-01 chat
```

Add `-v` to see which tools were called and how many tokens were used.

Run the tests (no API key needed; they use a fake client):

```bash
pytest
```

## Roadmap

1. ~~**Read and summarize**: briefings, contact summaries, stale lead detection.~~
2. ~~**Inbound inquiries**: parse, triage, draft, guardrails, approval queue.~~
3. **Live intake**: a lead-forwarding email address, Twilio number with webhook, and A2P 10DLC registration.
4. **Real CRM connectors**: e.g. Follow Up Boss, kvCORE/BoldTrail, Lofty (they already receive Zillow and Realtor.com leads).
5. **Real sending + write-back**: send approved replies, log them as CRM activities.
6. **Approval UI**: approve, edit or reject from a phone instead of the CLI.
