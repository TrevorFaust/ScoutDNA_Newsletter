"""Compare weekly prose to that week's final scores.

The model sometimes copies the right point total and still names the wrong
winner. This checks win/loss verbs against team_week_results before a draft
is saved, and tells the recompose pass the result it has to use.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date

from .teams import Team

_AMBIGUOUS_CITIES = {"new york", "los angeles"}
_SCORE = re.compile(r"\b(\d{1,2})\s*[-–]\s*(\d{1,2})\b")
_OTHER_WEEK = re.compile(r"\bweek\s+(\d+)\b", re.I)
_RECORD_PREFIX = re.compile(
    r"(?:\bto|\bat|\brecord\b|\bsitting\b|\bimprov\w*|\bmoved\b|\bdropp\w*|\bfall\w*|\bfell)\s*$",
    re.I,
)
_WIN = re.compile(
    r"\b(?:beat|beats|beating|edged|edging|upset|upsets|upsetting|stunned|stunning|"
    r"routed|routing|topped|topping|downed|defeated|defeating|knocked off|knocking off|"
    r"held off|holding off|rolled past|rolling past|blew out|blown out|handled|handling|"
    r"survived|outlasted|got past|took down|win over|win against|victory over|"
    r"victory against|rout of)\b",
    re.I,
)
_LOSS = re.compile(
    r"\b(?:lost to|losing to|fell to|falling to|loss to|defeat to|"
    r"dropped a \d{1,2}\s*[-–]\s*\d{1,2} decision (?:to|at)|"
    r"dropped a decision (?:to|at))\b",
    re.I,
)
_HANDED = re.compile(r"\bhanded\b", re.I)
_PUT_UP = re.compile(r"\bput up\s+(\d{1,3})\s+on\b", re.I)
_WON_SCORE = re.compile(r"\bwon\s+(\d{1,2})\s*[-–]\s*(\d{1,2})\b", re.I)
_LOST_SCORE = re.compile(r"\blost\s+(\d{1,2})\s*[-–]\s*(\d{1,2})\b", re.I)
_SCORE_WIN = re.compile(r"\b(\d{1,2})\s*[-–]\s*(\d{1,2})\s+win\b", re.I)
_SCORE_LOSS = re.compile(r"\b(\d{1,2})\s*[-–]\s*(\d{1,2})\s+loss\b", re.I)
_SKIP_HISTORY = ("last week", "a week ago", "earlier this season", "a week earlier")
_BEFORE_WORDS = 8
_AFTER_WORDS = 6


@dataclass(frozen=True)
class WeekGame:
    winner: str
    loser: str
    winner_pts: int
    loser_pts: int

    @property
    def tie(self) -> bool:
        return self.winner_pts == self.loser_pts

    def points_for(self, abbr: str) -> int | None:
        if abbr == self.winner:
            return self.winner_pts
        if abbr == self.loser:
            return self.loser_pts
        return None


@dataclass(frozen=True)
class ResultMiss:
    """One sentence that names the wrong winner or the wrong score."""

    where: str
    detail: str
    correction: str


@dataclass(frozen=True)
class _Mention:
    abbr: str
    start: int
    end: int


def load_week_games(issue_date: date) -> list[WeekGame]:
    """Finals for the recap week only. One row per game, winner listed first."""
    from .compose_context import USAGE_SEASON, _canon_team
    from .db import get_client
    from .weekly_window import nfl_week_number

    week = nfl_week_number(issue_date)
    if not week:
        return []
    rows = (
        get_client()
        .table("team_week_results")
        .select("team_abbr, opponent_abbr, home, points_for, points_against")
        .eq("season", USAGE_SEASON)
        .eq("season_type", "REG")
        .eq("week", week)
        .eq("home", True)
        .not_.is_("points_for", "null")
        .execute()
        .data
        or []
    )
    games: list[WeekGame] = []
    for row in rows:
        home = _canon_team(row.get("team_abbr") or "")
        away = _canon_team(row.get("opponent_abbr") or "")
        try:
            home_pts = int(row["points_for"])
            away_pts = int(row["points_against"])
        except (TypeError, ValueError):
            continue
        if home_pts >= away_pts:
            games.append(WeekGame(home, away, home_pts, away_pts))
        else:
            games.append(WeekGame(away, home, away_pts, home_pts))
    return games


def result_note(misses: list[ResultMiss]) -> str:
    if not misses:
        return ""
    lines = " ".join(dict.fromkeys(m.correction for m in misses))
    return (
        "\n\nRETRY (hard): a win or a score contradicts the week's results. "
        f"{lines} Use that result. Do not swap the winner.\n"
    )


def result_claim_errors(
    text: str,
    games: list[WeekGame],
    teams: list[Team],
    *,
    week: int | None,
    where: str,
) -> list[ResultMiss]:
    """Win/loss lines whose winner or score is not this week's final."""
    if not text or not games:
        return []
    by_pair = {frozenset((g.winner, g.loser)): g for g in games}
    names = {t.abbrev.upper(): t.name for t in teams}
    mentions_re = _mention_re(teams)
    misses: list[ResultMiss] = []
    seen: set[str] = set()
    for sentence in _sentences(text):
        if _skip_sentence(sentence, week):
            continue
        mentions = _mentions(sentence, mentions_re)
        if len({m.abbr for m in mentions}) < 1:
            continue
        for miss in _sentence_misses(sentence, mentions, by_pair, names, where):
            if miss.detail in seen:
                continue
            seen.add(miss.detail)
            misses.append(miss)
    return misses


