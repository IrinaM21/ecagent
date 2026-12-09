# Why relevance is not scored on real data

Evidence for one evaluation decision (`docs/design-decisions.md`, Evaluation, Metrics): the eval grades interests and dislikes against a hand-written answer key per fixture, not with an automatic relevance score on the real scraped data. Script: `docs/scripts/interest_test.py` (needs `sentence-transformers` and `matplotlib`, not used by the eval).

- We tested replacing the keyword check (`interest_keywords`) with **cosine similarity of local embeddings** (`all-MiniLM-L6-v2`, sentence-transformers): activity text from the snapshot (title | categories | description) vs. the student's `current_truth` interests, best match. Neither method is right on every activity, and the only way to measure either is against human labels, so human judgment is the ground truth for relevance anyway. This, plus the noisy real data, is why the eval uses fixtures with an answer key written in advance
- **Test cutoff 0.45** on `data/snapshot-2026-11-11.db` (plot: [`docs/figures/interest-test.png`](figures/interest-test.png))
  - Clubs separate cleanly: real matches 0.49-0.64 (Point Four Photography 0.59, Personal Finance Club 0.64, Game Night 0.59), rest well below, one wrong match just above (Amateur Artists of Illustration 0.46 for photography)
  - Events are noisier: top scores are packed into ~0.33-0.48, real and wrong matches interleaved (EnterpriseWorks Tour 0.48 (real: entrepreneurship), Artists Talk 0.44 (wrong: music ensemble), Symphony Orchestra 0.43 (real: music), Men's Basketball at Duke 0.39 (wrong: "pickup basketball")), so any cutoff in that range misses some or passes some
- **Why events are harder** (snapshot, week of 2026-11-16):
  - Little text: 91 of 132 events have no summary, so the model sees a short title + event type, but club missions average ~420 characters and say what the club is about
  - Many events aren't activities a student joins: the largest types are Athletics (26, mostly games to watch), Exhibition (21), and talks/informational sessions. "Illini Men's Basketball at Duke" shares words with "pickup basketball" but isn't something the student plays
  - Recurring events repeat once per day (deduplicated by title in the test script)
  - Only one event that week clears the cutoff for any profile (EnterpriseWorks Tour, P2). Best events for the others: P1 0.33, P3 0.41, P4 0.38, P5 0.44. Few relevant events exist for most profiles that week, which is why the rubric accepts "nothing fits"
- **Vs. the old keyword check** (same script, plot: [`docs/figures/interest-test-keywords.png`](figures/interest-test-keywords.png)): each activity at its embedding score, colored by whether `interest_keywords` matched it

  | Profile | Events: keyword / embedding / both | Clubs: keyword / embedding / both |
  |---|---|---|
  | P1-simple | 1 / 0 / 0 | 21 / 4 / 3 |
  | P2-busy | 5 / 1 / 1 | 38 / 10 / 9 |
  | P3-picky | 5 / 0 / 0 | 457 / 53 / 50 |
  | P4-changing | 0 / 0 / 0 | 32 / 10 / 6 |
  | P5-long-context | 5 / 0 / 0 | 125 / 8 / 8 |

  - Keywords pass far more, mostly false positives from broad stems: "health" for P3 (457 of 1249 clubs), "music"/"jam"/"ensemble" for P5 (125 clubs, incl. Hive Society Improv, a dislike), "film" for P1 (Weekend Films: Toy Story 5), "basketball" for P2 (Illini games to watch)
  - The embedding check at 0.45 is stricter, and also misses real matches just under the cutoff: FIRST Illini Robotics 0.44 (P2), Illini Film and Video 0.36 (P1), Investment Portfolio Organization 0.45 (P4, rounds up), Symphony Orchestra 0.43 (P5)
  - Few embedding-only passes, some wrong: Social Gaming Club 0.53 (P4, real), Dancing Illini 0.52 (P3, real), Competitive Super Smash Bros. Club 0.46 (P4, wrong: "casual board games"), Amateur Artists of Illustration 0.46 (P1, wrong)
  - So embeddings trade many false positives for some false negatives near the cutoff. We suspect tuning the cutoff or the model would move the errors, not remove them
  - Other automatic scores (e.g. a keyword + embedding hybrid) were not tested: any of them has the same validity/objectivity problem (it can only be checked against human labels), so relevance moves to manual grading instead
- Dislikes (`no_avoid`) have the same problem: `avoid_keywords` can't tell Hive Society Improv (P5 dislikes improv) from a music group, so dislikes go in the fixture answer key too
- The script and plots stay as the evidence for this decision, and `sentence-transformers` is only needed to rerun it (not by the eval)
