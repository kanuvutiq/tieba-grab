# tieba-grab — submission brief

ArchiveTeam-style warrior project for Baidu Tieba (百度贴吧). Companion to
`README.md` (full write-up). This brief is the short form for a reviewer
deciding whether to look further.

**Status: the archiver core and item supply both exist and are tested
end-to-end against the live site, including the full, unmodified
`run-warrior3` appliance. No real ArchiveTeam tracker, channel, or project
id exists for it.**

---

## 0. Why this, why now

Two concrete, dated signals, not a generic "big site, should archive it"
pitch:

* **Baidu has already done this once, with no warning.** On 2019-05-13,
  Baidu officially announced that all Tieba posts from before
  2017-01-01 had been "temporarily" hidden site-wide during a "data system
  upgrade" -- with no advance notice to users. Years of subsequent user
  reports describe only partial restoration ("最远只恢复到2016年初期") and
  no confirmed full fix, years later. This is not ancient history being
  cited for color: it is the single clearest piece of evidence available
  that Baidu is both willing and able to make a multi-year slice of this
  site's entire history disappear for its own operational reasons, without
  the kind of public process a site closure announcement would involve.
  Nothing says it can't happen again to a different date range.
* **The web frontend is actively being restructured, right now, in ways
  that make ad-hoc scraping fragile.** Live Chinese-language user reports
  (Stage1st, Zhihu; dated across 2026) describe the PC web UI's
  page-numbered thread view being replaced with infinite-scroll, and the
  "return to classic version" toggle being actively phased out rather than
  just deprecated, between January and at least November 2026. A project
  built against the web UI's current shape would already need rework.
  This project sidesteps that specific fragility by using the stable
  official app-client API instead (see README "Why not the web UI") -- but
  the underlying fact that the product is being actively, visibly
  restructured is itself a signal that nothing about today's access path
  should be assumed permanent.

Taken together: a real, dated precedent for abrupt, large-scale,
unannounced data loss on this exact site, plus visible, ongoing product
instability in how the site is normally accessed. Archiving via the one
access path that has stayed stable throughout this instability (the
app-client API) is a direct response to both.

## 1. What this project is, in brief

Two repos, mirroring this warrior's bowlroll.net/tstorage.info/
deviantart.com siblings:

* **`tieba-grab`** (this repo) -- the warrior pipeline. `tiebacore.py`
  archives one thread's complete post history (every page, every post,
  every "楼中楼" sub-reply, every image, thread-level video) via the real
  app-client protobuf API; `pipeline.py` wires that into a seesaw pipeline
  producing `.warc.zst`/`.warc.gz`.
* **`tieba-items`** -- the seeder. Sweeps the flat, global, sequential
  thread-id space directly (see below for the scale this implies).

## 2. Corpus size: a real estimate, not a guess

Methodology: 30 uniform-random thread ids sampled from `[1, 11249977491]`
(the live-detected frontier at the time of this writing -- the highest id
seen in a very active forum's newest-thread listing, plus a safety
margin), each existence-checked live via the same API the grab pipeline
uses.

| | measured |
|---|---:|
| ids sampled | 30 |
| existing (fetchable) | 5 |
| density | 16.7% |
| frontier | ≈1.125×10^10 |
| **estimated total threads** | **≈1.8×10^9 (1.8 billion)** |

This is explicitly not a small corpus, and this document does not pretend
otherwise: at even a generous average of a few posts per thread, this is a
DeviantArt-scale (or larger) undertaking. Consistent with how this
warrior's deviantart-items seeder frames its own ~2.8-3.2×10^8 deviation
estimate, this is stated as the real, measured scale a reviewer should
weigh this project against, not minimized to sound more tractable than it
is. `tieba-items`' `--order shuffle` mode exists specifically so a partial
run (which is the realistic outcome for most of this id space, for a long
time) samples broadly rather than being permanently biased toward
whichever end of the range got swept first.

### 2a. Total bytes, not just thread count

A second live sample: 15 EXISTING thread ids (found via a 60-id uniform-
random draw over the same `[1, 11249977491]` range, keeping the ones that
resolved), each archived for real and its actual WARC output size
measured.

| | measured |
|---|---:|
| existing threads sampled | 15 |
| size range observed | 4.8 KB – 176 KB |
| mean bytes/thread | ≈ 39.9 KB |
| **estimated total corpus** | **≈ 71.8 TB** |

Multiplying a per-thread mean this small by 1.8 billion threads is still
a genuinely large number precisely because the thread count itself is so
large -- the same "modest average, enormous multiplier" shape as
deviantart-items' own corpus, not a sign of an inflated per-item figure.
As with §2's own count estimate, this is an order-of-magnitude figure
from a small sample, not a precise one.

## 3. Comprehensiveness

* **Every post, across every page, regardless of thread length** -- paged
  via the real `pn` parameter the app-client API has always supported;
  confirmed against a real 59-reply thread that the top-level-post count
  (32) plus "楼中楼" sub-reply count (27) this project separately fetches
  sums to exactly the site's own reported `reply_num` (59).
* **"楼中楼" sub-replies**: fetched via a second API
  (`/c/f/pb/floor`) for any post reporting `sub_post_number > 0` --
  without this, a thread's true total reply count is systematically
  undercounted (confirmed: the 59-reply example above would otherwise show
  only 32).
* **Images**: the highest-resolution URL available per image fragment
  (`origin_src` preferred) is fetched, not just a thumbnail.