def _mention_re(teams: list[Team]) -> re.Pattern[str]:
    aliases: list[tuple[str, str]] = []
    for team in teams:
        abbr = team.abbrev.upper()
        aliases.append((team.name.lower(), abbr))
        nick = team.name.split()[-1].lower()
        aliases.append((nick, abbr))
        city = " ".join(team.name.split()[:-1]).lower()
        if city and city not in _AMBIGUOUS_CITIES:
            aliases.append((city, abbr))
    aliases.sort(key=lambda item: len(item[0]), reverse=True)
    _mention_re.lookup = {alias: abbr for alias, abbr in aliases}  # type: ignore[attr-defined]
    pattern = "|".join(re.escape(alias) for alias, _ in aliases)
    return re.compile(rf"\b(?:{pattern})\b", re.I)


def _mentions(sentence: str, pattern: re.Pattern[str]) -> list[_Mention]:
    lookup: dict[str, str] = _mention_re.lookup  # type: ignore[attr-defined]
    found: list[_Mention] = []
    for match in pattern.finditer(sentence):
        found.append(
            _Mention(lookup[match.group(0).lower()], match.start(), match.end())
        )
    return found


def _sentences(text: str) -> list[str]:
    parts = re.split(r"(?<=[.!?])\s+|\n+", text)
    return [part.strip() for part in parts if part.strip()]


def _skip_sentence(sentence: str, week: int | None) -> bool:
    low = sentence.lower()
    if any(phrase in low for phrase in _SKIP_HISTORY):
        return True
    if week is None:
        return False
    for match in _OTHER_WEEK.finditer(sentence):
        if int(match.group(1)) != week:
            return True
    return False


def _words_between(text: str, end: int, start: int) -> int:
    return len(text[end:start].split())


def _nearest_before(mentions: list[_Mention], pos: int, text: str) -> _Mention | None:
    prior = [m for m in mentions if m.end <= pos]
    if not prior:
        return None
    chosen = prior[-1]
    if _words_between(text, chosen.end, pos) > _BEFORE_WORDS:
        return None
    return chosen


def _nearest_after(mentions: list[_Mention], pos: int, text: str) -> _Mention | None:
    later = [m for m in mentions if m.start >= pos]
    if not later:
        return None
    chosen = later[0]
    if _words_between(text, pos, chosen.start) > _AFTER_WORDS:
        return None
    return chosen


def _is_record(text: str, match: re.Match[str]) -> bool:
    prefix = text[max(0, match.start() - 24) : match.start()]
    return _RECORD_PREFIX.search(prefix) is not None


def _score_near(text: str, start: int, end: int) -> tuple[int, int] | None:
    for match in _SCORE.finditer(text, start, end):
        if _is_record(text, match):
            continue
        return int(match.group(1)), int(match.group(2))
    return None


