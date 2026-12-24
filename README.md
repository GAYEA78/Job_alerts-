# Job alerts

Python job alerts for tech/CS and finance/business searches. Both profiles share
one collection pipeline, then receive separate ranked email digests. The matching
is rule-based by default; optional Claude review is disabled and is not required.
The project uses Python's standard library, with no paid dependencies.

## The New York / New Jersey switch

Open **[settings.py](settings.py)** and change this single boolean:

```python
NY_NJ_ONLY = True
```

It is **on by default for both profiles**. Only explicitly identified New York or
New Jersey locations pass. A posting offering several locations displays only its
matching locations. Remote roles explicitly based in NY/NJ pass; generic “Remote”,
“US Remote”, worldwide jobs, and hybrid jobs elsewhere do not.

Set it to `False` to restore the configured East Coast states plus remote postings
that explicitly permit US/worldwide applicants. Ambiguous or foreign locations
are rejected conservatively. This can exclude an eligible remote job whose
location field does not identify NY/NJ; it is intentional in strict mode.

## Coverage and matching

- Software, data, AI/ML/MLOps, cloud, security, QA, IT/application support,
  implementation, business systems, technology risk, product and related roles.
- Finance, banking, credit, risk, compliance, business analytics, operations,
  product, project coordination, pricing, strategy, assurance and related roles.
- Every collected job is checked independently against both profiles, regardless
  of its source. Suitable analyst, consulting, business and quantitative roles can
  appear in both digests, with an “Also matches” explanation. The Actions summary
  reports `shared_matches`. Collection and per-profile delivery history stay separate.
- `INCLUDE_CROSSOVER_ROLES = True` enables broader matching by default. A finance
  analyst accepting a CS/STEM degree or any discipline can also reach tech; an
  analytical technical role accepting finance/business/quantitative degrees can
  reach finance. Finance-only or CS-only degree requirements are respected;
  mandatory CPA coursework prevents a tech match. Unknown eligibility is labeled
  for review, not treated as proof that a candidate qualifies. Setting this switch
  to `False` disables the additional crossover rules; naturally shared titles
  such as business analyst can still match both profiles.
- Sources: Simplify, Greenhouse, Lever, Ashby, Workday, SmartRecruiters, BambooHR,
  The Muse, Remotive, RemoteOK, and optional Adzuna/USAJobs.
- Company boards are discovered automatically and rotated fairly; the discovery
  list is not cut down to a fixed top 150 per platform.
- Full Greenhouse descriptions are obtained in one request. Paginated sources
  resume unfinished work. Request budgets and provider cooldowns bound each run.
- Mandatory experience is distinct from preferred experience. “Campus” in a
  benefits paragraph cannot override a five-year requirement. “Member of Technical
  Staff” and “SQL Server Developer” are not rejected as senior/unrelated titles.
- `MAX_REQUIRED_YEARS = 0` preserves the existing zero-experience requirement.
  You can raise it deliberately. Unknown experience is clearly labeled for review;
  it is not represented as confirmed eligibility.
- Duplicate copies are merged by canonical job URL, preserving job ID query
  parameters. Adzuna search/redirect variants are identified by stable ad ID, while
  the original application link is retained. Existing delivery and application
  history migrates to that identity without resending previously delivered ads.
  Complete requirements take priority over longer snippets when merging copies.
- Listings with the same company and title share one email heading, with each
  location and application link retained. Different ad IDs may represent separate
  openings; presentation grouping does not erase them or combine their histories.
- Scores explain role, location, experience and skill matches. They are heuristic
  rankings, not probabilities of getting hired. Incomplete requirements cap a
  listing at 60/100 and require review; unspecified degree eligibility for a
  crossover caps it at 70/100. Employer requirements remain authoritative.
- Adzuna supplies description snippets. Its predicted or unconfirmed salary
  values are hidden and never used as hard salary filters. Pay marked as listed
  by the provider is formatted as a readable amount or range. Salary/sponsorship
  are marked unknown when unavailable; the collector does not invent missing pay.

Settings for skills, graduation year, salary, sponsorship, experience, cadence and
optional AI live in `settings.py`; profile vocabularies live in
`job_alerts/profiles.py`.

## Run locally

Python 3.12 is used in CI. No pip install is needed.

```bash
python -m unittest discover -s tests -v
python -m job_alerts.runner --input tests/sample_jobs.json --dry-run
python -m job_alerts.runner --profile all --dry-run
python -m job_alerts.runner --profile all --check-mail
python -m job_alerts.runner --profile all --queue-only
python -m job_alerts.runner --profile all --send
```

Preview is the default. `--dry-run` never sends email, invokes AI, marks a job sent,
or saves delivery state. Live previews may warm the disposable source cache.
Preview HTML, JSON matches and source health are written to `output/` (gitignored).
`python job_alert.py --send` and `python job_alert_finance.py --send` are compatible
entry points; use the shared runner to avoid duplicating collection.

## Email configuration

Use these GitHub Actions secrets/environment variables:

