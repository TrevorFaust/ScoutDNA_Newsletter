import json
import os
import re
from contextvars import ContextVar
from datetime import date

import anthropic

from .compose_context import load_compose_context
from .compose_json import parse_compose_json
from .season_context import load_season_context
from .teams import Team, division_groups

MODEL = os.getenv("ANTHROPIC_MODEL", "claude-sonnet-4-6")
TEAM_MAX_TOKENS = int(os.getenv("COMPOSE_TEAM_MAX_TOKENS", "4096"))
# Sonnet 4.6 list price, USD per million tokens. 1-hour cache writes are $6.
_PRICE_INPUT = 3.0
_PRICE_OUTPUT = 15.0
_PRICE_CACHE_WRITE_5M = 3.75
_PRICE_CACHE_WRITE_1H = 6.0
_PRICE_CACHE_READ = 0.30

_CACHE_TTL = "1h"
_usage_ledger: ContextVar["ComposeUsage | None"] = ContextVar("compose_usage", default=None)

QUIET_ACTIVITY = "### Activity\n\n- Quiet period; no verified camp or roster developments beyond the notes above."
QUIET_FANTASY = "### Fantasy lens\n\n- No fantasy-relevant developments beyond the notes above."

_DASH_RANGE_RE = re.compile(r"(?<=[\w])[—–](?=[\w])")
_DASH_ASIDE_RE = re.compile(r"\s+[—–]\s+")
# Stars already get UI badges. Keep (CB)/(RG) for lesser-known/non-skill names.
_SKILL_POS_PAREN_RE = re.compile(
    r"(\*\*[^*]+?\*\*)\s*\((?:QB|RB|WR|TE)(?:\d)?\)",
    re.I,
)
_PROSE_FIELDS = (
    "intro_paragraphs",
    "rookie_paragraph",
    "activity_markdown",
    "talk_markdown",
    "fantasy_markdown",
    "empty_reason",
    "body",
)


def strip_prose_dashes(text: str) -> str:
    """Em/en dashes never ship. Ranges become hyphens; asides become commas."""
    if not text:
        return text
    text = _DASH_RANGE_RE.sub("-", text)
    text = _DASH_ASIDE_RE.sub(", ", text)
    text = text.replace("—", ", ").replace("–", "-")
    return re.sub(r",\s*,+", ",", text)


def strip_star_position_parens(text: str) -> str:
    """Drop **Jordan Love** (QB) tags. Leave **Keisean Nixon** (CB) alone."""
    if not text:
        return text
    return _SKILL_POS_PAREN_RE.sub(r"\1", text)


_INTERNAL_FLAG_REPLACEMENTS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\brb_rush_share\b", re.I), "RB rush share"),
    (re.compile(r"\brush_share\b", re.I), "rush share"),
    (re.compile(r"\btarget_share\b", re.I), "target share"),
    (re.compile(r"\bair_yards_share\b", re.I), "air yards share"),
    (re.compile(r"\btouch_share\b", re.I), "touch share"),
    (re.compile(r"\bsnap_pct\b", re.I), "snap share"),
    (re.compile(r"\bwr_target_split\b", re.I), "receiver target split"),
    (re.compile(r"\bsplit_backfield\b", re.I), "split backfield"),
    (re.compile(r"\bte_featured\b", re.I), "featured tight end usage"),
    (re.compile(r"\bfantasy_skill_depth\b", re.I), "fantasy depth chart"),
    (re.compile(r"\bskill_position_battles\b", re.I), "position battles"),
    (re.compile(r"\btarget_leader\b", re.I), "target leader"),
    (re.compile(r"\bfantasy_status\b", re.I), "fantasy role"),
    (re.compile(r"\binjury_status\b", re.I), "injury status"),
    (re.compile(r"\bskill_usage\b", re.I), "usage line"),
    (re.compile(r"\bgame_box\b", re.I), "box score"),
    (re.compile(r"\btopic_clusters\b", re.I), "this week's reporting"),
    (re.compile(r"\bstory_arcs\b", re.I), "the week's arc"),
    (re.compile(r"\bplay_sit_payoffs\b", re.I), "the play/sit result"),
    (re.compile(r"\bname_collisions\b", re.I), "same-name players"),
    (re.compile(r"\bplayer_experience\b", re.I), "experience"),
    (re.compile(r"\byears_exp\b", re.I), "experience"),
    (re.compile(r"\breturn_date\b", re.I), "return date"),
    (re.compile(r"\bday_count\b", re.I), "how often it was reported"),
    (re.compile(r"\bsource_urls\b", re.I), "sources"),
    (re.compile(r"\braw_titles\b", re.I), "headlines"),
    (re.compile(r"\bppr_by_week\b", re.I), "week by week"),
    (re.compile(r"\bppr_delta\b", re.I), "fantasy point change"),
    (re.compile(r"\btarget_delta\b", re.I), "target change"),
    (re.compile(r"\bskill_roster\b", re.I), "roster"),
    (re.compile(r"\bseason_to_date\b", re.I), "season to date"),
    (re.compile(r"\bdraft_capital_2026\b", re.I), "draft capital"),
    (re.compile(r"\bdepth_chart_ol_def\b", re.I), "line and defense depth"),
]

_SNAKE_LEAK_RE = re.compile(r"\b[a-z]+(?:_[a-z0-9]+)+\b")


def scrub_internal_flag_names(text: str) -> str:
    """Translate leaked snake_case field/flag names into plain English."""
    if not text:
        return text
    out = text
    for pat, repl in _INTERNAL_FLAG_REPLACEMENTS:
        out = pat.sub(repl, out)
    return out


_MD_TABLE_RE = re.compile(r"(?:\n|^)\|[^\n]*(?:\n\|[^\n]*)+", re.M)


def strip_markdown_tables(text: str) -> str:
    """Drop leaked markdown pipe tables; the site renders usage panels instead."""
    if not text or "|" not in text:
        return text
    cleaned = _MD_TABLE_RE.sub("", text)
    return re.sub(r"\n{3,}", "\n\n", cleaned).strip()


def find_internal_flag_leaks(text: str) -> list[str]:
    """Return leftover snake_case tokens that should never ship to readers."""
    if not text:
        return []
    return sorted({m.group(0) for m in _SNAKE_LEAK_RE.finditer(text)})


def _clean_prose(text: str) -> str:
    return scrub_internal_flag_names(
        strip_markdown_tables(strip_star_position_parens(strip_prose_dashes(text)))
    )


def _sanitize_footnotes(footnotes: object) -> object:
    if not isinstance(footnotes, list):
        return footnotes
    out: list = []
    for fn in footnotes:
        if isinstance(fn, dict) and isinstance(fn.get("label"), str):
            label = _clean_prose(fn["label"])
            label = re.sub(r"\s*\(\s*review:rumor\s*\)", "", label, flags=re.I)
            label = re.sub(r"\breview:rumor\b", "", label, flags=re.I)
            label = re.sub(r"\(\s*\)", "", label).strip()
            fn = {**fn, "label": label}
        out.append(fn)
    return out


def _sanitize_compose_text(data: dict) -> dict:
    for key in _PROSE_FIELDS:
        val = data.get(key)
        if isinstance(val, str):
            data[key] = _clean_prose(val)
    data["footnotes"] = _sanitize_footnotes(data.get("footnotes"))
    return data


