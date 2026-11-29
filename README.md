# Rental watcher (self-hosted Stekkies alternative)

Polls Rentola/Huurportaal's sitemap for NEW listings, filters them (Rotterdam, <= EUR 1100,
1-2 bedrooms, >= 30 m2, no student/room/short-let), and pushes to your phone via ntfy.sh with a
tap-to-open link and a draft reaction. Stdlib-only Python 3.

## Setup (10 min)
1. Phone: install the **ntfy** app, subscribe to a long random topic name (it acts as the password).
   Girlfriend subscribes to the same topic -> you both get every alert.
2. Edit `config.json`: topic, names/intro for the reaction text, optional `household_gross_monthly_income`
   (then listings needing more than 3x rent are skipped), optional `notify.email`.
3. `python3 watcher.py --selftest 40` to see how the filters judge current listings.
4. `python3 watcher.py --baseline` once (remembers what exists), then run `python3 watcher.py` every
   few minutes via cron, e.g. `*/5 * * * * cd /path/rental-watcher && python3 watcher.py`.

## Or run it free in the cloud (no computer on)
Nothing personal is committed: add repository secrets NTFY_TOPIC, APPLICANT_NAMES, APPLICANT_INTRO
(optional: NOTIFY_EMAIL, HOUSEHOLD_INCOME). GitHub's own cron is throttled to a few runs/day on small
repos, so trigger the workflow from an external timer (e.g. cron-job.org -> workflow_dispatch API)
every 5 min. First run = baseline.

## Limits (honest)
- Covers what Rentola/Huurportaal aggregate. Pararius and Funda are behind bot protection (Cloudflare /
  captcha) and are NOT covered; keep their free saved-search alerts on in parallel.
- Aggregator lag means you may see a listing minutes to hours after the broker posts it.
- Never auto-sends applications; you tap and react yourself.