def _sentence_misses(
    sentence: str,
    mentions: list[_Mention],
    by_pair: dict[frozenset[str], WeekGame],
    names: dict[str, str],
    where: str,
) -> list[ResultMiss]:
    misses: list[ResultMiss] = []
    claims: list[tuple[_Mention, _Mention, str]] = []

    def add(subject: _Mention | None, obj: _Mention | None, kind: str) -> None:
        if subject is None or obj is None or subject.abbr == obj.abbr:
            return
        if frozenset((subject.abbr, obj.abbr)) not in by_pair:
            return
        claims.append((subject, obj, kind))

    for match in _WIN.finditer(sentence):
        if re.match(r"\s*\d", sentence[match.end() :]):
            continue
        add(
            _nearest_before(mentions, match.start(), sentence),
            _nearest_after(mentions, match.end(), sentence),
            "win",
        )
    for match in _LOSS.finditer(sentence):
        if re.match(r"\s*\d", sentence[match.end() :]):
            continue
        add(
            _nearest_before(mentions, match.start(), sentence),
            _nearest_after(mentions, match.end(), sentence),
            "loss",
        )
    for match in _HANDED.finditer(sentence):
        obj = _nearest_after(mentions, match.end(), sentence)
        if obj is None:
            continue
        tail = sentence[obj.end : obj.end + 40]
        if not re.match(r"\s+(?:a\s+)?(?:\d{1,2}\s*[-–]\s*\d{1,2}\s+)?loss\b", tail, re.I):
            continue
        add(_nearest_before(mentions, match.start(), sentence), obj, "win")
    for match in list(_WON_SCORE.finditer(sentence)) + list(_SCORE_WIN.finditer(sentence)):
        _solo_result(
            misses, sentence, mentions, by_pair, names, where, match, "win",
            int(match.group(1)), int(match.group(2)),
        )
    for match in list(_LOST_SCORE.finditer(sentence)) + list(_SCORE_LOSS.finditer(sentence)):
        _solo_result(
            misses, sentence, mentions, by_pair, names, where, match, "loss",
            int(match.group(1)), int(match.group(2)),
        )
    for match in _PUT_UP.finditer(sentence):
        subject = _nearest_before(mentions, match.start(), sentence)
        obj = _nearest_after(mentions, match.end(), sentence)
        if subject is None or obj is None:
            continue
        game = by_pair.get(frozenset((subject.abbr, obj.abbr)))
        if game is None or game.tie:
            continue
        scored = int(match.group(1))
        actual = game.points_for(subject.abbr)
        if actual is not None and scored != actual:
            misses.append(
                _miss(
                    where,
                    names,
                    game,
                    f"{names.get(subject.abbr, subject.abbr)} put up {scored}, "
                    f"but scored {actual}",
                )
            )

    seen_pairs: set[tuple[str, str, str]] = set()
    for subject, obj, kind in claims:
        key = (subject.abbr, obj.abbr, kind)
        if key in seen_pairs:
            continue
        seen_pairs.add(key)
        game = by_pair[frozenset((subject.abbr, obj.abbr))]
        claimed = subject.abbr if kind == "win" else obj.abbr
        if game.tie:
            misses.append(
                _miss(
                    where,
                    names,
                    game,
                    f"{names.get(subject.abbr, subject.abbr)} and "
                    f"{names.get(obj.abbr, obj.abbr)} tied "
                    f"{game.winner_pts}-{game.loser_pts}",
                )
            )
            continue
        if claimed != game.winner:
            winner = names.get(game.winner, game.winner)
            loser = names.get(game.loser, game.loser)
            misses.append(
                _miss(
                    where,
                    names,
                    game,
                    f"prose says {names.get(claimed, claimed)} won; "
                    f"{winner} beat {loser} {game.winner_pts}-{game.loser_pts}",
                )
            )
            continue
        span_end = max(subject.end, obj.end) + 24
        score = _score_near(sentence, min(subject.start, obj.start), span_end)
        if score is None:
            continue
        if {score[0], score[1]} != {game.winner_pts, game.loser_pts}:
            misses.append(
                _miss(
                    where,
                    names,
                    game,
                    f"prose score is {score[0]}-{score[1]}; "
                    f"the final was {game.winner_pts}-{game.loser_pts}",
                )
            )
    return misses


def _game_for(
    abbr: str,
    by_pair: dict[frozenset[str], WeekGame],
    score: tuple[int, int] | None = None,
) -> WeekGame | None:
    hits = [game for game in by_pair.values() if abbr in (game.winner, game.loser)]
    if score is not None:
        matched = [
            game for game in hits if {game.winner_pts, game.loser_pts} == set(score)
        ]
        if len(matched) == 1:
            return matched[0]
    if len(hits) == 1:
        return hits[0]
    return None


def _result_subject(
    sentence: str,
    match: re.Match[str],
    mentions: list[_Mention],
    game: WeekGame,
) -> _Mention | None:
    """The club the win/loss word is about, not the opponent it traveled to."""
    near = _nearest_before(mentions, match.start(), sentence)
    if near is None:
        return None
    other_abbr = game.loser if near.abbr == game.winner else game.winner
    earlier = [m for m in mentions if m.abbr == other_abbr and m.end <= near.start]
    prefix = sentence[max(0, near.start - 16) : near.start]
    if earlier and re.search(r"\b(?:to|against|at|versus|vs\.?)\s*$", prefix, re.I):
        return earlier[-1]
    return near