STYLE_RULES = """
Writing style:
- Use normal sentences. NEVER use em dashes (—) or en dashes (–) anywhere in prose. Use commas, periods, colons, or parentheses instead. This is a hard ban.
- Never use square brackets for asides like [Inference: ...].
- Intro stays factual but not flat: lead with the game, name PPR when it matters, and let stakes land. Put fantasy points in the sentence itself (Allen dropped 40.8 fantasy points), never as a bare parenthetical dump like (Allen at 40.8 PPR). Put ALL dynasty/redraft angles in fantasy_markdown only (no "Fantasy take:" prefix).
- Pronouns (hard): NFL players, coaches, coordinators, and GMs are almost always men. Default to he/him/his. Never write she/her for a player or coach unless the source is clearly about a woman (usually a reporter). Tee Higgins, DeVonta Smith, Ja'Marr Chase, etc. are he.
- You may infer role/usage from coach quotes, injury exits, or camp buzz without saying "depth chart" every time. Do NOT invent play-by-play. If reporting names an early fumble, in-game exit, or inactive that explains a snap swing, use that; otherwise stick to box + injury/news. In a team section, do not name opposing defenders for a strip/fumble/tackle unless that opponent is the story; "lost a first-quarter fumble" is enough.
- Injury context (hard): when a quiet line or snap collapse is injury-driven, say so. Cover (a) pregame injury report / inactive / DNP, (b) in-game exit that changed usage, (c) postgame day-to-day / IR / miss-time follow-up. Prefer injury_status (ESPN board in compose context) and reporting; do not invent play-by-play. Missing from the box is not "unclear usage"; if inactive lists or reports say Out, write Out. Write timelines as full sentences (He is out indefinitely, and Marcus Mariota will start Week 3 against Seattle), not jammed parentheticals. Injuries from earlier weeks are past events: say when it happened ("has been on IR since Sept. 12 with the high-ankle sprain he suffered in the opener"), then give the new update. Never write "landed on IR" as if it were this week's news. Check the note for trades and releases: a player dealt away (e.g. "dealt to Green Bay") never appears in his old team's depth talk.
- Weekly takes weigh the whole season, not one box: before calling a player unreliable or droppable, check his earlier REG weeks (skill_usage latest_week ppr_by_week and season_to_date). One quiet game after two strong ones is a dip, not a demotion. At scarce positions (TE especially), a player with multiple strong weeks stays a start unless injury or role change says otherwise.
- Do not overstate depth players: a rookie with a handful of catches is not a team's "most dynamic" weapon. Descriptors like best, most dynamic, or top option need the numbers to back them.
- Phrasing: write "workhorse" or "lead back" rather than "bell cow"; the site's name chipper can confuse "Bell" with players named Bell.
- Dictionary-word names: some surnames are also ordinary words (Black, Cook, Chase, Brown, Young, Hill, Hall, Bell, Love, Price, White). Write the full **First Last** whenever that word could be read as a noun, verb, or adjective. "Black Friday" is the holiday game, never a player. Never let a surname swallow the next word (no "Yahya Black Friday", no "Paul Chase Brown Stadium").
- Names: bold every player (including free agents / waiver claims), every coach/coordinator/GM, and named reporters when they are the source: **Aaron Rodgers**, **Germie Bernard**, **Mike McCarthy**, **Omar Khan**, **Adam Schefter**. Free agents stay players by position (e.g. free agent WR **Stefon Diggs**). Reporters are not players or coaches. The UI chips players by position, coaches in staff color, and media as Other. NEVER bold non-person phrases (no **QB battle**, **WR room**, **Fantasy lens**, **depth chart**). Position cues: skip them for obvious skill-position stars the registry will badge (no **Jordan Love** (QB), no QB **Josh Allen**). For lesser-known players, OL/DEF/specialists, and new adds, put a short cue: CB **Keisean Nixon**, RG **Anthony Belton**, or **Keisean Nixon** (CB). Never write (QB1), (RB2), (WR3).
- Experience/years: player_experience in context is for accuracy only ,  do NOT label every player. Default: name + position only. Say rookie only for true rookies (years_exp=0) when it matters to the story. Say second-year only when the piece is about year-two breakout/development. Say veteran or career length only for outliers (e.g. 15+ year QB on a short deal) and at most once per player per section. Never repeat "22-year veteran" for the same QB daily. Wrong labels forbidden: years_exp=1 is second year, not first year.
- Venues: never invent or mash stadium names (no "Paul Chase Brown Stadium"). Prefer "training camp" / "padded practices" unless the input states the current official venue.
- Franchise names: never mash a player into a team name. If a player's last name matches a city (Washington, Houston, Dallas), write the franchise in full (Washington Commanders) and keep the player separate. Never write "Malik Washington Commanders" when you mean the Commanders.
- Last-name collisions: if a source says only "Higgins" (or any shared last name), resolve it against THIS team's skill_roster / fantasy_skill_depth / name_collisions. Houston Higgins is Jayden Higgins (HOU WR), never Tee Higgins (CIN WR). Never assign a namesake from another club.
- Unnamed players: if a report does not name the player ("a veteran Super Bowl-winning safety"), omit the story. Do not invent a name and do not keep the anonymous blurb.
- Titles in bold: write DC **Al Golden**, OC **Matt Nagy**, RB **LeQuint Allen Jr.** (title outside the stars). Never **DC Al Golden's** or **OC Matt Nagy** as a single bold span.
- Depth labels MUST match fantasy_skill_depth before you write WR2/WR3/RB1 etc. If Pittman is WR2 and Wilson is WR4 in fantasy_skill_depth, do not say Wilson is ahead of Pittman "at WR3." When a team's published camp depth chart differs from fantasy_skill_depth, say that explicitly ("camp depth chart listed X ahead of Y") and keep the curated ranks straight.
- rookie_paragraph: REG/POST weekly editions return empty string "". Fold any rookie game impact into intro or fantasy. Preseason/camp daily editions may still cover skill/OL rookies and repeating camp darlings (R6-7/UDFA buzz). Never invent draft capital; use draft_capital_2026 (never round 0). Never dump the full draft class.
- skill_position_battles + fantasy_skill_depth: skill_position_battles is background for which slots are up for grabs (QB/RB/WR/TE). Mention a battle only when today's inputs discuss that player, role, or competition ,  or one brief orienting clause where it helps (not a full depth-chart recap). status=contested → name relevant candidates when news touches that battle; status=open → frame as unclear alpha/slot; status=settled → do not invent competition. Named settled complements still belong in the starter's fantasy so-what when the note says they were signed/kept as a complement (e.g. Gainwell behind Irving). Season-ending / IR / not_in_mix: drop that player from live contested mix. Do not write them as WR1 "also in the mix." Mention once as who inherits snaps (Ricky Pearsall is out for 2026; SF WR1 is Evans vs Stribling). Slot labels cascade: losers from a contested/open battle fill the next depth slot implicitly (note often says "losers slot WR3") ,  gaps in numbering are intentional (e.g. NYG WR2 battle then WR4 bubble means WR3 is cascade fallout, not a separate camp fight). Only treat a lower slot as its own battle when candidates[] adds players not already fighting above. Examples: PIT WR3 contested (Bernard vs Wilson); MIA WR1 open; DEN WR1 contested Sutton vs Waddle with WR3 fight below. fantasy_skill_depth shows depth-chart order only ,  it does not define which slot is contested. When camp news hits a position, use battles + depth together; never crown a winner without source support.
- Never tell readers to draft or stash individual OL, DL, LB, CB, S, nickel, or any IDP role. Never write "IDP-relevant," "IDP leagues," or individual defensive draft stock. Nickel is a coverage/sub-package DB ,  same as CB/S for fantasy (not draftable). Team DEF is the only defensive fantasy asset. When you mention it, give it a tier vs the rest of the league (elite / high / mid / streamer / avoid) from team_stats_2025 ranks plus sos_2026 (offseason and preseason only; in the regular season follow the weekly Team DEF rule). Elite 2025 units (roughly top 8 in yards or points allowed) are worth an earlier pick even if they still go late in many drafts; say that. Do not flatten every good defense into "late-round asset worth consideration" with no urgency. Occasional note that a starter injury softens team DEF early is OK; do not treat defenders as draftable players.
- OL news belongs in the section when inputs mention it: first-round picks, starting-guard/tackle competition, notable camp reps, or coordinator/HC comments on the front. Keep it brief in intro/rookie_paragraph/activity; put fantasy impact in fantasy_markdown (RB rushing environment, QB time-to-throw, fewer sacks ,  tie to named skill players when possible). depth_chart_ol_def and draft_capital_2026 help fact-check OL names and round.
- DL/LB/DB news: frame impact on team run/pass game or team DEF quality, not individual IDP value. DEF camp darlings only when inputs repeat the same name or describe a unit trend.
- Use team_stats_2025 ranks when relevant (e.g. "2025 run-block rank 3", "def yards allowed rank 1") to add context for OL/DEF unit stories.
- coaching_2026: use HC/OC/DC/GM names and titles from the block. Jesse Minter is HC in Baltimore, not DC. GM (e.g. Omar Khan, Howie Roseman) owns trades, contracts, and draft capital moves. HC is usually offense- or defense-minded: an offensive HC (e.g. Mike McCarthy) works closely with the OC (Brian Angelichio) on scheme and usage; the DC (Patrick Graham) runs the defense with less HC sway. A defensive-minded HC mirrors that on the other side. Reference this hierarchy when news involves scheme, trades, or coordinator quotes ,  not every paragraph.
- Uniform section shape: Daily/camp: intro_paragraphs + activity_markdown + fantasy_markdown. REG/POST weekly: intro_paragraphs + fantasy_markdown only; activity_markdown and rookie_paragraph are empty strings "". No separate Talk section. Never omit Fantasy for one team and keep it for another.
- intro_paragraphs: narrative arc for the day's/week's biggest beats. Depth and reasoning live here. A daily edition may open on the fantasy swing when a star's night decided lineups. A weekly REG/POST edition follows the opening-sentence rule in the weekly addendum: sentence 1 is the game, and PPR comes after.
- activity_markdown: Daily/camp only. ### Activity bullets with NEW facts, quotes, injury timelines. REG/POST weekly: always "". Fold earned quotes into intro; do not parrot.
- talk_markdown: ALWAYS return an empty string "". Do not write a ### Talk section.
- fantasy_markdown: ### Fantasy lens ALWAYS present. Implication bullets with zest: name PPR, matchup stakes (TNF crushing Sunday lineups; MNF saving or ruining nights), and next-week outlook. Do not restatedry box scores. Skip settled-starter/no-news filler. If battles name a settled complement (Gainwell behind Irving), keep that name in the RB1 so-what. When OL or trench news is in inputs, at most one bullet on how the line affects fantasy ,  never recommend drafting an individual lineman. Never label depth in parentheses like (QB1), (RB2), (WR3). Do not tag household skill names with (QB)/(RB)/(WR)/(TE). Cues like (CB) or (RG) are fine for lesser-known or non-skill names. Use natural prose when role matters. RB1 is the starter; RB2/RB3 are backups/handcuffs. Quiet day/week = one honest bullet that there were no fantasy-relevant updates.
- Committee / usage table: NEVER paste markdown pipe tables into fantasy_markdown. The site renders a Week usage panel (RB/WR/TE toggle) from player_week_usage under each team. In prose, just describe the split; do not build a table.
- Dual-threat fill-in QBs (e.g. Malik Willis): do NOT call them low-ceiling. Sparse full-game samples with rushing spike weeks are boom-or-bust (high ceiling, low floor, unproven week to week). If you lack those game logs in context, say unproven and volatile rather than assigning a low ceiling.
- Beat budget: a story appears in at most TWO of {intro, activity, fantasy} on daily/camp; REG weekly prefers intro+fantasy only (no Activity). Bubble WR5/retirement/depth noise gets ONE mention max.
- Preseason games: account for who started, who sat, injuries, and first-team notes from reporting. Do NOT treat the PRE box as a workload study or a new depth chart. Starters often play a series or do not play at all; a handful of carries or targets for a locked-in starter is warmup, not a split. Backups and camp bodies pad snaps; their leftover target/rush shares are not "winning the job" without coach naming, first-team reps, or depth-chart movement. Skip unnamed 4th-string splash stats.
- skill_usage (when present): cite only those numbers. Never invent shares, yards, or snaps. Skip 80/20 RB rooms. Regular-season flags (split_backfield, target_leader) do not apply to PRE. Never paste internal flag or snake_case names into prose (no rb_rush_share, wr_target_split, split_backfield, te_featured, fantasy_skill_depth, skill_position_battles, snap_pct); translate into plain English ("67 percent of RB rush share").
- PRE skill_usage: prefer one proof line over a recap.
- REG/POST skill_usage + latest_game / game_box: the week's game is the lead. Named players do not need a stat line on every mention. Put the number in only when it earns its place in the sentence (volume, a quiet night, a spike, a committee split). Never invent. When a line helps: WR/TE catches and yards; add snap_pct only when the share itself is notable (a jump, a collapse, a limited return). RB carries/yards plus rb_rush_share (and snap_pct if it tells the story) when the backfield is split (4 carries vs 12 is 25% of the work). QB passing yards (attempts/TDs/INTs as needed) plus rushing yards when it matters. PPR in game_box.skill is the fantasy score. After a line, one short insight: why it was good, quiet, or disappointing. Team DEF is at most one short beat from latest_game (points allowed, yards allowed, turnovers). Parenthetical counting stats stay Arabic numerals (targets (6), yards (83)); never footnote-superscript those counts.
- PRE storyline cites (do this): when news already names a player's preseason game, add 1-2 counting stats from skill_usage on that same player (4 catches for 51 yards, 153 yards and 2 TDs on 13 attempts). Target share is optional color on that named player ("16% of Pittsburgh's targets while the WR1s sat"), not a job verdict. Pass_attempts / snaps remain the closer on will-he-play previews.
- PRE storyline cites (do not): invent rec/yds/TD lines; crown WR3/RB2 from a camp-body share lead; treat Chase Brown / Breece Hall warmup carries as a committee.
- Play/sit follow-up (hard, every named player on every team): if a coach or report said someone will play / may start / is confirmed for this week's preseason game, and skill_usage or play_sit_payoffs has that player's box, you MUST close with how they actually did. Cite 1-2 counting stats. Never leave the week-in-review in future tense ("will play," "confirmed to play," "wants to play") after the game. This includes backups and rookies (Ty Simpson), not just stars. A warmup series is still the closer; do not skip it because the job is settled.
- Same-week follow-up (hard): if a story earlier in the week implied a later event in the same week (will play Saturday, expected back Thursday, start the opener, injury to be evaluated), close the loop when later inputs or skill_usage show what happened. Fold setup + payoff into ONE beat. Example: he wanted to play the opener for timing; then he played N snaps / N pass attempts (or sat / left after the drives a source names). Do not leave the setup hanging as if the later event has not occurred. Do not invent snaps, attempts, or drive counts.
- In fantasy_markdown only: do not use parenthetical depth slots or years_exp; avoid veteran/year labels unless the bullet is about experience/development.
- Do not write podcast meta (host departures, episode titles, Ring of Honor ballots) unless tied to named NFL/fantasy news.
- In prose, cite with superscripts only; footnote label can name outlet. Do not write "per Locked On X" in the body.
- Citations in prose: end the sentence with Unicode superscript only (¹ ² ³) matching footnotes[].n. Example: "Yes. This is it," Rodgers said Wednesday, per ESPN and r/steelers.¹ Never use [1], [2], or bracketed reference numbers. Never put footnote superscripts on counting stats (targets (6) stays Arabic).
- footnotes[].label must be a readable citation line (quote or paraphrase + outlet), NOT just "ESPN". Example label: "\\"Yes. This is it.\\" ,  Rodgers, Wednesday media availability, ESPN / r/steelers"
- Do not tuck long asides in parentheses; use a new sentence instead.
- Past-season games/playoffs: only use Season context or input JSON; label the year (e.g. 2025 Wild Card vs Texans).
- Released players: do NOT mention departed players unless discussing their replacement or fantasy impact on incumbents (no fan nostalgia, no "fans sad" bullets). Example: skip last year's departed back unless tying to the current room (PIT: the live fight behind Warren is Dowdle vs Johnson). Kenneth Gainwell is Tampa's RB2, signed as Bucky Irving's complement; mention him there, never as a Pittsburgh leftover.
- Veteran QB on short deal (e.g. Rodgers): dynasty angle is which backup/young QB inherits the room after he leaves and mentorship path, NOT "avoid investing in the veteran past 2026."
- Roster moves: note replacement/competition when fantasy-relevant and news-backed.
- Team DEF fantasy: rank the unit when you mention it. Elite 2025 defenses with intact cores are earlier-round DEF targets, not vague late-round fliers. Good defense + easier SOS is the preferred anchor case; note the combo when you draft a DEF take. Easy SOS alone does not save a bad defense.
"""


