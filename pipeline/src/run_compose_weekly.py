"""Compose Tuesday weekly recap from collected items (prior Tue–Mon PT)."""
import argparse
import os
from datetime import date, datetime

import anthropic

from .compose import (
    activate_compose_usage,
    compose_issue_weekly,
    compose_league_section_weekly,
    compose_team_section_weekly,
    format_compose_usage,
    scrub_internal_flag_names,
)
from .score_check import (
    ResultMiss,
    load_week_games,
    result_claim_errors,
    result_note,
)
from .recovery import (
    ATTEMPTS,
    exhausted_message,
    leak_hits,
    scrub_section,
    split_leak_hits,
)
from .config import TZ
from .db import get_client
from .storage import (
    _issue_title,
    ensure_issue,
    fetch_prior_weekly_briefs,
    fetch_team_id_map,
    log_pipeline_run,
    save_sections,
    weekly_compose_block,
)
from .roster_check import load_roster_index, section_roster_flags
from .tables import ISSUES
from .teams import division_groups, load_teams
from .weekly_input import build_league_weekly_input, build_team_weekly_input
from .weekly_window import (
    content_dates_for_week,
    daily_issue_dates_for_week,
    is_weekly_issue_day,
    nfl_week_number,
)


def default_weekly_issue_date() -> date:
    return datetime.now(TZ).date()


def _replace_team_section(
    sections: list[dict],
    slug: str,
    new_section: dict,
) -> None:
    for index, sec in enumerate(sections):
        if sec.get("team_slug") != slug:
            continue
        new_section["sort_order"] = sec.get("sort_order")
        new_section["team_slug"] = slug
        sections[index] = new_section
        return
    new_section["team_slug"] = slug
    sections.append(new_section)


def _repair_weekly_leaks(
    client: anthropic.Anthropic,
    teams: list,
    sections: list[dict],
    league_text: str | None,
    league_footnotes: list | None,
    issue_date: date,
    slug_to_id: dict[str, str],
    prior_by_slug: dict[str, str],
    *,
    allow_league: bool,
    league_prior: str = "",
) -> tuple[str | None, list | None]:
    """Recompose only the sections that still contain internal field names."""
    errors: list[str] = []
    for attempt in range(1, ATTEMPTS + 1):
        for sec in sections:
            scrub_section(sec)
        if league_text:
            league_text = scrub_internal_flag_names(league_text)
        hits = leak_hits(sections, league_text if allow_league else None)
        if not hits:
            return league_text, league_footnotes
        summary = ", ".join(hits[:20])
        errors.append(summary)
        print(
            f"[recover] weekly compose attempt {attempt}/{ATTEMPTS} still has leaked tokens: {summary}",
            flush=True,
        )
        if attempt == ATTEMPTS:
            raise RuntimeError(exhausted_message("weekly compose", errors))
        by_slug, league_tokens = split_leak_hits(hits)
        team_by_slug = {team.slug: team for team in teams}
        for slug, tokens in by_slug.items():
            team = team_by_slug.get(slug)
            if team is None:
                continue
            print(
                f"[recover] recomposing {slug} without {', '.join(sorted(tokens))}",
                flush=True,
            )
            team_input = build_team_weekly_input(team, issue_date, teams, slug_to_id)
            section = compose_team_section_weekly(
                client,
                team,
                team_input,
                issue_date,
                prior_context=prior_by_slug.get(slug, ""),
                forbid_tokens=sorted(tokens),
            )
            _replace_team_section(sections, slug, section)
        if allow_league and league_tokens:
            print(
                "[recover] recomposing league section without "
                + ", ".join(sorted(league_tokens)),
                flush=True,
            )
            league_input = build_league_weekly_input(issue_date, slug_to_id)
            league = compose_league_section_weekly(
                client,
                league_input,
                issue_date,
                prior_context=league_prior,
                forbid_tokens=sorted(league_tokens),
            )
            league_text = league["body"]
            league_footnotes = league.get("footnotes") or []
    raise RuntimeError(exhausted_message("weekly compose", errors))


