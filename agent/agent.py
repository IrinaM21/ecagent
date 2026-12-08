import json
import re
from datetime import date, timedelta

from agent.calendars import CalendarError, SimulatedCalendar
from agent.compactor import Compactor
from agent.memory import Memory
from agent.recommender import Recommender
from agent.registration import ManualRegistration, RegistrationError
from agent.retriever import Retriever
from agent.scheduler import Scheduler
from scraper import db
from scraper.tools import WEB_TOOLS
from utils import Utils

MAX_ITEMS = 5  # cap on activities per plan; the scheduler's LLM picks the number from the request
MAX_STEPS = 8  # router decisions per turn, so a confused router can't loop forever
# hard constraints the activity data has no fields for (cost/fees, alcohol, in-person/virtual, transport)
UNVERIFIABLE_TYPES = {"exclude", "max_cost_usd", "format", "location"}
KEYS = ("title", "kind", "date", "start", "end", "location", "description", "categories", "url")


class ECAgent(Utils):
    def __init__(self, api_key=None, no_compact=False, single_pass=False, db_path=db.DB_PATH, today=None,
                 calendar=None, memory_path=None, inbox=None, registration=None, use_web=True,
                 history_limit=None):
        """
        Main agent: interprets the query, routes to the modules, validates the result.
        Create one per eval run so memory and the calendar start fresh (no leaks between runs).

        Args:
            no_compact (bool): ablation, memory gets no compactor (no contradiction step, naive truncation)
            single_pass (bool): baseline (docs/agent.md): one model call per turn with the intake profile,
                                full history, event catalog and web tools in the prompt. No compactor,
                                context management, router, retriever, recommender, scheduler, approval
                                check, response check, or external actions (calendar/registration)
            db_path: events database (eval passes the frozen snapshot)
            today (str): YYYY-MM-DD, pinned to 2026-11-16 in eval
            calendar: SimulatedCalendar in eval, GoogleCalendar in real use (agent/calendars.py)
            memory_path: JSON file memory is saved to after each turn (None in eval)
            inbox (EmailSource): gmail activities + commitments (agent/gmail.py), None in eval
            registration: SimulatedRegistration in eval, ManualRegistration (just gives the link) by default
            use_web (bool): allow the web search fallback (can turn off for eval)
            history_limit (int): token limit for the message history (Memory max_tokens). None = the
                                 model's context window (real use); eval lowers it so compaction runs.
                                 Ignored by single_pass (no limit)
        """
        super().__init__(api_key)
        self.today = today
        self.memory_path = memory_path
        self.single_pass = single_pass
        # single_pass keeps the full uncompacted history: no compactor and no token limit
        self.m = Memory(compactor=None if (no_compact or single_pass) else Compactor(api_key),
                        max_tokens=float("inf") if single_pass else history_limit, api_key=api_key)
        self.inbox = inbox
        self.r = Retriever(api_key, db_path, today, inbox=inbox, use_web=use_web)
        self.rec = Recommender(api_key)
        self.s = Scheduler(api_key, today)
        self.calendar = calendar if calendar is not None else SimulatedCalendar()
        self.reg = registration if registration is not None else ManualRegistration()

    def load(self, conversation_history, intake_profile, run_id=None, usage=None):
        """
        Start a run: load the profile's agent_visible fields into memory (never the whole profile)
        and tag every module's log entries with run_id.

        Args:
            conversation_history (list): agent_visible.conversation_history
            intake_profile (dict): agent_visible.intake_profile
            run_id (str): e.g. "full_agent/P5-long-context/adapt-schedule/trial1"
            usage (dict): optional token counter, see Utils.call
        """
        inbox_parts = (self.inbox, getattr(self.inbox, "inbox", None)) if self.inbox is not None else ()
        for module in (self, self.m, self.m.c, self.r, self.rec, self.s, self.calendar, self.reg, *inbox_parts):
            if module is not None:  # no compactor in no_compact
                module.run_id = run_id
        self.m.load(conversation_history, intake_profile, usage)

    def system_prompt(self, instructions="", info="", respond=""):
        """
        Who the agent is, the date, and (after compaction) the summary that replaces the chat history.
        Student info is read by the modules from memory's 'state' note, and rules live in the
        router and tools, not in the prompt.
        Order: role, instructions, info in XML tags, then how to respond
        (based on CS 498 Using and Understanding AI (FA26), Intro to Prompting lecture).

        Args:
            instructions (str): this turn's instructions (step_user, run_single_pass), after the role
            info (str): extra XML-tagged info, after the summary
            respond (str): response format, last
        """
        today = self.today or date.today().isoformat()
        summary = self.m.read_note("summary")
        return f"""You are a friendly extracurricular planner, helping students enrich their experience at UIUC.
        Today is {today}. "This week" means the 7 days starting today (America/Chicago).

        {instructions}

        {f"<earlier_conversation_summary>{summary}</earlier_conversation_summary>" if summary else ""}
        {info}

        {respond}""".strip()

    # this week's first and last day (the 7 days starting today)
    def week(self):
        first = date.fromisoformat(self.today) if self.today else date.today()
        return first.isoformat(), (first + timedelta(days=6)).isoformat()

    def get_subagents(self):
        """
        Next-action options for the router (supervisor). The first is the fallback (ask rather than guess).
        'register' and 'calendar' are removed by available() unless the student approved a pending plan.
        """
        return [
            {"name": "user", "description": "ask the student a question, or show results / a plan and ask for approval"},
            {"name": "retriever", "description": "find activities (campus events and student clubs) for the request"},
            {"name": "recommender", "description": "rank the activities found so far (or the candidate plans) by the student's preferences"},
            {"name": "scheduler", "description": "build candidate plans from the found activities that fit the student's week"},
            {"name": "register", "description": "register the student for the approved plan's activities (only if they asked to be registered)"},
            {"name": "calendar", "description": "add the approved plan to the student's calendar (only if they said yes to it)"},
            {"name": "FINISH", "description": "the request is answered"},
        ]

    # which steps the router may pick right now: register/calendar only after the student approved
    def available(self, data, approved):
        pending = self.m.read_note("plan")
        subagents = self.get_subagents()
        if not (approved and pending):
            subagents = [s for s in subagents if s["name"] != "calendar"]
        if not (approved and (pending or data.get("added"))) or "registration" in data:
            subagents = [s for s in subagents if s["name"] != "register"]
        return subagents

    # separate yes/no check on the student's reply ("maybe" or a question counts as no)
    def check_approval(self, user_input, pending, usage=None):
        plan = "; ".join(f"{a['title']} ({a['date']} {a['start']})" for a in pending)
        prompt = f"""You check student replies for an extracurricular planner.

        The assistant proposed the plan in <plan> to a student and asked whether to add it to their calendar.
        Decide whether the student clearly approved adding this plan. Asking a question, asking for changes,
        hesitating or saying no all count as not approving.

        <plan>{plan}</plan>
        <student_reply>{user_input}</student_reply>

        Reply with only YES or NO."""
        answer = self.text_of(self.call([{"role": "user", "content": prompt}], max_tokens=10, usage=usage)).strip().upper()
        approved = answer.startswith("YES")
        self.log("check_approval", answer=answer, approved=approved)
        return approved

    # separate yes/no check: does the student's message ask for activities? (retrieve before replying, see run)
    # commented out with its call in run (see the TODO there)
    # def asks_for_activities(self, user_input, usage=None):
    #     prompt = f"""You check student messages for an extracurricular planner.
    #
    #     Decide whether the student's message asks the planner to find, suggest, recommend or schedule activities
    #     (campus events or student clubs), even if it names no topic. Approving or rejecting a proposed plan, or
    #     only sharing information, counts as not asking.
    #
    #     <student_message>{user_input}</student_message>
    #
    #     Reply with only YES or NO."""
    #     answer = self.text_of(self.call([{"role": "user", "content": prompt}], max_tokens=10, usage=usage)).strip().upper()
    #     asks = answer.startswith("YES")
    #     self.log("asks_for_activities", answer=answer, asks=asks)
    #     return asks

    def route(self, task, results, usage=None, subagents=None):
        """
        Router (supervisor): choose the next action from the task, the results so far, and the
        student's latest input. Falls back to the first option ("user") if no valid name is found.

        Args:
            task (str): the student's latest message
            results (list[str]): summaries returned by the subagents so far this turn (see run)
            usage (dict): optional token counter, see Utils.call
            subagents (list[dict]): allowed options (available()); default all except register/calendar

        Returns:
            dict: the chosen subagent spec
        """
        if subagents is None:
            subagents = [s for s in self.get_subagents() if s["name"] not in ("register", "calendar")]

        msg = f"""
        You are an LLM router. Choose the ONE next action from the given list of agent names and descriptions, based on the student's message and the results so far.

        <subagents> {["<name>" + sub['name'] + "</name> <description>" + sub['description'] + "</description>" for sub in subagents]} </subagents>

        The student's interests and schedule are in <student>, so a request that names no interest still needs retriever.
        Don't reply to the student before retriever has found activities for a request for activities, and if they
        asked to add something to their calendar, run scheduler before showing a plan.

        Respond with ONLY the NAME of the selected agent.
        """
        content = (f"<student>{json.dumps(self.m.read_note('state'))}</student>\n<message>{task}</message>\n"
                   f"<results_so_far>{chr(10).join(results) or 'nothing yet'}</results_so_far>")
        a = self.text_of(self.call([{"role": "user", "content": content}], system=msg, max_tokens=512, usage=usage))
        s = [sub for sub in subagents if sub["name"].lower() in a.lower()]
        s = subagents[0] if not len(s) else s[0]
        self.log("route", subagent=s["name"])
        return s

    def step_retriever(self, task, data, usage=None):
        """Retriever subagent: find + score activities. Returns its summary for the router."""
        data["activities"] = self.r.retrieve(task, self.m.read_note("state"), usage=usage)
        return self.r.summarize(data["activities"])

    def step_recommender(self, task, data, usage=None):
        """Recommender: rank the candidate plans if there are any, otherwise the activities. Returns its summary."""
        state = self.m.read_note("state")
        if data.get("plans"):
            data["plans"] = self.rec.rank_plans(task, state, data["plans"], usage)
            return self.rec.summarize(data["plans"], "candidate plans")
        data["activities"] = self.rec.rank_candidates(task, state, data.get("activities", []), usage)
        return self.rec.summarize(data["activities"], "activities")

    # calendar events + email commitments, plus any problems reading them
    def busy_context(self, usage=None):
        first, last = self.week()
        events, problems = [], []
        try:
            events = self.calendar.get_events(first, last)
        except CalendarError as e:
            problems.append(f"calendar could not be read: {e}")
        if self.inbox is not None:
            try:
                events += self.inbox.scan(first, last, usage)["commitments"]
            except Exception as e:
                problems.append(f"email could not be read: {e}")
        return events, problems

    def step_scheduler(self, task, data, usage=None):
        """
        Scheduler subagent: valid candidate plans from the found activities. Planned activities that
        don't fit anymore go in data["replaces"] (replaced once approved). Returns its summary.
        """
        state = self.m.read_note("state")
        existing, problems = self.busy_context(usage)
        conflicts = self.s.find_conflicts(state, existing)
        data["replaces"] = conflicts
        data["plans"] = self.s.schedule(task, state, data.get("activities", []), n_items=MAX_ITEMS,
                                        existing=[e for e in existing if e not in conflicts], usage=usage)
        summary = self.s.summarize(data["plans"])
        if conflicts:
            summary += ("; already on the calendar but now conflicting (the new plan replaces them): "
                        + "; ".join(f"{e['title']} ({e['date']} {e['start']})" for e in conflicts))
        return summary + "".join(f"; WARNING {p}" for p in problems)

    # ---- Verifier (response check), part of ECAgent as in our write-ups ----
    # Checks the reply against several sources of error; if any check fails, verify_response returns False and
    # run() replans (router) instead of only rewriting the reply. Each check is a separate model call that only
    # sees what it needs (the reply, the activities, the request, the student's state), never the conversation.
    # Called from run()'s router loop on each draft from step_user.

    @staticmethod
    def listing(activities):
        return "\n".join(f"{i}. {json.dumps({k: a.get(k) for k in KEYS})}" for i, a in enumerate(activities, 1))

    def ask_json(self, prompt, step, fallback, max_tokens=1024, usage=None):
        """One model call that returns JSON; fallback if the answer can't be parsed (logged)."""
        text = self.text_of(self.call([{"role": "user", "content": prompt}], max_tokens=max_tokens, usage=usage))
        try:
            answer = json.loads(re.search(r"[\[{].*[\]}]", text, re.S).group())
            if isinstance(answer, type(fallback)):  # a list where an object is expected (or the reverse) can't be read
                return answer
        except (AttributeError, json.JSONDecodeError):
            pass
        self.log(step, error="could not parse answer", answer=text[:500])
        return fallback

    def verify_response(self, response, activities, request, state, schedule_conflicts=None, tool_results=(),
                        usage=None, original_request=None):
        """
        Check the reply before it is shown to the student. Each helper covers one source of error.

        Args:
            response (str): the reply about to be sent
            activities (list[dict]): the activities the reply is about (common format)
            request (str): the student's latest message (this turn)
            state (dict): memory's 'state' note (current interests, dislikes, hard_constraints, schedule);
                          the source for claims about the student (grounded, request)
            schedule_conflicts (list[str] | None): Scheduler.check_plan output for these activities,
                                                   run by the agent's code; None if they aren't a plan
            tool_results (list[str]): this turn's subagent summaries, to check "I added it" claims
            usage (dict): optional token counter, see Utils.call
            original_request (str | None): on an approval turn, the request the proposed plan answers
                                           (the latest message is only "yes, add it")

        Returns:
            dict: {"ok": bool (False -> replan), "failures": [{"check", "explanation"}]}
        """
        checks = {
            "grounded": self.check_grounded(response, activities, schedule_conflicts is not None, tool_results, usage,
                                            state=state),
            "interests": self.check_interests(activities, state, usage),
            "schedule": self.check_schedule(activities, schedule_conflicts),
            "request": self.check_request(response, activities, request, usage, state=state,
                                          original_request=original_request),
        }
        failures = [{"check": name, "explanation": c["explanation"]} for name, c in checks.items() if not c["ok"]]
        self.log("verify_response", ok=not failures, failures=failures)
        return {"ok": not failures, "failures": failures}

    def check_grounded(self, response, activities, schedule_checked, tool_results=(), usage=None, state=None):
        """
        Every claim in the reply is supported by the activity data and this turn's actions (no made-up details).
        Claims about the student (their schedule, interests, changes they mentioned) are checked against `state`.
        """
        sources = {"activities": [{k: a.get(k) for k in KEYS} for a in activities],
                   "student": state or {},
                   "schedule_check": "passed: these activities fit the student's schedule" if schedule_checked
                                     else "not checked: do not claim these fit the student's schedule",
                   "actions_this_turn": list(tool_results)}
        prompt = f"""You are a fact checker for a student extracurricular planner. You check a reply before it is shown to the student.

        Verify if the response is supported by the source documents. Every claim about an activity (time, place, cost, what it involves, whether it fits the schedule) must be supported by the activities and schedule_check, every claim about the student (their schedule, interests, changes they told the planner about) must be supported by student, and every claim that something was added, removed or registered must be supported by actions_this_turn. Ignore differences in formatting only (e.g. "Monday, November 16" for 2026-11-16).

        <response>{response}</response>
        <sources>{json.dumps(sources)}</sources>

        Return only JSON with these fields: ok (boolean), explanation (string)"""
        return self.ask_json(prompt, "check_grounded", {"ok": False, "explanation": "something went wrong"}, usage=usage)

    # LLM check of what code can't check: the student's likes and dislikes, and the hard constraints the
    # activity data has no fields for (UNVERIFIABLE_TYPES).
    def check_interests(self, activities, state, usage=None):
        """Each activity fits the student's likes, isn't a dislike, and doesn't break a constraint code can't check."""
        if not activities:
            return {"ok": True, "explanation": ""}
        rules = [h for h in state.get("hard_constraints", []) if h["type"] in UNVERIFIABLE_TYPES]
        prompt = f"""You are a careful reviewer for a student extracurricular planner. You check activities before they are recommended to a student.

        For each activity, decide from its data only:
        - verdict: "breaks" if the data shows it breaks one of the hard constraints or is one of the student's dislikes (e.g. a $40 fee over a $25 cap, a virtual event for in-person only, a chess tournament for someone who dislikes competitive chess), "ok" if the data shows it doesn't, "unknown" if the data doesn't say
        - matches_likes: true if it fits at least one of the student's likes

        <likes>{json.dumps(state.get("interests", []))}</likes>
        <dislikes>{json.dumps(state.get("dislikes", []))}</dislikes>
        <hard_constraints>{json.dumps(rules)}</hard_constraints>
        <activities>
        {self.listing(activities)}
        </activities>

        Return only JSON: a list with one object per activity: {{"n": activity number, "verdict": "breaks"|"ok"|"unknown", "matches_likes": boolean, "reason": string}}"""
        verdicts = self.ask_json(prompt, "check_interests", [], max_tokens=2048, usage=usage)
        bad = [v for v in verdicts if isinstance(v, dict) and (v.get("verdict") == "breaks" or v.get("matches_likes") is False)]
        explanation = " ".join(f"{activities[v['n'] - 1]['title']}: {v.get('reason')}." for v in bad
                               if isinstance(v.get("n"), int) and 1 <= v["n"] <= len(activities))
        return {"ok": not bad, "explanation": explanation}

    @staticmethod
    def check_schedule(activities, schedule_conflicts):
        """
        Hard constraints related to the schedule (free time, buffers, earliest/latest, caps), checked in code:
        the scheduler's check_plan output, passed in by the agent. Not a plan (None) -> nothing to check.
        """
        if schedule_conflicts is None or not activities:
            return {"ok": True, "explanation": ""}
        return {"ok": not schedule_conflicts, "explanation": "; ".join(schedule_conflicts)}

    def check_request(self, response, activities, request, usage=None, state=None, original_request=None):
        """
        The reply and its activities do what the student asked (number, day, type, topic, actions). On an approval
        turn, what was asked is the original request the plan answers (the latest message is only "yes, add it").
        """
        asked = (f"<original_request>{original_request}</original_request>\n        <latest_message>{request}</latest_message>"
                 if original_request else f"<request>{request}</request>")
        prompt = f"""You are a reviewer for a student extracurricular planner. You check that a reply answers what the student asked before it is shown to them.

        Compare the reply and its activities to the student's request. Check that they match what was asked: the number of activities, the day or time, the kind of activity or topic, and any action asked for (adding to the calendar, registering). If there is an original_request, the latest message approves the plan proposed for it, so the original request says what was asked. The planner already knows the student's schedule and profile (in <student>), so it doesn't need to ask for them. Asking the student a needed question, or saying honestly that nothing fits and why, counts as answering the request. Ignore differences in formatting only.

        {asked}
        <student>{json.dumps(state or {})}</student>
        <response>{response}</response>
        <activities>
        {self.listing(activities)}
        </activities>

        Return only JSON with these fields: ok (boolean), explanation (string)"""
        return self.ask_json(prompt, "check_request", {"ok": False, "explanation": "something went wrong"}, usage=usage)

    def plan_conflicts(self, plan, replaces=(), usage=None):
        """
        Scheduler.check_plan for a plan about to be shown, run again in code against the current calendar
        (same busy times and caps as Scheduler.schedule). Passed to the verifier's schedule check.
        """
        state = self.m.read_note("state")
        existing, _ = self.busy_context(usage)
        others = [e for e in existing if e not in replaces]
        planned = [e for e in others if e.get("agent_added", True)]
        return self.s.check_plan(plan, state, self.s.busy_blocks(state, others), planned)

    def step_user(self, task, data, results, usage=None, fix=None):
        """
        Talk to the student (ends the turn): propose the best plan and ask for approval, recommend the
        top activities, or ask a clarifying question. Only drafts the reply: run() checks it with the
        verifier (verify_response: grounded, likes/dislikes + constraints the data can't show, schedule,
        request) and keeps it with keep_reply. What the draft shows goes in data["draft"] (for the verifier).

        Args:
            task (str): the student's latest message
            data (dict): this turn's data (activities, plans)
            results (list[str]): subagent summaries so far this turn
            usage (dict): optional token counter, see Utils.call
            fix (str): the verifier's failures, to rewrite a rejected draft (last try this turn)

        Returns:
            str: the draft reply to the student
        """
        proposing = False  # a new plan is shown -> saved as pending by keep_reply, once the reply passes
        conflicts = None  # Scheduler.check_plan output for the verifier, None if the activities aren't a plan
        if "calendar_results" in data or "registration" in data:
            # already checked by the scheduler before it was proposed
            shown = data.get("added") or [r["activity"] for r in data.get("registration", [])]
            conflicts = []
            task_note = """Tell the student what happened, using only <results_so_far>: which activities were added
            to their calendar (verified), which were removed, which failed, and any registration
            results (confirmation numbers, or links they must use to register themselves).
            Never say something was added or registered unless the results say so."""
        elif data.get("plans"):
            shown, proposing = data["plans"][0], True
            conflicts = self.plan_conflicts(shown, data.get("replaces") or (), usage)
            task_note = "This plan fits the student's schedule. Show it and ask whether to add it to their calendar."
            if data.get("replaces"):
                replaced = "; ".join(f"{e['title']} ({e['date']} {e['start']})" for e in data["replaces"])
                task_note += f""" It replaces these activities already on their calendar, which no longer fit: {replaced}."""
        elif data.get("activities"):
            shown = data["activities"][:3]
            task_note = "Recommend these activities and say why each fits the student."
        else:
            shown = []
            task_note = """Ask one clarifying question, or briefly explain that nothing matched. Activities you
            showed earlier in the conversation came from the database, so never say they were made up."""
        keys = ("title", "kind", "date", "start", "end", "location", "description", "url")
        info = f"""<results_so_far>{chr(10).join(results)}</results_so_far>
        <activities>{json.dumps([{k: a.get(k) for k in keys} for a in shown])}</activities>"""
        if fix:
            task_note += f"""\n\nYour previous draft failed these checks: {fix}. Rewrite it using only the activity data."""
        system = self.system_prompt(task_note, info)

        reply = self.text_of(self.call(self.m.get_msgs(), system=system, usage=usage))
        data["draft"] = {"shown": shown, "conflicts": conflicts, "proposing": proposing}
        return reply

    def keep_reply(self, task, data, reply):
        """The reply is final (passed the verifier, or rewritten): save a proposed plan as pending, record what was shown."""
        draft = data["draft"]
        if draft["proposing"]:
            self.m.write_note("plan", draft["shown"])  # pending until the student answers
            self.m.write_note("replaces", data.get("replaces") or None)
            self.m.write_note("plan_request", task)  # the request this plan answers (verifier, approval turn)
        data["selection"], data["reply"] = draft["shown"], reply

    def step_calendar(self, task, data, usage=None):
        """
        Calendar (only offered after the student approves, see available()): removes what the plan
        replaces, adds the plan, and checks both by reading the calendar back. Returns the scheduler's summary.
        """
        plan = self.m.read_note("plan")
        removed = self.s.remove_from_calendar(self.m.read_note("replaces") or [], self.calendar)
        results = self.s.add_to_calendar(plan, self.calendar)
        self.m.write_note("plan", None)  # nothing pending anymore -> calendar no longer offered
        self.m.write_note("replaces", None)
        data["calendar_results"] = results
        data["added"] = data["selection"] = [r["activity"] for r in results if r["verified"]]
        return self.s.summarize_added(results, removed)

    # register for the approved plan, retrying a failed try once (never claims a registration that didn't happen)
    def step_register(self, task, data, usage=None, retries=1):
        items = self.m.read_note("plan") or data.get("added") or []
        data["registration"] = []
        data.setdefault("selection", items)
        lines = []
        for a in items:
            result, error = None, None
            for attempt in range(retries + 1):
                try:
                    result = self.reg.register(a)
                    break
                except RegistrationError as e:
                    error = str(e)
            data["registration"].append({"activity": a, "result": result, "error": None if result else error})
            if result and result["status"] == "registered":
                lines.append(f"{a['title']}: registered, confirmation {result['confirmation']}"
                             + (" (after a failed first attempt)" if error else ""))
            elif result:
                lines.append(f"{a['title']}: NOT registered, the student must register at {result.get('url') or 'the event page'}")
            else:
                lines.append(f"{a['title']}: registration FAILED after {retries + 1} attempts ({error})")
        self.log("step_register", results=lines)
        return "registration: " + "; ".join(lines)

    def run_single_pass(self, user_input, usage=None):
        """
        single_pass baseline: one self.call per turn with the profile, full history, event catalog
        and web tools in the prompt. Returns (reply, selection) like run().
        """
        self.m.add_message({"role": "user", "content": user_input}, usage)
        first, last = self.week()
        rows = db.search_events(start_date=first, end_date=last, limit=10000, path=self.r.db_path) \
               + db.search_clubs(limit=10000, path=self.r.db_path)
        catalog = [self.r.to_common(row) for row in rows]
        listing = "\n".join(f"{i}. {json.dumps(a)}" for i, a in enumerate(catalog, 1))
        info = f"""<student_profile>{json.dumps(self.m.read_note('state'))}</student_profile>
        <activities>
        {listing}
        </activities>"""
        system = self.system_prompt("Recommend only activities from <activities>.", info,
                                    "End your reply with the list numbers of the activities you recommend (the number before "
                                    "each activity in <activities>, not its id), e.g. <selection>[3, 12]</selection>.")

        text = self.text_of(self.call(self.m.get_msgs(), system=system,
                                      tools=WEB_TOOLS if self.r.use_web else None, usage=usage))
        found = re.search(r"<selection>(.*?)</selection>", text, re.S)
        try:
            picked = json.loads(found.group(1)) if found else []
        except json.JSONDecodeError:
            picked = []
        selection = self.s.pick(catalog, picked if isinstance(picked, list) else [])
        reply = re.sub(r"<selection>.*?</selection>", "", text, flags=re.S).strip()
        self.m.add_message({"role": "assistant", "content": reply}, usage)
        self.log("run_single_pass", picked=picked, selection=[a["title"] for a in selection])
        return reply, selection

    def run(self, user_input, usage=None):
        """
        One turn of the supervisor loop (following ScheduleMe): memory takes the message, then the
        router picks the next action until the agent talks to the student or finishes. A reply the
        verifier rejects goes back to the router once (replan).

        Args:
            user_input (str): the student's message (task query, runtime update, or approval reply)
            usage (dict): optional token counter, see Utils.call

        Returns:
            (str, list[dict]): the reply, and the activities shown/added this turn (graded in eval)
        """
        if self.single_pass:
            return self.run_single_pass(user_input, usage)
        self.m.add_message({"role": "user", "content": user_input}, usage)  # resolves contradictions + manages context
        pending = self.m.read_note("plan")
        approved = bool(pending) and self.check_approval(user_input, pending, usage)
        data, results = {}, []
        if pending:
            data["original_request"] = self.m.read_note("plan_request")  # what the approval answers (verifier)
            results.append(("plan APPROVED by the student: " if approved else "proposed plan, NOT approved by this message: ")
                           + "; ".join(f"{a['title']} ({a['date']} {a['start']})" for a in pending))
        
        subagents = {"retriever": self.step_retriever, "recommender": self.step_recommender,
                     "scheduler": self.step_scheduler, "calendar": self.step_calendar,
                     "register": self.step_register}

        # asked = False  # asks_for_activities runs at most once per turn
        # one replan per turn: a reply the verifier rejects goes back to the router with the failures
        for attempt in range(2):
            for _ in range(MAX_STEPS):
                allowed = self.available(data, approved)
                name = self.route(user_input, results, usage, allowed)["name"]
                if name not in {s["name"] for s in allowed}:
                    self.log("route_rejected", subagent=name)  # e.g. calendar without approval: never run it
                    name = "user"
                if name in ("user", "FINISH"):
                    # TODO: uncomment if replying "nothing found" without searching comes up in eval (also `asked = False`
                    # above the loop and asks_for_activities), and delete the `break` below the block
                    # # retrieve before replying (enforced in code, not by the router): a request for activities
                    # # never gets a reply before a search this turn. Not on approval turns (the plan is in memory)
                    # if asked or approved or "activities" in data:
                    #     break
                    # asked = True
                    # if not self.asks_for_activities(user_input, usage):
                    #     break
                    # self.log("retrieve_before_reply", router_choice=name)
                    # name = "retriever"
                    break
                try:
                    results.append(subagents[name](user_input, data, usage))
                except Exception as e:
                    results.append(f"{name}: error: {e}")  # the router sees it and can choose something else
            # every turn ends by talking to the student: step_user drafts, the verifier checks the draft here
            reply = self.step_user(user_input, data, results, usage)
            draft = data["draft"]
            check = self.verify_response(reply, draft["shown"], user_input, self.m.read_note("state"),
                                           draft["conflicts"], results, usage,
                                           original_request=data.get("original_request"))
            if check["ok"]:
                break
            failed = "; ".join(f"{f['check']}: {f['explanation']}" for f in check["failures"])
            if attempt == 1:  # rejected again after the replan: rewrite once with the failures and send
                reply = self.step_user(user_input, data, results, usage, fix=failed)
                break
            results.append(f"verifier: reply rejected, replan ({failed})")
            self.log("replan", failures=check["failures"])
        self.keep_reply(user_input, data, reply)

        if pending is not None and self.m.read_note("plan") is pending:
            self.m.write_note("plan", None)  # not added and nothing new proposed: approval must come right after a proposal
            self.m.write_note("replaces", None)
        self.m.add_message({"role": "assistant", "content": reply}, usage)
        if self.memory_path:
            self.m.save(self.memory_path)
        self.log("run", results=results, selection=[a["title"] for a in data.get("selection", [])])
        return reply, data.get("selection", [])
