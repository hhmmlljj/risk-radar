# Risk Radar: AI support conversation analytics (prototype)

A working prototype of the MVP in *AI Support Conversation Analytics: MVP Requirements* (Dec 3, 2026).
It connects to Gorgias, finds customers at risk of churn, refunds or chargebacks, turns the risk into dollars,
alerts in Slack, sends a weekly report email, and has a small web app for the brand and for our internal team.

It runs fully offline: demo brands use generated Gorgias-shaped data, analysis uses a built-in rules engine,
and Slack/email go to the console and `data/outbox/`. Switch on Claude, a real Gorgias account, Slack and
SMTP with environment variables when you're ready.

## Quick start (about 2 minutes)

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python -m riskradar.cli demo --reset     # 2 mock brands, 90-day backfill, live messages, alerts, weekly reports
python -m riskradar.cli serve            # http://localhost:8000
python -m pytest -q                      # 24 tests
```

Sign in at http://localhost:8000/login. In dev mode the magic link is shown on screen.

| Email | Sees |
|---|---|
| `ops@riskradar.dev` | Internal admin: every brand, onboarding, review screen, LLM usage, report preview |
| `cx@demo-acme.com` | Brand user: Acme Apparel only |
| `cx@demo-beanbrew.com` | Brand user: Bean & Brew Coffee only |

Other useful commands:

```bash
python -m riskradar.cli simulate-live --subdomain demo-acme   # new risky messages arrive
python -m riskradar.cli sync && python -m riskradar.cli analyze
python -m riskradar.cli run-scheduler       # every 15 min: sync, analyse, alert, topic spikes, Monday reports
python -m riskradar.cli report --tenant 1   # send the weekly report now
python -m riskradar.cli delete-customer --tenant 1 --email someone@example.com   # privacy deletion
```

## Screenshots

All screenshots come from the offline demo (`python -m riskradar.cli demo`), so the brands, customers and
amounts are generated sample data. Regenerate them with `scripts/screenshots.py`.

**Overview** (brand user): revenue at risk this week, negative share, alert useful rate, top customers, topic mix.

![Overview](docs/screenshots/overview.png)

**At-risk customers**: sorted by dollar risk, with the customer's own words, a suggested action, the Gorgias
ticket link and follow-up status. Filters for date, topic and risk intent; CSV export.

![At-risk customers](docs/screenshots/at-risk.png)

**Alerts**: every Slack alert, with "Useful" / "False alarm" feedback and repeat counts.

![Alerts](docs/screenshots/alerts.png)

**Weekly report email**: sent Monday 9 a.m. in the brand's time zone.

<img src="docs/screenshots/weekly-report.png" alt="Weekly report email" width="520">

**Settings**: alert thresholds, review line, Slack webhook, report recipients, summary language, topic list.

![Settings](docs/screenshots/settings.png)

**Internal admin**: brands, backfill and sync status, alert usefulness, review accuracy, LLM cost.

![Internal admin](docs/screenshots/admin.png)

**Onboard a brand**: tests the Gorgias connection, then starts the 90-day backfill.

![Onboard a brand](docs/screenshots/onboard.png)

**Analysis review**: a random sample of results for the ops team to mark right or wrong.

![Analysis review](docs/screenshots/review.png)

## Using real services

Copy `.env.example` to `.env` and set what you need.

- **Claude analysis:** set `ANALYZER=claude`, then `ant auth login` (or set `ANTHROPIC_API_KEY`). Tier 1 runs
  every conversation on `claude-haiku-5-5` at low effort; conversations scoring at or above the review line
  (default 60) are re-analysed on `claude-opus-5-5` at medium effort, with server-side refusal fallback on.
  Both use structured outputs, so every result matches the FR-06 schema. Token use and cost per brand are
  recorded for FR-24 (prices in `riskradar/analysis/claude.py`).
- **Real Gorgias:** onboard the brand in Admin → Onboard a brand with its subdomain, the Gorgias user's
  email and an API key. Any subdomain not starting with `demo` uses the real API. The key is encrypted at rest
  and never shown or logged.
- **Slack:** paste the brand's incoming-webhook URL in Settings. `INTERNAL_SLACK_WEBHOOK` receives our own
  ops alerts (sync, analysis and delivery failures).
- **Email:** set `SMTP_HOST` and friends. Without it, reports are written to `data/outbox/`.

## How it fits together

```
Gorgias API ──► sync (backfill, then every 15 min, ≤1 call/s) ──► assemble + redact ──► tier 1 model
                                                                               │ score ≥ 60
                                                                               ▼
                       SQLite (every row keyed by tenant_id) ◄── risk + alerts ◄── tier 2 model
                            │            │              │
                     weekly email     web app       Slack alert (+ feedback links)
