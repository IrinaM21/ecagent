# ECAgent

## Overview

ECAgent helps UIUC students find extracurricular activities (campus events and clubs) that match their interests and fit their schedules, and adds approved plans to their calendar. A router (supervisor loop) calls subagents for retrieval, ranking and scheduling, memory keeps a structured, up-to-date note of the student, and every reply is checked before it is sent. This page is the technical companion to our agent paper: how the agent is built (Agent Design), how it is evaluated (Experimental Setup) and every eval run so far (Results). Design choices and their reasons are in `docs/design-decisions.md`, the simulated students in `docs/benchmark.md`.

Related agents we build on: CoS [1] (ranking candidate plans), ScheduleMe [2] (supervisor loop over specialized agents) and Calendar.help [3] (explicit task-to-agent mapping, human approval before acting).

## Agent Design

![agent-architecture](./figures/architecture.png)

One turn: (1) student request, (2) memory update (compactor), (3) retriever, (4) recommender, (5) scheduler, (6) plan draft to the student, checked by the verifier, (7) approved plan to the calendar (`scripts/architecture.py`).

### Components
- (`agent/agent.py`): Interfaces with the user and coordinates actions [2]. Interprets the query and validates ECAgent response [3]. The verifier is part of this module: it checks every draft reply (grounded in the activity data and the student's state, fits the student's interests and constraints, fits the schedule, does what was asked).
- (`agent/retriever.py`): Discovers relevant events from event info cached in `scraper/db.py` (scraped weekly by `scraper/scrape.py`). If there are insufficient relevant results (k < 3 at approval score threshold = 7), appends info found with web_search / web_fetch. Converts event info to a common structured representation [4].
- (`agent/memory.py`): Persistent memory (structured note-taking). Calls context management (`agent/compactor.py`) module if near token limit, returns relevant user interest and preference info.
- (`agent/compactor.py`): Identifies salient details, contradictions in persistent memory --> LLM-generated summary (`Claude Sonnet 4.6`)
- (`agent/recommender.py`): Ranks retrieved event info (`agent/retriever.py`) and generated plans (`agent/scheduler.py`) [1] according to the query and retrieved user info (`agent/memory.py`).
- (`agent/scheduler.py`): Generates candidate schedules, checks them against hard constraints. The final selection (`agent/recommender.py`) is returned to the main agent (`agent/agent.py`) for validation and user approval.

### Pipeline
Supervisor loop [2]: for each student message, memory resolves contradictions and manages context, then the router (`agent/agent.py`) picks the next action from the task + results so far + user input (retriever, recommender, scheduler, calendar, or reply to the student). The router sees the student's `state` note, so a request that names no interest still leads to a search (see `docs/design-decisions.md`). Subagents return their results to the agent. Each turn ends with a reply, checked by the verifier (grounded in the data, fits the student's likes and constraints, fits the schedule, does what was asked). A rejected reply goes back to the router once (replan), and a second rejection gets one rewrite with the failed checks. Plans are only added to the calendar after the student approves them.

## Experimental Setup