def _solo_result(
    misses: list[ResultMiss],
    sentence: str,
    mentions: list[_Mention],
    by_pair: dict[frozenset[str], WeekGame],
    names: dict[str, str],
    where: str,
    match: re.Match[str],
    kind: str,
    left: int,
    right: int,
) -> None:
    """'won 23-20' or 'a 23-20 loss', including 'went to X and won'."""
    if _is_record(sentence, match):
        return
    near = _nearest_before(mentions, match.start(), sentence)
    if near is None:
        return
    game = _game_for(near.abbr, by_pair, (left, right))
    if game is None:
        return
    subject = _result_subject(sentence, match, mentions, game)
    if subject is None or {left, right} != {game.winner_pts, game.loser_pts}:
        return
    claimed_win = kind == "win"
    if game.tie or claimed_win != (subject.abbr == game.winner):
        misses.append(
            _miss(
                where,
                names,
                game,
                f"{names.get(subject.abbr, subject.abbr)} marked as a "
                f"{'win' if claimed_win else 'loss'}; "
                f"the final was {game.winner_pts}-{game.loser_pts}",
            )
        )


def _miss(
    where: str,
    names: dict[str, str],
    game: WeekGame,
    detail: str,
) -> ResultMiss:
    if game.tie:
        correction = (
            f"{names.get(game.winner, game.winner)} and "
            f"{names.get(game.loser, game.loser)} tied "
            f"{game.winner_pts}-{game.loser_pts}."
        )
    else:
        correction = (
            f"{names.get(game.winner, game.winner)} beat "
            f"{names.get(game.loser, game.loser)} "
            f"{game.winner_pts}-{game.loser_pts}. "
            f"{names.get(game.winner, game.winner)} won."
        )
    return ResultMiss(where=where, detail=detail, correction=correction)


def _self_check() -> None:
    """Offline examples from the Week 10 Chargers miss and the lines around it."""
    from .teams import load_teams

    teams = load_teams()
    games = [
        WeekGame("LAC", "BAL", 23, 20),
        WeekGame("JAX", "TEN", 40, 23),
        WeekGame("CLE", "HOU", 27, 24),
        WeekGame("KC", "ATL", 35, 13),
        WeekGame("WAS", "NYG", 24, 21),
        WeekGame("SF", "DAL", 46, 40),
        WeekGame("DAL", "TEN", 51, 30),
        WeekGame("CAR", "BAL", 35, 33),
        WeekGame("CAR", "NO", 20, 17),
        WeekGame("DET", "NE", 35, 10),
    ]
    bad = (
        "The Los Angeles Chargers lost to Baltimore 23-20 on Monday night "
        "despite Justin Herbert returning from a finger injury, dropping LA to 1-8."
    )
    good = [
        "The Los Angeles Chargers beat Baltimore 23-20 on Monday night for their first win of the season.",
        "Los Angeles stunned Baltimore 23-20 on the road Monday night.",
        "Baltimore dropped a 23-20 decision to the Los Angeles Chargers on Monday Night Football at home.",
        "Jacksonville beat Tennessee 40-23 to improve to 7-2.",
        "Cleveland upset Houston 27-24, and Carolina edged New Orleans 20-17.",
        "Kansas City stayed neck-and-neck with the Broncos, beating Atlanta 35-13 to match their record at 7-2.",
        "Houston dropped a 27-24 decision at Cleveland on Sunday.",
        "Washington edging the Giants 24-21.",
        "Carolina handed Baltimore a 35-33 loss on Sunday.",
        "The Cowboys put up 51 on Tennessee.",
        "San Francisco stayed dominant with a 46-40 win over Dallas.",
        "The Chargers won 23-20.",
        "Carolina went to New Orleans and won 20-17, moving to 4-5.",
        "New England traveled to Munich for a neutral-site game against Detroit and came home with a 35-10 loss.",
    ]
    solo_bad = "Baltimore won 23-20 on Monday night."
    misses = result_claim_errors(bad, games, teams, week=10, where="league")
    if not misses:
        raise SystemExit(f"missed the Chargers loss line: {bad}")
    if "Chargers won" not in misses[0].correction and "Chargers beat" not in misses[0].correction:
        raise SystemExit(f"correction did not name the winner: {misses[0]}")
    flipped = result_claim_errors(
        "Houston beat Cleveland 27-24 at home.",
        games,
        teams,
        week=10,
        where="league",
    )
    if not flipped:
        raise SystemExit("missed a flipped Houston win")
    solo = result_claim_errors(solo_bad, games, teams, week=10, where="league")
    if not solo:
        raise SystemExit("missed a solo 'won' line for the losing club")
    for line in good:
        found = result_claim_errors(line, games, teams, week=10, where="league")
        if found:
            raise SystemExit(f"false positive: {line}\n  {found[0].detail}")
    print(f"score check ok ({len(good)} clean lines, Chargers miss caught)")


if __name__ == "__main__":
    _self_check()
