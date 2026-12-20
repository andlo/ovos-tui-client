"""The Textual App: a 4-pane layout for testing OVOS without a
mic/speaker. No custom modal screens at all - F1 toggles Textual's own
built-in HelpPanel (a side panel, see APP_HELP/action_toggle_help_panel),
and every other action (services, installed skills, log-display skill
filter) lives in the Command Palette, filtered in place, with results
written to the conversation pane. See get_system_commands() for why.

    ┌──────────────────────────────────────────┐
    │ Sources/Levels checkboxes (compact, one   │
    │ line each) - directly visible, no modal   │
    ├───────────────────────────┬───────────────┤
    │ Conversation (2/3 width)  │ Activity (1/3) │
    │ (auto-scrolls to bottom)  │                │
    ├───────────────────────────┴───────────────┤
    │ Input (bottom) - Up/Down browses history   │
    └──────────────────────────────────────────┘

Logs and activity are populated by polling logs.py/bus.py on a timer -
Textual widgets aren't thread-safe to update directly from the
bus-client's background thread, so incoming lines are queued and
drained on the UI's own event loop instead.

KEYBINDINGS - F1 toggles the help side panel, F5-F8
jump focus to Logs/Conversation/Activity/Input, Ctrl+P opens Textual's
built-in command palette (all the F-key actions are
also available there, fuzzy-searchable), Escape closes any open modal.
Tab/Shift+Tab cycle focus across everything focusable (checkboxes,
panes, input) - this is a Textual built-in, not custom code here.
Typing a printable character while focus is on Logs/Conversation/
Activity (none of which are normally typable) redirects that keypress
to the utterance input instead of doing nothing - see on_key - since
that's almost always what was actually meant.

FILTER SEMANTICS - unchecked-by-default, checking narrows (per
category, independently): an UNCHECKED box does not mean "hidden" - it
means "not specifically filtered to". With nothing checked in a
category, nothing in that category is restricted and everything shows.
Checking one or more boxes restricts that category to only the checked
ones. Sources and Log Levels are CHECKED by default (short, fixed
lists - "everything on, uncheck what you don't want" reads naturally);
Skills default UNCHECKED (an open-ended, growing list - "check the few
you care about" reads naturally instead). The underlying filter rule
is identical either way, only the starting values differ.

SCROLL BEHAVIOR: all three RichLog panes (logs/conversation/activity)
only auto-scroll to the newest line if the user is already at (or very
near) the bottom when a new line arrives - scrolling back to read or
copy something is never yanked back down by incoming content. See
_write_to_log().
"""
import argparse
import json
import importlib.metadata
import sys
import tempfile
import collections
import io
import time
from collections import deque
from pathlib import Path
from functools import partial

from textual import work
from textual.app import App, ComposeResult, SystemCommand
from textual.command import Hit, Hits, Provider
from textual.containers import Horizontal, Vertical
from textual.css.query import NoMatches
from textual.screen import ModalScreen, Screen
from textual.widgets import Header, Footer, Input, RichLog, Checkbox, Label, ListView, ListItem

from ovos_bus_names import legacy
from ovos_tui_client.bus import OVOSBusConnection, TUI_CONTEXT_KEY, describe_speaker
from ovos_tui_client.logs import (
    find_log_dir, discover_log_sources, line_matches_filter, strip_log_prefix, log_time,
    is_stdout_only_logging,
    extract_log_level, extract_skill_id, KNOWN_LOG_NAMES, KNOWN_LOG_LEVELS,
)
from ovos_tui_client.services import discover_services_with_state, service_scope, restart_service, stop_service, start_service, detect_container_runtime, start_container_log_bridges, stop_container_log_bridges
from ovos_tui_client.state import load_filter_state, save_filter_state, load_input_history, save_input_history
from ovos_tui_client.skill_examples import (
    find_skill_distribution, find_skill_examples, find_skill_json, short_skill_name,
)
from ovos_tui_client.scripts import (
    GOLDEN_CACHE_DIR, SCRIPTS_DIR, PASS, FAIL, TIMEOUT, SENT, ScriptRunner, expand_includes,
    find_repo_url, list_user_scripts, load_golden, parse_script,
)
from ovos_tui_client.about import (
    SkillAboutScreen, SkillsScreen, TextAboutScreen, ChoiceAboutScreen,
    skill_about_markdown, tui_about_markdown,
)
from rich.markup import escape
from rich.text import Text
from ovos_tui_client.test_picker import TestPickerScreen
from ovos_tui_client.results import RESULTS_DIR, markdown_meta, save_result, summary_parts
from ovos_tui_client.channel import channel_markdown, summary as channel_summary
from ovos_tui_client.manifest import build_manifest, channel_check, local_stack
from ovos_tui_client.report import build_report, report_json, submit_url
from ovos_tui_client.report_screen import ReportScreen, ReportViewScreen, ShareScreen, SubmitUrlScreen

LOG_POLL_INTERVAL = 0.5  # seconds
# How long "OK ready." waits for the release-channel check at startup (it
# fetches the constraints files); a slower answer is written when it comes.
CHANNEL_STARTUP_WAIT = 10.0
LOG_BUFFER_SIZE = 5000  # lines kept in memory for re-filtering; oldest dropped past this

SOURCE_TAG_WIDTH = max(len(name) for name in KNOWN_LOG_NAMES)

LOG_SOURCE_COLORS = {
    # bus is deliberately muted (bright_black, not a vivid color) - bus
    # traffic is by far the highest-volume, most constant category, so
    # giving it a loud color would dominate the pane visually far more
    # than its actual importance warrants.
    "bus": "bright_black", "skills": "green", "audio": "yellow", "media": "yellow",
    "voice": "cyan", "gui": "blue", "enclosure": "white", "phal": "red",
}
DEFAULT_LOG_COLOR = "white"


# The panes keep their last lines only: a run of every golden utterance
# (hours, thousands of lines) mustn't grow the TUI on a device with 2 GB of
# RAM. The saved result has everything.
MAX_PANE_LINES = 5000


def _ovos_tui_version() -> str:
    """Reads the installed package version via importlib.metadata, not
    a direct import of version.py - that file lives at the repo root,
    outside the ovos_tui_client package itself (setup.py reads it
    directly at BUILD time to populate the installed package's own
    metadata; it isn't shipped inside the package for import at
    runtime). Falls back to 'unknown' rather than raising if the
    package isn't actually installed (e.g. running from a raw source
    checkout without `pip install -e .`)."""
    try:
        return importlib.metadata.version("ovos-tui-client")
    except importlib.metadata.PackageNotFoundError:
        return "unknown"


# Widgets where typing a plain character should redirect focus to the
# utterance input rather than doing nothing - see on_key().
REDIRECT_TO_INPUT_IDS = {"logs-view", "conversation", "activity"}


def format_log_line(source_name: str, line: str) -> str:
    """Colors a log line by its source, bolding it if it contains
    'ERROR'. Strips OVOS's own 'TIMESTAMP - COMPONENT - ' prefix first
    and shows the time of day as its own fixed-width column instead
    ('14:31:05.401', blank for a line without one), and pads the source
    tag to a fixed width, so message text starts at the same column
    whatever the source or the line."""
    clean_line = strip_log_prefix(line)
    color = LOG_SOURCE_COLORS.get(source_name, DEFAULT_LOG_COLOR)
    padded_name = source_name.ljust(SOURCE_TAG_WIDTH)
    # the time of day as a fixed-width column after the source, so lines
    # line up whatever their source or whether they carry a time
    text = f"[{color}]\\[{padded_name}][/{color}] [dim]{log_time(line)}[/dim] {clean_line}"
    if "ERROR" in clean_line:
        text = f"[bold]{text}[/bold]"
    return text


# Shared help content for Textual's own built-in HelpPanel (F1, a
# genuine side panel docked to the right - not a modal), rather than a
# custom-built HelpScreen. HelpPanel combines two things automatically:
# this markdown text (from the focused widget's own .HELP attribute)
# AND a live, always-accurate KeyPanel listing every current binding -
# so there's no separate, hand-maintained keybinding list to let go
# stale as bindings change. Assigned to every focusable widget below
# (compose()) since HelpPanel only shows .HELP from whichever widget
# currently has focus, not the App itself.
APP_HELP = """\
# ovos-tui-client

Services/skills/log-filter: use the Command Palette (Ctrl+P) - type
"service", "skill", or "log". Results appear in the Conversation pane.

Typing in Logs/Conversation/Activity jumps focus to the input.

Checkboxes: unchecked = show all. Checked = narrow to only those.

Scripted test runs: Ctrl+P, type "test" (a skill's own golden
utterances: "- All", or "- Choose" to pick which) or "script" (your own, in
~/.config/ovos-tui-client/scripts/).
Each step, its result and a final summary appear in the Conversation pane.
"""