```

| Module | What it does |
|---|---|
| `riskradar/gorgias.py` | Real Gorgias REST client (token-bucket rate limiter, 429 handling) and the mock source |
| `riskradar/mockdata.py` | Generates realistic demo brands, including PII to show redaction |
| `riskradar/sync.py` | Backfill, incremental sync, conversation assembly, order value from Shopify data, retries |
| `riskradar/redact.py` | Removes emails, phones, addresses, card numbers and the customer's name |
| `riskradar/analysis/` | FR-06 schema, offline rules engine, Claude engine, two-tier pipeline |
| `riskradar/alerts.py` | Thresholds, Slack payload, 24-hour dedupe, feedback, topic spike alerts |
| `riskradar/metrics.py` | Figures shared by the web app and the weekly report, so they always match |
| `riskradar/report.py` | Monday 9 a.m. weekly email in each brand's time zone |
| `riskradar/web/` | FastAPI app and templates |
| `riskradar/scheduler.py` | The 15-minute loop |

## Requirement coverage

All 16 P0 and all 8 P1 requirements are implemented at prototype level.

| ID | Status | Notes |
|---|---|---|
| FR-01 | Done | Connection test on onboarding; API key encrypted (Fernet), masked in the admin log |
| FR-02 | Done | 90-day backfill in a background job; rate limited to 1 call/s by default |
| FR-03 | Done | Incremental by `updated_datetime`, every 15 minutes |
| FR-04 | Done | Ordered turns labelled CUSTOMER / AGENT / BOT, order count and 12-month value attached |
| FR-05 | Done | 3 retries per run; internal alert after 3 failed runs in a row |
| FR-06 | Done | Pydantic schema, validated on every result, retried up to 3 times |
| FR-07 | Done | Redaction before storage, so nothing unredacted reaches any model |
| FR-08 | Done | Review line per brand (default 60); both results stored, tier 2 is current |
| FR-09 | Done | Topic list editable in Settings, used for the next analysis |
| FR-10 | Done | Any content change re-runs analysis |
| FR-11 | Done | Any input language; summaries in English or Chinese |
| FR-12 | Done | Score ÷ 100 × 12-month order value; "amount unknown" without order data |
| FR-13 | Done | Alert when score and dollar thresholds are both met; chargeback threats need only the score |
| FR-14 | Done | Signed one-click links in Slack, plus buttons in the web app; useful rate per brand |
| FR-15 | Done | Same customer + intent within 24 hours updates the existing alert record |
| FR-16 | Done | Thresholds in Settings, effective immediately |
| FR-17 | Done | Topic volume vs its own 7-day baseline (mean + 3σ, at least 5) |
| FR-18 | Done | HTML email: total, week-over-week change, top 5 topics, top 10 customers, daily trend |
| FR-19 | Done | Magic-link login; every query filtered by tenant; isolation tests included |
| FR-20 | Done | Sorted by dollar risk, filters for date, topic, intent |
| FR-21 | Done | Open / contacted / recovered / churned, CSV export |
| FR-22 | Done | Overview page built from the same figures as the report |
| FR-23 | Done | Random sample, right / wrong, weekly accuracy |
| FR-24 | Done | Tokens and cost per brand per model per day |

## Assumptions made for the prototype

The open questions in the requirements review were set aside on purpose. These are the choices made instead,
all easy to change:

1. **Pilot timing:** not modelled. Nothing in the code depends on it.
2. **Team size:** not relevant to the prototype.
3. **DPAs / data access:** demo brands use generated data, so no customer data is needed to try it.
4. **Slack:** a plain incoming webhook, as the spec's data model says. Because a webhook can't edit a posted
   message or carry interactive buttons, FR-15 updates the alert record (visible in the web app) instead of the
   Slack message, and FR-14 feedback uses signed links. A Slack app would fix both later.
5. **Revenue at risk:** exactly the spec formula (score ÷ 100 × 12-month order value). Customers with no
   order data show "amount unknown" and never meet the dollar threshold, so only a chargeback threat alerts for them.
6. **Order value source:** the Shopify data inside the Gorgias customer object (`integrations`). Not yet
   checked against a real account for how many months of orders it holds.
7. **Default thresholds:** review line 60, alert at score ≥ 70 and ≥ $100 at risk (chargeback threats: score ≥ 70, any amount). "At risk" in lists and
   reports means score ≥ 50.
8. **Backfill never alerts.** Only customer messages after go-live (end of backfill) can trigger Slack.
9. **Database:** SQLite for zero setup. The schema is plain SQL and moves to Postgres (with row-level security
   on `tenant_id`) for the pilot.
10. **Bots:** Gorgias messages from an agent with `via` in rule/api/automation are labelled BOT.
11. **Gorgias messages endpoint:** `GET /api/messages?ticket_id=…` is assumed; check on a live account.
12. **Web stack:** FastAPI with server-rendered pages, not Streamlit, because of login and tenant isolation.

## Known limitations

- The offline rules engine is a stand-in so the product runs without an API key. Use `ANALYZER=claude` to judge
  real analysis quality.
- Redaction is regex based. European street-first addresses ("18 rue de Rivoli") are only partly caught.
- Alerts are checked right after analysis inside the 15-minute loop. Worst case from customer message to alert
  is about 15 minutes plus model time.
- Single process: the scheduler and web app share one SQLite file. Fine for a pilot of a few brands, not beyond.
