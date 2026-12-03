# The proactive loop

The worker runs this check every 15 minutes (and `real-agent sweep` runs it once). Each check has
a unique key, so it fires once no matter how often the loop runs. Source of truth:
`app/proactive.py`. Settings are per agent, on the Rules page and in setup.

## Messages to vendors
Only between the agent's quiet hours (default: not before 8am or after 7pm, local time).

| When | What | Sent automatically? |
| --- | --- | --- |
| A quote request has had no reply for the follow-up window (default 24h) | Follow-up 1 | If "send follow-ups" is on, otherwise drafted |
| Still nothing after twice that window | Follow-up 2, plus quote requests to the next vendors of that trade, plus a heads-up | Same; the new requests follow the quote-request rule |
| A booked visit is tomorrow and the vendor hasn't confirmed | Day-before check-in | If "send check-ins" is on, otherwise drafted |

## Heads-ups to the agent (shown in Needs you, and in the digest)
| When | Heads-up |
| --- | --- |
| Projected go-live is after the date promised to the seller | Listing is late, by how many days |
| Two or fewer days of slack left | Listing is tight |
| A booked job's last day has passed and it isn't marked done | Did it finish? Add the final invoice |
| A vendor job is due to start within 3 days and nobody is booked | Book someone, or quotes are waiting |
| Quotes have been waiting on the agent's decision for over a day | Decide |

## Morning digest
Once a day at the agent's hour (default 7am), by email or text, or off. Built from the open
heads-ups, the messages waiting for approval, today's visits, and what happened since yesterday.
