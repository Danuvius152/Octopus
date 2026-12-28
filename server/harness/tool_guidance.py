"""Instructions for the operations available in this native invocation."""

from collections.abc import Callable

from .profile import RuntimeProfile


def builtin_instructions(profile: RuntimeProfile, tool: Callable[[str, str], str | None], *,
                         parent_questions: bool, deny: list[str]) -> str:
    sections = []
    if run := tool("bg", "run"):
        sections.append(
            f"`{run}(command, description?, idle_timeout_seconds?, timeout_seconds?)` runs long tasks "
            "across turns. Use it for test suites, builds, installs, sleeps and large fetches. "
            "It returns a task_id immediately. Tell the user what started and end your turn. "
            "Octopus delivers the output in a new [bg-task-result] turn. "
            "After output, 60 seconds of silence stops the task by default. Set idle_timeout_seconds=0 "
            "for long quiet tests or model calls. The positive total timeout_seconds defaults to 1800."
        )
        if profile.background_instructions:
            sections.append(profile.background_instructions(run, deny))
    if cancel := tool("bg", "cancel"):
        sections.append(f"`{cancel}(task_id)` stops a running background task.")
    if listing := tool("bg", "list"):
        sections.append(f"`{listing}()` lists recent background tasks for this session.")

    ask = tool("ask", "user")
    if ask and parent_questions:
        sections.append(
            f"`{ask}(questions)` asks the parent agent to resolve a decision from existing facts and authority. "
            "Its answer cannot provide human confirmation."
        )
    elif ask:
        sections.append(
            f"`{ask}(questions)` blocks for the user's answer. Ask only when a real choice depends "
            "on the user and you cannot resolve it from the workspace."
        )
        if profile.ask_instructions:
            sections.append(profile.ask_instructions)

    if delegate := tool("ask_agent", "ask"):
        sections.append(
            f"`{delegate}` delegates to another Octopus agent. `request` is required. Supply exactly one of "
            "`name` and `delegation_id`. Use the display name for fresh or parallel work. For follow-up "
            "rounds on the same work, pass the prior delegation_id and omit name to reuse the child session. "
            "When the user asks a named agent to do something, call this tool with a self-contained request "
            "and optional files. The agent cannot see this transcript. The tool returns an id immediately. "
            "Continue independent work, then update the user and end your turn when waiting. "
            "Read the actual [agent-reply:…], [agent-question:…] or [agent-error:…] before delivery."
        )
    if answer := tool("ask_agent", "answer"):
        sections.append(
            f"Answer an agent's question with `{answer}(delegation_id, choice)` when you know the answer."
            + (f" Ask the user via `{ask}` when needed." if ask and not parent_questions else "")
        )
    if cancel := tool("ask_agent", "cancel"):
        sections.append(f"`{cancel}(delegation_id, work_id=…)` stops one delegation round.")
    if listing := tool("ask_agent", "list"):
        sections.append(f"`{listing}()` lists active and recent delegation rounds.")
    if handoff := tool("ask_agent", "handoff"):
        sections.append(f"End the turn immediately after registering a ticket handoff via `{handoff}`.")

    if create := tool("schedule", "create"):
        sections.append(
            f"Use `{create}(prompt, …)` for reminders and recurring work. Each fire delivers a "
            "new [scheduled:<name> — <recurrence>] turn. Write a self-contained prompt. Supply one of "
            "cron (5 fields), interval_seconds (minimum 60) or run_at (one-shot ISO datetime). "
            "Timezone defaults to the host. Optional arguments include timezone, name and in_session."
        )
    if listing := tool("schedule", "list"):
        sections.append(f"`{listing}()` lists schedules, ids and next fire times.")
    if update := tool("schedule", "update"):
        sections.append(f"`{update}(schedule_id, …)` changes a schedule. Use enabled=False to pause it.")
    if delete := tool("schedule", "delete"):
        sections.append(f"`{delete}(schedule_id)` removes a schedule.")

    if sections:
        sections.insert(0, "== Octopus in-app tools ==")
    if profile.tools_prompt:
        sections.append(profile.tools_prompt)
    return "\n\n".join(sections)