class TimedLog(RichLog):
    """A RichLog that also remembers when each write happened and its
    plain text, so 'Save:' / 'Copy:' can give the conversation and
    activity with a time on each entry (the log view has OVOS's own),
    and a long entry as one line rather than cut where the pane wraps."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.entries = collections.deque(maxlen=self.max_lines or None)

    def write(self, content, *args, **kwargs):
        self.entries.append((time.time(), _plain(content)))
        return super().write(content, *args, **kwargs)

    def clear(self):
        self.entries.clear()
        return super().clear()

    def timed_text(self) -> str:
        """'14:31:05.401 text' per entry; an entry's later lines are
        indented under its text, so the times stay a column."""
        out = []
        for t, text in self.entries:
            stamp = time.strftime("%H:%M:%S", time.localtime(t)) + f".{int(t * 1000) % 1000:03d}"
            lines = text.splitlines() or [""]
            out.append(f"{stamp} {lines[0]}".rstrip())
            out.extend((" " * (len(stamp) + 1) + line).rstrip() for line in lines[1:])
        return "\n".join(out)


def _plain(content) -> str:
    """The text a pane shows for what was written to it, without markup."""
    if isinstance(content, Text):
        return content.plain
    if isinstance(content, str):
        try:
            return Text.from_markup(content).plain
        except Exception:  # noqa: BLE001 - not valid markup: as written
            return content
    try:
        from rich.console import Console
        console = Console(width=120, color_system=None, record=True, file=io.StringIO())
        console.print(content)
        return console.export_text().rstrip("\n")
    except Exception:  # noqa: BLE001
        return str(content)


class SkillFilterCommandProvider(Provider):
    """Command Palette provider (Ctrl+P) for toggling the log-display
    skill filter (this is DIFFERENT from SkillCommandProvider below,
    which activates/deactivates installed skills in OVOS itself - this
    one only affects what's shown in the Logs pane here, same concept
    as the Source/Level toggles). Replaces the old F4/SkillFilterScreen
    modal - the log-display skill filter lives in the palette like
    everything else now, not its own screen.

    Hits share the "Log: " prefix with the Source/Level toggle
    SystemCommand entries (see get_system_commands()) so typing "log"
    clusters all three filter dimensions together - this one is a
    Provider rather than a static list because self.app.skill_enabled
    grows dynamically as new skill_ids are discovered from the log
    stream, same reasoning as ServiceCommandProvider/
    SkillCommandProvider above.

    Same unchecked-narrows-nothing / checked-narrows-to-checked
    semantics as the inline Source/Level checkboxes (see module
    docstring) - Skills default UNCHECKED, not checked, since
    "check the few you care about" reads naturally for a list that
    keeps growing."""

    async def search(self, query: str) -> Hits:
        matcher = self.matcher(query)
        for skill_id, enabled in self.app.skill_enabled.items():
            state = "checked" if enabled else "unchecked"
            command_text = f"Log: Skill: {skill_id} ({state})"
            score = matcher.match(command_text)
            if score > 0:
                yield Hit(
                    score,
                    matcher.highlight(command_text),
                    partial(self.app._toggle_skill, skill_id),
                )


class PipelineCommandProvider(Provider):
    """Command Palette provider (Ctrl+P) for browsing the intent
    pipeline order (mycroft.conf's intents.pipeline array) - typing
    "pipeline" shows every stage with its position, e.g. "Pipeline:
    1. stop_high", "Pipeline: 2. ovos-common-reading-pipeline-plugin".
    Replaces the old one-shot "Pipeline: List" command that dumped the
    whole list to the conversation pane in one go - redundant once the
    list is directly browsable/searchable here, same reasoning as
    removing "Skill: List installed" once "Skill: " search already
    shows every skill.

    Read directly from config on every search call rather than cached -
    unlike installed_skills (a real bus round-trip with a timeout),
    reading mycroft.conf is fast/local, and pipeline order essentially
    never changes without an OVOS restart, so there's no staleness
    concern worth caching against. Uses ovos_config (respects OVOS's
    own config layering) by default - rather than parsing the raw file
    - UNLESS --mycroft-conf was given (see build_arg_parser()), in
    which case that specific file is read directly instead (still
    tolerating JSON5-style '//' comments via the same
    load_commented_json() helper ovos_config itself uses internally,
    not a plain json.load()).

    The override exists because ovos_config's own XDG-based lookup
    doesn't know about Docker/Podman installs: confirmed via
    ovos-docker's own compose files that the real, live mycroft.conf
    commonly lives at a host path like ~/ovos/config/mycroft.conf
    (configurable per-install via the compose stack's CONFIG_FOLDER
    variable) rather than the standard ~/.config/mycroft/mycroft.conf
    ovos_config looks for on the host by default - since
    ovos-tui-client itself typically runs on the host, not inside the
    same containers, it has no way to know that non-standard path
    without being told. The direct-read fallback doesn't get
    ovos_config's config-layering (system/user/web-cache merge) - a
    reasonable trade-off for a quick lookup, and clearly indicated in
    the resulting message so it's never mistaken for the full,
    layered picture.

    Read-only - toggling stages on/off would mean writing to
    mycroft.conf itself, which needs its own careful design pass (see
    issue #6 on viewing/editing mycroft.conf generally, and the
    follow-up issue on pipeline-stage toggling specifically - no
    confirmed live bus message exists for this, only static config).
    Selecting a hit here just confirms which stage you found by
    writing it to the conversation pane - there's no state to change."""

    async def search(self, query: str) -> Hits:
        matcher = self.matcher(query)
        try:
            if self.app.mycroft_conf_override:
                from json_database.utils import load_commented_json
                conf = load_commented_json(self.app.mycroft_conf_override)
                pipeline = (conf or {}).get("intents", {}).get("pipeline", [])
            else:
                from ovos_config.config import Configuration
                pipeline = Configuration().get("intents", {}).get("pipeline", [])
        except Exception:
            return
        for i, stage in enumerate(pipeline, start=1):
            command_text = f"Pipeline: {i}. {stage}"
            score = matcher.match(command_text)
            if score > 0:
                yield Hit(
                    score,
                    matcher.highlight(command_text),
                    partial(self._show, i, stage),
                )

    def _show(self, position: int, stage: str) -> None:
        self.app._write_status(f"Pipeline stage {position}: {stage}")


class ClickableLabel(Label):
    """A Label that also responds to being clicked, so it can double
    as a lightweight button without separate Button styling - used
    for the 'Skills: N/M' status text, which opens the Command Palette
    (type "Log: Skill" from there - no F4/modal anymore, that
    filter now lives in SkillFilterCommandProvider like everything
    else) when clicked. `can_focus = True` so it also picks
    up a visible focus outline and participates in the normal Tab
    cycle, useful for keyboard/no-mouse users - Enter or Space on a
    focused Label doesn't activate it by default in Textual, so on_key
    is added explicitly alongside on_click."""
    can_focus = True

    def on_click(self, event) -> None:
        self.app.action_command_palette()

    def on_key(self, event) -> None:
        if event.key in ("enter", "space"):
            self.app.action_command_palette()
            event.stop()


class ServiceCommandProvider(Provider):
    """Command Palette provider (Ctrl+P) for restart/stop/start against
    any discovered ovos-*.service unit, filtered in place as you type
    - no modal window. Every hit's text starts with "Service: " so
    typing "service" clusters all of them together (the palette has
    no native grouping/submenus - a shared literal prefix is the
    practical way to get that effect out of what's fundamentally a
    flat fuzzy-matched list); typing "service restart" narrows further
    to just restart actions; "service restart core" narrows to the
    specific unit. Service names/state come from
    services.discover_services_with_state() at search time, not a
    fixed list.

    Only offers actions that make sense for each unit's CURRENT state:
    a running service offers Stop/Restart but not Start; a stopped one
    offers only Start. Determined from
    systemctl's own ACTIVE column - see discover_services_with_state()
    in services.py.

    Selecting a hit runs the action immediately and writes the result
    to the conversation pane (dim/grey, via App._write_status()) -
    deliberately not a popup: this tool prefers palette +
    conversation-pane output over modal windows wherever the action
    doesn't inherently need its own screen."""

    async def search(self, query: str) -> Hits:
        matcher = self.matcher(query)
        for unit_name, is_active in discover_services_with_state():
            actions = (
                [("Stop", stop_service), ("Restart", restart_service)]
                if is_active
                else [("Start", start_service)]
            )
            for label, action_fn in actions:
                command_text = f"Service: {label} {unit_name}"
                score = matcher.match(command_text)
                if score > 0:
                    yield Hit(
                        score,
                        matcher.highlight(command_text),
                        partial(self._run, action_fn, unit_name),
                    )

    def _run(self, action_fn, unit_name: str) -> None:
        ok, msg = action_fn(unit_name)
        self.app._write_status(msg, ok=ok)


class SkillCommandProvider(Provider):
    """Command Palette provider (Ctrl+P) for activating/deactivating
    any known installed skill, same in-place filtering as
    ServiceCommandProvider above - no modal window. Hits read from
    OVOSTUIApp.installed_skills, a cache populated once at startup by
    _refresh_installed_skills() (see on_mount()) rather than fetched
    fresh on every keystroke, since that would mean a bus round-trip
    per character typed. If the cache is still empty (nothing
    successfully fetched yet), this simply has no hits to offer yet -
    not an error, just nothing to show.

    installed_skills maps skill_id -> active (True/False/None -
    confirmed directly against a live OVOS instance: 'skillmanager.
    list' really does report per-skill active state, not just names).

    For a KNOWN state (True/False), one entry is shown - "Skill:
    skill_id (Active)" or "Skill: skill_id (Inactive)" - matching the
    same "current state shown in the title, selecting it toggles"
    convention already used for Log: Source/Level/Skill. Only the
    resulting action differs internally (deactivate_skill if currently
    Active, activate_skill if currently Inactive).

    For an unknown state (None), BOTH Activate and Deactivate are
    still shown explicitly - unlike the known-state case, there's no
    "current state" to display and toggle from, and this project's own
    principle elsewhere (see OCP/common-query's "no answer still
    shown") is to not silently guess when genuinely unsure.

    Activate/deactivate themselves go through bus.py's
    activate_skill()/deactivate_skill(), which use the classic
    mycroft-core 'skillmanager.activate'/'skillmanager.deactivate'
    convention. Fire-and-forget, so the conversation-pane line this
    writes confirms the REQUEST was sent, not that OVOS actually
    applied it."""

    async def search(self, query: str) -> Hits:
        matcher = self.matcher(query)
        for skill_id, active in self.app.installed_skills.items():
            if active is None:
                for label, method_name in (("Activate", "activate_skill"), ("Deactivate", "deactivate_skill")):
                    command_text = f"Skill: {label} {skill_id}"
                    score = matcher.match(command_text)
                    if score > 0:
                        yield Hit(
                            score,
                            matcher.highlight(command_text),
                            partial(self._run, method_name, skill_id, label),
                        )
                continue
            state_label = "Active" if active else "Inactive"
            method_name = "deactivate_skill" if active else "activate_skill"
            action_label = "Deactivate" if active else "Activate"
            command_text = f"Skill: {skill_id} ({state_label})"
            score = matcher.match(command_text)
            if score > 0:
                yield Hit(
                    score,
                    matcher.highlight(command_text),
                    partial(self._run, method_name, skill_id, action_label),
                )

    def _run(self, method_name: str, skill_id: str, label: str) -> None:
        # same path as the Skills/About windows: sends the request,
        # updates optimistically, then confirms against OVOS's own list
        self.app.set_skill_active(skill_id, method_name == "activate_skill")


class ExampleCommandProvider(Provider):
    """Command Palette provider (Ctrl+P) offering real example
    utterances pulled from installed skills' own skill.json files
    (skill_examples.py) - "Example: read me the story about the little
    mermaid" style entries built from what a skill's own author
    actually wrote as a sample phrase, not made up. Selecting one
    sends it exactly as if it had been typed and Enter pressed
    (App._send_utterance() - the same method on_input_submitted itself
    calls), landing in the conversation pane and utterance history
    like any other utterance.

    Hits read from OVOSTUIApp.skill_examples, a cache populated once
    by _refresh_skill_examples() (see on_mount()) - same reasoning as
    SkillCommandProvider's installed_skills cache above: reading every
    installed skill's skill.json on every keystroke would mean
    repeated file I/O per character typed, not just a bus round-trip.
    If the cache is still empty (nothing successfully found yet - see
    skill_examples.py's own docstring for why that's the normal,
    expected case on a Docker/Podman install, not an error), this
    simply has no hits to offer, same as SkillCommandProvider's own
    empty-cache handling.

    Deliberately does NOT try to fetch examples on demand per skill
    during search() - the cache-or-nothing approach keeps this
    Provider's search() as fast and synchronous as every other one
    here, matching the existing pattern rather than introducing the
    one Provider that might block on file I/O mid-keystroke.

    Each hit's title includes the skill's own short name ("Example:
    naptime: Go to sleep", not just "Example: Go to sleep") via
    skill_examples.short_skill_name() - with 172 real examples across
    23 skills on a real install, telling several apart by content
    alone gets hard fast, and the short name (skill_id with the
    common "ovos-skill-"/".openvoiceos"-style noise stripped) is far
    more scannable than repeating the full skill_id for every line."""

    async def search(self, query: str) -> Hits:
        matcher = self.matcher(query)
        for skill_id, examples in self.app.skill_examples.items():
            name = short_skill_name(skill_id)
            for example in examples:
                command_text = f"Example: {name}: {example}"
                score = matcher.match(command_text)
                if score > 0:
                    yield Hit(
                        score,
                        matcher.highlight(command_text),
                        partial(self.app._send_utterance, example),
                    )


def display_skill_name(skill_id: str) -> str:
    """'ovos-skill-alerts.openvoiceos' -> 'Alerts' - short_skill_name()
    with a capital first letter, for the Test: palette entries."""
    name = short_skill_name(skill_id)
    return name[:1].upper() + name[1:]


class SkillTestCommandProvider(Provider):
    """Command Palette provider (Ctrl+P) for scripted test runs of
    installed skills' own golden utterances (#30) - "Test: weather"
    replays every golden_utterances_<lang>.jsonl row that skill ships
    against the live install and checks which intent handled each one.
    See scripts.py for where the rows come from (they're NOT in the
    installed package) and how a step is judged.

    Built from installed_skills (same cache as SkillCommandProvider) -
    the golden files themselves are only looked up when an entry is
    actually selected, not per keystroke, since that can mean a
    network fetch. Once a skill's set has been loaded, its entry shows
    the count ("Test: Weather - All (14)") from self.app.golden_counts."""

    async def search(self, query: str) -> Hits:
        if self.app.script_runner is not None:
            return
        matcher = self.matcher(query)
        if self.app.installed_skills:
            command_text = "Test: All installed skills"
            score = matcher.match(command_text)
            if score > 0:
                yield Hit(score, matcher.highlight(command_text), self.app.start_all_skill_tests)
        for skill_id in sorted(self.app.installed_skills):
            count = self.app.golden_counts.get(skill_id)
            if count == 0:
                continue  # looked up before, nothing for this language
            name = display_skill_name(skill_id)
            suffix = f" ({count})" if count else ""
            command_text = f"Test: {name} - All{suffix}"
            score = matcher.match(command_text)
            if score > 0:
                yield Hit(score, matcher.highlight(command_text),
                          partial(self.app.start_skill_tests, [skill_id], f"Test: {name} - All"))
            # #34: pick a subset instead of always running everything
            # ("Test: Alerts - All" / "- Choose" / "- Last selection" -
            #  naming the user asked for, so the three read as one family)
            command_text = f"Test: {name} - Choose"
            score = matcher.match(command_text)
            if score > 0:
                yield Hit(score, matcher.highlight(command_text), partial(self.app.choose_skill_tests, skill_id))
            last = self.app.last_selection.get(skill_id)
            if last:
                command_text = f"Test: {name} - Last selection ({len(last)})"
                score = matcher.match(command_text)
                if score > 0:
                    yield Hit(score, matcher.highlight(command_text), partial(self.app.rerun_last_selection, skill_id))
                # keep a chosen subset beyond this session (a small piece of #11)
                command_text = f"Test: {name} - Save last selection as script"
                score = matcher.match(command_text)
                if score > 0:
                    yield Hit(score, matcher.highlight(command_text), partial(self.app.save_last_selection, skill_id))


class AboutCommandProvider(Provider):
    """Command Palette provider (Ctrl+P) for the About windows (#29, #15):
    'About: <Skill>' per installed skill, 'About: Installed skills (N)'
    and 'About: ovos-tui-client'. Read-only - see about.py."""

    async def search(self, query: str) -> Hits:
        matcher = self.matcher(query)
        fixed = [("About: ovos-tui-client", self.app.show_tui_about)]
        if self.app.installed_skills:
            n = len(self.app.installed_skills)
            fixed.append((f"About: Installed skills ({n})", self.app.show_installed_skills))
            # same window - found from the "skill" side too
            fixed.append((f"Skill: Activate / deactivate… ({n})", self.app.show_installed_skills))
        for command_text, action in fixed:
            score = matcher.match(command_text)
            if score > 0:
                yield Hit(score, matcher.highlight(command_text), action)
        for skill_id in sorted(self.app.installed_skills):
            command_text = f"About: {display_skill_name(skill_id)}"
            score = matcher.match(command_text)
            if score > 0:
                yield Hit(score, matcher.highlight(command_text), partial(self.app.show_skill_about, skill_id))


class ScriptCommandProvider(Provider):
    """Command Palette provider (Ctrl+P) for the user's own scripts in
    ~/.config/ovos-tui-client/scripts/ (*.jsonl or *.txt - see
    scripts.py for the format), plus "Script: Stop" while a run is in
    progress. The folder listing is read per search rather than cached:
    it's a handful of directory entries, and reading it fresh means a
    script saved while the TUI is open shows up without a reload."""

    async def search(self, query: str) -> Hits:
        matcher = self.matcher(query)
        if self.app.script_runner is not None:
            command_text = "Script: Stop running script"
            score = matcher.match(command_text)
            if score > 0:
                yield Hit(score, matcher.highlight(command_text), self.app.stop_script)
            return
        for path in list_user_scripts(self.app.scripts_dir):
            command_text = f"Script: {path.stem}"
            score = matcher.match(command_text)
            if score > 0:
                yield Hit(score, matcher.highlight(command_text), partial(self.app.start_user_script, path))
        command_text = "Script: Where do scripts go?"
        score = matcher.match(command_text)
        if score > 0:
            yield Hit(score, matcher.highlight(command_text), self.app.show_scripts_help)


class OVOSTUIApp(App):
    CSS = """
    #logs-container {
        height: 45%;
        border: solid $accent;
    }
    #filter-row {
        height: 1;
    }
    #filter-row Checkbox {
        height: 1;
        padding: 0;
        border: none;
        margin-right: 2;
    }
    #filter-row Checkbox .toggle--label {
        color: $text-muted;
    }
    .filter-label {
        margin-right: 1;
        color: $text-muted;
    }
    #skills-status {
        margin-right: 1;
        color: $text-muted;
    }
    #skills-status:focus {
        color: $accent;
    }
    #log-filter {
        height: 1;
        border: none;
    }
    #middle-row {
        height: 1fr;
    }
    #conversation {
        width: 2fr;
        border: solid $accent;
    }
    #activity {
        width: 1fr;
        border: solid $accent;
    }
    #utterance-input {
        dock: bottom;
    }
    /* Scripted test run in progress (#30): a heavy, warning-coloured
       border with a progress title on the conversation pane, where the
       script's steps and results are written - hard to miss. */
    #conversation.script-running {
        border: heavy $warning;
        background: $warning 7%;
        border-title-color: $warning;
        border-title-style: bold;
    }
    #utterance-input.script-running {
        border: tall $warning;
    }
    """

    BINDINGS = [
        ("ctrl+q", "quit", "Quit"),
        ("f1", "toggle_help_panel", "Help"),
        ("f5", "focus_logs", "Logs"),
        ("f6", "focus_conversation", "Conversation"),
        ("f7", "focus_activity", "Activity"),
        ("f8", "focus_input", "Input"),
    ]
    # No F2/Services, F3/Skills, or F4/Skill-filter bindings anymore -
    # service management, installed-skill list/activate/deactivate,
    # AND the log-display skill filter all moved entirely into the
    # Command Palette (type "service", "skill", or "log", see
    # get_system_commands()/ServiceCommandProvider/SkillCommandProvider/
    # SkillFilterCommandProvider), with results written to the
    # conversation pane instead of a popup window - this tool prefers
    # palette + conversation-pane output over modal windows wherever
    # an action doesn't inherently need its own screen. Not
    # renumbering F5+ to fill the gap - no benefit to disrupting keys
    # that already work.

    COMMANDS = App.COMMANDS | {ServiceCommandProvider, SkillCommandProvider, SkillFilterCommandProvider, PipelineCommandProvider, ExampleCommandProvider, SkillTestCommandProvider, ScriptCommandProvider, AboutCommandProvider}

    def __init__(self, host="127.0.0.1", port=8181, lang="en-us", log_dir_override=None, mycroft_conf_override=None,
                 golden_dirs=None, scripts_dir=None, profile=None):
        super().__init__()
        # Scripted test runs (#30) - see scripts.py.
        self.golden_dirs = list(golden_dirs or [])
        self.profile = profile  # #62: a requirements file, the profile report's third profile
        self.scripts_dir = Path(scripts_dir).expanduser() if scripts_dir else SCRIPTS_DIR
        self.golden_counts = {}  # skill_id -> number of golden rows for this lang (0 = none found)
        self.script_runner = None
        self._own_progress = ""  # header text for this TUI's own running script
        self._remote_runs = {}   # other TUI instance -> header text for ITS running script (#32)
        self.last_summary = None  # the last test run, for 'Test: Save result'
        self.results_dir = RESULTS_DIR
        # 'OVOS: Release channel' / the report window: channel.detect()'s
        # result for this device, None until checked (or when remote)
        self.channel_result = None
        self.last_report = None  # {"title", "text", "path"} for 'Test: Show last result'
        self._channel_checked = False
        self._channel_short = ""  # header text, from channel.summary()
        self.last_selection = {} # skill_id -> steps chosen in the picker last time (#34), this session only
        self._last_picked = {}   # skill_id -> utterances ticked last time, to pre-tick the picker again
        self.host = host
        self.port = port
        # ovos_utils.log's own config-based discovery (find_log_dir's
        # primary method - see logs.py's module docstring) resolves
        # the LOCAL machine's config, so it's only meaningful when
        # actually talking to a local OVOS instance - a remote --host
        # connection has no relationship to this machine's own config.
        self.is_local = host in ("127.0.0.1", "localhost", "::1")
        self.bus = OVOSBusConnection(host=host, port=port, lang=lang)
        self.log_dir = find_log_dir(override=log_dir_override, is_local=self.is_local)
        self.log_sources = discover_log_sources(self.log_dir)
        self.mycroft_conf_override = mycroft_conf_override
        self.log_bridge_handles = []  # subprocess.Popen list from start_container_log_bridges(), see action_quit()
        # Real bug found via live testing on an actual ovos-docker
        # install: this Docker/Podman log-bridge attempt used to live
        # in on_mount(), but compose() (which builds the Sources:
        # checkboxes FROM self.log_sources) runs BEFORE on_mount() -
        # so even though bridging correctly populated self.log_sources
        # eventually, it was always too late for the checkboxes to
        # ever be built for the bridged sources. Confirmed directly:
        # log_sources showed the right names, but zero Sources:
        # checkboxes existed for them at all. Moved here instead,
        # since __init__ runs before compose() and there's nothing
        # UI-dependent about starting the bridge itself (only the
        # conversation-pane MESSAGE about it needs to wait for
        # on_mount(), once the widgets actually exist - see there).
        self._bridge_containers_detected = []
        if not self.log_sources:
            self._bridge_containers_detected = detect_container_runtime()
            if self._bridge_containers_detected:
                bridge_dir = Path(tempfile.mkdtemp(prefix="ovos-tui-docker-logs-"))
                self.log_bridge_handles = start_container_log_bridges(self._bridge_containers_detected, bridge_dir)
                if self.log_bridge_handles:
                    self.log_dir = bridge_dir
                    # No `names=` override here - start_container_log_
                    # bridges() groups containers into the SAME
                    # skills.log/audio.log/etc filenames a normal
                    # install already uses (see
                    # categorize_container_name()), not one file per
                    # container, so the default KNOWN_LOG_NAMES
                    # already finds them - same coloring, same
                    # Sources: checkboxes, no special-casing needed
                    # here at all.
                    self.log_sources = discover_log_sources(bridge_dir)
        # Restored from disk (see state.py) so Up/Down-arrow browsing
        # still has last session's utterances available, not just
        # whatever gets typed in THIS session - previously reset to
        # empty every launch. history_index stays None (not "at the
        # oldest saved entry") so the FIRST Up press lands on the most
        # recent saved utterance, matching how it already behaves
        # within a single session.
        self.utterance_history = load_input_history()
        self.history_index = None
        self.log_buffer = deque(maxlen=LOG_BUFFER_SIZE)
        self.log_filter_text = ""
        # True by default: Sources/Levels are short, fixed-length
        # lists where "everything on, uncheck what you don't want"
        # reads naturally - see module docstring's FILTER SEMANTICS.
        self.level_enabled = {level: True for level in KNOWN_LOG_LEVELS}
        self.skill_enabled = {}  # skill_id -> bool, unchecked by default as discovered
        self.installed_skills = {}  # skill_id -> active (True/False/None) - see _refresh_installed_skills()
        self.skill_examples = {}  # skill_id -> list of example utterances - see _refresh_skill_examples()

        # Restores filter choices from a previous session (state.py) -
        # only for sources/levels that still exist on THIS run (a
        # saved 'phal: False' is meaningless if phal.log doesn't exist
        # here), applied on top of the defaults above rather than
        # replacing them, so anything not covered by the save just
        # keeps its normal default.
        saved = load_filter_state()
        for src in self.log_sources:
            if src.name in saved["sources"]:
                src.enabled = saved["sources"][src.name]
        for level in self.level_enabled:
            if level in saved["levels"]:
                self.level_enabled[level] = saved["levels"][level]
        self.skill_enabled.update(saved["skills"])

    def compose(self) -> ComposeResult:
        yield Header()
        with Vertical(id="logs-container"):
            with Horizontal(id="filter-row"):
                yield Label("Sources:", classes="filter-label")
                for src in self.log_sources:
                    yield Checkbox(src.name, value=src.enabled, id=f"toggle-source-{src.name}")
                yield Label("Log Levels:", classes="filter-label")
                for level in KNOWN_LOG_LEVELS:
                    yield Checkbox(level, value=self.level_enabled.get(level, True), id=f"toggle-level-{level}")
                yield ClickableLabel("", id="skills-status")
            log_filter = Input(placeholder="Filter logs (free text)...", id="log-filter")
            log_filter.HELP = APP_HELP
            yield log_filter
            logs_view = RichLog(id="logs-view", wrap=False, markup=True, auto_scroll=True, max_lines=MAX_PANE_LINES)
            logs_view.HELP = APP_HELP
            yield logs_view
        with Horizontal(id="middle-row"):
            conversation = TimedLog(id="conversation", wrap=True, markup=True, auto_scroll=True, max_lines=MAX_PANE_LINES)
            conversation.HELP = APP_HELP
            yield conversation
            activity = TimedLog(id="activity", wrap=True, markup=True, auto_scroll=True, max_lines=MAX_PANE_LINES)
            activity.HELP = APP_HELP
            yield activity
        utterance_input = Input(placeholder="Type what you'd say to OVOS...", id="utterance-input", select_on_focus=False)
        utterance_input.HELP = APP_HELP
        yield utterance_input
        yield Footer()

    def on_mount(self) -> None:
        """A compact boot-sequence narration in the conversation pane -
        each line corresponds to a REAL step actually happening at
        that point (not just decorative filler).

        Two real bugs fixed here, both worth remembering:

        1. discover_services_with_state() makes a genuine, blocking
           subprocess call (systemctl). Calling it directly here froze
           the WHOLE UI (Textual's event loop is single-threaded) until
           it returned - nothing responded until something appeared in
           the log. Moved to _check_services_worker(), a
           @work(thread=True) background worker, so on_mount itself
           returns immediately and the UI is interactive from the
           start - set_interval() and focusing the input now happen
           BEFORE kicking off either async step below, not after.

        2. 'OK ready.' was written unconditionally right after
           KICKING OFF the skill lookup, not after it actually
           finished - so it could appear before the result did. Fixed
           with _finish_startup(): both the service-state worker and
           the skill lookup call it on completion (success OR failure/
           timeout - both have their own timeouts, so this always
           eventually fires), and only once BOTH have reported in does
           'OK ready.' get written - genuinely accurate now, not just
           well-intentioned."""
        self._write_status(f"ovos-tui-client v{_ovos_tui_version()}")

        if self.log_bridge_handles:
            # Bridging already happened in __init__() (see that
            # docstring note for why) - just report the outcome now
            # that the conversation pane actually exists to write to.
            self._write_status(
                f"Containers in use ({len(self._bridge_containers_detected)} found) - "
                f"bridging logs via `logs -f`"
            )
        elif not self.log_sources:
            # Three-tier message, most precise first:
            # 1. is_stdout_only_logging() - a DEFINITIVE answer,
            #    not a guess: reads the actual configured
            #    logging.path via ovos_utils.log (only meaningful
            #    when self.is_local - see __init__'s note).
            # 2. self._bridge_containers_detected - a real Docker/
            #    Podman install was detected in __init__ (but bridging
            #    still didn't work out, e.g. no docker/podman binary
            #    actually runnable despite containers being listed) -
            #    an informed guess, worded accordingly.
            # 3. generic fallback - genuinely no idea, point at
            #    --log-dir.
            if is_stdout_only_logging(is_local=self.is_local):
                msg = (
                    "[yellow]No log files - logging.path is configured as \"stdout\" "
                    "(confirmed from mycroft.conf, not guessed), and no Docker/Podman "
                    "container could be bridged either. Use `docker logs <container>` / "
                    "`docker compose logs -f` directly instead.[/yellow]"
                )
            elif self._bridge_containers_detected:
                msg = (
                    "[yellow]No log files found, and bridging the detected Docker/Podman "
                    "container(s) didn't work out (no usable `docker`/`podman` binary?) - "
                    "use `docker logs <container>` / `docker compose logs -f` directly "
                    "instead.[/yellow]"
                )
            else:
                msg = (
                    f"[yellow]No known log files found"
                    + (f" in {self.log_dir}" if self.log_dir else " in any candidate directory")
                    + ". Pass --log-dir to point at the right one.[/yellow]"
                )
            self._write_to_log(self.query_one("#logs-view", RichLog), msg)

        # Always reports the FINAL state, regardless of which branch
        # above ran (normal discovery, successful bridging, or
        # neither) - one line, no duplicated logic.
        if self.log_sources:
            names = ", ".join(src.name for src in self.log_sources)
            self._write_status(f"Logs found and loaded: {names}")
        else:
            self._write_status("Logs found and loaded: none")
        self._update_skills_status()

        self.bus.on_speak(self._handle_speak)
        self.bus.on_activity(self._handle_activity)
        self.bus.on_message(self._handle_bus_message)
        self.bus.on_heard(self._handle_heard)
        self.bus.on_tui_event(self._handle_tui_event)
        self.bus.connect()

        self.set_interval(LOG_POLL_INTERVAL, self._poll_logs)
        self.query_one("#utterance-input", Input).focus()

        # services, skills, and the release channel (which needs the
        # network, so 'OK ready.' waits for it at most CHANNEL_STARTUP_WAIT)
        self._startup_steps_remaining = 3
        self._channel_step_done = False
        self._check_services_worker()
        self._refresh_installed_skills(on_complete=self._after_installed_skills_known)
        self._channel_worker(announce=True)
        self.set_timer(CHANNEL_STARTUP_WAIT, self._channel_startup_step_done)

    def _after_installed_skills_known(self) -> None:
        """Runs once _refresh_installed_skills() has populated
        self.installed_skills - kicks off _refresh_skill_examples()
        (which needs that populated first, to know which skill_ids to
        look examples up for) alongside calling _finish_startup() as
        before. The two are independent from here on: skill_examples
        loading doesn't block 'OK ready.' (see that method's own
        docstring for why), it just happens to need to START after
        this specific point."""
        self._refresh_skill_examples()
        self._finish_startup()

    def _finish_startup(self) -> None:
        """Called once each of the two async/off-thread startup steps
        (service-state check, skill lookup) has actually completed, in
        whichever order - only then is 'Connected to messagebus' and
        'OK ready.' written. See on_mount()'s docstring for the
        ordering bug this fixes. Connection status is deliberately the
        second-to-last line (not printed at connect() time) so it
        settles near 'OK ready.' rather than appearing ahead of the
        service/skill summaries, which now take a moment to gather."""
        self._startup_steps_remaining -= 1
        # == 0, not <= 0: the services worker also runs for Refresh (#41)
        # long after startup, and must not announce 'OK ready.' again
        if self._startup_steps_remaining == 0:
            self._write_status(f"Connected to messagebus at {self.host}:{self.port}")
            self._write_status("OK ready.")

    @work(thread=True)
    def _check_services_worker(self) -> None:
        """Runs discover_services_with_state() off the main thread -
        see on_mount()'s docstring for the UI-freeze bug this fixes.
        call_from_thread() is required for every UI touch from here,
        per Textual's thread-worker rules. Writes a "Services:" header
        followed by one indented line per unit, matching the boot
        style the rest of the app now uses - not just a count, since
        which specific services are up/down is exactly what's useful
        to see at a glance during startup.

        The whole block is built as ONE multi-line string and written
        via a SINGLE call_from_thread() call - a real bug found via
        testing: writing the header and each service line as separate
        call_from_thread() calls let this worker's own writes get
        interleaved with the concurrent skill-lookup's write (both
        running on different threads, both landing on the same
        conversation pane) - e.g. "Services:" would appear, then
        "Skills found: ...", then the service lines, because
        call_from_thread() only guarantees THIS call finishes before
        returning, not that no other thread's call can be scheduled in
        between two of THIS thread's separate calls. One call = one
        atomic write, no other thread's output can land inside it.

        When systemd finds nothing, this checks for a Docker/Podman
        install before settling on a bare "none found" - a confirmed
        real gap: OVOS installed via ovos-docker runs everything as
        containers, not systemd --user units, so systemctl genuinely
        has nothing to report there, and "none found" alone reads like
        something's broken rather than "this is a different kind of
        install". Only detection + an honest message, not container
        start/stop/restart - see detect_container_runtime()'s own
        docstring for why that's separate, larger, tracked work."""
        services = discover_services_with_state()
        if services:
            # #63: say so when they are system units (actions go via sudo)
            lines = ["Services (system units, run via sudo):" if service_scope() == "system" else "Services:"]
            for name, is_active in services:
                state = "Active" if is_active else "Inactive"
                lines.append(f"    {name} {state}")
            self.call_from_thread(self._write_status, "\n".join(lines))
        else:
            containers = detect_container_runtime()
            if containers:
                self.call_from_thread(
                    self._write_status,
                    f"Services: {len(containers)} container(s) in use - "
                    f"start/stop from here isn't supported yet for containers"
                )
            else:
                self.call_from_thread(self._write_status, "Services: none found")
        self.call_from_thread(self._finish_startup)

    def _write_to_log(self, widget: RichLog, content) -> None:
        """The one place every RichLog write goes through, for all
        three panes (logs/conversation/activity). Only keeps
        auto-scrolling if the user is already at (or very near) the
        bottom - scrolling back to read or copy something is never
        yanked back down by new content arriving. is_vertical_scroll_end
        is checked fresh on every write, so it re-engages automatically
        once the user scrolls back to the bottom themselves."""
        widget.auto_scroll = widget.is_vertical_scroll_end
        widget.write(content)

    def _handle_speak(self, utterance: str) -> None:
        self.call_from_thread(self._write_conversation, f"[blue]OVOS: {utterance}[/blue]")

    def _handle_activity(self, line: str) -> None:
        self.call_from_thread(self._write_activity, line)

    def _handle_heard(self, text: str, context: dict) -> None:
        """#32: someone else said something to OVOS (mic, HiveMind,
        another TUI) - bus thread."""
        self.call_from_thread(self._write_heard, text, context)

    def _write_heard(self, text: str, context: dict) -> None:
        speaker = describe_speaker(context)
        tui = context.get(TUI_CONTEXT_KEY) if isinstance(context.get(TUI_CONTEXT_KEY), dict) else {}
        script = tui.get("script") if isinstance(tui.get("script"), dict) else None
        step = f"\\[{script.get('i')}/{script.get('n')}] " if script else ""
        self._write_conversation(f"[cyan]{escape(speaker)} {step}said: {escape(text)}[/cyan]")

    def _handle_tui_event(self, msg_type: str, data: dict, context: dict) -> None:
        self.call_from_thread(self._show_remote_script_event, msg_type, data, context)

    def _show_remote_script_event(self, msg_type: str, data: dict, context: dict) -> None:
        """#32: another TUI's script run (ovos.tui.script.*), shown in
        the conversation pane and the header so it's clear why results
        here might be affected."""
        tui = context.get(TUI_CONTEXT_KEY) if isinstance(context.get(TUI_CONTEXT_KEY), dict) else {}
        instance = tui.get("instance") or "?"
        who = escape(describe_speaker(context))
        title = escape(str(data.get("title", "script")))
        if msg_type == "ovos.tui.script.started":
            self._remote_runs[instance] = f"{tui.get('host') or 'another TUI'}: {data.get('title', 'script')} 0/{data.get('n', '?')}"
            self._write_conversation(
                f"[cyan]{who} ▶ started {title} - {data.get('n', '?')} utterance(s), lang {escape(str(data.get('lang', '?')))}[/cyan]")
        elif msg_type == "ovos.tui.script.step":
            self._remote_runs[instance] = f"{tui.get('host') or 'another TUI'}: {data.get('title', 'script')} {data.get('i')}/{data.get('n')}"
            result = self._result_markup(data.get("status"), data.get("detail")).replace("    ", "", 1)
            self._write_conversation(f"[cyan]{who} \\[{data.get('i')}/{data.get('n')}][/cyan] {result}")
        elif msg_type == "ovos.tui.script.finished":
            self._remote_runs.pop(instance, None)
            colour = data.get("colour") if data.get("colour") in ("green", "red", "yellow") else "cyan"
            self._write_conversation(
                f"[bold {colour}]{who} ■ {title} {escape(str(data.get('state', 'finished')))}: {escape(str(data.get('summary', '')))}[/]")
            for i, utterance, status, detail in data.get("failures") or []:
                mark = "✗" if status == FAIL else "⏱"
                self._write_conversation(
                    f"[{colour}]    {mark} \\[{i}] \"{escape(str(utterance))}\" → {escape(str(detail))}[/{colour}]")
        else:
            return
        self._refresh_sub_title()

    def _refresh_sub_title(self) -> None:
        parts = []
        if self._own_progress:
            parts.append(f"▶ {self._own_progress}")
        parts += [f"⚠ {text}" for text in self._remote_runs.values()]
        if self._channel_checked and self._channel_short:
            parts.append(self._channel_short)
        self.sub_title = "   ".join(parts)

    def _handle_bus_message(self, msg_type: str, data: dict, context: dict) -> None:
        """Every raw bus message (bus thread) - forwarded to a running
        script so it can tell when a step is done and what matched."""
        runner = self.script_runner
        if runner is not None:
            runner.feed(msg_type, data, context)
        if self._is_skill_change(msg_type, data, context):
            self._on_app_thread(self._schedule_skill_refresh)

    def _write_conversation(self, line: str) -> None:
        """Guards against NoMatches - a background worker's delayed
        call_from_thread callback (e.g. _check_services_worker,
        _refresh_installed_skills's bus callback) can arrive after the
        app has torn down (app teardown can race a still-running
        systemctl subprocess call in a background thread). Same
        'nothing to update anymore, not a bug' reasoning as
        _poll_logs's existing NoMatches guard."""
        try:
            widget = self.query_one("#conversation", RichLog)
        except NoMatches:
            return
        self._write_to_log(widget, line)

    def _write_activity(self, line: str) -> None:
        try:
            widget = self.query_one("#activity", RichLog)
        except NoMatches:
            return
        self._write_to_log(widget, line)

    def _write_status(self, text: str, ok: bool = True) -> None:
        """Dim/grey status lines in the conversation pane - startup
        connection info, service restart/stop/start results, skill
        activate/deactivate/list results. Distinct from the green
        'You:'/blue 'OVOS:' lines so it doesn't compete for attention -
        action results belong here rather than in a separate popup
        result window. `ok` picks dim (normal) vs red (failure)
        styling - still muted, not alarming, since this is
        background/informational, not a modal error."""
        style = "dim" if ok else "red"
        self._write_conversation(f"[{style}]{text}[/{style}]")

    def _refresh_installed_skills(self, on_complete=None) -> None:
        """Populates self.installed_skills (SkillCommandProvider's
        autocomplete source) via bus.list_skills(). Called once at
        startup, not on every palette keystroke, since each call is a
        real bus round-trip with a timeout - the cache is what
        SkillCommandProvider actually searches against.

        Writes a terse "Skills found: N active M inactive" summary to
        the conversation pane - no separate full listing anymore
        (there used to be a "Skill: List installed" palette command
        for that; removed as redundant once typing "skill" in the
        palette already shows every skill with its current state, per
        SkillCommandProvider). See issue #15 for the not-yet-
        implemented idea of grouping/categorizing by skill type
        (skill/ocp/reading/pipeline etc) - deferred pending research
        into whether that's reliably detectable from skill_id alone.

        on_complete, if given, is called (via call_from_thread, same
        as everything else here) after the result is written -
        regardless of success or timeout, both are "done" as far as a
        caller waiting on completion is concerned. Used by on_mount()
        to know when it's genuinely safe to say 'OK ready.' - see that
        docstring for the bug this fixes (the old code wrote 'OK
        ready.' immediately after KICKING OFF this lookup, not after
        it finished, so it could appear before the result did)."""
        def _on_result(skills):
            if skills is None:
                self._on_app_thread(self._schedule_skill_list_retry)
            else:
                self.installed_skills = skills
                n_active = sum(1 for v in self.installed_skills.values() if v)
                n_inactive = sum(1 for v in self.installed_skills.values() if v is False)
                n_unknown = sum(1 for v in self.installed_skills.values() if v is None)
                summary = f"Skills found: {n_active} active {n_inactive} inactive"
                if n_unknown:
                    summary += f" {n_unknown} unknown"
                self.call_from_thread(self._write_status, summary)
            if on_complete is not None:
                self.call_from_thread(on_complete)
        self.bus.list_skills(_on_result)

    @work(thread=True)
    def _refresh_skill_examples(self) -> None:
        """Populates self.skill_examples (ExampleCommandProvider's
        source) via skill_examples.find_skill_examples() for every
        skill_id currently in self.installed_skills - so this must run
        AFTER _refresh_installed_skills() has actually populated that,
        not in parallel with it (see on_mount(), where this is chained
        via that method's own on_complete callback).

        @work(thread=True), same reasoning as _check_services_worker()
        above: this does real file I/O (reading each installed skill's
        skill.json, potentially dozens of them) which would otherwise
        block the main UI thread exactly like the log-backlog freeze
        bug already fixed elsewhere in this project - not a bus
        round-trip like installed_skills itself, so it can't reuse
        that method's own callback-based async pattern.

        Deliberately NOT part of the startup-completion count
        (_startup_steps_remaining) that gates 'OK ready.' - unlike
        services/skills, an empty or still-loading skill_examples cache
        isn't a problem ExampleCommandProvider needs to guard against
        with anything more than 'no hits yet' (same as
        SkillCommandProvider's own empty-cache handling), so there's
        no reason to make the person wait for this specifically before
        the tool is usable. Silently becomes available whenever it's
        done, same principle as everything else that isn't strictly
        required for a working session."""
        results = {}
        for skill_id in list(self.installed_skills.keys()):
            examples = find_skill_examples(skill_id, lang=self.bus.lang)
            if examples:
                results[skill_id] = examples
        self.call_from_thread(setattr, self, "skill_examples", results)



    # ----------------------------------------------------------------
    # Keeping the skill list current without a restart (#41)
    # ----------------------------------------------------------------

    SKILL_REFRESH_DEBOUNCE = 3.0
    # A busy ovos-core (e.g. waiting for speech to end) can leave
    # 'skillmanager.list' unanswered for tens of seconds. Rather than
    # treating one timeout as "no skills", ask again with these delays.
    SKILL_LIST_RETRY_DELAYS = (5, 10, 20, 30, 30, 30, 30, 30, 30, 30)
    # Seen live when a skill is loaded / removed: ovos-core 3.x sends
    # ovos.skill.loaded + mycroft.skills.loaded; 2.1.x sends neither, so
    # a registration from a skill_id we don't know yet is the signal there.
    SKILL_CHANGE_TYPES = frozenset({"detach_skill", "ovos.skill.loaded", "mycroft.skills.loaded",
                                    "mycroft.skills.initialized", "mycroft.ready"})
    SKILL_LOAD_HINT_TYPES = frozenset({"homescreen.register.examples", "register_intent",
                                       "padatious:register_intent"})

    def _is_skill_change(self, msg_type: str, data: dict, context: dict) -> bool:
        if legacy(msg_type) in self.SKILL_CHANGE_TYPES:     # detach_skill under either name
            return True
        if msg_type in self.SKILL_LOAD_HINT_TYPES:
            data, context = data or {}, context or {}
            skill_id = data.get("skill_id") or context.get("skill_id")
            if not skill_id and ":" in str(data.get("name", "")):
                skill_id = str(data["name"]).split(":", 1)[0]
            # every startup re-registers the known skills - only new ones count
            return bool(skill_id) and skill_id not in self.installed_skills
        return False

    def _on_app_thread(self, fn, *args) -> None:
        """Bus callbacks arrive on the bus thread; tests and a few code
        paths are already on the app thread, where call_from_thread
        raises."""
        try:
            self.call_from_thread(fn, *args)
        except RuntimeError:
            fn(*args)

    def _schedule_skill_refresh(self) -> None:
        """Debounced: loading one skill sends a burst of messages, a
        restart of ovos-core hundreds - one refresh after it goes quiet."""
        timer = getattr(self, "_skill_refresh_timer", None)
        if timer is not None:
            timer.stop()
        self._skill_refresh_timer = self.set_timer(self.SKILL_REFRESH_DEBOUNCE, self._auto_refresh_skills)

    def _auto_refresh_skills(self) -> None:
        self._skill_refresh_timer = None
        self.refresh_skills(announce=False)

    def _schedule_skill_list_retry(self) -> None:
        """OVOS didn't answer the skill list. Say so, and ask again
        later - until it answers or SKILL_LIST_RETRY_DELAYS runs out."""
        attempt = getattr(self, "_skill_list_retries", 0)
        if attempt >= len(self.SKILL_LIST_RETRY_DELAYS):
            self._write_status(
                "Skill list: OVOS still doesn't answer - giving up for now. "
                "Ctrl+P, 'Refresh: Skills and services' to ask again", ok=False)
            self._skill_list_retries = 0
            return
        delay = self.SKILL_LIST_RETRY_DELAYS[attempt]
        self._skill_list_retries = attempt + 1
        self._write_status(f"Skill list: no response yet (OVOS busy?) - asking again in {delay:g} s", ok=False)
        self._skill_list_retry_timer = self.set_timer(delay, self._retry_skill_list)

    def _retry_skill_list(self) -> None:
        self._skill_list_retry_timer = None
        def _on_result(skills):
            self._on_app_thread(self._apply_skill_list_retry, skills)
        self.bus.list_skills(_on_result)

    def _apply_skill_list_retry(self, skills) -> None:
        if skills is None:
            self._schedule_skill_list_retry()
            return
        self._skill_list_retries = 0
        self._apply_skill_refresh(skills, dict(self.installed_skills), announce=False)

    def refresh_skills(self, announce: bool = True) -> None:
        """Re-reads the installed skills and everything derived from them.
        announce=True is the palette command: it always reports, and also
        forgets every "no golden tests" verdict so skills hidden from the
        Test: entries get another chance. The automatic refresh only
        speaks up when skills were added or removed."""
        before = dict(self.installed_skills)

        def _on_result(skills):
            self._on_app_thread(self._apply_skill_refresh, skills, before, announce)
        self.bus.list_skills(_on_result)

    def _apply_skill_refresh(self, skills, before: dict, announce: bool) -> None:
        if skills is None:
            if announce:
                self._write_status("Refresh: skill list - no response (timed out)", ok=False)
            if not self.installed_skills and getattr(self, "_skill_list_retry_timer", None) is None:
                self._schedule_skill_list_retry()
            return
        # in place: the Skills window holds a reference to this dict
        self.installed_skills.clear()
        self.installed_skills.update(skills)
        added = sorted(set(skills) - set(before))
        removed = sorted(set(before) - set(skills))
        if announce:
            self.golden_counts.clear()
        else:
            for skill_id in added + removed:
                self.golden_counts.pop(skill_id, None)
        self._refresh_skill_examples()
        self._refresh_skill_windows()
        parts = []
        if added:
            parts.append("added " + ", ".join(display_skill_name(s) for s in added))
        if removed:
            parts.append("removed " + ", ".join(display_skill_name(s) for s in removed))
        if not before and skills:
            # first answer (e.g. after a timeout): a summary, not 60 names
            n_active = sum(1 for v in skills.values() if v)
            n_inactive = sum(1 for v in skills.values() if v is False)
            self._write_status(f"Skills found: {n_active} active {n_inactive} inactive")
        elif parts:
            self._write_status("Skills changed: " + "; ".join(parts))
        elif announce:
            n_active = sum(1 for v in skills.values() if v)
            n_inactive = sum(1 for v in skills.values() if v is False)
            self._write_status(f"Refresh: {n_active} active {n_inactive} inactive skills - no changes")

    def refresh_all(self) -> None:
        """Palette: 'Refresh: Skills and services' - what startup does,
        without restarting (conversation and input history stay)."""
        self.refresh_skills(announce=True)
        self._check_services_worker()

    def _update_skills_status(self) -> None:
        """Sources/Levels are now directly visible as checkboxes, so
        they need no separate status text. Skills stays behind the
        Command Palette (its list can grow long) - a small trailing
        count is shown here, clickable (ClickableLabel) to open the
        palette directly. No F4 mention - that binding doesn't exist
        anymore (moved entirely into the palette, see
        SkillFilterCommandProvider)."""
        try:
            label = self.query_one("#skills-status", ClickableLabel)
        except NoMatches:
            return
        if not self.skill_enabled:
            label.update("Skills: none seen yet")
            return
        n_sk = len(self.skill_enabled)
        n_sk_on = sum(1 for v in self.skill_enabled.values() if v)
        label.update(f"Skills: {n_sk_on}/{n_sk} filtered (click)")

    def _line_passes_all_filters(self, source_name: str, line: str) -> bool:
        """The full filter chain a line must pass to be shown - see
        the module docstring's FILTER SEMANTICS section: an empty
        'checked' set for a category means that category is
        unrestricted (everything passes); a non-empty checked set
        restricts to only the checked ones. Lines where a category
        doesn't apply at all (e.g. no detectable log level or
        skill_id) always pass that category's check regardless of
        what's checked, since the filter has nothing to match against."""
        checked_sources = {s.name for s in self.log_sources if s.enabled}
        if checked_sources and source_name not in checked_sources:
            return False
        checked_levels = {lvl for lvl, on in self.level_enabled.items() if on}
        if checked_levels:
            level = extract_log_level(line)
            if level is not None and level not in checked_levels:
                return False
        checked_skills = {sid for sid, on in self.skill_enabled.items() if on}
        if checked_skills:
            skill_id = extract_skill_id(line)
            if skill_id is not None and skill_id not in checked_skills:
                return False
        return line_matches_filter(line, self.log_filter_text)

    def _maybe_register_skill(self, line: str) -> None:
        """Best-effort: tracks a new skill_id the first time it's seen
        in log text, so it shows up next time the F4 skill-filter
        modal is opened. See logs.extract_skill_id's docstring for why
        this only catches some lines, not all skill-related ones."""
        skill_id = extract_skill_id(line)
        if skill_id is None or skill_id in self.skill_enabled:
            return
        self.skill_enabled[skill_id] = False

    def _poll_logs(self) -> None:
        """Runs on a recurring timer (set_interval) - can fire during
        app teardown (e.g. right as a test's `async with app.run_test()`
        block exits, before the timer itself has been cancelled),
        which is a real, if intermittent, source of test flakiness:
        the '#logs-view' widget can already be gone by the time this
        callback runs. NoMatches here just means 'nothing to update
        anymore', not a bug - skip this tick rather than crash."""
        try:
            view = self.query_one("#logs-view", RichLog)
        except NoMatches:
            return
        new_skill_seen = False
        for src in self.log_sources:
            new_lines = src.read_new_lines()
            for line in new_lines:
                self.log_buffer.append((src.name, line))
                before = len(self.skill_enabled)
                self._maybe_register_skill(line)
                if len(self.skill_enabled) != before:
                    new_skill_seen = True
                if self._line_passes_all_filters(src.name, line):
                    self._write_to_log(view, format_log_line(src.name, line))
        if new_skill_seen:
            self._update_skills_status()

    def _rerender_logs(self) -> None:
        """Re-draws the whole logs pane from self.log_buffer against
        the current filters - needed because RichLog is append-only,
        so a filter/toggle change has to replay history rather than
        just affecting future lines. Also refreshes the skills status
        label, since this is called from the skill-filter modal on
        every toggle. Forces auto-scroll back on for this one
        operation regardless of prior scroll position - a filter
        change is a deliberate action, unlike new background log
        activity, so jumping to the (re-filtered) bottom is expected
        here rather than something to protect the user's place from."""
        view = self.query_one("#logs-view", RichLog)
        view.auto_scroll = True
        view.clear()
        for source_name, line in self.log_buffer:
            if self._line_passes_all_filters(source_name, line):
                view.write(format_log_line(source_name, line))
        self._update_skills_status()

    def on_checkbox_changed(self, event: Checkbox.Changed) -> None:
        """Handles the inline Sources/Levels checkboxes that now live
        directly in the main view (compose()). Checkboxes belonging to
        a pushed modal screen (SkillFilterScreen, etc) have their own
        on_checkbox_changed on the screen itself, which Textual calls
        instead of this one - this only sees the main screen's own
        checkboxes."""
        checkbox_id = event.checkbox.id or ""
        if checkbox_id.startswith("toggle-source-"):
            name = checkbox_id.removeprefix("toggle-source-")
            for src in self.log_sources:
                if src.name == name:
                    src.enabled = event.value
        elif checkbox_id.startswith("toggle-level-"):
            level = checkbox_id.removeprefix("toggle-level-")
            self.level_enabled[level] = event.value
        else:
            return
        self._rerender_logs()

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id != "log-filter":
            return
        self.log_filter_text = event.value
        self._rerender_logs()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id != "utterance-input":
            return
        text = event.value.strip()
        if not text:
            return
        self._send_utterance(text)
        event.input.value = ""

    def _send_utterance(self, text: str) -> None:
        """The actual "say this to OVOS" action - shared by typing
        into the input box and pressing Enter (on_input_submitted,
        above) AND by selecting an "Example: ..." entry from the
        Command Palette (ExampleCommandProvider, below), so an example
        behaves exactly like typing it yourself, not some separate,
        parallel path that could drift out of sync with what actually
        happens when you type."""
        self._write_conversation(f"[green]You: {text}[/green]")
        self.bus.send_utterance(text)
        self.utterance_history.append(text)
        self.history_index = None
        # Real bug found via user testing: selecting an example from
        # the Command Palette correctly appended to utterance_history
        # (confirmed above), but Up-arrow afterward did nothing -
        # _navigate_history()'s own focus check (`if self.focused is
        # not input_widget: return`) silently no-ops unless the input
        # box itself has keyboard focus, and closing the palette
        # doesn't reliably leave focus there. Explicitly re-focusing
        # here makes history browsing work right after EITHER path
        # (typing+Enter already had focus naturally; this covers the
        # palette-selection path where it wasn't guaranteed).
        self.query_one("#utterance-input", Input).focus()

    # ----------------------------------------------------------------
    # Scripted test runs (#30)
    # ----------------------------------------------------------------

    def start_skill_tests(self, skill_ids, title=None) -> None:
        if self.script_runner is not None:
            self._write_status("A script is already running - Ctrl+P, 'Script: Stop' first", ok=False)
            return
        self._skill_tests_worker(list(skill_ids), title or "Test: All installed skills")

    def choose_skill_tests(self, skill_id: str) -> None:
        """#34: load the skill's golden set, then open the picker."""
        if self.script_runner is not None:
            self._write_status("A script is already running - Ctrl+P, 'Script: Stop' first", ok=False)
            return
        self._choose_worker(skill_id)

    @work(thread=True, exclusive=True, group="script")
    def _choose_worker(self, skill_id: str) -> None:
        steps = self._load_golden_steps(skill_id)
        if not steps:
            self.call_from_thread(
                self._write_status,
                f"{skill_id}: nothing to test for {self.bus.lang} - no golden utterances and no skill.json examples", ok=False)
            return
        self.call_from_thread(self._open_picker, skill_id, steps)

    def _open_picker(self, skill_id: str, steps: list) -> None:
        name = display_skill_name(skill_id)
        previous = self._last_picked.get(skill_id, set())
        preselected = [i for i, st in enumerate(steps) if st.utterance in previous]

        def _picked(indices):
            if not indices:
                return
            chosen = [steps[i] for i in indices]
            self.last_selection[skill_id] = chosen
            self._last_picked[skill_id] = {st.utterance for st in chosen}
            self._run_steps_worker(f"Test: {name} - Choose ({len(chosen)} of {len(steps)})", chosen)

        self.push_screen(
            TestPickerScreen(f"Test: {name} - {len(steps)} utterance(s), {self.bus.lang} - tick the ones to run",
                             steps, preselected),
            _picked)

    def rerun_last_selection(self, skill_id: str) -> None:
        chosen = self.last_selection.get(skill_id)
        if not chosen:
            return
        if self.script_runner is not None:
            self._write_status("A script is already running - Ctrl+P, 'Script: Stop' first", ok=False)
            return
        self._run_steps_worker(f"Test: {display_skill_name(skill_id)} - Last selection ({len(chosen)})", list(chosen))

    @work(thread=True, exclusive=True, group="script")
    def _run_steps_worker(self, title: str, steps: list) -> None:
        self._run_steps(title, steps)

    def start_all_skill_tests(self) -> None:
        if not self.installed_skills:
            self._write_status(
                "Test: All installed skills - no skills known yet (OVOS hasn't answered the skill list). "
                "Asking again - start the test once 'Skills found' appears", ok=False)
            self.refresh_skills(announce=True)
            return
        self.start_skill_tests(sorted(self.installed_skills), "Test: All installed skills")

    def start_user_script(self, path) -> None:
        if self.script_runner is not None:
            self._write_status("A script is already running - Ctrl+P, 'Script: Stop' first", ok=False)
            return
        self._user_script_worker(Path(path))

    def stop_script(self) -> None:
        runner = self.script_runner
        if runner is not None:
            runner.stop()
            self._write_status("Stopping script...")

    def show_scripts_help(self) -> None:
        self._write_status(
            f"Scripts folder: {self.scripts_dir}\n"
            "    *.txt   - one utterance per line ('#' = comment)\n"
            "    *.jsonl - one JSON row per line, same format as skills' golden utterances:\n"
            '              {"utterance": "...", "skill_id": "...", "intent_label": "..."}\n'
            "              skill_id/intent_label are optional - without them a step is just sent.\n"
            '              {"golden": "<skill_id>"} includes that skill\'s golden utterances.'
        )

    def _load_golden_steps(self, skill_id: str) -> list:
        """Worker-thread only (may hit the network)."""
        result = load_golden(skill_id, self.bus.lang, golden_dirs=self.golden_dirs)
        self.golden_counts[skill_id] = len(result.steps)
        if result.steps:
            self.call_from_thread(
                self._write_status,
                f"{short_skill_name(skill_id)}: {len(result.steps)} golden utterance(s) from {result.source}")
        return result.steps

    @work(thread=True, exclusive=True, group="script")
    def _skill_tests_worker(self, skill_ids, title) -> None:
        many = len(skill_ids) > 1
        self.call_from_thread(self._write_status, f"{title}: looking up golden utterances ({self.bus.lang})...")
        steps = []
        for skill_id in skill_ids:
            found = self._load_golden_steps(skill_id)
            steps.extend(found)
            if not found and not many:
                self.call_from_thread(
                    self._write_status,
                    f"{skill_id}: nothing to test for {self.bus.lang} - no golden utterances "
                    f"(local --golden-dir, the skill's GitHub repo, the cache) and no skill.json examples", ok=False)
        if not steps:
            if many:
                self.call_from_thread(self._write_status, f"{title}: no golden utterances found for any installed skill", ok=False)
            return
        self._run_steps(title, steps)

    @work(thread=True, exclusive=True, group="script")
    def _user_script_worker(self, path: Path) -> None:
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as e:
            self.call_from_thread(self._write_status, f"Could not read {path}: {e}", ok=False)
            return
        items = parse_script(text, lang=self.bus.lang)
        steps = expand_includes(items, self._load_golden_steps)
        if not steps:
            self.call_from_thread(self._write_status, f"Script {path.name}: no steps for {self.bus.lang}", ok=False)
            return
        self._run_steps(f"Script: {path.stem}", steps)

    def _run_steps(self, title: str, steps: list, then=None) -> None:
        """Worker thread: builds and runs a ScriptRunner, with every UI
        touch marshalled through call_from_thread()."""
        from ovos_tui_client import partial as partial_run
        from ovos_tui_client.diagnose import diagnose, local_context, padatious_conf, remote_context
        installed = dict(self.installed_skills or {})
        ctx = local_context(installed, self.log_dir) if self.is_local else remote_context(installed)

        # a run of these steps cut short before (TUI closed, device restarted):
        # go on from where it stopped?
        fp = partial_run.fingerprint(title, steps)
        resume = None
        found = partial_run.find(self.results_dir, fp)
        if found:
            when = str(found.get("updated_at") or "")[:16].replace("T", " ")
            choice = self._ask_in_worker(
                f"# {title}\n\nThis run was cut short at step **{found['done']}/{found['total']}** "
                f"(saved {when} UTC). Go on from where it stopped, or start over?",
                [("resume", f"Resume from step {found['done'] + 1}"), ("over", "Start over")])
            if choice is None:
                self.call_from_thread(self._write_status, "Not started.")
                return
            if choice == "resume":
                resume = partial_run.load(found["path"], title, steps)
                if resume is None:
                    self.call_from_thread(self._write_status, "The saved part doesn't fit these steps any "
                                          "more (they changed), so the run starts over.", ok=False)
        manifest = self._partial_manifest()

        def _step_done(i, n, step, result, obs):
            self.call_from_thread(self._script_step_done, i, n, step, result)
            so_far = runner.summary
            # autosave: every SAVE_EVERY steps, and at once on a warning
            if so_far is not None and (len(so_far.results) % partial_run.SAVE_EVERY == 0 or result.notes):
                partial_run.save(so_far, manifest, self.results_dir, fp)

        runner = ScriptRunner(
            steps, title,
            send=lambda i, n, step: self.call_from_thread(self._script_send, i, n, step),
            on_step_done=_step_done,
            known_skills=lambda: list(self.installed_skills),
            stop_session=self.bus.stop_session,
            stop_all=getattr(self.bus, "stop_all", None),
            on_busy=lambda i, n, step, wait: self.call_from_thread(
                self._write_status,
                f"[{i}/{n}] no response yet: waiting up to {wait / 60:.0f} min for OVOS to finish it before "
                "the next step (OVOS handles one sentence at a time). 'Script: Stop running script' ends the run."),
            answer=lambda session, text, lang: self.bus.send_utterance(text, lang=lang, session_id=session),
            # #48: why a step failed, asked before the next step starts
            diagnose=lambda step, result, obs, since: diagnose(
                step, result, obs, self.bus.request, ctx, since).as_dict(),
            # #49: padatious' score for a padatious match, for comparing installs
            match_conf=lambda step, obs: padatious_conf(step, obs, self.bus.request),
            # #74: a skill that keeps talking after stop - said once
            on_stuck=lambda i, n, step, skill: self.call_from_thread(
                self._write_status,
                f"[{i}/{n}] {skill} is still speaking after stop. Steps run while it talks are marked "
                "'possibly affected'; 'Script: Stop running script' ends the run, and stopping "
                f"{skill} (say 'stop', or restart ovos-audio) frees the audio.", ok=False),
        )
        self.script_runner = runner
        self.call_from_thread(self._script_started, title, len(steps))
        if resume is not None:
            self.call_from_thread(self._write_status, f"Resuming: {len(resume.results)}/{len(steps)} steps "
                                  f"from the saved run, going on from step {len(resume.results) + 1}.")
        try:
            summary = runner.run(resume=resume)
        finally:
            self.script_runner = None
        if len(summary.results) < summary.total:
            if partial_run.save(summary, manifest, self.results_dir, fp):
                self.call_from_thread(self._write_status, f"Saved the run so far ({len(summary.results)}/"
                                      f"{summary.total}) - start the same run again to go on from step "
                                      f"{len(summary.results) + 1}.")
        else:
            partial_run.remove(self.results_dir, fp)
        self.call_from_thread(self._script_finished, summary)
        if then is not None:   # still in the worker thread
            then(summary)

    def _ask_in_worker(self, markdown: str, choices):
        """From a worker thread: show a choice and wait for it. The chosen
        id, or None on Esc."""
        import threading
        answered, box = threading.Event(), {}

        def _push():
            def _done(choice):
                box["choice"] = choice
                answered.set()
            self.push_screen(ChoiceAboutScreen(markdown, choices), _done)
        self.call_from_thread(_push)
        answered.wait()
        return box.get("choice")

    def _partial_manifest(self) -> dict:
        """What a saved partial run was tested against; never fails."""
        try:
            res = self.channel_result or {}
            return build_manifest(self.host, self.bus.lang, [], installed_skills=dict(self.installed_skills or {}),
                                  channel_result=(res.get("channel"), res.get("source"), res.get("note")),
                                  tool_version=_ovos_tui_version())
        except Exception:  # noqa: BLE001
            return {}

    def _set_script_ui(self, running: bool, progress: str = "") -> None:
        try:
            conversation = self.query_one("#conversation", RichLog)
            utterance_input = self.query_one("#utterance-input", Input)
        except NoMatches:
            return
        conversation.set_class(running, "script-running")
        conversation.border_title = f"▶ {progress}" if running else None
        utterance_input.set_class(running, "script-running")
        utterance_input.disabled = running
        utterance_input.placeholder = (
            "Script running - Ctrl+P → 'Script: Stop' to abort" if running
            else "Type what you'd say to OVOS..."
        )
        self._own_progress = progress if running else ""
        self._refresh_sub_title()
        if not running:
            utterance_input.focus()

    def _script_started(self, title: str, n: int) -> None:
        self._set_script_ui(True, f"{title}  0/{n}")
        self.bus.emit_tui_event("script.started", {"title": title, "n": n, "lang": self.bus.lang})
        self._write_conversation(
            f"[bold yellow]━━ ▶ {escape(title)} - {n} utterance(s), lang {escape(self.bus.lang)} ━━[/]")
        self._write_status("Utterances go to your real OVOS - timers, alarms, media etc. really happen. "
                           "Each step runs in its own session, so leftover conversation state can't interfere.")

    def _script_send(self, i: int, n: int, step) -> None:
        runner = self.script_runner
        title = runner.title if runner else "Script"
        self._set_script_ui(True, f"{title}  {i}/{n}")
        self._write_conversation(
            f"[bold yellow]\\[{i}/{n}][/] [green]You: {escape(step.utterance)}[/green]")
        # Own session per step (see bus.send_utterance) so steps can't
        # leak conversational state into each other or get captured by
        # something left waiting in the default session.
        self.bus.send_utterance(step.utterance, session_id=runner.session_id if runner else None,
                                script={"title": title, "i": i, "n": n})

    @staticmethod
    def _result_markup(status, detail) -> str:
        detail = escape(str(detail or ""))
        if status == PASS:
            return f"[green]    ✓ {detail}[/green]"
        if status == FAIL:
            return f"[red]    ✗ {detail}[/red]"
        if status == TIMEOUT:
            return "[yellow]    ⏱ no response within the time limit[/yellow]"
        return f"[dim]    → {detail}[/dim]"

    def _script_step_done(self, i: int, n: int, step, result) -> None:
        self._write_conversation(self._result_markup(result.status, result.detail))
        for line in (getattr(result, "diagnosis", None) or {}).get("lines") or []:
            self._write_conversation(f"[dim]      ↳ {escape(str(line))}[/dim]")
        for note in getattr(result, "notes", None) or []:
            self._write_conversation(f"[yellow]      ⚠ {escape(str(note))}[/yellow]")
        runner = self.script_runner
        self.bus.emit_tui_event("script.step", {
            "title": runner.title if runner else "Script", "i": i, "n": n,
            "utterance": step.utterance, "status": result.status, "detail": result.detail,
        })

    def _script_finished(self, summary) -> None:
        self._set_script_ui(False)
        # Stop anything the steps left running in their own sessions
        # (see RunSummary.session_ids) - after a normal finish AND after
        # 'Script: Stop'.
        for session_id in summary.session_ids:
            self.bus.stop_session(session_id)
        if summary.session_ids:
            self._write_status(f"Sent stop to the {len(summary.session_ids)} test session(s) - nothing the script started keeps running.")
        if getattr(summary, "halted_by", None):
            self._write_status(f"The run stopped at step {len(summary.results)}/{summary.total}: {summary.halted_by} "
                               "kept talking after a stop to its session and a stop for everything, so what came "
                               "after couldn't be trusted. If it still talks, restart ovos-core "
                               "(Ctrl+P → 'Service: Restart ovos-core').", ok=False)
        failed, timeouts = summary.count(FAIL), summary.count(TIMEOUT)
        parts = summary_parts(summary)
        state = "stopped" if summary.cancelled else "finished"
        if summary.results:
            self.last_summary = summary
        colour = "green" if not (failed or timeouts or summary.cancelled) else ("red" if failed or timeouts else "yellow")
        self._write_conversation(
            f"[bold {colour}]━━ ■ {escape(summary.title)} {state}: {escape(' · '.join(parts))} ━━[/]")
        for i, step, result in summary.failures:
            mark = "✗" if result.status == FAIL else "⏱"
            self._write_conversation(
                f"[{colour}]    {mark} \\[{i}] \"{escape(step.utterance)}\" → {escape(result.detail)}[/{colour}]")
        self.bus.emit_tui_event("script.finished", {
            "title": summary.title, "state": state, "summary": " · ".join(parts), "colour": colour,
            "failures": [[i, step.utterance, result.status, result.detail] for i, step, result in summary.failures],
        })
        if summary.results:
            self._write_status("Ctrl+P → 'Test: Save result' saves this run: a readable .md and a report to share.")

    # ----------------------------------------------------------------
    # Release channel and shareable reports (#51, interactive side)
    # ----------------------------------------------------------------

    @work(thread=True, group="channel")
    def _channel_worker(self, then=None, announce: bool = False) -> None:
        """channel.detect() needs the network (the constraints files are
        fetched live), so never on the UI thread. announce: write the
        'OVOS: testing · ovos-core ...' line (at startup)."""
        result = None
        stack = {}
        if self.is_local:
            try:
                stack = local_stack()
                result = channel_check(stack)
            except Exception:  # noqa: BLE001 - informational only
                result = None

        def _done():
            self.channel_result = result
            self._channel_checked = True
            self._channel_short, line = channel_summary(result, stack, remote=not self.is_local)
            # #64: the install's health on that channel goes on the same line,
            # so startup says it once, before 'OK ready.'
            line = self._with_install_health(result, h, line)
            if announce:
                self._write_status(line)
                self._channel_startup_step_done()
            self._refresh_sub_title()
            if then is not None:
                then()
        # how clean the install is on that channel (pip check: seconds), worked
        # out before the line so it is one line; CHANNEL_STARTUP_WAIT allows for it
        h = self._install_health(result)
        self.call_from_thread(_done)

    def _install_health(self, result):
        """Install health on the detected channel (#64): packages behind the
        channel, pre-releases nothing asks for, pip check. No pip resolve,
        so seconds, not minutes. Runs in a worker thread; None if unknown."""
        res = result or {}
        ch = res.get("channel") or res.get("declared")
        text = (res.get("constraints") or {}).get(ch) if ch else None
        if not (self.is_local and ch and text):
            return None
        try:
            from ovos_tui_client.setchannel import Pip, health, installed_dists
            return health(text, installed_dists(), Pip().check())
        except Exception:  # noqa: BLE001 - informational only
            return None

    def _with_install_health(self, result, h, line: str) -> str:
        """Keeps the health on the result, adds ' · 3 conflicts' etc to the
        header, and returns the channel line with it."""
        if h is None or result is None:
            return line
        from ovos_tui_client.setchannel import health_counts
        ch = result.get("channel") or result.get("declared")
        result["health"] = h
        counts = health_counts(h)
        if not counts:
            return line
        self._channel_short = self._channel_short.split(" · ")[0] + "".join(f" · {c}" for c in counts)
        return (f"{line.rstrip('.')}, but not quite clean: {', '.join(counts)}. Ctrl+P → 'OVOS: Release "
                f"channel' shows what, and 'Set channel: {ch}…' fixes what it can.")

    def _channel_startup_step_done(self) -> None:
        """The channel's part of startup is over: its line is written, or
        CHANNEL_STARTUP_WAIT passed (then the line comes when it's ready)."""
        if not self._channel_step_done:
            self._channel_step_done = True
            self._finish_startup()

    def show_channel(self) -> None:
        """'OVOS: Release channel': what this install runs, and how to change."""
        def _show():
            stack = local_stack() if self.is_local else {}
            md = channel_markdown(self.channel_result or {}, stack, remote=not self.is_local)
            if not self.is_local:  # setting the channel needs this machine's venv
                self.push_screen(TextAboutScreen(md))
                return
            # the window offers the action too, not only the palette (#65):
            # the channel this install runs first
            res = self.channel_result or {}
            current = res.get("channel") or res.get("declared")
            order = sorted(("testing", "alpha", "stable"), key=lambda c: c != current)
            choices = [(ch, f"Set channel: {ch}…") for ch in order]
            self.push_screen(ChoiceAboutScreen(md, choices),
                             lambda ch: ch and self.set_channel(ch))
        self._write_status("Checking the release channel against today's constraints…")
        self._channel_worker(then=_show)

    # 'Test: Profile report' (#62)
    def profile_report(self, routes: bool) -> None:
        res = self.channel_result or {}
        channel = res.get("channel") or res.get("declared")
        if channel not in ("stable", "testing", "alpha"):
            self._write_status("A profile report is per release channel, and this install's channel isn't "
                               "known yet (Ctrl+P → 'OVOS: Release channel').", ok=False)
            return
        self._write_status(f"Profile report for {channel}" + (" with routes: every loaded skill's golden "
                           "utterances run first, which takes a while…" if routes else "…"))
        self._profile_report_worker(channel, routes)

    @work(thread=True, exclusive=True, group="profile-report")
    def _profile_report_worker(self, channel: str, routes: bool) -> None:
        from ovos_tui_client import profile_report as pr
        from ovos_tui_client.channel import CONSTRAINTS_URL
        from ovos_tui_client.diagnose import local_context
        from ovos_tui_client.headless import _log_lines, fallback_taken, profile_inputs, resolve_steps, routing_from
        installed = dict(self.installed_skills or {})
        ctx = local_context(installed, self.log_dir)
        default, extra, custom, sources = profile_inputs(
            self.profile, log=lambda line: self.call_from_thread(self._write_status, line, ok=False))
        profiles = pr.profile_members(default, extra, custom, ctx.pipeline)

        def _finish(routing=None, talking=(), last_resort=()):
            manifest = build_manifest(self.host, self.bus.lang, [], installed_skills=installed,
                                      channel=channel, tool_version=_ovos_tui_version())
            report = pr.build_report(
                channel, profiles, loaded=installed, pipeline=ctx.pipeline,
                left_out=pr.left_out_stages(_log_lines(self.log_dir)), routing=routing, keeps_talking=talking,
                last_resort=last_resort,
                constraints_url=CONSTRAINTS_URL.format(channel=channel), sources=sources, manifest=manifest,
                tool=f"ovos-tui-client {_ovos_tui_version()}")
            md = pr.report_markdown(report)
            base = Path(self.results_dir) / f"{time.strftime('%Y-%m-%d_%H%M%S')}_profile-report_{channel}"
            try:
                Path(self.results_dir).mkdir(parents=True, exist_ok=True)
                base.with_suffix(".md").write_text(md, encoding="utf-8")
                Path(str(base) + ".profile-report.json").write_text(
                    json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                saved = f"Saved {base}.md and {base.name}.profile-report.json."
            except OSError as e:
                saved = f"Could not save it in {self.results_dir}: {e}"
            def _show():
                # the screen is made on the UI thread: on Python 3.9 its
                # asyncio parts need that thread's event loop
                self._write_status(f"Profile report ready. {saved}")
                self.push_screen(TextAboutScreen(md))
            self.call_from_thread(_show)

        if not routes:
            _finish()
            return
        skills = [rid for p in profiles for rid, kind, _ in p["members"]
                  if kind == "skill" and installed.get(rid) is not False and rid in installed]
        steps = []
        for skill_id in skills:
            _, s, _ = resolve_steps(skill_id, installed, pr.LEVEL3_LANG, self.golden_dirs, log=lambda *a: None)
            steps += [x for x in s if x.has_expectation]
        if not steps:
            self.call_from_thread(self._write_status, "No golden utterances found for the profiles' skills - "
                                  "level 3 not measured.", ok=False)
            _finish()
            return
        def _routes_done(summary):
            routing, talking = routing_from(summary)
            last_resort = pr.last_resort_fallbacks(pr.fallback_skills(_log_lines(self.log_dir)),
                                                   fallback_taken(summary))
            _finish(routing, talking, last_resort)
        self._run_steps("Profile report: routes", steps, then=_routes_done)

    # 'Test: Compare results' (#49): pick A, pick B, compare, classes, save
    def compare_results(self) -> None:
        from ovos_tui_client import compare as cmp
        from ovos_tui_client.compare_screen import ComparisonScreen, ResultPickerScreen, saved_results
        files = saved_results(self.results_dir)
        if len(files) < 2:
            self._write_status(f"Comparing needs two saved results ('Test: Save result…') in {self.results_dir}; "
                               f"there {'is' if len(files) == 1 else 'are'} {len(files)}. A result from another "
                               "machine: copy its .report.json there.", ok=False)
            return

        def _saved(choice, c):
            if choice != "save":
                return
            md, js = cmp.save_comparison(c, self.results_dir)
            s = c["summary"]
            self._write_status(f"Comparison saved: {md} and {js.name} - {s['fix']} fix, "
                               f"{s['regression']} regression, {s['unclear']} unclear.")

        def _picked_b(b_path, a_path):
            if b_path is None:
                return
            try:
                c = cmp.compare(cmp.load_report(a_path), cmp.load_report(b_path), str(a_path), str(b_path))
            except cmp.NotAReport as e:
                self._write_status(f"Can't compare: {e}", ok=False)
                return
            self.push_screen(ComparisonScreen(c), lambda choice: _saved(choice, c))

        def _picked_a(a_path):
            if a_path is None:
                return
            rest = [p for p in files if p != a_path]
            self.push_screen(ResultPickerScreen("Compare with B (e.g. alpha)", rest, self.results_dir),
                             lambda b: _picked_b(b, a_path))
        self.push_screen(ResultPickerScreen("Compare: pick A (e.g. testing)", files, self.results_dir), _picked_a)

    # --set-channel from the palette (#65): dry run, confirm, apply, restart
    def set_channel(self, channel: str) -> None:
        """'OVOS: Set channel: <channel>…' (= --set-channel): a dry run first."""
        if not self.is_local:
            self._write_status("Setting the channel changes this machine's Python environment, and OVOS "
                               "is on another machine: run ovos-tui there.", ok=False)
            return
        self._write_status(f"Dry run of set channel {channel}: what would change "
                           "(pip resolves every package, so this takes a few minutes)…")
        self._set_channel_worker(channel, True)

    @work(thread=True, exclusive=True, group="set-channel")
    def _set_channel_worker(self, channel: str, dry_run: bool) -> None:
        from ovos_tui_client.setchannel import run as set_channel_run
        try:
            res = set_channel_run(channel, dry_run=dry_run,
                                  out=lambda line: self.call_from_thread(self._write_status, line))
        except Exception as e:  # noqa: BLE001 - shown, never a crash
            res = {"channel": channel, "dry_run": dry_run, "error": f"{e.__class__.__name__}: {e}"}
        # systemctl is a blocking call: found here, off the main thread
        res["_units"] = ([u for u, _active in discover_services_with_state()]
                         if not dry_run and res.get("changed") else [])
        self.call_from_thread(self._set_channel_done, res)

    @work(thread=True, exclusive=True, group="set-channel")
    def _restart_units_worker(self, units) -> None:
        for unit in units:
            ok, msg = restart_service(unit)
            self.call_from_thread(self._write_status, msg, ok=ok)

    def _set_channel_done(self, res: dict) -> None:
        from ovos_tui_client.setchannel import render
        md = render(res)
        ch = res.get("channel")
        if res.get("error"):
            self._write_status(f"Could not set channel {ch}: {res['error']}", ok=False)
            self.push_screen(TextAboutScreen(md))
            return
        if res.get("dry_run"):
            if not (res.get("changed") or res.get("prereleases_moved")):
                self._write_status(f"This install already follows {ch} as far as it can.")
                self.push_screen(TextAboutScreen(md))
                return

            def _decided(choice):
                if choice == "apply":
                    self._write_status(f"Making this install {ch}…")
                    self._set_channel_worker(ch, False)
            self.push_screen(ChoiceAboutScreen(md, [("apply", f"Set channel: {ch}")]), _decided)
            return
        self._write_status(f"This install now follows {ch}: {len(res.get('changed') or {})} packages changed.")
        units = res.get("_units") or []
        if not units:
            if res.get("changed"):
                md += ("\nRestart OVOS yourself, e.g. `sudo systemctl restart 'ovos*'` for system "
                       "services or `systemctl --user restart 'ovos*'`.\n")
            self.push_screen(TextAboutScreen(md))
            return

        def _restart(choice):
            if choice == "restart":
                self._write_status("Restarting OVOS (this bus connection drops and comes back)…")
                self._restart_units_worker(units)
        self.push_screen(ChoiceAboutScreen(md, [("restart", "Restart OVOS services")]), _restart)

    def create_report(self) -> None:
        """'Test: Save result…': asks for the channel, a note and replies
        on/off, then saves the run as .md + .report.json (results.py)."""
        summary = self.last_summary
        if summary is None:
            return

        def _open():
            result = self.channel_result if self.is_local else None
            self.push_screen(ReportScreen(summary.title, result, len(summary.results)),
                             partial(self._write_report, summary, result))
        if self._channel_checked:
            _open()
        else:
            self._write_status("Checking the release channel…")
            self._channel_worker(then=_open)

    def _write_report(self, summary, result, values) -> None:
        if not values:
            return
        chosen = values["channel"]
        if chosen and chosen == (result or {}).get("channel"):
            channel_result = (chosen, result.get("source"), None)
        elif chosen:
            channel_result = (chosen, "chosen by the tester", None)
        else:
            channel_result = (None, None, "not known to the tester")
        tested = sorted({step.skill_id for _, step, _ in summary.results if step.skill_id})
        manifest = build_manifest(self.host, self.bus.lang, tested,
                                  installed_skills=dict(self.installed_skills),
                                  mycroft_conf_override=self.mycroft_conf_override,
                                  tool_version=_ovos_tui_version(), channel_result=channel_result)
        report = build_report(summary, manifest, include_replies=values["replies"], notes=values["notes"])
        text = report_json(report)
        meta, versions = markdown_meta(manifest)
        try:
            md, path = save_result(summary, meta, versions, self.results_dir, report_text=text)
        except OSError as e:
            self._write_status(f"Could not save the result: {e}", ok=False)
            return
        self._write_status(f"Saved {md} (readable) and {path.name} (the report to share)")
        self.last_report = {"title": summary.title, "text": text, "path": path}
        if values.get("action") == "show":
            self.show_last_report()
        elif values.get("action") == "share":
            self.share_last_report()
        else:
            try:
                self.copy_to_clipboard(text)
                self._write_status("The report is copied to the clipboard, if your terminal allows it. If "
                                   "nothing arrives there (GNOME Terminal, over ssh): Ctrl+P → 'Test: Share last "
                                   "result' gives a link to open it in your own browser.")
            except Exception:  # noqa: BLE001 - clipboard is a convenience
                pass
        if values["replies"]:
            self._write_status("It includes OVOS's replies: keep it to yourself, a store will refuse it.", ok=False)
        if not chosen:
            self._write_status("The channel is 'unknown': a store may work it out from the versions, "
                               "or refuse the report. Ctrl+P → 'OVOS: Release channel'.")
        from ovos_tui_client.headless import load_config
        template = load_config().get("submit_url")
        if template:
            link = submit_url(template, report)
            self._write_status(f"Submit it here: {link}" if link else
                               "The report is too long for a link: paste it on the store's page instead.")

    def show_last_report(self) -> None:
        """'Test: Show last result': the report as text, from its file when
        it is still there (so it is exactly what was saved)."""
        report = self.last_report
        if report is None:
            return
        text = report["text"]
        try:
            text = Path(report["path"]).read_text(encoding="utf-8")
        except (OSError, TypeError):
            pass
        self.push_screen(ReportViewScreen(report["title"], text, report["path"]),
                         callback=lambda result: self.share_last_report() if result == "share" else None)

    def share_last_report(self) -> None:
        """'Test: Share last result': a short link to the report served from
        this device, and an scp command - for terminals that don't pass Copy
        on to the clipboard (GNOME Terminal, over ssh). Asks once for a
        store's report link, so the page can open the store with it."""
        from ovos_tui_client.headless import load_config, save_config
        if self.last_report is None:
            return
        config = load_config()
        if not config.get("submit_url"):
            def _answered(value):
                if value:
                    save_config({"submit_url": value})
                self._share_report(value or None)
            self.push_screen(SubmitUrlScreen(), callback=_answered)
            return
        self._share_report(config.get("submit_url"))

    def set_submit_url(self) -> None:
        """'Settings: Skill store report link': set or change the store link
        the share page uses (kept as submit_url in the config file)."""
        from ovos_tui_client.headless import CONFIG_FILE, load_config, save_config

        def _answered(value):
            if value is None:
                return
            save_config({"submit_url": value})
            self._write_status(f"Skill store report link saved in {CONFIG_FILE}" if value else
                               "Skill store report link removed.")
        self.push_screen(SubmitUrlScreen(current=load_config().get("submit_url") or "", setting=True),
                         callback=_answered)

    def _share_report(self, template) -> None:
        from ovos_tui_client.headless import share_report
        from ovos_tui_client.share import scp_hint
        report = self.last_report
        text = report["text"]
        try:
            text = Path(report["path"]).read_text(encoding="utf-8")
        except (OSError, TypeError):
            pass
        link = None
        if template:
            try:
                link = submit_url(template, json.loads(text))
            except ValueError:
                link = None
        from ovos_tui_client.share import SHARE_TTL, ReportShare
        share = ReportShare(text, title=report["title"], store_link=link)
        try:
            url = share.start()
        except OSError as e:
            self._write_status(f"Could not serve the report on a link ({e}). "
                               f"Fetch the file with: {scp_hint(report['path'])}", ok=False)
            return
        scp = scp_hint(report["path"]) if report.get("path") else ""

        def _closed(result):
            share.stop()
            if result == "outside":
                self._share_outside(text, report, link)
            else:
                self._write_status("Stopped sharing the report.")
        self.push_screen(ShareScreen(report["title"], url, scp, bool(link), int(SHARE_TTL // 60)),
                         callback=_closed)

    def _share_outside(self, text, report, link) -> None:
        """The same, printed outside the TUI, where the terminal's own link
        handling and selection work whatever the terminal."""
        from ovos_tui_client.headless import share_report
        from ovos_tui_client.share import scp_hint
        try:
            with self.suspend():
                print(f"\nReport: {report['title']}")
                share_report(text, report["title"], report["path"], link, print, wait=input)
        except Exception:  # noqa: BLE001 - e.g. no suspend in the browser (--web)
            self._write_status(f"Fetch the report with: {scp_hint(report['path'])}")


    # ----------------------------------------------------------------
    # Clear panes (#13)
    # ----------------------------------------------------------------

    def clear_panes(self, *panes) -> None:
        """Clears the given panes. Logs clears the RichLog AND the
        log_buffer it's re-rendered from - otherwise the old lines would
        come back on the next filter change. Input history is untouched."""
        for pane in panes:
            try:
                if pane == "logs":
                    self.log_buffer.clear()
                    self.query_one("#logs-view", RichLog).clear()
                elif pane == "conversation":
                    self.query_one("#conversation", RichLog).clear()
                elif pane == "activity":
                    self.query_one("#activity", RichLog).clear()
            except NoMatches:
                pass

    # Copy / save a pane: the TUI takes the mouse, so a terminal can't
    # select its text (unless Shift is held), and what scrolled past is out
    # of reach anyway. Asked for in the OVOS Matrix room.
    PANES = {"logs": ("#logs-view", "Logs"), "conversation": ("#conversation", "Conversation"),
             "activity": ("#activity", "Activity")}

    def pane_text(self, pane: str) -> str:
        """What the pane shows, as plain text: the log view as filtered
        (each line has OVOS's time), the conversation and activity with
        the time each entry was written."""
        try:
            view = self.query_one(self.PANES[pane][0], RichLog)
        except (NoMatches, KeyError):
            return ""
        if isinstance(view, TimedLog):
            return view.timed_text()  # with the time of each entry
        return "\n".join(strip.text.rstrip() for strip in view.lines).strip("\n")

    def copy_pane(self, pane: str) -> None:
        name = self.PANES[pane][1]
        text = self.pane_text(pane)
        if not text:
            self._write_status(f"The {name} pane is empty: nothing to copy.")
            return
        try:
            self.copy_to_clipboard(text)
        except Exception:  # noqa: BLE001 - the clipboard is a convenience
            pass
        self._write_status(f"Copied the {name} pane ({len(text.splitlines())} lines) to the clipboard, if your "
                           f"terminal allows it. If nothing arrives (GNOME Terminal, over ssh): Ctrl+P → "
                           f"'Save: {name} to file'.")

    def save_pane(self, pane: str) -> None:
        name = self.PANES[pane][1]
        text = self.pane_text(pane)
        if not text:
            self._write_status(f"The {name} pane is empty: nothing to save.")
            return
        path = Path(self.results_dir) / f"{time.strftime('%Y-%m-%d_%H%M%S')}_{pane}.txt"
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text + "\n", encoding="utf-8")
        except OSError as e:
            self._write_status(f"Could not save the {name} pane: {e}", ok=False)
            return
        self._write_status(f"Saved the {name} pane ({len(text.splitlines())} lines) to {path}")

    # ----------------------------------------------------------------
    # About windows (#29, #15)
    # ----------------------------------------------------------------

    def show_tui_about(self) -> None:
        markdown = tui_about_markdown(
            _ovos_tui_version(), self.host, self.port, self.bus.lang, self.log_dir,
            [src.name for src in self.log_sources], self.scripts_dir, GOLDEN_CACHE_DIR,
            self.golden_dirs, len(self.installed_skills))
        self.push_screen(TextAboutScreen(markdown))

    def show_installed_skills(self) -> None:
        """One window for all skills: checkbox = active (Space toggles),
        Enter = that skill's About."""
        def version_of(skill_id):
            dist = find_skill_distribution(skill_id)
            return dist[1] if dist else None

        def _closed(skill_id):
            if skill_id:
                self.show_skill_about(skill_id, back_to_skills=True)

        self.push_screen(SkillsScreen(self.installed_skills, display_skill_name, version_of,
                                      self.set_skill_active), _closed)

    def show_skill_about(self, skill_id: str, back_to_skills: bool = False) -> None:
        lang = self.bus.lang
        info = {"json": find_skill_json(skill_id, lang), "dist": find_skill_distribution(skill_id),
                "repo": None}

        def render(golden, source):
            return skill_about_markdown(skill_id, display_skill_name(skill_id), info["json"],
                                        self.installed_skills.get(skill_id), info["dist"],
                                        info["repo"], golden, source, lang)

        screen = SkillAboutScreen(
            render, show_test_buttons=self.script_runner is None,
            get_active=lambda: self.installed_skills.get(skill_id),
            on_toggle_active=lambda active: self.set_skill_active(skill_id, active))

        def _closed(action):
            if action == "test_all":
                self.start_skill_tests([skill_id], f"Test: {display_skill_name(skill_id)} - All")
            elif action == "choose":
                self.choose_skill_tests(skill_id)
            elif back_to_skills:
                self.show_installed_skills()

        self.push_screen(screen, _closed)
        self._about_golden_worker(skill_id, screen, info)

    # ----------------------------------------------------------------
    # Activate / deactivate - one path for palette, Skills and About
    # ----------------------------------------------------------------

    SKILL_STATE_CONFIRM_DELAY = 2.0

    def set_skill_active(self, skill_id: str, active: bool) -> None:
        """Sends skillmanager.activate/deactivate (verified live on
        ovos-core 2.1.1), updates the local state straight away so the
        UI reflects it, then re-reads OVOS's own skill list after a
        moment and reports if the change didn't stick."""
        if active:
            self.bus.activate_skill(skill_id)
        else:
            self.bus.deactivate_skill(skill_id)
        self.installed_skills[skill_id] = active
        self._write_status(f"{display_skill_name(skill_id)}: {'activate' if active else 'deactivate'} requested")
        self._refresh_skill_windows()
        self.set_timer(self.SKILL_STATE_CONFIRM_DELAY, partial(self._confirm_skill_state, skill_id, active))

    def _confirm_skill_state(self, skill_id: str, expected: bool) -> None:
        def _on_result(skills):
            # normally the bus thread; call directly if already on the app's
            try:
                self.call_from_thread(self._apply_confirmed_states, skills, skill_id, expected)
            except RuntimeError:
                self._apply_confirmed_states(skills, skill_id, expected)
        self.bus.list_skills(_on_result)

    def _apply_confirmed_states(self, skills, skill_id: str, expected: bool) -> None:
        if skills is None:
            self._write_status(f"{display_skill_name(skill_id)}: couldn't confirm the change (skill list timed out)", ok=False)
            return
        # update in place - the Skills window holds a reference to this dict
        self.installed_skills.clear()
        self.installed_skills.update(skills)
        actual = skills.get(skill_id)
        if actual is expected:
            self._write_status(f"{display_skill_name(skill_id)}: now {'active' if expected else 'inactive'} (confirmed by OVOS)")
        else:
            state = {True: "active", False: "inactive"}.get(actual, "in an unknown state")
            self._write_status(f"{display_skill_name(skill_id)}: OVOS reports it is still {state}", ok=False)
        self._refresh_skill_windows()

    def _refresh_skill_windows(self) -> None:
        for screen in self.screen_stack:
            if isinstance(screen, SkillsScreen):
                screen.refresh_states()
            elif isinstance(screen, SkillAboutScreen):
                screen.refresh_state()

    @work(thread=True, group="about")
    def _about_golden_worker(self, skill_id: str, screen, info) -> None:
        """Repo URL + golden coverage can mean network - done after the
        window is already showing the local skill.json parts."""
        info["repo"] = find_repo_url(skill_id)
        result = load_golden(skill_id, self.bus.lang, golden_dirs=self.golden_dirs)
        self.golden_counts[skill_id] = len(result.steps)

        def _show():
            # the window may already be closed again - nothing to update then
            try:
                screen.show_golden(result.steps, result.source)
            except NoMatches:
                pass
        self.call_from_thread(_show)

    # ----------------------------------------------------------------
    # Save a chosen subset as a script (part of #11)
    # ----------------------------------------------------------------

    def save_last_selection(self, skill_id: str) -> None:
        chosen = self.last_selection.get(skill_id)
        if not chosen:
            return
        base = short_skill_name(skill_id).lower().replace(" ", "-") + "-selection"
        try:
            self.scripts_dir.mkdir(parents=True, exist_ok=True)
            path = self.scripts_dir / f"{base}.jsonl"
            n = 2
            while path.exists():
                path = self.scripts_dir / f"{base}-{n}.jsonl"
                n += 1
            rows = [json.dumps({"skill_id": step.skill_id, "utterance": step.utterance,
                                "lang": step.lang, "intent_label": step.intent_label},
                               ensure_ascii=False) for step in chosen]
            path.write_text("\n".join(rows) + "\n", encoding="utf-8")
        except OSError as e:
            self._write_status(f"Could not save the selection: {e}", ok=False)
            return
        self._write_status(f"Saved {len(chosen)} utterance(s) to {path} - run it any time as 'Script: {path.stem}'")


    def get_system_commands(self, screen: Screen):
        """Surfaces the same actions available via F1/F5-F8 in
        Textual's built-in command palette (Ctrl+P) too, so they're
        discoverable by fuzzy search as well as by key.

        GROUPING BY PREFIX: the palette has no native submenu/nested-
        selection support (confirmed - it's a flat fuzzy-matched list,
        same as every other command-palette implementation), so
        "typing a category, then narrowing" is achieved by giving
        related commands a shared literal prefix. Typing "log"
        clusters every Source/Level/Skill-filter toggle together
        (Source/Level are the static entries below; Skill-filter is
        SkillFilterCommandProvider, registered via COMMANDS); typing
        "service" clusters restart/stop/start (ServiceCommandProvider);
        typing "skill" clusters List/Activate/Deactivate (List is the
        one static entry below; Activate/Deactivate are
        SkillCommandProvider). All three Provider classes filter IN
        PLACE as you type, no popup.

        NO POPUP WINDOWS for any of these: results are written to the
        conversation pane (_write_status(), dim/grey text) instead of
        a modal result screen or Textual's toast notifications - this
        is also why the old standalone Services (F2), Skills-list
        (F3), and Skill-filter (F4) modals are gone entirely, replaced
        by palette entries + conversation-pane output.

        Textual's own default 'Keys' command (titled "Show keys and
        help panel" in the actual palette, not literally "Keys" -
        confirmed directly; a previous version of this filter checked
        for "Keys" and "Screenshot" as exact titles, which never
        actually matched either real title and silently filtered
        nothing at all) is filtered out below - it's the exact same
        show-help-panel action our own 'Help: Toggle panel' entry
        already calls, so keeping both would just be two entries doing
        the same thing under different names.

        Textual's own default 'Save screenshot' command is ALSO
        filtered out here, replaced with our own below - not because
        the feature isn't wanted (it is), but because Textual's own
        version saves to the current working directory by default,
        which real testing confirmed fails with "Failed to save
        screenshot" whenever that directory isn't writable - reliably
        the case inside the companion container specifically (WORKDIR
        /app is root-owned, the container runs as a non-root user).
        Our replacement passes an explicit, always-writable path
        (the user's home directory) instead."""
        for cmd in super().get_system_commands(screen):
            if "help panel" not in cmd.title.lower() and cmd.title != "Save screenshot":
                yield cmd
        yield SystemCommand("Save screenshot", "", self._save_screenshot)
        # #13: clear panes - input history (Up/Down) is deliberately kept
        yield SystemCommand("Clear: Logs", "", partial(self.clear_panes, "logs"))
        yield SystemCommand("Clear: Conversation", "", partial(self.clear_panes, "conversation"))
        yield SystemCommand("Clear: Activity", "", partial(self.clear_panes, "activity"))
        yield SystemCommand("Clear: All (keeps input history)", "", partial(self.clear_panes, "logs", "conversation", "activity"))
        for pane, (_, name) in self.PANES.items():
            yield SystemCommand(f"Copy: {name}", f"Everything the {name} pane shows, to the clipboard",
                                partial(self.copy_pane, pane))
            yield SystemCommand(f"Save: {name} to file", f"Everything the {name} pane shows, to a text file",
                                partial(self.save_pane, pane))
        yield SystemCommand("Settings: Skill store report link", "The link template a skill store gives for test reports - used by 'Share'", self.set_submit_url)
        # #41: pick up skills installed/removed while the TUI is running
        yield SystemCommand("Refresh: Skills and services", "", self.refresh_all)
        if self.last_summary is not None:
            yield SystemCommand(f"Test: Save result… ({self.last_summary.title})", "", self.create_report)
        if self.last_report is not None:
            yield SystemCommand(f"Test: Show last result ({self.last_report['title']})", "", self.show_last_report)
            yield SystemCommand(f"Test: Share last result - link / file ({self.last_report['title']})",
                                "A short link to open it in your own browser, and a command to fetch the file",
                                self.share_last_report)
        if self.is_local:
            # #62: what passes here, per profile, like a skill store reports it
            yield SystemCommand("Test: Profile report",
                                "What passes on this install per profile: installed and loads - takes seconds",
                                partial(self.profile_report, False))
            yield SystemCommand("Test: Profile report with routes (long)",
                                "Also runs every loaded skill's golden utterances (en-US) for level 3",
                                partial(self.profile_report, True))
        # #49: e.g. the same test set on a testing and an alpha install
        yield SystemCommand("Test: Compare results…",
                            "Two saved results step by step: what got fixed, what regressed, and why",
                            self.compare_results)
        channel = (self._channel_short.replace("OVOS: ", "").replace("OVOS ", "")
                   if self._channel_checked else "checking…")
        yield SystemCommand(f"OVOS: Release channel ({channel})", "", self.show_channel)
        if self.is_local:
            # #65: the channel this install says it runs first
            current = (self.channel_result or {}).get("channel") or (self.channel_result or {}).get("declared")
            for ch in sorted(("testing", "alpha", "stable"), key=lambda c: c != current):
                yield SystemCommand(f"OVOS: Set channel: {ch}…",
                                    "Dry run first: what it takes for every package the channel names, then confirm",
                                    partial(self.set_channel, ch))
        yield SystemCommand("Help: Toggle panel", "", self.action_toggle_help_panel)
        yield SystemCommand("Focus: Logs", "", self.action_focus_logs)
        yield SystemCommand("Focus: Conversation", "", self.action_focus_conversation)
        yield SystemCommand("Focus: Activity", "", self.action_focus_activity)
        yield SystemCommand("Focus: Utterance input", "", self.action_focus_input)
        for src in self.log_sources:
            state = "checked" if src.enabled else "unchecked"
            yield SystemCommand(f"Log: Source: {src.name} ({state})", "", partial(self._toggle_source, src.name))
        for level in KNOWN_LOG_LEVELS:
            state = "checked" if self.level_enabled.get(level, True) else "unchecked"
            yield SystemCommand(f"Log: Level: {level} ({state})", "", partial(self._toggle_level, level))
        if self.skill_enabled:
            yield SystemCommand("Log: Select all skills", "", self._select_all_skills)
            yield SystemCommand("Log: Deselect all skills", "", self._deselect_all_skills)

    def _toggle_source(self, name: str) -> None:
        """Flips a source's enabled state and syncs the visible
        checkbox + re-renders - shared by both the palette command
        above and could be reused anywhere else that needs to toggle a
        source programmatically."""
        for src in self.log_sources:
            if src.name == name:
                src.enabled = not src.enabled
        try:
            self.query_one(f"#toggle-source-{name}", Checkbox).value = next(
                s.enabled for s in self.log_sources if s.name == name
            )
        except NoMatches:
            pass
        self._rerender_logs()

    def _toggle_level(self, level: str) -> None:
        self.level_enabled[level] = not self.level_enabled.get(level, True)
        try:
            self.query_one(f"#toggle-level-{level}", Checkbox).value = self.level_enabled[level]
        except NoMatches:
            pass
        self._rerender_logs()

    def _toggle_skill(self, skill_id: str) -> None:
        """The log-DISPLAY skill filter (not skill activate/deactivate
        - see SkillFilterCommandProvider's docstring for that
        distinction), toggled from the palette. No corresponding
        checkbox to sync (unlike _toggle_source/_toggle_level, this
        filter dimension never had inline checkboxes - it was always
        behind F4/a modal before this)."""
        self.skill_enabled[skill_id] = not self.skill_enabled.get(skill_id, False)
        self._rerender_logs()

    def _select_all_skills(self) -> None:
        """Checks every currently-known skill_id, so the log display
        narrows to exactly that set. Note this is a real, distinct
        state from 'nothing checked' (see _deselect_all_skills) even
        though both currently show the same lines: a skill_id
        discovered AFTER this runs would NOT be included (its entry
        gets added unchecked, per _maybe_register_skill()), whereas
        'nothing checked' means unrestricted regardless of what's
        discovered later. Per feedback requesting a quick select-all/
        select-none for the skill filter."""
        for skill_id in self.skill_enabled:
            self.skill_enabled[skill_id] = True
        self._rerender_logs()

    def _deselect_all_skills(self) -> None:
        """Unchecks every known skill_id - returns to the default,
        unrestricted state (see FILTER SEMANTICS in the module
        docstring): nothing checked means nothing in this category is
        restricted, including skills discovered afterward."""
        for skill_id in self.skill_enabled:
            self.skill_enabled[skill_id] = False
        self._rerender_logs()

    def _save_screenshot(self) -> None:
        """Replacement for Textual's own default 'Save screenshot'
        command - see get_system_commands()'s docstring for why this
        exists instead of just using Textual's built-in one directly
        (it defaults to the current working directory, which real
        testing confirmed isn't reliably writable, especially inside
        the companion container). Home directory instead - always
        exists, always writable by the user running this tool, and is
        already where this tool keeps its own state (state.py).

        Scheduled via set_timer(), same as Textual's own version -
        matters because the command palette itself is still visually
        on screen at the exact moment this callback fires, and would
        otherwise end up IN the screenshot rather than showing the app
        underneath it."""
        def _do_save():
            try:
                path = self.deliver_screenshot(path=str(Path.home()))
                self._write_status(f"Screenshot saved to {path}" if path else "Screenshot saved")
            except Exception as e:
                self._write_status(f"Failed to save screenshot: {e}")
        self.set_timer(0.1, _do_save)

    def action_toggle_help_panel(self) -> None:
        """F1 (and 'Help: Toggle panel' in the Command Palette) toggle
        Textual's own built-in HelpPanel - a genuine side panel docked
        to the right, not a modal (much better fit here than a popup).
        Shows a combination of APP_HELP (this
        project's own explanatory markdown, assigned to every
        focusable widget in compose() - see APP_HELP's own comment for
        why per-widget rather than per-app) and a live, always-
        accurate list of every current binding (Textual's own
        KeyPanel widget) - no separate hand-maintained keybinding list
        to go stale.

        There is no single built-in toggle action (only show/hide
        separately), hence this wrapper - checks whether a HelpPanel
        is currently mounted and calls the appropriate one."""
        from textual.widgets import HelpPanel
        if self.query(HelpPanel):
            self.action_hide_help_panel()
        else:
            self.action_show_help_panel()

    def action_focus_logs(self) -> None:
        self.query_one("#logs-view", RichLog).focus()

    def action_focus_conversation(self) -> None:
        self.query_one("#conversation", RichLog).focus()

    def action_focus_activity(self) -> None:
        self.query_one("#activity", RichLog).focus()

    def action_focus_input(self) -> None:
        self.query_one("#utterance-input", Input).focus()

    async def action_quit(self) -> None:
        """Overrides Textual's default just to save filter state and
        input history first (state.py) - so Sources/Levels/Skills
        choices and Up/Down-arrow utterance history both survive to
        the next session. Neither save function ever raises, so this
        can't turn a normal quit into a crash. Also terminates any
        Docker/Podman log-bridge subprocesses (see on_mount()'s
        docstring note on start_container_log_bridges()) - without
        this they'd be orphaned, continuing to run and write to a temp
        directory nobody's reading from anymore."""
        checked_sources = {s.name: s.enabled for s in self.log_sources}
        save_filter_state(checked_sources, dict(self.level_enabled), dict(self.skill_enabled))
        save_input_history(self.utterance_history)
        stop_container_log_bridges(self.log_bridge_handles)
        if self.script_runner is not None:
            self.script_runner.stop()
        await super().action_quit()

    def on_key(self, event) -> None:
        input_widget = self.query_one("#utterance-input", Input)

        # Typing a plain printable character while focus is on a pane
        # that was never meant to receive text (Logs/Conversation/
        # Activity - none of them are Input widgets) almost certainly
        # means the person meant to talk to OVOS and just hadn't
        # clicked into the input box first. Redirect the keystroke
        # there instead of silently doing nothing. Deliberately scoped
        # to those three ids only - checkboxes' own Space-to-toggle
        # handling must NOT be intercepted here.
        focused_id = self.focused.id if self.focused else None
        if focused_id in REDIRECT_TO_INPUT_IDS and event.character and event.character.isprintable():
            input_widget.focus()
            # insert_text_at_cursor(), not a manual `.value +=` - the
            # latter leaves Input's internal selection/cursor state
            # inconsistent. A subtler bug: Input's own
            # _on_focus() has a built-in "select all on focus" default
            # (select_on_focus=True), which fired AFTER this method's
            # own code ran (the Focus message is processed on a later
            # tick, not synchronously within this call) and silently
            # re-selected the just-inserted text - so the VERY NEXT
            # keystroke replaced it instead of appending (standard
            # text-widget behavior: typing over a selection replaces
            # it), and "hi" typed as two redirected keystrokes ended
            # up as just "i". Fixed at the source: the utterance-input
            # is constructed with select_on_focus=False in compose()
            # (makes sense for a chat-style input anyway - you're
            # almost always continuing to type, not overwriting).
            input_widget.insert_text_at_cursor(event.character)
            event.prevent_default()
            event.stop()
            return

        if self.focused is not input_widget:
            return
        if event.key == "up":
            self._navigate_history(-1)
            event.prevent_default()
            event.stop()
        elif event.key == "down":
            self._navigate_history(1)
            event.prevent_default()
            event.stop()

    def _navigate_history(self, direction: int) -> None:
        """Up/down arrow browsing of previously submitted utterances,
        shell-style: past the most recent entry, the input clears back
        to blank rather than stopping at the last item."""
        if not self.utterance_history:
            return
        input_widget = self.query_one("#utterance-input", Input)
        if self.history_index is None:
            self.history_index = len(self.utterance_history)
        new_index = self.history_index + direction
        if new_index < 0:
            new_index = 0
        elif new_index >= len(self.utterance_history):
            self.history_index = None
            input_widget.value = ""
            input_widget.cursor_position = 0
            return
        self.history_index = new_index
        input_widget.value = self.utterance_history[new_index]
        input_widget.cursor_position = len(input_widget.value)


def build_arg_parser():
    parser = argparse.ArgumentParser(description="A split-pane terminal UI for testing OVOS without a mic/speaker")
    parser.add_argument("--host", default="127.0.0.1", help="messagebus host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8181, help="messagebus port (default: 8181)")
    parser.add_argument("--lang", default="en-us", help="BCP-47 language code for typed utterances (default: en-us)")
    parser.add_argument("--log-dir", default=None, help="override log directory auto-detection")
    parser.add_argument("--mycroft-conf", default=None, help="path to a specific mycroft.conf for the pipeline view to read (default: auto-detected - only needed on some Docker/Podman installs, see README)")
    parser.add_argument("--golden-dir", action="append", default=[], metavar="DIR", help="folder holding local skill checkouts (DIR/<skill-repo>/test/end2end/golden_utterances_<lang>.jsonl), searched before GitHub for 'Test:' runs - repeatable")
    parser.add_argument("--scripts-dir", default=None, help="folder with your own test scripts (default: ~/.config/ovos-tui-client/scripts)")
    parser.add_argument("--web", action="store_true", help="serve this tool as a web app instead of running in this terminal - needs 'pip install ovos-tui-client[web]', see README")
    parser.add_argument("--web-host", default=None, help="address the web server BINDS to (default: auto-detected outbound IP). This is also what gets embedded in the served page's own asset/WebSocket URLs UNLESS --web-public-url is set - see that flag if this server can't bind its own externally-reachable address (e.g. behind Docker port-publishing/NAT), see README")
    parser.add_argument("--web-public-url", default=None, help="the URL a browser should actually use to reach this server, if different from --web-host (e.g. 'http://203.0.113.5:8000' when this container can only bind 0.0.0.0 or its own internal address, not the host's real one) - only affects the URLs embedded in the served page, never the bind address, see README")
    parser.add_argument("--web-port", type=int, default=8000, help="port for the web server (default: 8000) - see --web")

    headless = parser.add_argument_group(
        "headless test runs (no UI)",
        "Run tests from the command line, e.g. from cron or CI, and write a report. See docs/headless.md.")
    headless.add_argument("--run", metavar="TARGET", default=None,
                          help="run tests without the UI and exit: 'all' (every installed skill), a skill_id, "
                               "or a .jsonl/.txt script file. Exit code 0 = all passed, 1 = failures, 2 = could not run")
    headless.add_argument("--output", metavar="DIR", default=None,
                          help="where the .md and .report.json go (default: ~/.local/share/ovos-tui-client/results)")
    headless.add_argument("--report", metavar="FILE", default=None,
                          help="also put a copy of the report (ovos-test-report/1) in FILE, or '-' to print it for copy-paste")
    headless.add_argument("--report-replies", action="store_true",
                          help="include OVOS's replies in the report (off by default: replies can contain personal data)")
    headless.add_argument("--channel", default=None,
                          help="the OVOS release channel this install runs (default: read from ovos-installer's state file)")
    headless.add_argument("--notes", default=None,
                          help="free text for the report, e.g. what the skill needs ('API key set', 'Mark II')")
    headless.add_argument("--submit-url", metavar="TEMPLATE", default=None,
                          help="a skill store's report link template, with {report_fragment} (or {report}), {skill_id}, "
                               "{channel}, {title}: ovos-tui fills it in so the store's page opens with the report - it "
                               "never submits anything. Asked once when not set; kept as 'submit_url' in "
                               "~/.config/ovos-tui-client/config.json")
    headless.add_argument("--share", action="store_true",
                          help="serve the report on a short temporary link (from this device, for 15 min) even when "
                               "not run from a terminal; from a terminal this happens by itself")
    headless.add_argument("--no-share", action="store_true",
                          help="don't serve the report on a link, only save it")

    prof = parser.add_argument_group(
        "profile report",
        "What passes on this install, per profile: the OVOS installer's default and extra skills, "
        "and a requirements file of your own. Same format and rules as a skill store's profile report "
        "(ovos-profile-report/1). Run it on the device itself.")
    prof.add_argument("--profile-report", action="store_true",
                      help="write the profile report (levels 1 installed and 2 loads; add --routes for 3)")
    prof.add_argument("--profile", metavar="FILE|URL", default=None,
                      help="a requirements file as a third profile on top of the installer's, e.g. a store's "
                           "curated list - for --profile-report, and for 'Test: Profile report' in the TUI")
    parser.add_argument("--resume", action="store_true",
                        help="with --run or --profile-report --routes: go on from where the same run was cut "
                             "short (it is saved as it runs)")
    prof.add_argument("--routes", action="store_true",
                      help="with --profile-report: also run every loaded skill's golden utterances (en-US) "
                           "for level 3 - takes a while")

    parser.add_argument("--compare", nargs=2, metavar=("A", "B"), default=None,
                        help="compare two saved results (.report.json) step by step, e.g. a testing and an "
                             "alpha install; saves .md + .comparison.json (to --output, or the results "
                             "folder). Exit code 1 if anything regressed")

    setch = parser.add_argument_group(
        "release channel setup",
        "Make this install exactly an OVOS release channel, the way the channel's own tests "
        "install it. Changes the Python environment ovos-tui runs in. See docs/channels.md.")
    setch.add_argument("--set-channel", metavar="CHANNEL", choices=("stable", "testing", "alpha"), default=None,
                       help="move every package the channel names onto it, lock the core, and move "
                            "pre-releases nothing asks for to final releases; never downgrades the core")
    setch.add_argument("--dry-run", action="store_true",
                       help="with --set-channel: only show what would change (exit code 1 if anything would)")
    setch.add_argument("--constraints", metavar="FILE|URL", default=None,
                       help="with --set-channel: use this constraints file instead of the channel's own, "
                            "e.g. a pending change to OpenVoiceOS/OpenVoiceOS")
    return parser


def _detect_outbound_ip():
    """Best-effort local IP detection for --web-host's default - the
    standard trick of opening a UDP 'connection' to a public address
    (nothing is actually sent - UDP has no handshake) purely to ask the
    OS which local interface/IP it would route through, then reading
    that back. Falls back to '127.0.0.1' (won't be reachable from
    another machine, but won't crash the server either) if this
    genuinely fails, e.g. no network route configured at all."""
    import socket
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("8.8.8.8", 80))
            return s.getsockname()[0]
        finally:
            s.close()
    except OSError:
        return "127.0.0.1"


def run():
    parser = build_arg_parser()
    args = parser.parse_args()
    if (args.dry_run or args.constraints) and not args.set_channel:
        parser.error("--dry-run and --constraints go with --set-channel")
    if args.set_channel:
        from ovos_tui_client.setchannel import cli as set_channel_cli
        sys.exit(set_channel_cli(args))
    if args.compare:
        from ovos_tui_client.compare import cli as compare_cli
        sys.exit(compare_cli(args.compare[0], args.compare[1], output=args.output))
    if args.routes and not args.profile_report:
        parser.error("--routes goes with --profile-report")
    if args.profile_report:
        from ovos_tui_client.headless import run_profile_report
        sys.exit(run_profile_report(args, tool_version=_ovos_tui_version()))
    if args.run:
        from ovos_tui_client.headless import run_headless
        sys.exit(run_headless(args, tool_version=_ovos_tui_version()))
    if args.web:
        try:
            from textual_serve.server import Server
        except ImportError:
            print(
                "--web needs textual-serve, which isn't installed. "
                "Install it with: pip install ovos-tui-client[web]",
                file=sys.stderr,
            )
            sys.exit(1)
        web_host = args.web_host or _detect_outbound_ip()
        # Rebuilds the equivalent plain (non---web) command line to
        # hand to textual-serve, which launches it in a subprocess per
        # visitor - shlex.quote() on every value, not just the ones
        # that look risky today, since --mycroft-conf in particular is
        # a user-supplied filesystem path that can contain spaces.
        import shlex
        parts = ["ovos-tui", "--host", args.host, "--port", str(args.port), "--lang", args.lang]
        if args.log_dir:
            parts += ["--log-dir", args.log_dir]
        if args.mycroft_conf:
            parts += ["--mycroft-conf", args.mycroft_conf]
        for d in args.golden_dir:
            parts += ["--golden-dir", d]
        if args.scripts_dir:
            parts += ["--scripts-dir", args.scripts_dir]
        command = " ".join(shlex.quote(p) for p in parts)
        print(f"Serving on {args.web_public_url or f'http://{web_host}:{args.web_port}'}")
        Server(
            command=command,
            host=web_host,
            port=args.web_port,
            public_url=args.web_public_url,
        ).serve()
        return
    app = OVOSTUIApp(host=args.host, port=args.port, lang=args.lang, log_dir_override=args.log_dir, mycroft_conf_override=args.mycroft_conf,
                     golden_dirs=args.golden_dir, scripts_dir=args.scripts_dir, profile=args.profile)
    app.run()


if __name__ == "__main__":
    run()
