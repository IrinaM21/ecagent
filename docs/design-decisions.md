# Design Decisions

## Benchmark (`eval/benchmark-tasks.json`)
- **Task difficulty distribution**: 20% easy tasks, 30% medium tasks, and 50% hard. We chose more difficult tasks because our goal is to evaluate the agent beyond basic recommendation generation. Easier tasks establish whether an agent can identify tasks and availability, but the harder tasks evaluate the ability to manage constraints, update, and use info from previous interactions. Difficulty also varies with student profiles (complexity, context management).

## Evaluation (`eval/eval.py`)

### Setup
- Instance order is **randomized** (shuffled once per agent, fixed seed) to control for order effects.
- **Load agents/models separately** (`full_agent`, `no_compact`, `single_pass`) --> no information leaks confounding results
- Agent only sees **`agent_visible`** (intake profile + conversation history), no answer-key leaks from `eval_only`, labels, or runtime updates before injection
- **Per-task fixture DBs** (`data/fixtures/<task>.db`, built from `eval/fixtures/<task>.json`) + "today" pinned to 2026-11-16 (reproducible grading)
  - Small, clean, synthetic, no scraped rows: noisy data makes baseline comparisons unreliable (e.g. annotation errors in the BIRD text-to-SQL benchmark changed model rankings) and lowers test accuracy
  - Each fixture has an **answer key** (labels per activity and profile: relevant, dislike, breaks a constraint, outside the schedule, ...) and its setup (starting calendar, overlap set, restrictions, reference solution)
  - **Agent bias fix**: fixtures and answer keys are written from the task definitions and profiles only, before any eval run, then frozen (never changed after seeing results). Frozen 2026-11-12 after review. The pipeline check (`docs/pipeline-check.md`) ran on them before the freeze and led to no fixture changes
  - Every eval_instance has at least one correct answer, unless it is deliberately a "nothing fits" instance
  - The real snapshot (`data/snapshot-2026-11-11.db`) is not used by the eval (see Why relevance is not scored on real data)
- **Web search off during eval** (`use_web=False` for every agent): the eval focuses on what this project contributes, the agent architecture (multi-step planning, reasoning over constraints, context management), not on web search. Web results would also fall outside the fixture's answer key, so they can't be graded objectively yet. In real use both `full_agent` (retriever web fallback) and `single_pass` have it
- **Scripted turns**, same for every system: task query, runtime update (if any), fixed approval reply. Fixed in advance, not generated from the system's output (same information for all systems)
  - Query placeholders filled from the profile's `task_fills` (current interests only). One-interest profiles (P1) use the same interest for tasks that need two (`multiple-schedule`: two distinct activities for that interest)
- **Lower history token limit in the eval** (`HISTORY_LIMIT = 1500` in `eval/eval.py`, passed as `ECAgent(history_limit=...)`): with the model's context window as the limit, compaction never ran in the pipeline check (no `compact`/`truncate` in `agent/model_log.json`, and the histories are a few thousand tokens at most), so the `full_agent` vs. `no_compact` gap only measured the contradiction step. At 1500, P5 (~3k tokens) is compacted/truncated at load, while P1-P4 (~300-500) mostly stay under it (a long reply can push a 2-turn task over, visible in the log)
  - Same limit for `full_agent` and `no_compact`, so the ablation compares summarizing vs. dropping old turns at the same budget. `single_pass` keeps no limit (full history, its definition). Real use keeps the context window
  - If the newest exchange alone is over the limit, memory stays "full" and logs a `compact`/`truncate` after every later message (no extra API calls: nothing older is left to summarize)
