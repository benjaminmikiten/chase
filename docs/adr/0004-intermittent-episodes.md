# 0004. Intermittent barking is an episode too

- **Status:** Accepted
- **Date:** 2026-11-28

## Decision

An episode is barking that meets **either** rule:

- **continuous** (unchanged): at least `episode_min_minutes` with no gap over `max_gap_seconds`;
- **intermittent** (new, optional): some window of `intermittent_window_minutes` UTC clock
  minutes in which at least `intermittent_min_minutes` minutes contain a barking window.

San Antonio ships 15 of 30. Spans from either rule that overlap form one bout; bouts closer than
`min_separation_minutes` merge as before. Episodes carry `triggers` (`continuous`,
`intermittent` or both) and `barking_minutes`, in the log, events, evidence metadata and replay.

Evidence for an episode is written `settle_seconds` after its end: `max(max_gap,
min_separation)` as before, or `min_separation + W + 1 min` with the intermittent rule on (41 min
for San Antonio). A window anchored before `end + min_separation` only qualifies once its W
minutes have passed, so finalizing earlier would let live results differ from replay (ADR 0003).
The lookback-edge margin grows by the same amount.

## Why

After 19 days of data (2026-11-09 to 11-28) the continuous rule had found one episode, while
most days had 30 to 60 minutes with barking in a 3-hour stretch. The barking is short bursts
with 30 s to several-minute pauses: a dog left out who barks on and off the whole time. The two
real cases are a dog barking at us the whole time we're in the yard (11-23 afternoon), and two
yards of dogs going at each other all morning (11-28, 10:03 to 11:20).

Raising `max_gap_seconds` instead was tried in replay. Up to 120 s it added almost nothing. At
180 s and above it produced episodes that were 90 % or more silence (0.8 min of barking across
12 min), which make weak evidence. Counting minutes with barking matches how a person hears it.
15 of 30 caught both real cases, with barking in more than half the minutes of every episode it
found (9 episodes on 8 days and 1 violation over the 19 days). 10 of 30 found 27 episodes,
several at around 30 %. 20 of 30 found only 3.

## Consequences

- One window at the confidence threshold marks a whole minute, so a minute with a single short
  bark counts the same as a minute of barking. The weakest episode in replay had 1.2 min of
  barking across 15 barking minutes. If that turns out too loose, add a per-minute floor.
- Evidence arrives up to ~41 min after the barking stops instead of ~10.
- The live page and `chase_seconds_until_episode` still describe only the continuous rule.
- Los Angeles also counts intermittent barking. We believe its wording is "30 minutes or more
  within a 3-hour period", but that's unverified, and 15 of 30 is our own threshold. The
  preset's caveat, which is printed into evidence, says so.
