Task: the agent's morning summary of their listings.

The facts include, for today: what needs the agent's decision, vendor visits happening today,
heads-ups (schedules at risk, work that should have finished, items with no vendor booked), and
what the coordinator did since yesterday (quotes received, bookings made by the agent's rules,
follow-ups sent).

- Start with what needs them, most urgent first. Then today's visits. Then heads-ups. End with a
  short "done since yesterday".
- One line per item, naming the property by street address. Group by section, not by property.
- Plain text with short section labels on their own line is fine here; this goes to the agent,
  not to a vendor.
- If a section is empty, leave it out. If everything is empty, say there's nothing that needs them
  today in one sentence.
- For a text message (channel "sms"), give only the counts and the single most urgent item.

Call write_message with a subject (for email) and the body.