def _section_prose(section: dict) -> str:
    return "\n".join(
        part
        for part in (
            section.get("intro_paragraphs") or "",
            section.get("fantasy_markdown") or "",
        )
        if part
    )


def _league_prose(league: dict) -> str:
    parts = [
        league.get("body") or "",
        league.get("hook") or "",
        league.get("deck") or "",
    ]
    parts.extend(league.get("storylines") or [])
    return "\n".join(part for part in parts if part)


def _collect_result_misses(
    sections: list[dict],
    league: dict | None,
    games: list,
    teams: list,
    week: int | None,
) -> tuple[dict[str, list[ResultMiss]], list[ResultMiss]]:
    by_slug: dict[str, list[ResultMiss]] = {}
    for section in sections:
        slug = section.get("team_slug") or ""
        misses = result_claim_errors(
            _section_prose(section),
            games,
            teams,
            week=week,
            where=slug,
        )
        if misses:
            by_slug[slug] = misses
    league_misses: list[ResultMiss] = []
    if league is not None:
        league_misses = result_claim_errors(
            _league_prose(league),
            games,
            teams,
            week=week,
            where="league",
        )
    return by_slug, league_misses


def _repair_weekly_results(
    client: anthropic.Anthropic,
    teams: list,
    sections: list[dict],
    league: dict | None,
    issue_date: date,
    slug_to_id: dict[str, str],
    prior_by_slug: dict[str, str],
    *,
    league_prior: str = "",
) -> dict | None:
    """Recompose any section that names the wrong winner or the wrong score.

    Returns the league dict when the opener was rewritten, otherwise the same
    dict that was passed in.
    """
    games = load_week_games(issue_date)
    week = nfl_week_number(issue_date)
    if not games:
        return league
    team_by_slug = {team.slug: team for team in teams}
    for attempt in range(1, 3):
        by_slug, league_misses = _collect_result_misses(
            sections, league, games, teams, week
        )
        if not by_slug and not league_misses:
            return league
        summary = "; ".join(
            miss.detail
            for misses in (*by_slug.values(), league_misses)
            for miss in misses
        )
        print(
            f"[score] result check {attempt}/2: {summary}",
            flush=True,
        )
        for slug, misses in by_slug.items():
            team = team_by_slug.get(slug)
            if team is None:
                continue
            print(f"[score] recomposing {slug}", flush=True)
            section = compose_team_section_weekly(
                client,
                team,
                build_team_weekly_input(team, issue_date, teams, slug_to_id),
                issue_date,
                prior_context=prior_by_slug.get(slug, ""),
                extra_note=result_note(misses),
            )
            scrub_section(section)
            _replace_team_section(sections, slug, section)
        if league is not None and league_misses:
            print("[score] recomposing league opener", flush=True)
            rebuilt = compose_league_section_weekly(
                client,
                build_league_weekly_input(issue_date, slug_to_id),
                issue_date,
                prior_context=league_prior,
                extra_note=result_note(league_misses),
            )
            if rebuilt.get("body"):
                rebuilt["body"] = scrub_internal_flag_names(rebuilt["body"])
            league = rebuilt
    by_slug, league_misses = _collect_result_misses(
        sections, league, games, teams, week
    )
    if by_slug or league_misses:
        summary = "; ".join(
            miss.detail
            for misses in (*by_slug.values(), league_misses)
            for miss in misses
        )
        raise RuntimeError(
            f"weekly results still contradict the scoreboard after 2 repairs: {summary}"
        )
    return league