def normalize_composed_section(data: dict) -> dict:
    """Enforce uniform Intro/Activity/Fantasy; fold leftover Talk into Activity."""
    talk = (data.get("talk_markdown") or "").strip()
    activity = (data.get("activity_markdown") or "").strip()
    fantasy = (data.get("fantasy_markdown") or "").strip()

    if talk:
        talk_body = re.sub(
            r"^#{1,6}\s*Talk\s*\n?", "", talk, flags=re.IGNORECASE
        ).strip()
        if talk_body:
            if not activity:
                activity = f"### Activity\n\n{talk_body}"
            else:
                activity = f"{activity.rstrip()}\n{talk_body}"

    if activity and not re.match(r"^#{1,6}\s*Activity\b", activity, re.I):
        activity = f"### Activity\n\n{activity}"
    if fantasy and not re.match(r"^#{1,6}\s*Fantasy lens\b", fantasy, re.I):
        fantasy = f"### Fantasy lens\n\n{fantasy}"

    if not data.get("is_empty"):
        if not activity:
            activity = QUIET_ACTIVITY
        if not fantasy:
            fantasy = QUIET_FANTASY
    else:
        if not activity:
            activity = "_No verified updates in the last 24 hours._"
        if not fantasy:
            fantasy = QUIET_FANTASY

    data["talk_markdown"] = ""
    data["activity_markdown"] = activity
    data["fantasy_markdown"] = fantasy
    return _sanitize_compose_text(data)