* **Thread-level video**: fetched when present.
* **Outlinks**: collected from post/comment text and link/Tieba+-card
  fragments, as candidates for ArchiveTeam's URLs project, via the same
  real backfeed mechanism (`warcutil.submit_backfeed`) this warrior's
  siblings implement -- off by default, no key issued.
* **Known, stated gap**: voice-message audio bytes are not fetched (no
  verified download URL pattern found for the `voice_md5` identifier this
  API exposes) -- see README "Known gaps."

## 3a. A post-release audit found and fixed two real bugs, and a direct
question surfaced a third

Prompted by a real pagination bug this warrior's gaia-grab sibling found
in its own codebase, every sibling project (including this one) was
audited for the same classes of mistake. Two real, confirmed findings,
both in how comment ("楼中楼" sub-reply) content was handled -- the §3
"Outlinks" claim above was not actually true before this fix:

* Images embedded in comments were never fetched at all, only images in a
  thread's own top-level posts -- the image-fetch/outlink logic was only
  ever invoked on a post's own fragments, never a comment's. A comment's
  link/tiebaplus fragments were similarly never collected as outlinks
  (only "text" was, unlike posts). Fixed by sharing one fragment-
  processing function (`_collect_fragments`) for both.
* A repeated image url within one thread was silently dropped from the
  WARC entirely on its second occurrence, with no trace at all -- the
  original `fetch_image` had no dedup/revisit mechanism whatsoever;
  `archive_thread` wrapped it in a bare, thread-local `set()` that just
  skipped a second download with nothing written to the WARC in its
  place. Fixed: `fetch_image` now accepts a `seen_images` dict (shared
  across a whole multi-item batch via `pipeline.py`, the same convention
  this warrior's gaia-grab/bowlroll-grab siblings use) and writes a
  proper WARC `revisit` record for a real repeat.

Checked and found clean, not a bug: the main pagination loop's stop
condition is the API's own authoritative `page.total_page` field (with an
empty-post-list backstop) -- structurally immune to the self-referential-
link class of bug gaia-grab found in its own HTML-scraped pagination,
since this project talks to a structured protobuf API instead, with no
HTML page chrome to be fooled by.

Separately, a direct question ("does this save user avatars?") revealed
user avatars were not being archived at all. Confirmed live that a
user's `User.portrait` field, appended to
`https://himg.bdimg.com/sys/portrait/item/`, is a real avatar image url.
Implementing the fetch (once per distinct user per thread, for both post
authors via `user_list` and comment authors via each comment's own
embedded `User` message) surfaced two more real bugs:

* A comment's own top-level `author_id` field is never populated by the
  real API (confirmed live, always `0`); the real id is in the nested
  `author.id` field instead, so dedup had to be keyed on portrait value,
  not `author_id`.
* `User.portrait` carries a volatile `?t=<timestamp>` suffix the API
  changes on every response, even for the same physical user within one
  thread -- confirmed live, by the same real user's avatar being fetched
  3 separate times under 3 different keys in one single-page thread. The
  bytes behind the url are identical with or without the suffix
  (confirmed live), so it is stripped before use as a dedup key. A live
  rerun of the same thread after the fix recorded exactly 7 distinct
  avatars, matching the 7 real distinct users.

## 4. Test status

```
$ python3 tests/test_core.py      # 10 assertions, all pass
$ python3 tests/test_pipeline.py  # 8 assertions, all pass
```

(`tieba-items` has its own `tests/test_items.py`, 5 assertions, all pass.)
All three suites pass on a fresh clone of the pushed repositories.

**The actual, unmodified ArchiveTeam Warrior appliance (`run-warrior3`) was
run against this project, live, end to end** -- the same standard this
warrior's bowlroll.net/tstorage.info siblings' SUBMISSION.md documents,
reusing the exact same mock-Warrior-HQ/mock-tracker/real-rsync-daemon
harness. Only those AT-infrastructure endpoints were mocked; the live
`tiebac.baidu.com` API was left completely untouched. Result: registered,
installed, archived a real thread (including its sub-replies and images),
uploaded a valid WARC via the real rsync daemon under the correct naming
convention, got a tracker `done` confirmation. The WARC passes
`warcio check`.

## 5. Still open

* **No real tracker, channel, or project id.** `tieba-items`' output is a
  seed file an ArchiveTeam admin would need to load into a real tracker
  queue.
* **Scale (§2).** ~1.8 billion threads is an estimate from a 30-id sample;
  a reviewer wanting tighter bounds could sample more (cheap -- one
  existence check per id). No single-operator or small-fleet run will
  cover a meaningful fraction of this quickly; that's stated here as a
  planning fact, not hidden.
* **Voice-message audio** (see §3/README) -- a real gap, not yet solved,
  not guessed around.
* **Forum-directory browsing requires login** (`BDUSS`) in Tieba's own
  API, unlike everything else this project uses -- out of scope here since
  thread-id sweeping doesn't need it (see README "Known gaps").
* Recommended concurrency (2) and the IP-visibility note (README "Before
  you run this") are this project's own precautionary defaults, not
  measured ceilings -- there is no real-world run yet to revise them from.

---

Code: `tieba-grab` (this repo, MIT) + `tieba-items` (companion seeder
repo). Vendored protobuf schemas: `tbproto/` (public domain, from
aiotieba -- see `tbproto/README.md`). Full write-up: `README.md`.
