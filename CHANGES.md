# Change ledger

What changed on the RevOps site (this repo) and, more importantly, **why and who asked**. Code history
says what; this file says what the owner wanted, so later changes don't undo a decision by accident.

**Read "Standing decisions" before changing anything. Add an entry for every change you ship.**
How: see `.claude/skills/desk-changes/SKILL.md`.

## Standing decisions

Rules that came from a person and still hold. Change one only when its owner says so, and note who and when.

- **The site is called "RevOps"** (header and sign-in page). Each tab is named for the page it shows
  ("Scrape Desk", "Inbox Health"), and the browser tab reads "RevOps · <tab>". New pages get a new tab,
  not a new site name. (Derek, 2026-11-20)
- **Safety stays with a person.** Dry run by default; never raise daily budgets, add launches or loosen the
  breaker without the owner asking. Rotation defaults to dry; ordering domains is off by default.
  (Derek, 2026-10-13; see CLAUDE.md)
- **The site never posts to Chat or Slack.** Notifications go through the Make "RevOps Daily Connection
  Check", which reads `/api/check`. (Max, 2026-11-09, #13)
- **One scrape run per account per day.** A short second run is not worth the risk to the account. (Max, 2026-11-24, #40)
- **Live swaps at most once a week.** (Max, 2026-11-30, #43)
- **Rotation reacts to lasting problems, not quiet weeks.** The score uses lifetime numbers; the recent window is information, except bounce spikes and hard-fails. (Max, 2026-11-23, #37)
- **VICTIG brand look** (Poppins/Ubuntu, #333 + #84B637 green). Keep new UI in it. (Max, 2026-11-19, #33)

## Entries

Newest first. One line per change: date, PR, who asked, what changed and why.

- 2026-12-11 · Max · Self-healing rebuild, phase 3 (dry run only): `python heal.py cycle` and a "Check what a park would do" button on Inbox Health list the domains a park would pick, the campaigns they leave, any campaign that would be left empty, and what the replacements need. Writes only the desk's own ledger, plan and report files; changes nothing in Bison or at Hypertide. `--apply` is refused until a person approves a first real park.
- 2026-12-11 · Max · Inbox Health trend leaves out 7-day windows under 500 sends (a September window of 8 sends drew a 14% spike).
- 2026-12-10 · Max · Self-healing rebuild, phase 2 (read-only): nightly export with warm-up history, and a new Inbox Health page (next-park preview, reply-rate trend, domains weakest first, rotations, editable picking rules, per-domain history). The health-score table is gone; the old bench rotation stays folded at the bottom. Domains the old rotation retired are never picked.
- 2026-12-10 · Max · Self-healing rebuild, phase 1 (read-only): nightly per-sender snapshots and a peer-compared ranking of domains (`python heal.py rank`, `/api/heal/rank`). Retired domains will still go to the Backup Pool (Max, 2026-12-10). The old rotation was switched to dry run while this is built.
- 2026-12-07 · Max · Accounts table shows "Last searched" next to "Next slice" (the next county was read as today's). A run PhantomBuster kills for memory now says so and alerts until a run succeeds.
- 2026-12-07 · Max · Each account's phantom now writes a new results file every month (`<account>-YYYY-MM`), and an alert says so if PhantomBuster ignores the name. Why: Blake's run was killed for memory while saving to an ever-growing file. Also: a hand run that died before saving no longer marks its counties scraped.
- 2026-12-04 · #51 · Max · `/api/check` now also returns `checks`: four named lines (Scrape Desk running, LinkedIn scraping accounts connected, Clay tables under 80% full, Domain rotation working), each ok or with its problems, for the Make daily check to print one ✅/🔴 line each. The Inbox sync age is left out; existing fields are unchanged. Why: the daily check could not see the desk.
- 2026-12-03 · #50 · Derek · The 2-hourly Bison sync also removes Mimecast-tagged leads (Bison tag 18) from the G2 and research-intent campaigns (14 and 15) before they get their first email, the same rule campaign 10 already has. Leads already emailed are left alone. Why: Mimecast filters reject our mail as spam. On campaign 14, 243 of the 417 Mimecast leads emailed bounced (58%, vs 4.0% for every other lead), which was half of the campaign's bounces, on the same sender inboxes the DoorDash campaign uses.
- 2026-12-02 · #49 · Derek · The 2-hourly Bison sync also fills blank merge fields on G2 and research-intent leads (campaigns 14 and 15, created in the last 14 days): a blank "personalized line" becomes "Quick question" and a blank "area" becomes "your area". Only blanks are touched. Why: the copy reads "{PERSONALIZED LINE}, are you..." and "turn around times in {AREA}", and Clay leaves both blank on about two thirds of G2 leads since October, so those emails went out with a sentence starting with a comma and "in ." The 629 blank leads already in sequence were filled by hand the same day.
- 2026-12-02 · #48 · Derek · The DoorDash campaign-10 sync now runs on its own thread instead of inside the scheduler loop, one run at a time. Why: one pass pages through Bison for 10+ minutes, which would have held up scrape launches and run polling every two hours once the job is switched on (it is replacing the PC task that stopped on 11/10).
- 2026-12-02 · #47 · Derek · Before launch, a small slice takes in later queued slices (same counties with other headcount bands, or the same bands in other counties, same title group) until its estimate reaches 85% of the target; the folded slices close as "merged". Budgets, the one-run-a-day limit and the breaker are unchanged. Why: with one run a day, single-band and leftover slices (Bexar E 751 then F 523 on separate days; Albemarle 127) left each account at about 1,000 profiles a day against a 2,000 budget.
- 2026-12-01 · #46 · Max · On-screen fixes from the desk audit. "Slices done" no longer counts split or skipped slices as work done (about 20% showed where 15% was true). Looking at the page no longer splits queued slices. Map: the former Valdez-Cordova area is drawn from today's areas, "days ago" counts calendar days, counties LinkedIn doesn't list show grey, and each region card says how many are not searchable. Bar chart's last date no longer cut off. Sending domains table is narrower (counts sit under their rates, the two trend columns are labelled apart) and swapped-out domains say so instead of "Retire". The page says when it can't refresh, keeps unsaved settings, and follows #inbox links. Clay row counts include a run that was still going when the count was set, and a mistyped count is refused. Connecticut, Anchorage and Juneau are now searchable: the desk had Connecticut as nine Census planning regions that LinkedIn doesn't list, so none of it was ever searched; it now uses LinkedIn's eight counties (Middlesex and New Haven ids are looked up by the desk within a day or two), and Anchorage and Juneau use LinkedIn's borough entries. Applied once at startup on the live desk; existing working ids are left alone. Why: these were wrong or misleading, and a whole state was never scraped.
- 2026-12-01 · #45 · Max · Account safety and reliability fixes from the desk audit. Runs launched by hand now count toward the one-run-per-day limit (checked right before each launch; if today's runs can't be read, nothing launches). "Launch now" says why when nothing launched, can't start two runs, warns if the account already ran today, and a launch request is never blindly re-sent. A broken account's alert stays until a run succeeds. One unreadable PhantomBuster run no longer stops other accounts and is cleared after 3 hours. Bad settings values and unknown region numbers are refused. Saving settings rebuilds queues only when slicing settings change, and a rebuild keeps skipped searches skipped and title-split halves queued. A failed inbox sync keeps the previous mailbox data. Why: the audit showed these could cause extra launches, missed alerts, a broken page or lost queue entries.
- 2026-12-01 · #44 · Max · Three fixes found on the first live swaps. (1) A bench domain that has been swapped in no longer counts as ready bench, so it cannot be used twice and the bench shows the real shortfall. (2) A retired domain whose Hypertide cancellation is scheduled for a later date now waits for that date instead of counting failed tries and raising an alert; it is added to the Backup Pool afterwards. (3) The "too many domains in Retire, rotation stopped" alert left open by an older version is cleared. Why: the bench said 5/5 with two of them already sending, and both retired domains were on course for a false alert.
- 2026-11-30 · #43 · Max · Live rotation now makes swaps at most once every 7 days (was: at every 6-hour check). Up to 5 worst Retire domains go in that one pass; domains that retire in between wait, with a note on the page showing the next swap day. Bison syncing, Backup Pool follow-up steps and dry checks are unchanged. Why: every six hours is too often to be swapping domains.
- 2026-11-30 · #42 · Max · Bench & rotation has a switch for live swaps. Turning it on first runs a check on real data, then shows a confirm listing the swaps it would make, what live mode does (campaign mailbox swap, Hypertide cancel and Backup Pool) and whether auto-ordering is on. One click switches back to dry run. The default is still dry. Why: bench domains were ready and there was no way on the page to activate them.
- 2026-11-24 · #41 · Max · The Clay tables list at the bottom of Scrape Desk shows only tables for accounts that are switched on; turning an account off hides its table (and clears its Clay-full alerts), turning one on shows it right away. Why: a paused rep's table is noise; the list should follow who is scraping.
- 2026-11-24 · #40 · Max · Launches per account per day is now 1 (was 3), including the saved setting on the live desk (changed once at startup; it can still be raised on the Settings fold). Why: a second run that does not reach the 2,000 budget is not worth the risk to the LinkedIn account's reputation; Derek's account had just been disconnected by LinkedIn.
- 2026-11-23 · #39 · Max · Layout: the stat tiles on both pages moved from a row across the top to a column down the left side (sticky while scrolling; stacks above the content on narrow screens). The Sending domains table on Inbox Health is now a dropdown, closed by default, to save space. Why: Max asked for both to save vertical space.
- 2026-11-23 · #38 · Max · County map: hovering a county shows a card with the county and state, the date it was last scraped (and how many days ago) and its region, replacing the slow browser tooltip. `/api/coverage` now also returns the last-scraped timestamp. Why: the map only said "scraped N days ago" after a long hover delay and gave no date.
- 2026-11-23 · #37 · Max · Health score and zone now come from lifetime numbers; the last 7-14 days is shown on the hover card for information, and only a bounce spike in it (2%+ caps at Danger, 5%+ retires) can change the zone. Why: victigbackgroundhelp.com (1.6% lifetime reply, 1.2% bounce, warm-up 96) fell to Danger at 53.8 on a quiet week, and a quiet week must not get a good domain swapped out for a bench domain. Standing rule: recent dips inform, they do not trigger rotation.
- 2026-11-23 · #36 · Max · Inbox Health: hovering a domain's score, zone or reason shows a card with the signals behind it (the number behind each, its score, the points it cost) and what is needed to reach the next zone. Why: four domains sat in Danger and nobody could tell why.
- 2026-11-20 · #35 · Derek · Header renamed "Scrape Desk" → "RevOps"; tabs keep naming their page; browser tab
  title follows the open tab; sign-in page says RevOps. Why: the site now covers more than scraping.
  Also started this ledger.

### Before the ledger (from merged PRs, all by Max unless noted)

- 2026-11-19 #33-34 VICTIG brand restyle; layout and motion pass for both pages
- 2026-11-19 #30-32 Health score ignores positive replies and idle warm-up; rotation worst-5-first; Hypertide paging
- 2026-11-16-18 #24-29 Stuck-run watchdog; 10am check reports only broken automation; reply/bounce-by-day graph; canceled domains excluded
- 2026-11-12-13 #15-23 Domain health score and zones; bench tracking + automatic rotation (dry); bench ordering in Hypertide (off by default)
- 2026-11-05-11 #10-14 Inbox Health tab, trend column, reply rate as headline signal, /api/check, no Chat posts
- 2026-11-02-04 #7-9 Old runs load as history; split oversized slices by title group; Clay table row tracking
- 2026-10-19-30 #1-6 Slice packing to 2,200; per-county size learning; county geo ids filled; favicon
- 2026-10-13-14 Derek: first build of the Scrape Desk; CLAUDE.md