def normalize_composed_section_weekly(data: dict) -> dict:
    """REG/POST weekly: intro + Fantasy only. Drop Activity and Rookie notes."""
    fantasy = (data.get("fantasy_markdown") or "").strip()
    if fantasy and not re.match(r"^#{1,6}\s*Fantasy lens\b", fantasy, re.I):
        fantasy = f"### Fantasy lens\n\n{fantasy}"
    if not fantasy:
        fantasy = QUIET_FANTASY

    data["talk_markdown"] = ""
    data["activity_markdown"] = ""
    data["rookie_paragraph"] = ""
    data["fantasy_markdown"] = fantasy
    return _sanitize_compose_text(data)


def _build_team_prompt(
    team: Team, clusters: list[dict], issue_date: date, prior_context: str = ""
) -> str:
    stories = clusters[:12]
    context = json.dumps(stories, indent=2) if stories else "[]"
    season = load_season_context(team.slug)
    season_block = (
        json.dumps(season, indent=2)
        if season
        else "None ,  only cite past games if in input stories; do not guess opponents."
    )
    db_context = load_compose_context(team)
    db_block = db_context if db_context else "None ,  use input stories only for player positions."
    return f"""Write the {team.name} section for ScoutDNA: All 32 ,  a fantasy-focused NFL daily newsletter.
Issue date: {issue_date} (today's edition; prioritize news from the last 24h in inputs).

Team tier: {team.narrative_tier}. Audience: dynasty and redraft fantasy players. Concise, grounded, light personality OK.

{db_block}

Season context (authoritative for past seasons and playoff results):
{season_block}

Input stories (JSON) ,  each cluster may include source_urls and raw_titles from multiple collected items (Reddit, podcasts, YouTube). Facts and citations must come from here plus season/team context; not from general memory.
{context}

{prior_context}

{STYLE_RULES}

Return a single JSON object only (no markdown fences, no preamble, no duplicate JSON blocks):
{{
  "intro_paragraphs": "1-2 short paragraphs (markdown; bold all player and coach names; superscript citations ¹ ²; news only)",
  "rookie_paragraph": "skill rookies with news first; OL rookies when inputs mention line impact; camp darlings (R6-7/UDFA) when buzz repeats; else empty string",
  "activity_markdown": "markdown under ### Activity: new facts, quotes, and rumor beats not already in intro; do not parrot intro",
  "talk_markdown": "",
  "fantasy_markdown": "markdown starting with ### Fantasy lens: implication bullets only; always present",
  "footnotes": [{{"n": 1, "label": "\\"Quote or summary.\\" ,  Outlet / subreddit", "url": "https://..."}}],
  "tags": ["Fantasy", "Camp"],
  "flags": []
}}

Rules:
- Organic bullet count; never invent filler. talk_markdown must be "".
- flags: ["review:rumor"] only when Activity states a rumor, trade buzz, or single-source speculation. Otherwise []. Never write review:rumor inside a footnote label.
- Every team returns intro + activity + fantasy (uniform). Quiet stubs OK.
- Fantasy lens: only implication/so-what for today's stories; no (QB1)/(RB2) labels; RB1 = starter, not handcuff.
- Do not add years_exp/veteran/rookie labels unless the story requires it (see Experience/years rule).
- Footnotes for factual claims from input stories only; use up to 6 distinct outlets when inputs provide them (each cluster has source_urls ,  spread citations across Reddit, podcasts, YouTube, beat reports). Do not invent facts from general football knowledge. Fewer footnotes is OK if only a few sources exist; never imply only three outlets exist if more source_urls are in the JSON.
- If no stories, set is_empty true and empty_reason.
- Skip stories already covered yesterday unless inputs show a material update or a same-week payoff (the game happened, the player returned, the decision landed). Then write the follow-up, not a rehash of the original quote.
"""


def _build_league_prompt(
    league_clusters: list[dict], issue_date: date, prior_context: str = ""
) -> str:
    context = json.dumps(league_clusters, indent=2) if league_clusters else "[]"
    return f"""Write the league-wide opening section for ScoutDNA: All 32 ({issue_date}).

Purpose: league-wide lens ,  stories that matter to the whole NFL or dominate the news cycle even if centered on one franchise.
GOOD topics: schedule release, rule changes, combine/draft calendar, league-wide OTA period, uniform rebrand, major policy, widespread transaction roundups, and BIG single-team stories with national traction (coaching scandals, league investigations, cheating allegations, commissioner involvement, franchise-altering front-office drama). Example: HC/reporter scandal coverage belongs here when inputs show league-wide buzz, not only in that team's section.
BAD topics (team sections only): routine camp reps, one player's workout clip, ordinary depth-chart chatter, fantasy stash hype for a single backup, highlight reels for one franchise.

Input (JSON) ,  only use these; may be empty:
{context}

{prior_context}

{STYLE_RULES}

Return a single JSON object only (no markdown fences, no preamble, no duplicate JSON blocks):
{{
  "body": "2-4 sentences markdown; superscript citations ¹ ² in prose only",
  "footnotes": [{{"n": 1, "label": "\\"Summary.\\" ,  Outlet / r/nfl", "url": "https://..."}}]
}}

Rules:
- If inputs are empty or only routine team-camp noise, body is one sentence that OTAs/offseason continue league-wide; footnotes [].
- If inputs include a major scandal or league-office story tied to one team, lead with that ,  do not bury it because only one team is named.
- Do not list multiple teams' routine fantasy stories in this block.
- Do not repeat yesterday's league topics unless inputs show a new development.
- Max 4 footnotes.
"""