1. `eval/profiles/simulated-profiles.json` --> load simulated student `profiles` with preferences, interests, + hard (scheduling) constraints
2. `eval/benchmark-tasks.json` --> load `tasks`, `eval/fixtures/<task>.json` --> load each task's fixture (a small synthetic events/clubs database + an answer key saying which activities are correct for each profile, written before any run and frozen)
3. Load: `full_agent` (our design), `no_compact` (`full_agent` with naive truncation in place of `agent/compactor.py`), `single_pass` (`full_agent` - `agent/compactor.py` - `agent/memory.py` - `agent/retriever.py` - `agent/scheduler.py` + manually input user preferences, constraints + event catalog in the prompt + web search tools, one model call per turn). Web search is off for every agent in the eval (see `docs/design-decisions.md`)
4. Pre-compute the cross product (`profiles` x `tasks`), limited to each task's profiles --> 36 evaluative instance pairs.
5. For each agent/ablation: (1) randomly select an instance (2) run it for 3 trials 
6. Score results: (1) pass^3 (auto in loop: picks checked against the fixture's answer key + hard constraints. The reply text checks are labeled manually, blind. Required actions are a separate `full_agent` score, not compared to baselines), (2) manually grade subjective quality from 1 to 5
7. Report results (`eval/results/results.json`): Overall pass/fail (`pass_overall=True` if average pass^3 per instance is at least 10 percentage points higher than both baselines', mean per-trial quality scores >= 4, with standard deviation <= 0.5, else `False`) + pass^3 and quality score for each instance/trial

## Results

### Final results (paper): run C2

Batch `2026-12-08T04:22:53` in `eval/results/results.json`, the code in this repo. 3 trials per agent per instance (324 trials). The table uses automatic checks. All 108 `full_agent` trials were also graded by a human: with the manual checks its pass^3 is still 29/36, and quality is 3.81 (SD 1.00) on the 1-5 scale. Baseline trials were not manually graded. Regenerate every number below with `python -m eval.summarize 2026-12-08T04:22:53` and the verifier numbers with `eval/results/verifier-stats.json` (`README.md`, Reproduce the results).

| | `full_agent` | `no_compact` | `single_pass` |
|---|---|---|---|
| pass^3 (instances) | 29/36 (80.6%) | 21/36 (58.3%) | 16/36 (44.4%) |
| Trials passed | 95/108 (88.0%) | 72/108 (66.7%) | 65/108 (60.2%) |
| Required actions | 62/66 | 61/66 | N/A |
| Tokens / cost per trial | 38.8k / $0.189 | 32.1k / $0.138 | 8.8k / $0.033 |

![results-by-task](./figures/results-by-task.png)

The sections below are the runs that led here, in order: the pipeline check (1 trial per instance, batches 1-5), then the 3-trial runs (A, B, C, C2 and three single fixes).

### Known weaknesses (from these runs)
- **Verifier false rejections**: it rejects 79% of `full_agent`'s drafts in C2, often wrongly (replies that ask for approval before adding, check answers that can't be parsed), so most turns replan and cost goes up
- **Constraints recorded as preferences**: in P4 `match-interest`, memory saved the student's new "no weekends" as a ranked soft preference, not a hard constraint, so the code checks (hard constraints only) allowed a Saturday event
- **`adapt-schedule`** (0/3 trials): on the schedule-change turn the router ran the scheduler without retrieving activities first. The scheduler flagged the clashing planned event but had nothing to replace it with. On the approval turn there was no plan to approve, so the agent only proposed a replacement. The calendar stayed unchanged (clashing event not removed, nothing added), and the proposal on top of the two planned events breaks P4's limit of 2 activities per week
- **Unrequested registration**: `full_agent` registered the student without being asked in 48 of 93 trials of tasks that don't ask for it. Not a graded check
- **`match-interest`** (2/5 pass^3): open-ended requests sometimes get an event that doesn't fit the schedule (`club_or_fitting_event` 6/15 failures)

### Pipeline check (`docs/pipeline-check.md`, `eval/results/pipeline-check.json`)
One trial per agent/ablation per eval_instance (36 x 3 = 108 trials per batch), automatic checks only (no manual grading), not the full eval. Pass = all automatic checks pass. Empty = no activity picked (fails once manually graded).

| Batch | `full_agent` pass / empty | `no_compact` pass / empty | `single_pass` pass / empty | Cost (`full_agent`) |
|---|---|---|---|---|
| 1. Original router | 19/36 / 14 | 17/36 / 14 | 18/36 / 3 | $3.22 |
| 2. Student state passed to the router (current router) | 32/36 / 0 | 21/36 / 0 | 17/36 / 4 | $4.72 |
| 3. Retriever description instead | 29/36 / 0 | 21/36 / 0 | 19/36 / 2 | $3.86 |
| 4. Batch 2's router + retrieve-before-replying check | 31/36 / 0 | 23/36 / 0 | 21/36 / 2 | $4.45 |
| 5. Batch 3's router + retrieve-before-replying check | 29/36 / 0 | 21/36 / 0 | 24/36 / 1 | $4.01 |

Batch 3's last 4 `single_pass` trials first failed on the API account's credit limit (not the agent) and were rerun into the same batch (`eval/rerun_errors.py`).

- Batch 1: on requests that name no interest, the router replied before any search, so `full_agent` and `no_compact` picked nothing in 14 instances each and said their activity list was empty
- Batches 2-3 fixed this (no empty instances). Batch 3 does it with a router description instead of the student's state, at 32% fewer `full_agent` input tokens than batch 2. `full_agent` passed 29/36 in batch 3 and 32/36 in batch 2 (one trial per instance)
- Batch 4 (2026-12-07) returned to batch 2's router for its better results and added the code check. Same fixtures, profiles, tasks, model, date and seed as batches 2-3, history limit = the model's context window (the eval's 1,500-token cap was off for this batch). No empty `full_agent`/`no_compact` instances, as in batches 2-3. The code check never had to run the retriever (the router always retrieved first)
- Batch 5 (2026-12-07): batch 3's router (description, no state) + the same check, same setup as batch 4. No empty instances either, and the check never fired again, so it was removed (the active code is batch 2's router). `full_agent` 29/36 vs. 31/36 in batch 4 at 10% lower cost (571k vs. 731k input tokens): with the state, `full_agent` passed 32 and 31 (batches 2, 4), without it 29 and 29 (batches 3, 5)
- Batch 2 vs. 4 differences are nondeterminism: the code path is the same (the check only ran when the router was about to reply, always answered "no", and changed nothing). The one `full_agent` difference, P2 `resolve-conflicting`, passed in 2 of its 7 runs so far, under both routers
- `full_agent` required actions (calendar, registration): 22/22 in batch 3
- `full_agent` required actions: 21/22 in batches 4 and 5
- All batches: `full_agent` and `no_compact` sometimes register the student without being asked (13-17 trials per agent per batch, 32 and 33 of 72 `full_agent` + `no_compact` trials in batches 4 and 5)

### 3-trial runs (`eval/results/results.json`, `eval/results/fix-*.json`)
3 trials per agent/ablation per eval_instance (324 trials per run), automatic checks only (only run C2's `full_agent` trials were manually graded). pass^3 = instances where all 3 trials pass, trials = trials that pass. Same fixtures, profiles, tasks, model, date and seed as the pipeline check, and batch 2's router (student state). Cost = `full_agent` at $3 / $15 per million input / output tokens.

| Run | History limit | `full_agent` pass^3 / trials | `no_compact` pass^3 / trials | `single_pass` pass^3 / trials | Cost (`full_agent`) |
|---|---|---|---|---|---|
| A. Batch 4 setup | context window | 29/36 / 92/108 | 20/36 / 66/108 | 15/36 / 67/108 | $13.19 |
| B. A + history limit | 1,500 | 27/36 / 89/108 | 20/36 / 65/108 | 16/36 / 68/108 | $13.39 |
| C. B + verifier | 1,500 | 30/36 / 96/108 | 23/36 / 74/108 | 18/36 / 68/108 | $18.02 |
| C2. C + verifier context | 1,500 | 29/36 / 95/108 | 21/36 / 72/108 | 16/36 / 65/108 | $20.45 |
| A + register only when asked | context window | 28/36 / 93/108 | 21/36 / 69/108 | 13/36 / 61/108 | $13.01 |
| A + no false "no data" claims | context window | 29/36 / 92/108 | 20/36 / 66/108 | 17/36 / 68/108 | $13.16 |
| A + response check without activities | context window | 30/36 / 95/108 | 21/36 / 69/108 | 14/36 / 60/108 | $13.45 |

- **Run-to-run variation**: `single_pass` runs the same code in every row (it has no history limit, verifier or fixes) and still ranges 13-18 pass^3 and 60-68 trials, so differences of that size are noise. Within run A, `full_agent` passed 32 instances at least once but 29 in all 3 trials
- **No empty instances** for `full_agent` or `no_compact` in any run (`single_pass`: 2-6 trials)
- **History limit (A --> B)**: compaction now runs, but only for P5 (~3k tokens of history, P1-P4 stay under 1,500): `full_agent` compacted once per P5 trial at load, `no_compact` truncated 64 times. Summarizing kept almost everything: `full_agent` passed 18/21 P5 trials with compaction vs. 19/21 without. `no_compact` stays weak on the profiles whose facts change (P4 1/21, P5 6/21 vs. 21-22/24 on P2, P3)
- **Verifier (B --> C)**: both agents gained 3 pass^3 instances and lost none (`full_agent`: P1 `multiple-schedule`, P3 `resolve-conflicting`, P3 `match-interest`). `full_agent` passed all 24 P3 trials (20/24 before), `club_or_fitting_event` failures 11 --> 5, required actions 64/66 (62/66). Cost +35% (`no_compact` +68%). But it rejected 87% of `full_agent`'s replies (90% `no_compact`, failures: grounded 477, request 361, interests 12), so 206 trials replanned: much of the gain is the second attempt. Many rejections were false, from missing context: `request` only saw "Yes, please add it" on approval turns, and `grounded` didn't see the student's state (flagged "you dropped ECON 102", "before your rehearsal"), plus date-format nitpicks. Real catches: schedule claims for unchecked activities, "I'll add it now" + "Shall I add it?", unrequested registration. Run C2 (verifier with context, `docs/design-decisions.md`) measures the fix
- **Verifier context (C --> C2)**: same results within run-to-run variation (`full_agent` 29/36, 95/108. Gained P5 `match-interest`, lost P1 `multiple-schedule` and P3 `match-interest`. P5 20/21 trials vs. 17/21), at +13% `full_agent` cost (the state goes into two checks per draft). Rejections only fell from 87% to 79% (`full_agent`) and 90% to 85% (`no_compact`). Of 510 rejected drafts: 94 were `request` failures for asking approval before adding to the calendar (the check doesn't know the agent always asks first), and 69 had a check whose answer couldn't be parsed (counts as a failure: 48 `grounded`, 27 `request`, and 31 drafts were rejected only for that). Remaining catches include real ones (a made-up "home every weekend" rule, "the only robotics activity this week" when the retriever found 5)
- **Register only when asked**: unrequested registrations 48 --> 0 (`full_agent`) and 46 --> 0 (`no_compact`), but `multi-step` (the only task that asks) registered in 11/15 and 12/15 trials (15/15 before): the yes/no check said "no" on all 6 P1 `multi-step` approvals and 1 P5 one. A reworded prompt (the approval only confirms the plan, it doesn't take back a request to register) answered all 22 eval request/approval pairs correctly (2 calls each). Not run as a 3-trial eval yet. Pass rates are unaffected (registration isn't a graded check). Not in the code yet
- **No false "no data" claims**: no measurable effect, nothing left to fix (0 empty instances and no false "nothing found" replies in run A). Not in the code
- **Response check without activities**: best of the three fixes (`full_agent` 30/36, 95/108, `hard_constraints` failures 5 --> 2), within run-to-run variation, +2% cost. Covered in the code by the verifier, which checks every reply (run C)
- The fixes ran as in-memory variants of the run A code, 3 at a time in parallel with run B. One run B trial hit a network error and was rerun with run B's code. Run C's first attempt hit the API credit limit after 3 trials, and the other 321 were rerun into the same batch

## References
[1] @misc{zhao2025cosoptimaleventscheduling,
      title={CoS: Towards Optimal Event Scheduling via Chain-of-Scheduling}, 
      author={Yiming Zhao and Jiwei Tang and Shimin Di and Libin Zheng and Jianxing Yu and Jian Yin},
      year={2025},
      eprint={2511.12913},
      archivePrefix={arXiv},
      primaryClass={cs.AI},
      url={https://arxiv.org/abs/2511.12913}, 
      }
[2] @misc{wijerathne2026schedulememultiagentcalendarassistant,
      title={ScheduleMe: Multi-Agent Calendar Assistant}, 
      author={Oshadha Wijerathne and Amandi Nimasha and Dushan Fernando and Nisansa de Silva and Srinath Perera},
      year={2026},
      eprint={2509.25693},
      archivePrefix={arXiv},
      primaryClass={cs.AI},
      url={https://arxiv.org/abs/2509.25693}, 
      }
[3] @inproceedings{Cranshaw_2017, series={CHI ’17},
    title={Calendar.help: Designing a Workflow-Based Scheduling Agent with Humans in the Loop},
    url={http://dx.doi.org/10.1145/3025453.3025780},
    DOI={10.1145/3025453.3025780},
    booktitle={Proceedings of the 2017 CHI Conference on Human Factors in Computing Systems},
    publisher={ACM},
    author={Cranshaw, Justin and Elwany, Emad and Newman, Todd and Kocielnik, Rafal and Yu, Bowen and Soni, Sandeep and Teevan, Jaime and Monroy-Hernández, Andrés},
    year={2017},
    month=May, pages={2382–2393},
    collection={CHI ’17} }

[4] @article{10.1145/1869397.1869401,
    author = {Refanidis, Ioannis and Yorke-Smith, Neil},
    title = {A constraint-based approach to scheduling an individual's activities},
    year = {2010},
    issue_date = {November 2010},
    publisher = {Association for Computing Machinery},
    address = {New York, NY, USA},
    volume = {1},
    number = {2},
    issn = {2157-6904},
    url = {https://doi.org/10.1145/1869397.1869401},
    doi = {10.1145/1869397.1869401},
    abstract = {The goal of helping to automate the management of an individual's time is ambitious in terms both of knowledge engineering and of the quality of the plans produced by an AI system. Modeling an individual's activities is itself a challenge, due to the variety of activity, constraint, and preference types involved. Activities might be simple or interruptible; they might have fixed or variable durations, constraints over their temporal domains, and binary constraints between them. Activities might require the individual being at specific locations in order, whereas traveling time should be taken into account. Some activities might require exclusivity, whereas others can be overlapped with compatible concurrent activities. Finally, while scheduled activities generate utility for the individual, extra utility might result from the way activities are scheduled in time, individually and in conjunction.This article presents a rigorous, expressive model to represent an individual's activities, that is, activities whose scheduling is not contingent on any other person. Joint activities such as meetings are outside our remit; it is expected that these are arranged manually or through negotiation mechanisms and they are considered as fixed busy times in the individual's calendar. The model, formulated as a constraint optimization problem, is general enough to accommodate a variety of situations. We present a scheduler that operates on this rich model, based on the general squeaky wheel optimization framework and enhanced with domain-dependent heuristics and forward checking. Our empirical evaluation demonstrates both the efficiency and the effectiveness of the selected approach. Part of the work described has been implemented in the SelfPlanner system, a Web-based intelligent calendar application that utilizes Google Calendar.},
    journal = {ACM Trans. Intell. Syst. Technol.},
    month = dec,
    articleno = {12},
    numpages = {32},
    keywords = {Greedy algorithms, activity modeling, constraints, intelligent calendar applications, preferences}
    }