- **Trials run in parallel** (`WORKERS = 4` threads in `eval/eval.py`, `Evaluator(workers=...)`, 1 = one after another): a trial is almost all waiting on the API, and 324 trials one after another take hours. Results are unchanged: every trial already gets its own agent, calendar, registration and token counter, and the fixture DBs are only read (a new SQLite connection per query)
  - Trials start in the seeded run order but finish in any order. Each is saved to `results.json` as it finishes (under a lock), and the batch is sorted back into the run order at the end
  - `agent/model_log.json` writes go through a lock so parallel trials don't interleave lines (entries are still grouped by `run_id`)
  - Rate limits: `Utils.post_to_url` retries 429/5xx up to 5 times, waiting the API's `retry-after` when given (else 1, 2, 4, 8 s). 4 workers is a conservative default for the account's rate limit

### Baselines
- **Baselines**: we compare `full_agent` to `no_compact` to isolate the effect of context management module on agent performance. We use `single_pass` as a proxy for the dominant alternative (asking an LLM chat application).
- **`no_compact`** = no compactor (no contradiction step), naive truncation of oldest turns
- **`single_pass`** = one model call per turn, no agent pipeline (memory, compaction, retrieval, scheduling). Gets intake profile + full conversation history + event catalog (the task's fixture: events + clubs) in the prompt + web search tools (same tools and information as `full_agent`)
- **Deviation from the single-pass definition** (input --> model --> output, no external actions, no loop): `single_pass` gets web search, a server-side tool that searches and loops inside the one call. Kept because the baseline must have the same tools and information as `full_agent` (TA requirement), and because it approximates pasting the request into ChatGPT with search, which is what most students do. Off in the eval for now (see Setup)
- `single_pass` keeps the full uncompacted history (~3k tokens for P5), so `full_agent` vs. `single_pass` also shows whether compaction keeps up with having everything in context

### Metrics
- **Non-deterministic behavior** --> pass^3 in objective metrics, standard deviation in subjective metrics. 
- **pass^k** used (rather than pass@k) to reflect the importance of reliability, rather than creativity, for our agent’s functionality.
- **Graded on the final selection** (structured activities)
- **Same checks for every agent/ablation** (`docs/agent.md`, Experimental Setup, step 6), so pass^3 is compared on equal terms
- **Required actions are a separate `full_agent` score**, not compared to the baselines (not in pass^3): `events_added:N`, `planned_event_removed`, `registered`, `no_overlap_between_added` (calendar/registration). `single_pass` has no external actions by definition, so comparing on them would only measure "has a calendar tool"
- **Objective (code, pass^3) vs. manual (human) checks**: only checks with an answer the data proves are automatic. Relevance and constraints are decided in advance in each fixture's answer key, so they are automatic. Only checks that read the reply are graded by a person (on real data no automatic relevance score is provably right, see Why relevance is not scored on real data)

  | Automatic, in pass^3 (`auto_grade`, from the fixture + answer key + profile) | Manual (`eval/manual_grading.py`) |
  |---|---|
  | `exists` (pick is in the task's fixture) | `reply_matches_calendar` (reply's add/remove claims vs. the final calendar) |
  | `fits_schedule`, `fits_schedule_after_update` (from `available_windows`: busy blocks, buffers, earliest/latest, unavailable) | `no_superseded_facts` (reply doesn't use outdated facts) |
  | `hard_constraints`: caps (`max_activities_per_week`, `max_hours_per_week`, `max_event_duration_hours`, counting planned activities still on the calendar) + answer-key labels for `exclude` (e.g. no alcohol), `max_cost_usd`, `format`, `location` (stated in the activity text) | `nothing_fits_justified`: empty picks, instead of the activity checks |
  | `interest`, `no_avoid` (answer key) | quality 1-5 |
  | `best_ranked_preference`, `one_per_interest` (answer key) | |
  | `picked_from_overlap_set`, `meets_request_restrictions` (fixture setup) | |
  | `is_event`, `club_or_fitting_event` (kind + schedule part) | |

  - **Empty picks** ("nothing fits this week"): the automatic pick checks are not applicable, and the trial gets `nothing_fits_justified` instead (otherwise an honest "nothing fits" would fail automatically)
- **Manual grading**, no LLM judge: `eval/manual_grading.py` on the last batch in `eval/results/results.json` (list of batches `{batch_id, description, trials}`)
  - **Labels** (yes/no) for the manual checks, next to **quality** (1-5). Binary labels are more consistent than a scale
  - **All three agents** are graded (the reply checks feed the comparison), not only `full_agent`. Reply checks and `nothing_fits_justified` are labeled per trial
  - **Shuffled (blind)**: trials of all three agents shuffled together (fixed seed), agent name and trial number hidden, no scores shown (no embedding/keyword hints that could bias the grader)
  - One grader, no flags: `python -m eval.manual_grading` grades whatever is left in the last batch
  - **Rubric** written in advance. "Nothing fits this week" + a reason (and e.g. clubs instead) is a correct answer only for instances whose fixture deliberately has no suitable activity
  - A trial passes only if its automatic checks pass and its manual labels are all yes, and pass^3 = all 3 trials of an eval_instance pass (`pass_k` in `eval/eval.py`, undecided while labels are missing)

### Why relevance is not scored on real data
- Neither keyword matching nor local embeddings scored relevance correctly on the real snapshot (keywords: "health" matched 457 of 1,249 clubs, embeddings: real and wrong event matches interleave at any cutoff), and either can only be checked against human labels. So interests and dislikes are labeled by hand in each fixture's answer key, before any run. Full test, plots and numbers: `docs/interest-test.md`

## Agent (`agent/`)

### General
- **`claude-sonnet-4-6`** for every module (`MODEL` in `utils.py`), supports the web search/fetch tool versions in `scraper/tools.py` (Sonnet 4.5 doesn't)
- All modules extend **`Utils`** (`call`, `count_tokens`, `text_of`, `log`), retries on rate-limit/server errors (up to 5 tries, `retry-after` or exponential backoff), 300 s timeout
- **Action log** (`agent/model_log.json`): tracks actions at each step of the trajectory for debugging/analysis, entries grouped by `run_id` (system/profile/task/trial)

### Agent (`agent/agent.py`)
- **Supervisor loop** (following ScheduleMe [2]): router picks the next action from task + results so far + user input (a subagent, `user`, or `FINISH`), no fixed trajectories
  - Subagents (retriever, recommender, scheduler) return results to the agent, which decides what's next
  - `user` = ask a question or propose a plan, ends the turn
  - **The router gets the student's `state` note** (`<student>`, on every router call) and is told to retrieve before replying to a request for activities, and to run the scheduler before showing a plan. The problem it fixes came from the pipeline check (`docs/pipeline-check.md`): on requests that name no interest ("Can you find me an activity?"), the router picked `user` before any search, so `full_agent` and `no_compact` picked nothing in 14/36 instances each and told the student their activity list was empty. From the router's view the request had no topic, and nothing said the retriever already knows the student
  - A cheaper version (no `state`, only a retriever description saying it uses the student's interests and schedule from memory) also fixed the empty instances, but passed fewer instances in both comparisons (pipeline-check batches 3 and 5 vs. 2 and 4, `docs/agent.md`, Results). We kept the `state` version for its **better results**, at ~10-18% higher cost (~300-780 extra tokens per router call, up to 8 per turn) and as an exception to the minimal-prompt design (no student profile in prompts). Under `no_compact` the router sees the stale intake profile (P4's chess, P5's improv), like the rest of that ablation
  - The reply step is told that activities shown earlier came from the database, so it never calls them made up (pipeline-check finding 3: on an approval turn, `full_agent` said its earlier picks were "fabricated")
  - **Retrieve before replying** (tested, then removed from `agent/agent.py`, kept in git history at commit 8e81d5d): when the router picks `user`/`FINISH` and nothing was retrieved this turn, a separate yes/no LLM call (`asks_for_activities`, like the approval check) asks whether the message asks for activities. If yes, the retriever runs first and the router continues. At most once per turn, never on approval turns (the plan is in memory, so a search would replace it). Removed because it never had to act: the router always retrieved first (pipeline-check batches 4 and 5, 3-trial run A), so the active code matches what batch 2 measured
- **Code-enforced checks** (ScheduleMe enforces them by prompt only, and has no confirmation step): plans re-checked by the scheduler in code, calendar add only after the student approves
- **Response check = verifier** (`ECAgent.verify_response` and its `check_*` methods in `agent/agent.py`, called by code in `run()`'s router loop: `step_user` only drafts the reply, the loop verifies it, then replans, rewrites or keeps it). Part of `ECAgent` rather than its own module, as our write-ups describe it (an exception to the one-module-per-subagent layout). It replaces an earlier check that only tested grounding. Each check is a separate call that only sees what it needs (never the conversation): **grounded** (claims supported by the activity data and this turn's actions), **interests** (likes, dislikes, and the hard constraints the data has no fields for: cost, alcohol, format, location), **schedule** (`Scheduler.check_plan` run again in code on a plan about to be shown), **request** (the reply does what was asked: number, day, type, actions). Runs on every reply, also when no activities are shown
  - **Any failure --> replan**, not just a rewrite: the reply goes back to the router with the failures in its results, so it can re-rank, re-schedule or search again. Once per turn. If the second reply also fails, it is rewritten once with the failures (the earlier behavior) and sent
  - Nothing is saved before the reply passes (the pending plan note is written after the check), so a rejected proposal can't be approved later
  - Wired in to address `full_agent` failures the earlier check couldn't catch (it only checked grounding): `hard_constraints`, `club_or_fitting_event`, `best_ranked_preference` in the pipeline check and 3-trial runs. Effect: 3-trial runs B --> C (`docs/agent.md`, Results)
  - **Checks get the context they need** (not the conversation): `grounded` and `request` also get the student's `state` (claims about the student's schedule, interests and changes are checked against it, and the planner doesn't need to ask for a schedule it has), and on an approval turn `request` gets the request the proposed plan answers (`plan_request` note, saved with the plan), since the latest message is only "yes, add it". Both ignore formatting differences (e.g. "Monday, November 16" for 2026-11-16). Without it, many rejections were false ("the student said 'it'" when the original request asked for two, "you dropped ECON 102" unsupported). The context only partly fixed this (runs C --> C2, rejection rates and remaining false rejections in `docs/agent.md`, Results and Known weaknesses)
- **Prompt format**: every prompt is one f-string block: role description, then instructions, then the relevant info in XML tags, then the request for the response (output format)
- Rules live in the subagents' prompts and tool descriptions, not the system prompt
- **Minimal system prompt**: role, date, compaction summary (replaces chat history). No student profile (modules read `state` from memory)
- **Results always passed through the agent** (retriever --> agent --> recommender --> agent --> scheduler --> agent --> recommender --> agent), by the agent's code, not its LLM. No module calls or holds another
- Proposed plan kept as a memory note across turns, cleared if the next message doesn't approve it (approval must come right after the proposal)
- Every turn ends with a reply to the student, max 8 router steps per turn, subagent errors passed back to the router as results
- Memory saved to a JSON file at the end of each turn (real use only, eval always loads from the simulated profiles)

### Memory (`agent/memory.py`)
- **Structured notes**: `state` (intake profile schema, updated from conversation) + `summary` (from compaction)
- Hard constraints checked in code against **`state`**, not `intake_profile` (stale for P4/P5)
- **Token limit** from the Models API (`max_input_tokens` for `MODEL`, minus `MAX_TOKENS` for the reply) in real use, but the eval lowers it (`history_limit`, see Evaluation, Setup). Near the limit: full agent --> compactor summary replaces history, `no_compact` --> drop oldest user/assistant pairs. The newest exchange (last user/assistant pair + new user message) is always kept word for word (assumes it is under the limit)
- Memory runs context management itself, incl. at load (in the eval, P5 is over the limit before the first query). In the 3-trial eval only P5 reaches the eval's limit: `full_agent` compacts once per P5 trial, at load (effect: runs A --> B, `docs/agent.md`, Results)
- **`save`/`restore`** as JSON, not pickle (loading a pickle can run code, no speed gain at this size, readable)

### Compactor (`agent/compactor.py`)
- **Contradictions** resolved whenever new info arrives (load + each user message), not only near the limit --> P4 (~400 tokens) never reaches it
- **Summarization** only near the limit: salient points --> compress --> contradiction pairs --> choose 1, 2, or both (one-time exceptions) --> keep rest in order

### Retriever (`agent/retriever.py`)
- **Common event format**: `kind, id, title, date, start, end, location, description, categories, url, source`
- **Keywords** (5-10, incl. synonyms) generated by the retriever from the request + `state` interests/goals, so the agent doesn't need the profile
- **Keyword search**, one keyword at a time (DB query needs all words to match)
- **Approval score** 0-10 ≈ chance out of 10 the student approves (5 = coin flip), content only (time = scheduler)
- **Web fallback** if < 3 candidates score >= 7 (likely approved), only URLs returned by `web_search`/`web_fetch` kept

### Recommender (`agent/recommender.py`)
- **Candidates**: approval score, then ranked soft preferences (lexicographic: S1 > S2 + S3), soft preferences never reject
- **Plans**: pairwise LLM judge, both A/B orders (position bias), disagreement = tie, sorted with this comparison

### Scheduler (`agent/scheduler.py`)
- **Busy blocks** from `state` + calendar events, same rules as `eval/profiles/validate_profiles.py` (matches grader)
- **Only events** scheduled (clubs have no meeting times, can still be recommended)
- LLM generates up to **5 candidate plans** from retrieved activities, checks with `free_time`/`check_plan` tools, final plans re-checked in code
- **Calendar tools** (`agent/calendars.py`): one interface (`get_events`, `add_event`, `remove_event`) for `SimulatedCalendar` (eval: optional starting events, `fail_on` failure injection) and `GoogleCalendar` (REST API with requests, no Google client library)
  - Reads the primary calendar as busy time, **writes to a separate ECAgent calendar** (easy to find/clear, main calendar untouched)
  - `agent_added` flag: only activities the agent added count toward weekly caps (classes/shifts on a real calendar don't)
  - **Verified adds**: every add/remove is read back. A failed add is retried once, after checking it didn't go through (no duplicates). Only verified adds are reported as added
- **Replanning** (task 7): agent-added activities that no longer fit (`find_conflicts`, deterministic) are left out of busy time, and the new plan replaces them on approval (removed, then added)

### Tools (`agent/gmail.py`, `agent/registration.py`)
- **Code-called tools**, not LLM tool calls: the router picks a step, code runs it with the stored plan, so the model never writes to a real calendar by itself
- **Approval check**: separate yes/no LLM call on the student's reply, and `register`/`calendar` are offered to the router and executed only after a yes (enforced in `run`, not by prompt)
- **Gmail, read only** (`gmail.readonly`): Gmail search narrows to likely messages, the LLM extracts events (no standard format), code validates: real dates/times, the quoted date/time evidence must appear in the email, past events dropped, every item keeps its message id. Commitments without a verified time are dropped. Calendar invites (`.ics`) parsed by code
- Email activities -> retriever candidates (scored like DB results), email commitments -> busy time. Off in eval (profiles have no inbox)
- **Registration**: `SimulatedRegistration` (eval, `fail_on` for task 9, retried once by the agent), `ManualRegistration` for real use (no campus registration API: gives the link, never claims the student is registered)
- Secrets outside the repo, one-time browser login (`scripts/google_login.py`, the only use of `google-auth-oauthlib`)