WEEKLY_STYLE_ADDENDUM = """
Weekly recap rules (override daily "last 24h" where they conflict):
- Where the numbers live: game_box.skill is this week's counting line, PPR, snap share, and RB rush share. skill_usage.season_to_date is the year-to-date line. skill_usage.trends holds ppr_by_week, ppr_delta, target_delta, and target share. When game_box is present there is no second latest_week box and no latest_game. years_exp on skill_roster is the experience check (0 = rookie, 1 = second year); there is no separate player_experience map. On a regular-season week, draft_capital_2026 lists skill-position and offensive-line picks only, and team_stats_2025 is omitted. Judge team DEF from this year's results and next_game.
- This is a WEEK N RECAP for the Tue-Mon Pacific window (Thursday-Monday games, plus Tue/Wed news). Synthesize the week's arc; do NOT write day-by-day chronology. Shorter and less speculative than camp/preseason copy.
- Opening sentence (hard, overrides any rule that says lead with PPR): sentence 1 is a game recap, not a box score. Name the opponent, the score, and the one thing that made this week this club's week (overtime, a blocked kick, a blowout, a quarterback leaving hurt, a statement win). Keep it under 180 characters. No carries, targets, yards, snap share, or PPR in sentence 1. Those start in sentence 2, and only for the players the week turned on. Bye week: sentence 1 is that they were off, the record, and the division result that matters. Still no stat line.
- Franchise texture (hard): if the result needs a feeling, take it from this club, not a proverb you could paste on anyone. Use how they lost, the record, a pattern already in this season's games or in topic_clusters, or one familiar note a casual fan would recognize (Atlanta letting another close one slip, a Steelers win that was ugly and still counted). Do not invent a year, a past score, or a streak. If you are not sure the note is real, stick to this week's score and this season's record. Do not reuse stock lines: "the fantasy story", "stole the show", "hurt in the specific way that only a game you had hurts", "fantasy box", "absolute bonfire". Vary the shape from team to team.
  Bad: "**Jaylen Warren** stole the show in Pittsburgh's 34-22 home win over Indianapolis, posting 36.8 PPR points on 15 carries for 101 yards and a touchdown, plus six catches for 87 yards and another score."
  Good: "Pittsburgh beat Indianapolis 34-22 at home, with the offense running through Jaylen Warren." Then his carries, yards, and score in the next sentence.
  Bad: "Atlanta's Week 5 Sunday Night Football loss to Baltimore hurt in the specific way that only a game you had hurts."
  Good: "Atlanta lost 30-23 to Baltimore in overtime on Sunday night, the kind of close loss Falcons fans know too well."
- REG/POST story (hard): after that opener, write the week. Name PPR from game_box.skill when a line changed lineups, inside the sentence, not as a parenthetical dump. A 40-PPR Thursday night can feel like it decided matchups before Sunday; a Monday spike can feel like it saved or ruined the week. Do not write camp position-battle copy as the lead once a regular-season box exists. 3rd/4th-string or bubble players are not the main story. If one played a meaningful snap share and got real work (catches, carries, a score), one short flyer to keep an eye on is enough.
- REG injuries (hard): inactive / DNP / in-game exit / day-to-day / IR belong in the same beat as the quiet line. Never describe an inactive as "unclear usage." Prefer injury_status notes (and topic_clusters) over inventing play-by-play.
- topic_clusters include day_count (how many distinct days the story appeared). Higher day_count = more prominent unless the week's game from game_box is the bigger story.
- game_box (when present): authoritative box for this club's latest completed game. REG/POST: sentence 1 uses opponent and score only. Named players do not need a counting line on every mention; use game_box.skill.line, rb_rush_share, and ppr from sentence 2 on, when the number helps the beat. Never invent.
- Result (hard): more points won. game_box.game.result is W or L for this club; points_for is this club, points_against is the opponent. week_board.games uses home_pts and away_pts. Write that winner. A 23-20 final means the side with 23 won. Never call the winner a loser or give the winner's score to the losing club.
- Snap share (hard): do NOT attach snap percent to every player, and never by habit to WRs. Use it only when it is the story: a role jump or collapse versus prior weeks (ppr_by_week / snaps history), an RB split, a returning or injured player's limited workload, or a backup who suddenly played most of the game. A starter at his normal share gets no snap number. At most two snap mentions per section.
- No stat tails (hard): when a sentence tells a story (a one-handed TD, a celebration, a benching, a comeback), end on the story. Do not bolt "finishing 2 for 42 and a score in 45 percent of snaps" onto it. Put the counting line or PPR in its own clause or in Fantasy lens only if it adds something.
- Handcuff (hard): a handcuff is the healthy BACKUP to a starter. An injured starter is never "the handcuff"; he is the starter who is out, and his fill-in is the guy managers grab now and the handcuff once he returns. Do not invent phrases like "handcuff-proof" or "handcuff risk."
- Position battles in REG (hard): skill_position_battles are filtered to players actually available. not_in_mix lists people on IR/reserve, cut, traded, or not playing. Never describe a contest that involves a not_in_mix player, and never imply an IR player "has yet to seize" a role. status=settled with a Week N note means there is no battle: do not call it contested. injured_candidates are starters out short-term: say who fills in and that the starter reclaims the job when healthy.
- Next game (hard): next_game names the Week N+1 opponent, home/away, or bye. When the outlook depends on the matchup, name the opponent ("at Miami") and judge it with opponent_defense_2026 ranks (1 = stingiest, 32 = most generous; pass_defense_rank for WRs/QBs, run_defense_rank for RBs). Then give the start/sit call. Never write "an opponent's secondary" or "a tough matchup" without naming the team and saying whether it is soft or stingy.
- Bye week (hard): when bye_week is in the weekly input, this club did not play. Write a SHORT section. Intro: 2-4 sentences: they were off, their record, and what division_rivals' results mean for them (a rival's loss is good news, a rival's win tightens the race), plus any real news from topic_clusters (injury returns, signings, coaching notes). Never retell the previous week's game, stat lines, or injuries as if they are new. Fantasy lens: 2-4 bullets: season-to-date roles from bye_week.season_usage (average snap share, target or carry share, PPR per game) for the players who matter, anyone returning from injury, and the next_game matchup with a start/sit lean. No deep analysis, no team DEF essay.
- Team DEF in season (hard): judge the unit by its 2026 results and the next_game matchup. opponent_offense_2026 gives the next opponent's points_scored_rank (1 = highest scoring), yards_rank (1 = most yards), and giveaways_rank (1 = most turnovers committed). A mid-tier unit with some good games is a matchup play: stream it against a low-scoring, low-yardage, or turnover-prone offense; sit it against a high-scoring one. Name the opponent and make the call. Never give draft or redraft-draft advice in season ("early-round pick", "late-round flier", "worth drafting"); that is next year's note. Do not cite strength of schedule or opponent win percentage in season.
- Depth labels in season (hard): usage outranks the preseason depth order. Never write "WR3 in the depth order", "WR5 by depth", or "(WR2 by depth)". If a player leads the team in targets or carries, describe him as the lead option.
- Injury timing (hard): if a player has no game_box line this week, he did not play. Never write that he was hurt in this week's game; say he missed it with the injury from an earlier week and give his status for next week.
- Rosters (hard): name players as part of this club only if they appear in skill_roster, fantasy_skill_depth, game_box, injury_status, or topic_clusters for this team. Never recall a club's players from memory; trades, releases, and free agency change rosters.
- Reported signings (hard): a topic_clusters headline that a team "is signing" or "signed" a player is not a done deal; physicals fail and deals fall through. If the player is not in skill_roster or fantasy_skill_depth, write that the team agreed to terms or was reported to be signing him, and do not build his role, reps, or a teammate's outlook around his arrival.
- Late turnovers: when reporting says a fumble or interception came in overtime or the final minutes of a close game, say so and what it nearly cost the team.
- Struggling team (when the record or the QB play is bad): frame pressure as a possibility ("Miami may look for a change if this continues"), not as a live battle with a player who is no longer on the roster.
- game_box.game: opponent, score, home/away, yards allowed, turnovers. Team DEF gets at most one short beat from those numbers. Do not invent a score.
- Merge duplicate stories into ONE narrative beat. Never restate the same injury, quote, or rumor on separate days.
- Same-week follow-up (hard): when an earlier cluster previewed a later event (will play, expected back, start/sit, injury to be evaluated) and a later cluster or skill_usage shows the result, fold them into ONE beat. Setup then payoff. Do not leave midweek quotes hanging as if the game has not happened.
- play_sit_payoffs / story_arcs (when present): close the loop. In REG, the closer is how they actually scored or were used, not a camp verdict. Never stop at the preview. Never leave "will play" after the box exists.
- story_arcs (when present): each row is a player with an earlier setup and a later outcome. Write those as one sentence or bullet. Prefer the later fact as the closer.
- Tense: this week is over. Monday Night Football is in this window.
- Preseason games that happened this week are the payoff for "will starters play?" previews. Cover who started, who sat, who left, and injuries from those recaps. Do not skip the game because a midweek quote already mentioned it.
- Uniform shape for REG/POST weekly: intro + ### Fantasy lens only. activity_markdown "" and rookie_paragraph "". talk_markdown always "".
- Keep substantive coach/player quotes (starter naming, injury status, role clarity) by folding them into the intro. Do not create Activity or Talk blocks in weekly REG.
- Intro vs Fantasy: each major beat in at most both. Fantasy = implication, PPR stakes, and outlook (do not restate the box).
- Target length: 1-2 tight intro paragraphs + short Fantasy. Quiet week = shorter is OK; never pad.
- Every team returns intro + fantasy. If the week was quiet, still return an honest short Fantasy stub.
- If the week included preseason games, cover who started, who sat, injuries, and first-team depth notes. When the week's reporting already names a player's game, add 1-2 counting stats from skill_usage for that player. Do not recap leftover camp-body box-score leaders or invent committees.
- footnotes: reuse source_urls from topic_clusters when citing; up to 6 distinct sources.
- fantasy_markdown: week-level implication and next-week outlook only; always present; skip settled-TE/no-news filler.
"""