def _header_fields(league: dict) -> dict:
    return {
        key: league[key]
        for key in ("edition_title", "hook", "deck", "storylines")
        if league.get(key)
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Compose Tuesday weekly recap")
    parser.add_argument(
        "--date",
        type=str,
        help="Weekly issue date (Tuesday YYYY-MM-DD). Default: today PT.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Allow compose even if issue date is not a Tuesday (backfill).",
    )
    parser.add_argument(
        "--team",
        type=str,
        help="Recompose only these team slug(s), comma-separated (e.g. dallas-cowboys).",
    )
    parser.add_argument(
        "--league",
        action="store_true",
        help="Recompose only the league-wide opener and edition header (edition title, hook, deck, storylines).",
    )
    args = parser.parse_args()

    issue_date = date.fromisoformat(args.date) if args.date else default_weekly_issue_date()
    if not is_weekly_issue_day(issue_date) and not args.force:
        raise SystemExit(
            f"Weekly issue date must be a Tuesday (got {issue_date}). Use --force for backfill."
        )

    teams = load_teams()
    compose_slugs: set[str] | None = None
    if args.team:
        compose_slugs = set()
        for token in args.team.split(","):
            token = token.strip()
            if not token:
                continue
            match = [t for t in teams if t.slug == token or t.abbrev == token]
            if not match:
                raise SystemExit(f"Unknown team: {token}. Use slug like dallas-cowboys")
            compose_slugs.add(match[0].slug)

    if not args.force and not compose_slugs and not args.league:
        block = weekly_compose_block(issue_date)
        if block:
            print(f"Weekly compose skipped for {issue_date}: {block}.")
            return

    slug_to_id = fetch_team_id_map()
    week_start, week_end = content_dates_for_week(issue_date)
    daily_dates = daily_issue_dates_for_week(issue_date)

    log_pipeline_run(
        "compose",
        issue_date,
        "started",
        details={
            "mode": "weekly",
            "teams": sorted(compose_slugs) if compose_slugs else "all",
            "content_start": week_start.isoformat(),
            "content_end": week_end.isoformat(),
            "daily_issue_dates": [d.isoformat() for d in daily_dates],
        },
    )

    league_prior, prior_by_slug = fetch_prior_weekly_briefs(issue_date)
    ledger = activate_compose_usage()

    try:
        issue = ensure_issue(issue_date, "weekly")
        issue_id = issue["id"]
        sb = get_client()

        api_key = os.getenv("ANTHROPIC_API_KEY")
        if not api_key:
            raise RuntimeError("ANTHROPIC_API_KEY required for compose")
        client = anthropic.Anthropic(api_key=api_key)

        league_header: dict = {}
        if args.league:
            league = compose_league_section_weekly(
                client,
                build_league_weekly_input(issue_date, slug_to_id),
                issue_date,
                prior_context=league_prior,
            )
            league = _repair_weekly_results(
                client,
                teams,
                [],
                league,
                issue_date,
                slug_to_id,
                prior_by_slug,
                league_prior=league_prior,
            )
            sb.table(ISSUES).update(
                {
                    "league_section": league["body"],
                    "league_footnotes": league.get("footnotes") or [],
                    **_header_fields(league),
                }
            ).eq("id", issue_id).execute()
            if league.get("edition_title"):
                print(
                    f"[weekly] edition title: {league['edition_title']}",
                    flush=True,
                )
            print(f"[weekly] league opener updated for {issue_date}", flush=True)
            return

        league = None
        if compose_slugs:
            sections = []
            sort = 0
            for _div, div_teams in division_groups(teams).items():
                for team in div_teams:
                    sort += 1
                    if team.slug not in compose_slugs:
                        continue
                    team_input = build_team_weekly_input(
                        team, issue_date, teams, slug_to_id
                    )
                    section = compose_team_section_weekly(
                        client,
                        team,
                        team_input,
                        issue_date,
                        prior_context=prior_by_slug.get(team.slug, ""),
                    )
                    section["sort_order"] = sort
                    section["team_slug"] = team.slug
                    sections.append(section)
            league_text = None
            league_footnotes = None
        else:
            league, sections = compose_issue_weekly(
                teams,
                issue_date,
                slug_to_id,
                prior_context=league_prior,
                prior_by_slug=prior_by_slug,
            )
            league_text = league["body"]
            league_footnotes = league.get("footnotes") or []
            league_header = _header_fields(league)

        league_text, league_footnotes = _repair_weekly_leaks(
            client,
            teams,
            sections,
            league_text,
            league_footnotes,
            issue_date,
            slug_to_id,
            prior_by_slug,
            allow_league=league_text is not None,
            league_prior=league_prior,
        )
        if league is not None and league_text is not None:
            league["body"] = league_text
            league["footnotes"] = league_footnotes or []
        league = _repair_weekly_results(
            client,
            teams,
            sections,
            league,
            issue_date,
            slug_to_id,
            prior_by_slug,
            league_prior=league_prior,
        )
        if league is not None:
            league_text = league.get("body")
            league_footnotes = league.get("footnotes") or []
            league_header = _header_fields(league)

        sb.table(ISSUES).update({"title": _issue_title(issue_date, "weekly")}).eq(
            "id", issue_id
        ).execute()

        try:
            roster_index = load_roster_index()
        except Exception as exc:
            print(f"[weekly] roster check skipped: {exc}", flush=True)
            roster_index = {}
        abbr_by_slug = {t.slug: t.abbrev.upper() for t in teams}

        sb_sections = []
        for sec in sections:
            team_id = slug_to_id.get(sec["team_slug"])
            if not team_id:
                continue
            if roster_index and sec["team_slug"] in abbr_by_slug:
                roster_flags = section_roster_flags(
                    f"{sec.get('intro_paragraphs') or ''}\n{sec.get('fantasy_markdown') or ''}",
                    abbr_by_slug[sec["team_slug"]],
                    roster_index,
                )
                if roster_flags:
                    print(f"[weekly] {sec['team_slug']}: {'; '.join(roster_flags)}", flush=True)
                    sec["flags"] = [*(sec.get("flags") or []), *roster_flags]
            sb_sections.append(
                {
                    "team_id": team_id,
                    "intro_paragraphs": sec.get("intro_paragraphs"),
                    "rookie_paragraph": "",
                    "activity_markdown": "",
                    "talk_markdown": "",
                    "fantasy_markdown": sec.get("fantasy_markdown"),
                    "footnotes": sec.get("footnotes", []),
                    "tags": sec.get("tags", []),
                    "flags": sec.get("flags", []),
                    "is_empty": sec.get("is_empty", False),
                    "empty_reason": sec.get("empty_reason"),
                    "sort_order": sec["sort_order"],
                }
            )

        issue_update: dict = {"status": "in_review"}
        if league_text is not None:
            issue_update["league_section"] = league_text
            issue_update["league_footnotes"] = league_footnotes or []
            issue_update.update(league_header)
        sb.table(ISSUES).update(issue_update).eq("id", issue_id).execute()
        save_sections(issue_id, sb_sections)

        teams_with_content = sum(1 for s in sections if not s.get("is_empty"))
        log_pipeline_run(
            "compose",
            issue_date,
            "success",
            teams_with_items=teams_with_content,
            details={
                "mode": "weekly",
                "teams": sorted(compose_slugs) if compose_slugs else "all",
            },
        )
        slug = f"{issue_date.isoformat()}-weekly"
        if compose_slugs:
            print(
                f"Weekly team recompose ready for {', '.join(sorted(compose_slugs))} "
                f"— review at /admin/review/{slug}"
            )
        else:
            print(f"Weekly draft ready for {issue_date} — review at /admin/review/{slug}")
    except Exception as e:
        log_pipeline_run(
            "compose", issue_date, "failed", error_message=str(e), details={"mode": "weekly"}
        )
        raise
    finally:
        print(format_compose_usage(ledger), flush=True)


if __name__ == "__main__":
    main()