| Variable | Purpose |
|---|---|
| `GMAIL_ADDRESS` | Existing sender address |
| `GMAIL_APP_PASSWORD` | Google app password for the sender account |
| `TECH_EMAIL_RECIPIENTS` | Comma-separated tech recipients |
| `FINANCE_EMAIL_RECIPIENTS` | Comma-separated finance/business recipients |
| `ADZUNA_APP_ID`, `ADZUNA_APP_KEY` | Optional Adzuna access |
| `USAJOBS_EMAIL`, `USAJOBS_API_KEY` | Optional federal jobs access |
| `ANTHROPIC_API_KEY` | Optional; only used when `ENABLE_AI = True` |

Sender and recipient addresses are loaded exclusively from environment variables
or GitHub Actions secrets. No personal address defaults remain in the current
source. Removing addresses from current files does not erase old Git history.

Run **Check Gmail connection** in Actions or use `--check-mail` to verify login
and see counts for the saved queue. It sends no messages and leaves state untouched.
For a 534 or 535 rejection, confirm the sender, create a new Google app password
for that account and update the Actions secret. Never put credentials in Git.
Scheduled runs wait 12 hours between rejected authentication attempts and
continue collecting. A fresh manual send bypasses that wait after a successful check.

Recipients receive separate messages over one TLS session. An address rejection
leaves that recipient queued and processing continues. A shared connection or
login error stops further sends in that run. Each acceptance updates the local
checkpoint and that recipient's digest clock. An interruption between acceptance
and a successful state push can still cause a duplicate. Check the saved history
before retrying a failed run with accepted mail.

The Actions summary separates `messages_accepted` (messages) from `delivered`
(listings summed across recipients). SMTP acceptance does not prove inbox delivery.
Check the sender's bounce notices and a recipient inbox for that.

## Scheduling and state

GitHub Actions requests collection hourly at minute 17. Actual run times vary.
Each recipient waits at least six hours between regular digests. The first
40 eligible jobs go into the digest and overflow stays queued. Delivery rechecks
the location switch and `HOURS_LOOKBACK` (seven days by default). Undated jobs
use the last observation time. Older jobs stay out of digests and their pending
entries expire after the configured retention period.
Set `IMMEDIATE_HIGH_MATCH_ALERTS = True` to send matches above `HIGH_MATCH_SCORE`
between digests. It is off by default.

The **Job alerts** workflow defaults to preview on manual runs. To send, start
a fresh run on main with `dry_run` unchecked and tracking set to `none`. Live
reruns are blocked to avoid using old history. While scheduled mail is paused,
`--queue-only` saves matches without contacting Gmail. The pause affects schedules
only. A manual live run can still send. For a catch-up, select `dated_only`
to require a known posting date within the lookback window. This applies to
both newly collected and queued matches. Scheduled runs keep the normal
fallback for undated listings.

`state/alerts_v2.json` records per-recipient delivery fingerprints, queued matches,
pagination, cooldowns and application statuses. It is committed atomically by the
workflow; save/push errors fail visibly. The old `seen_jobs*.json` histories migrate
by URL on first use; broad company/title fingerprints are discarded. They remain
in Git as a migration source, so an upgrade does not erase alert history.

**The repository is public.** State and any application status committed through
the workflow are public, even though recipient addresses are not included in v2
state. For private application tracking, set `JOB_ALERT_HOME` to a private local
directory and do not commit that file. Caches and previews are gitignored.

Source caches are disposable and reused via GitHub Actions cache. One shared
Remotive feed is refreshed no more than four times a day while cache persists.
The workflow attempts to save the cache even if a delivery fails. Each platform
has a separate board cursor. The client honors Retry-After and keeps the shared
Workday rate limit. The initial HTTP failure counts as failed. Subsequent blocked
requests count as deferred. The health summary groups reasons by provider,
reports missing API keys as disabled and flags partial coverage. Searches with
zero successful sources or at least 75% failures among attempted sources fail
independently of mail status.

## Track applications

```bash
python track_job.py tech "https://employer.example/jobs/123" saved
python track_job.py tech "https://employer.example/jobs/123" applied
```

Statuses: `saved`, `applied`, `interviewing`, `rejected`, `dismissed`, `reset`.
Applied/interviewing/rejected/dismissed jobs are suppressed from future alerts.
Use `reset` to remove a status. This records your status; it never submits an
application. For GitHub-managed state, use the workflow's optional `track_profile`,
`track_url`, and `track_status` fields (this is public as noted above).

## Validation

Tests cover labeled posting examples, strict/broad locations, title exclusions,
required/preferred experience, duplicate merging, pagination/resumption, retries,
cache reuse, partial source failures, HTML escaping, strict AI JSON parsing,
legacy migration, recipient-specific retries, overflow, tracking and dry runs.
These regression examples are not a measured real-world accuracy benchmark.

## Development

I defined the requirements and used AI assistance to build and review this project.
See the source health summary to assess coverage; no job collector can guarantee
every available opening or that an employer will accept a particular candidate.