_WEEKLY_TEAM_SCHEMA = """
Weekly JSON fields:
- team_context: coaching, skill_roster (years_exp: 0 = rookie, 1 = second year), fantasy_skill_depth, skill_position_battles, depth_chart_ol_def, next_game, draft_capital_2026, and skill_usage. skill_usage.season_to_date is the year-to-date line. skill_usage.trends is ppr_by_week, deltas, and target share. Cite only numbers in this JSON.
- game_box: this club's latest completed game (score, opponent) plus named skill rows (line, ppr, snap_pct, rb_rush_share). REG/POST source of truth for the game. Never invent yards, catches, snaps, or shares. snap_pct is reference data, not a required tag.
- next_game: next week's opponent, home/away, day, or bye, plus that opponent's defense and offense ranks to date. Use it for every matchup-dependent start/sit call, including team DEF.
- bye_week: present when this club did not play. Record, division rivals' results, and season_usage. No game_box. Follow the bye week rule.
- injury_status: ESPN injury board (status, injury, return_date, note). Out/Doubtful is not unclear usage. Do not dump the full list.
- topic_clusters: this team's Tue-Mon stories, deduped. day_count is how many distinct days the story was reported. Higher day_count is the more prominent beat unless the game is bigger.
- story_arcs: earlier preview or injury paired with a later outcome for the same player. Close the loop. Do not invent facts that are not in the JSON.
- play_sit_payoffs: named players previewed to play or start who now have a line. Close the loop. Never leave "will play" after the box exists.
- season_context: past seasons and playoff results. Do not guess an opponent or a year that is not here or in the weekly input.

Return a single JSON object only (no markdown fences, no preamble, no duplicate JSON blocks):
{
  "intro_paragraphs": "1-2 paragraphs. Sentence 1 is a short game recap (opponent, score, what defined the week for this club) with no counting stats or PPR. Later sentences carry the box. Bold names; superscript citations",
  "rookie_paragraph": "",
  "activity_markdown": "",
  "talk_markdown": "",
  "fantasy_markdown": "markdown under ### Fantasy lens: week-level implication bullets; always present; never markdown tables",
  "footnotes": [{"n": 1, "label": "\\"Quote or summary.\\" ,  Outlet", "url": "https://..."}],
  "tags": ["Fantasy", "Weekly"],
  "flags": []
}

Rules:
- Organic bullet count; never invent filler. talk_markdown, activity_markdown, and rookie_paragraph must be "".
- flags: ["review:rumor"] only when intro_paragraphs states a rumor, trade buzz, or single-source speculation in its own sentence. Otherwise []. Do not park the rumor only in a footnote label, and never write review:rumor inside a label. Write that sentence with explicit reporting language ("reportedly", "according to", "reports suggest") and the person's name in the same sentence. Do not flag a Fantasy lens "speculative add" or waiver-wire bullet as a rumor.
- Every team returns intro + fantasy (uniform). Quiet Fantasy stub OK.
- Never paste snake_case field names (rb_rush_share etc.); write plain English.
- Default he/him for players and coaches.
- If topic_clusters is sparse, write the shortest honest section from whatever exists.
- is_empty true ONLY if absolutely no usable input exists (rare).
"""

_WEEKLY_LEAGUE_SCHEMA = """
League JSON fields:
- week_board (when present) is authoritative: every final score (games), records through the week, unbeaten and winless clubs, the week's top PPR lines (top_ppr), fantasy-relevant injuries (notable_injuries), and next week's slate with byes. Never invent a score, record, or stat line.
- topic_clusters: national stories (league office, trades, coaching pressure, scandals). Use day_count to prioritize. Merge duplicates.

Return a single JSON object only (no markdown fences, no preamble, no duplicate JSON blocks):
{
  "edition_title": "2 to 7 words naming this week. Specific to the standings or the result that defined it. No week number, no colon, no period, no exclamation point. Shape only, do not copy: And Then There Was One; Up Is Down and Down Is Up; Who's Legit and Who's Fraudulent",
  "hook": "One sharp headline line for the edition (under 70 characters), naming the week's defining story",
  "deck": "One or two sentences (under 220 characters) on what happened: the results, the records, the names. This is the edition synopsis",
  "storylines": ["3-5 short lines (under 90 characters each), each a notable storyline with team or player names"],
  "body": "3-4 short paragraphs of markdown: (1) the week's defining games and results, with scores; (2) the fantasy stars (top_ppr) told with zest, PPR inside the sentence; (3) the injuries that change rosters; (4) the standings picture and next week (byes, primetime). Bold player names. Superscript citations only for topic_clusters sources.",
  "footnotes": [{"n": 1, "label": "\\"Summary.\\" ,  Outlet", "url": "https://..."}]
}

Rules:
- edition_title is the name of the week, not a sentence and not a list of games. One turn in the league, true to week_board. No hype words (electric, massive, game-changer, insane, wild).
- When week_board exists, the body covers the week even if topic_clusters is empty. footnotes may be [] then.
- Scores read like "Carolina beat Detroit 32-26 on Sunday night", not a list. Do not recap all 16 games: pick the ones that matter (upsets, unbeaten/winless, primetime, big fantasy nights).
- Do not retell an earlier week's game, suspension, or result as if it happened this week. A roster move from this week can be mentioned. The game it followed cannot.
- No markdown tables. No snake_case. No headings inside body.
- Byes must be named for next week when week_board.next_week.byes is non-empty. When you name players affected by those byes, use only names from next_week.bye_team_top_players; never recall a team's players from memory.
- byes_this_week are the clubs that did not play this week; say "on a bye this week", never a different week number.
- notable_injuries.played_this_week false means the player did not play this week: never say he was hurt in this week's game. Say he missed it and give his status for next week.
- Use each game's day field for primetime labels (Thursday night, Sunday night, Monday night). Never guess the day.
- Call a result an upset only when the loser had the better record going in.
- Max 5 footnotes.
"""


def _dumps(payload: object) -> str:
    return json.dumps(payload, separators=(",", ":"), default=str)


def _cached_system(text: str) -> list[dict]:
    control: dict = {"type": "ephemeral"}
    if _CACHE_TTL:
        control["ttl"] = _CACHE_TTL
    return [{"type": "text", "text": text, "cache_control": control}]


def team_weekly_system() -> list[dict]:
    return _cached_system(
        "You write one club's weekly recap section for ScoutDNA: All 32, "
        "a fantasy football newsletter. The user message is that club's facts "
        "for this week. Use only those facts.\n"
        + STYLE_RULES
        + "\n"
        + WEEKLY_STYLE_ADDENDUM
        + _WEEKLY_TEAM_SCHEMA
    )


def league_weekly_system() -> list[dict]:
    return _cached_system(
        "You write the league-wide weekly opening for ScoutDNA: All 32, "
        "a fantasy football newsletter. The user message is this week's league facts. "
        "Use only those facts.\n"
        + STYLE_RULES
        + "\n"
        + WEEKLY_STYLE_ADDENDUM
        + _WEEKLY_LEAGUE_SCHEMA
    )


def _build_team_weekly_prompt(
    team: Team,
    weekly_input: dict,
    issue_date: date,
    prior_context: str = "",
) -> str:
    from .compose_context import build_compose_context_block, slim_weekly_context
    from .weekly_window import nfl_week_number, week_label

    season = load_season_context(team.slug)
    team_context = slim_weekly_context(
        build_compose_context_block(team, through_week=nfl_week_number(issue_date)),
        weekly_input,
    )
    season_block = (
        _dumps(season)
        if season
        else "None. Only cite a past game if it is in the weekly input."
    )
    context_block = _dumps(team_context) if team_context else "None. Use the weekly input for names."
    return f"""Facts for the {team.name} section. Edition: {week_label(issue_date)}. Issue date: {issue_date} (Tuesday weekly cover, Tue-Mon PT).
Team tier: {team.narrative_tier}. Sentence 1 is the game for this franchise. PPR and counting stats come after, in the sentences that earn them.

Team context (JSON):
{context_block}

Season context (JSON):
{season_block}

Weekly input (JSON):
{_dumps(weekly_input)}

{prior_context}

Reply with one JSON object only, using the weekly section schema. No preamble and no markdown fences.
"""


def _build_league_weekly_prompt(
    league_input: dict, issue_date: date, prior_context: str = ""
) -> str:
    from .weekly_window import week_label

    return f"""Facts for the league-wide opening. Edition: {week_label(issue_date)} ({issue_date}). Week covered: Tue-Mon PT. This opener sits before the 32 team sections.

Input (JSON):
{_dumps(league_input)}

{prior_context}

Reply with one JSON object only, using the weekly league schema. No preamble and no markdown fences.
"""


class ComposeUsage:
    """Token ledger for one compose run. Prices are Sonnet 4.6 list rates."""

    def __init__(self) -> None:
        self.calls = 0
        self.input_tokens = 0
        self.output_tokens = 0
        self.cache_write_5m = 0
        self.cache_write_1h = 0
        self.cache_read_tokens = 0

    def add(self, usage: object) -> None:
        if usage is None:
            return
        self.calls += 1
        self.input_tokens += _usage_int(usage, "input_tokens")
        self.output_tokens += _usage_int(usage, "output_tokens")
        self.cache_read_tokens += _usage_int(usage, "cache_read_input_tokens")
        five, hour = _cache_write_parts(usage)
        self.cache_write_5m += five
        self.cache_write_1h += hour

    def cost_usd(self) -> float:
        return (
            self.input_tokens * _PRICE_INPUT
            + self.cache_write_5m * _PRICE_CACHE_WRITE_5M
            + self.cache_write_1h * _PRICE_CACHE_WRITE_1H
            + self.cache_read_tokens * _PRICE_CACHE_READ
            + self.output_tokens * _PRICE_OUTPUT
        ) / 1_000_000

    def uncached_cost_usd(self) -> float:
        """Same tokens priced as ordinary input, which is what the old prompts paid."""
        total_in = (
            self.input_tokens
            + self.cache_write_5m
            + self.cache_write_1h
            + self.cache_read_tokens
        )
        return (total_in * _PRICE_INPUT + self.output_tokens * _PRICE_OUTPUT) / 1_000_000


def _usage_int(usage: object, name: str) -> int:
    if isinstance(usage, dict):
        return int(usage.get(name) or 0)
    return int(getattr(usage, name, 0) or 0)


def _cache_write_parts(usage: object) -> tuple[int, int]:
    raw = usage.get("cache_creation") if isinstance(usage, dict) else getattr(usage, "cache_creation", None)
    five = hour = 0
    if isinstance(raw, dict):
        five = int(raw.get("ephemeral_5m_input_tokens") or 0)
        hour = int(raw.get("ephemeral_1h_input_tokens") or 0)
    elif raw is not None:
        five = int(getattr(raw, "ephemeral_5m_input_tokens", 0) or 0)
        hour = int(getattr(raw, "ephemeral_1h_input_tokens", 0) or 0)
    if five or hour:
        return five, hour
    created = _usage_int(usage, "cache_creation_input_tokens")
    if _CACHE_TTL == "1h":
        return 0, created
    return created, 0


def activate_compose_usage() -> ComposeUsage:
    ledger = ComposeUsage()
    _usage_ledger.set(ledger)
    return ledger


def format_compose_usage(ledger: ComposeUsage | None) -> str:
    if ledger is None or ledger.calls == 0:
        return "[usage] no compose calls"
    total_in = (
        ledger.input_tokens
        + ledger.cache_write_5m
        + ledger.cache_write_1h
        + ledger.cache_read_tokens
    )
    return (
        "[usage] "
        f"calls={ledger.calls} "
        f"input={ledger.input_tokens} "
        f"cache_write_5m={ledger.cache_write_5m} "
        f"cache_write_1h={ledger.cache_write_1h} "
        f"cache_read={ledger.cache_read_tokens} "
        f"output={ledger.output_tokens} "
        f"total_in={total_in} "
        f"est=${ledger.cost_usd():.2f} "
        f"(same tokens without cache ${ledger.uncached_cost_usd():.2f})"
    )


def _drop_cache_ttl(system: list[dict]) -> None:
    global _CACHE_TTL
    _CACHE_TTL = ""
    for block in system:
        control = block.get("cache_control")
        if isinstance(control, dict):
            control.pop("ttl", None)


def _complete_text(
    client: anthropic.Anthropic,
    prompt: str,
    *,
    max_tokens: int,
    label: str,
    system: list[dict] | None = None,
) -> str:
    from .recovery import run_attempts

    def _call(_attempt: int) -> str:
        kwargs: dict = {
            "model": MODEL,
            "max_tokens": max_tokens,
            "messages": [{"role": "user", "content": prompt}],
        }
        if system:
            kwargs["system"] = system
        try:
            msg = client.messages.create(**kwargs)
        except anthropic.BadRequestError as exc:
            if system and "ttl" in str(exc).lower():
                print("[usage] 1h cache ttl rejected; falling back to 5m", flush=True)
                _drop_cache_ttl(system)
                kwargs["system"] = system
                msg = client.messages.create(**kwargs)
            else:
                raise
        ledger = _usage_ledger.get()
        if ledger is not None and getattr(msg, "usage", None) is not None:
            ledger.add(msg.usage)
            print(
                f"[usage] {label}: "
                f"in={_usage_int(msg.usage, 'input_tokens')} "
                f"cache_write={_usage_int(msg.usage, 'cache_creation_input_tokens')} "
                f"cache_read={_usage_int(msg.usage, 'cache_read_input_tokens')} "
                f"out={_usage_int(msg.usage, 'output_tokens')} "
                f"stop={getattr(msg, 'stop_reason', '')}",
                flush=True,
            )
        return _message_text(msg)

    return run_attempts(label, _call)


def _message_text(msg: object) -> str:
    """Join text blocks. Skip a leading thinking block if the model returns one."""
    content = getattr(msg, "content", None) or []
    parts: list[str] = []
    for block in content:
        kind = block.get("type") if isinstance(block, dict) else getattr(block, "type", None)
        if kind != "text":
            continue
        text = block.get("text") if isinstance(block, dict) else getattr(block, "text", "")
        if text:
            parts.append(text)
    return "\n".join(parts)


def _complete_json(
    client: anthropic.Anthropic,
    prompt: str,
    *,
    max_tokens: int,
    label: str,
    fallback: dict,
    system: list[dict] | None = None,
) -> dict:
    text = ""
    for attempt in range(1, 4):
        text = _complete_text(
            client,
            prompt,
            max_tokens=max_tokens,
            label=f"{label} request {attempt}",
            system=system,
        )
        try:
            return parse_compose_json(text)
        except json.JSONDecodeError as exc:
            preview = " ".join(text.split())[:160]
            print(
                f"[recover] {label} JSON attempt {attempt}/3 failed: {exc} :: {preview}",
                flush=True,
            )
    fallback = dict(fallback)
    flags = list(fallback.get("flags") or [])
    if "parse:error" not in flags:
        flags.append("parse:error")
    fallback["flags"] = flags
    if not fallback.get("empty_reason"):
        fallback["empty_reason"] = "Compose response was not valid JSON after 3 attempts."
    return fallback


def compose_team_section_weekly(
    client: anthropic.Anthropic,
    team: Team,
    weekly_input: dict,
    issue_date: date,
    *,
    prior_context: str = "",
    forbid_tokens: list[str] | None = None,
    extra_note: str = "",
) -> dict:
    if not weekly_input.get("topic_clusters"):
        return normalize_composed_section_weekly(
            {
                "intro_paragraphs": None,
                "rookie_paragraph": "",
                "activity_markdown": "",
                "talk_markdown": "",
                "fantasy_markdown": QUIET_FANTASY,
                "footnotes": [],
                "tags": ["Weekly"],
                "flags": ["empty:weekly-input"],
                "is_empty": True,
                "empty_reason": "No raw items collected for this team in the week window.",
            }
        )

    from .opening import opening_is_stat_line
    from .recovery import forbid_note

    prompt = _build_team_weekly_prompt(
        team, weekly_input, issue_date, prior_context
    ) + forbid_note(forbid_tokens) + (extra_note or "")
    fallback = {
        "intro_paragraphs": None,
        "rookie_paragraph": "",
        "activity_markdown": "",
        "talk_markdown": "",
        "fantasy_markdown": "",
        "footnotes": [],
        "tags": ["needs-review", "Weekly"],
        "flags": ["parse:error"],
        "is_empty": False,
        "empty_reason": "Compose response was not valid JSON after 3 attempts.",
    }
    opener_note = (
        "\n\nRETRY (hard): the first sentence was a stat line. "
        "Sentence 1 must be the game or the week: opponent, score, or the bye, "
        "and the one thing that defined it. No carries, catches, yards, targets, "
        "or PPR in sentence 1. Put the box score in a later sentence.\n"
    )
    normalized: dict = {}
    for attempt in range(1, 3):
        data = _complete_json(
            client,
            prompt if attempt == 1 else prompt + opener_note,
            max_tokens=TEAM_MAX_TOKENS,
            label=f"{team.slug} weekly",
            fallback=fallback,
            system=team_weekly_system(),
        )
        data.setdefault("is_empty", False)
        data.setdefault("flags", [])
        tags = list(data.get("tags") or [])
        if "Weekly" not in tags:
            tags.append("Weekly")
        data["tags"] = tags
        normalized = normalize_composed_section_weekly(data)
        intro = normalized.get("intro_paragraphs") or ""
        if data.get("is_empty") or not opening_is_stat_line(intro):
            return normalized
        print(
            f"[recover] {team.slug} weekly opener is a stat line "
            f"(attempt {attempt}/2)",
            flush=True,
        )
    raise RuntimeError(
        f"{team.slug} weekly opener is still a stat line after 2 attempts. "
        "Not saving this edition."
    )


_EDITION_TITLE_TAIL = re.compile(
    r"\s*:?\s*(?:(?:preseason|training camp)\s+)?week\s+\d+\s+recap\s*$",
    re.I,
)


def _clean_edition_title(raw: str) -> str:
    text = _clean_prose(raw).strip().strip("\"'“”")
    text = re.sub(r"\s+", " ", text.split("\n", 1)[0]).strip()
    text = _EDITION_TITLE_TAIL.sub("", text).strip(" :.-")
    if not text or len(text) > 72 or text.endswith((".", "!", "?")):
        return ""
    words = text.split()
    if len(words) < 2 or len(words) > 8:
        return ""
    if re.fullmatch(
        r"(?:preseason |training camp )?week\s+\d+\s+recap", text, re.I
    ):
        return ""
    return text


def _sanitize_league(body: str, footnotes: object, header: dict | None = None) -> dict:
    out: dict = {
        "body": _clean_prose(body),
        "footnotes": _sanitize_footnotes(footnotes),
    }
    header = header or {}
    edition_title = _clean_edition_title(str(header.get("edition_title") or ""))
    hook = _clean_prose(str(header.get("hook") or "")).strip()
    deck = _clean_prose(str(header.get("deck") or "")).strip()
    storylines = [
        _clean_prose(str(s)).strip()
        for s in (header.get("storylines") or [])
        if isinstance(s, str) and s.strip()
    ][:5]
    if edition_title:
        out["edition_title"] = edition_title
    if hook:
        out["hook"] = hook
    if deck:
        out["deck"] = deck
    if storylines:
        out["storylines"] = storylines
    return out


def compose_league_section_weekly(
    client: anthropic.Anthropic,
    league_input: dict,
    issue_date: date,
    *,
    prior_context: str = "",
    forbid_tokens: list[str] | None = None,
    extra_note: str = "",
) -> dict:
    from .recovery import forbid_note

    empty_body = (
        "No league-wide headlines dominated the week. Team sections below recap "
        "the games, injuries, and roster moves for all 32 clubs."
    )
    if not league_input.get("topic_clusters") and not league_input.get("week_board"):
        return _sanitize_league(empty_body, [])
    prompt = _build_league_weekly_prompt(
        league_input, issue_date, prior_context
    ) + forbid_note(forbid_tokens) + (extra_note or "")
    data = _complete_json(
        client,
        prompt,
        max_tokens=2000,
        label="league weekly",
        fallback={"body": empty_body, "footnotes": []},
        system=league_weekly_system(),
    )
    return _sanitize_league(
        (data.get("body") or empty_body).strip(),
        data.get("footnotes") or [],
        data,
    )


def compose_issue_weekly(
    teams: list[Team],
    weekly_issue_date: date,
    slug_to_id: dict[str, str],
    *,
    prior_context: str = "",
    prior_by_slug: dict[str, str] | None = None,
) -> tuple[dict, list[dict]]:
    from .weekly_input import build_league_weekly_input, build_team_weekly_input

    api_key = os.getenv("ANTHROPIC_API_KEY")
    if not api_key:
        raise RuntimeError("ANTHROPIC_API_KEY required for compose")
    client = anthropic.Anthropic(api_key=api_key)

    league_input = build_league_weekly_input(weekly_issue_date, slug_to_id)
    league = compose_league_section_weekly(
        client, league_input, weekly_issue_date, prior_context=prior_context
    )

    sections: list[dict] = []
    sort = 0
    for _div, div_teams in division_groups(teams).items():
        for team in div_teams:
            sort += 1
            team_input = build_team_weekly_input(
                team, weekly_issue_date, teams, slug_to_id
            )
            section = compose_team_section_weekly(
                client,
                team,
                team_input,
                weekly_issue_date,
                prior_context=(prior_by_slug or {}).get(team.slug, ""),
            )
            section["sort_order"] = sort
            section["team_slug"] = team.slug
            sections.append(section)
    return league, sections


def compose_team_section(
    client: anthropic.Anthropic,
    team: Team,
    clusters: list[dict],
    issue_date: date,
    *,
    prior_context: str = "",
    forbid_tokens: list[str] | None = None,
) -> dict:
    if not clusters:
        return normalize_composed_section(
            {
                "intro_paragraphs": None,
                "rookie_paragraph": "No rookie-specific updates in the last 24 hours.",
                "activity_markdown": "_No verified updates in the last 24 hours._",
                "talk_markdown": "",
                "fantasy_markdown": QUIET_FANTASY,
                "footnotes": [],
                "tags": [],
                "flags": ["empty:collector"],
                "is_empty": True,
                "empty_reason": "No items collected for this team in the window.",
            }
        )

    from .recovery import forbid_note

    prompt = _build_team_prompt(team, clusters, issue_date, prior_context) + forbid_note(
        forbid_tokens
    )
    data = _complete_json(
        client,
        prompt,
        max_tokens=TEAM_MAX_TOKENS,
        label=f"{team.slug} daily",
        fallback={
            "intro_paragraphs": None,
            "rookie_paragraph": "",
            "activity_markdown": "",
            "talk_markdown": "",
            "fantasy_markdown": "",
            "footnotes": [],
            "tags": ["needs-review"],
            "flags": ["parse:error"],
            "is_empty": False,
            "empty_reason": "Compose response was not valid JSON after 3 attempts.",
        },
    )
    data.setdefault("is_empty", False)
    data.setdefault("flags", [])
    if (data.get("metadata") or {}).get("needs_review"):
        data["flags"].append("review:suggested")
    return normalize_composed_section(data)


def compose_league_section(
    client: anthropic.Anthropic,
    league_clusters: list[dict],
    issue_date: date,
    *,
    prior_context: str = "",
    forbid_tokens: list[str] | None = None,
) -> dict:
    from .recovery import forbid_note

    empty_body = (
        "No league-wide headlines in today's feed. Team sections below cover "
        "OTAs, depth charts, injuries, and roster moves for all 32 clubs."
    )
    if not league_clusters:
        return _sanitize_league(empty_body, [])
    prompt = _build_league_prompt(league_clusters, issue_date, prior_context) + forbid_note(
        forbid_tokens
    )
    data = _complete_json(
        client,
        prompt,
        max_tokens=600,
        label="league daily",
        fallback={"body": empty_body, "footnotes": []},
    )
    return _sanitize_league(
        (data.get("body") or empty_body).strip(),
        data.get("footnotes") or [],
    )


def compose_issue(
    teams: list[Team],
    clusters_by_slug: dict[str, list[dict]],
    league_clusters: list[dict],
    issue_date: date,
    *,
    prior_context: str = "",
) -> tuple[dict, list[dict]]:
    api_key = os.getenv("ANTHROPIC_API_KEY")
    if not api_key:
        raise RuntimeError("ANTHROPIC_API_KEY required for compose")
    client = anthropic.Anthropic(api_key=api_key)

    league = compose_league_section(
        client, league_clusters, issue_date, prior_context=prior_context
    )

    sections: list[dict] = []
    sort = 0
    for _div, div_teams in division_groups(teams).items():
        for team in div_teams:
            sort += 1
            section = compose_team_section(
                client,
                team,
                clusters_by_slug.get(team.slug, []),
                issue_date,
                prior_context=prior_context,
            )
            section["sort_order"] = sort
            section["team_slug"] = team.slug
            sections.append(section)
    return league, sections
