import { createServerClient } from "@/lib/supabase";
import type { UsageSeasonType } from "@/lib/playerUsage";

export type TeamGame = {
  week: number;
  /** Site abbrev (LAR, WAS, ARI), uppercase. */
  opponent: string;
  home: boolean | null;
  pointsFor: number | null;
  pointsAgainst: number | null;
  result: "W" | "L" | "T" | null;
};

/** Keyed by site abbrev (LAR, WAS, ARI), uppercase. */
export type TeamGamesByTeam = Record<string, TeamGame[]>;

const SITE_ABBREV: Record<string, string> = { LA: "LAR", AZ: "ARI", WSH: "WAS" };

export function siteTeamAbbrev(abbrev: string) {
  const upper = abbrev.toUpperCase();
  return SITE_ABBREV[upper] ?? upper;
}

type ResultRow = {
  week: number;
  team_abbr: string;
  opponent_abbr: string;
  home: boolean | null;
  points_for: number | null;
  points_against: number | null;
  result: "W" | "L" | "T" | null;
};

const TTL_MS = 5 * 60 * 1000;
const cache = new Map<string, { expires: number; value: Promise<TeamGamesByTeam> }>();

/** Every scheduled game for the slice. Opponents only; filter to played weeks at the call site. */
export function fetchTeamGames(
  season: number,
  seasonType: UsageSeasonType
): Promise<TeamGamesByTeam> {
  const key = `${season}:${seasonType}`;
  const hit = cache.get(key);
  if (hit && hit.expires > Date.now()) return hit.value;
  const value = loadTeamGames(season, seasonType);
  cache.set(key, { expires: Date.now() + TTL_MS, value });
  value.catch(() => cache.delete(key));
  return value;
}

async function loadTeamGames(
  season: number,
  seasonType: UsageSeasonType
): Promise<TeamGamesByTeam> {
  const { data, error } = await createServerClient()
    .from("team_week_results")
    .select("week,team_abbr,opponent_abbr,home,points_for,points_against,result")
    .eq("season", season)
    .eq("season_type", seasonType)
    .order("week");
  if (error) throw error;
  const out: TeamGamesByTeam = {};
  for (const row of (data ?? []) as ResultRow[]) {
    (out[siteTeamAbbrev(row.team_abbr)] ??= []).push({
      week: Number(row.week),
      opponent: siteTeamAbbrev(row.opponent_abbr),
      home: row.home,
      pointsFor: row.points_for,
      pointsAgainst: row.points_against,
      result: row.result,
    });
  }
  return out;
}

export function gamesInWeeks(games: TeamGamesByTeam, weeks: number[]): TeamGamesByTeam {
  const wanted = new Set(weeks);
  const out: TeamGamesByTeam = {};
  for (const [team, list] of Object.entries(games)) {
    const kept = list.filter((g) => wanted.has(g.week));
    if (kept.length) out[team] = kept;
  }
  return out;
}

export type TeamRecord = {
  wins: number;
  losses: number;
  ties: number;
  pointDiff: number;
};

/** W-L-T through `throughWeek`, counting only games with a recorded result. */
export function recordsThroughWeek(
  games: TeamGamesByTeam,
  throughWeek: number
): Record<string, TeamRecord> {
  const out: Record<string, TeamRecord> = {};
  for (const [team, list] of Object.entries(games)) {
    const rec: TeamRecord = { wins: 0, losses: 0, ties: 0, pointDiff: 0 };
    for (const g of list) {
      if (g.week > throughWeek) continue;
      if (g.result === "W") rec.wins += 1;
      else if (g.result === "L") rec.losses += 1;
      else if (g.result === "T") rec.ties += 1;
      else continue;
      rec.pointDiff += (g.pointsFor ?? 0) - (g.pointsAgainst ?? 0);
    }
    out[team] = rec;
  }
  return out;
}

export function formatRecord(rec: TeamRecord): string {
  if (rec.ties > 0) return `${rec.wins}-${rec.losses}-${rec.ties}`;
  return `${rec.wins}-${rec.losses}`;
}

/** Winning percentage, then wins, then point differential. Fallback when the game log is missing. */
export function compareStandings(a: TeamRecord, b: TeamRecord): number {
  const pct = (r: TeamRecord) => {
    const games = r.wins + r.losses + r.ties;
    return games ? (r.wins + 0.5 * r.ties) / games : 0;
  };
  const byPct = pct(b) - pct(a);
  if (byPct !== 0) return byPct;
  if (b.wins !== a.wins) return b.wins - a.wins;
  return b.pointDiff - a.pointDiff;
}

type PlayedGame = {
  opponent: string;
  result: "W" | "L" | "T";
  pf: number;
  pa: number;
};

type Tally = { w: number; l: number; t: number; pf: number; pa: number };

export type StandingsBook = {
  played: Map<string, PlayedGame[]>;
  tally: Map<string, Tally>;
  divisions: Map<string, string[]>;
  conferences: Map<string, string[]>;
  divisionOf: Map<string, string>;
  conferenceOf: Map<string, string>;
  divisionOrder: Map<string, number>;
  pfRank: { conference: Map<string, number>; league: Map<string, number> };
  paRank: { conference: Map<string, number>; league: Map<string, number> };
};

function emptyTally(): Tally {
  return { w: 0, l: 0, t: 0, pf: 0, pa: 0 };
}

function addPlayed(tally: Tally, game: PlayedGame) {
  if (game.result === "W") tally.w += 1;
  else if (game.result === "L") tally.l += 1;
  else tally.t += 1;
  tally.pf += game.pf;
  tally.pa += game.pa;
}

/** Higher is better. No games sorts last. */
function pctScore(tally: Tally): number {
  const games = tally.w + tally.l + tally.t;
  return games ? (tally.w + 0.5 * tally.t) / games : -1;
}

function tallyGames(games: PlayedGame[], opponents: Set<string> | null): Tally {
  const tally = emptyTally();
  for (const game of games) {
    if (opponents && !opponents.has(game.opponent)) continue;
    addPlayed(tally, game);
  }
  return tally;
}

function rankValues(
  teams: string[],
  value: (team: string) => number,
  higherBetter: boolean
): Map<string, number> {
  const sorted = [...teams].sort((a, b) => {
    const diff = value(a) - value(b);
    return higherBetter ? -diff : diff;
  });
  const ranks = new Map<string, number>();
  let rank = 1;
  for (let i = 0; i < sorted.length; i++) {
    if (i > 0 && value(sorted[i]) !== value(sorted[i - 1])) rank = i + 1;
    ranks.set(sorted[i], rank);
  }
  return ranks;
}

export function buildStandingsBook(
  games: TeamGamesByTeam,
  throughWeek: number,
  teams: { abbrev: string; conference: string; division: string; division_order: number }[]
): StandingsBook {
  const played = new Map<string, PlayedGame[]>();
  const tally = new Map<string, Tally>();
  const divisions = new Map<string, string[]>();
  const conferences = new Map<string, string[]>();
  const divisionOf = new Map<string, string>();
  const conferenceOf = new Map<string, string>();
  const divisionOrder = new Map<string, number>();

  for (const team of teams) {
    const abbrev = siteTeamAbbrev(team.abbrev);
    const divisionKey = `${team.conference} ${team.division}`;
    divisionOf.set(abbrev, divisionKey);
    conferenceOf.set(abbrev, team.conference);
    divisionOrder.set(abbrev, team.division_order);
    const divisionList = divisions.get(divisionKey) ?? [];
    divisionList.push(abbrev);
    divisions.set(divisionKey, divisionList);
    const conferenceList = conferences.get(team.conference) ?? [];
    conferenceList.push(abbrev);
    conferences.set(team.conference, conferenceList);
    const list: PlayedGame[] = [];
    for (const game of games[abbrev] ?? []) {
      if (game.week > throughWeek || !game.result) continue;
      list.push({
        opponent: siteTeamAbbrev(game.opponent),
        result: game.result,
        pf: game.pointsFor ?? 0,
        pa: game.pointsAgainst ?? 0,
      });
    }
    played.set(abbrev, list);
    const rec = emptyTally();
    for (const game of list) addPlayed(rec, game);
    tally.set(abbrev, rec);
  }

  const pf = (team: string) => tally.get(team)?.pf ?? 0;
  const pa = (team: string) => tally.get(team)?.pa ?? 0;
  const all = [...tally.keys()];
  const pfRank = { conference: new Map<string, number>(), league: rankValues(all, pf, true) };
  const paRank = { conference: new Map<string, number>(), league: rankValues(all, pa, false) };
  for (const conferenceTeams of conferences.values()) {
    for (const [team, rank] of rankValues(conferenceTeams, pf, true)) pfRank.conference.set(team, rank);
    for (const [team, rank] of rankValues(conferenceTeams, pa, false)) paRank.conference.set(team, rank);
  }

  return {
    played,
    tally,
    divisions,
    conferences,
    divisionOf,
    conferenceOf,
    divisionOrder,
    pfRank,
    paRank,
  };
}

function recordAgainst(book: StandingsBook, team: string, opponents: Set<string>): Tally {
  return tallyGames(book.played.get(team) ?? [], opponents);
}

function strength(
  book: StandingsBook,
  team: string,
  winsOnly: boolean
): number | null {
  let wins = 0;
  let losses = 0;
  let ties = 0;
  let counted = 0;
  for (const game of book.played.get(team) ?? []) {
    if (winsOnly && game.result !== "W") continue;
    const opp = book.tally.get(game.opponent);
    if (!opp) return null;
    const games = opp.w + opp.l + opp.t;
    if (!games) continue;
    wins += opp.w;
    losses += opp.l;
    ties += opp.t;
    counted += 1;
  }
  if (!counted) return null;
  const games = wins + losses + ties;
  return games ? (wins + 0.5 * ties) / games : null;
}

function commonOpponents(book: StandingsBook, group: string[]): Set<string> {
  const tied = new Set(group);
  let common: Set<string> | null = null;
  for (const team of group) {
    const opponents = new Set(
      (book.played.get(team) ?? [])
        .map((game) => game.opponent)
        .filter((opponent) => !tied.has(opponent))
    );
    common = common
      ? new Set([...common].filter((opponent) => opponents.has(opponent)))
      : opponents;
  }
  return common ?? new Set();
}

/**
 * NFL division tiebreakers. Same winning percentage is not enough:
 * head-to-head, division record, and common games come before point differential.
 * Returns abbrevs best first.
 */
export function orderDivision(book: StandingsBook, divisionKey: string): string[] {
  const teams = book.divisions.get(divisionKey) ?? [];
  const buckets = new Map<number, string[]>();
  for (const team of teams) {
    const key = Math.round(pctScore(book.tally.get(team) ?? emptyTally()) * 1e6);
    const bucket = buckets.get(key);
    if (bucket) bucket.push(team);
    else buckets.set(key, [team]);
  }
  const ordered: string[] = [];
  for (const key of [...buckets.keys()].sort((a, b) => b - a)) {
    const group = buckets.get(key) ?? [];
    group.sort(
      (a, b) => (book.divisionOrder.get(a) ?? 0) - (book.divisionOrder.get(b) ?? 0)
    );
    ordered.push(...breakTie(book, group));
  }
  return ordered;
}

function breakTie(book: StandingsBook, group: string[]): string[] {
  if (group.length <= 1) return group;
  const steps = group.length === 2 ? twoClubSteps(book, group) : multiClubSteps(book, group);
  for (const raw of steps) {
    if (!raw) continue;
    const scores = raw.map((score) => Math.round(score * 1e6) / 1e6);
    if (scores.every((score) => score === scores[0])) continue;
    const buckets = new Map<number, string[]>();
    group.forEach((team, index) => {
      const score = scores[index];
      const bucket = buckets.get(score);
      if (bucket) bucket.push(team);
      else buckets.set(score, [team]);
    });
    return [...buckets.keys()]
      .sort((a, b) => b - a)
      .flatMap((score) => breakTie(book, buckets.get(score) ?? []));
  }
  return group;
}

function twoClubSteps(book: StandingsBook, group: string[]): Array<number[] | null> {
  return [
    headToHeadScores(book, group),
    divisionScores(book, group),
    commonScores(book, group, 1),
    conferenceScores(book, group),
    strengthScores(book, group, true),
    strengthScores(book, group, false),
    pointRankScores(book, group, true),
    pointRankScores(book, group, false),
    netPointScores(book, group, true),
    netPointScores(book, group, false),
  ];
}

function multiClubSteps(book: StandingsBook, group: string[]): Array<number[] | null> {
  return [
    headToHeadScores(book, group),
    divisionScores(book, group),
    commonScores(book, group, 4),
    conferenceScores(book, group),
    strengthScores(book, group, true),
    strengthScores(book, group, false),
    pointRankScores(book, group, true),
    pointRankScores(book, group, false),
    netPointScores(book, group, true),
    netPointScores(book, group, false),
  ];
}

function scoresOrSkip(values: Array<number | null>): number[] | null {
  if (values.some((value) => value == null)) return null;
  const scores = values as number[];
  if (scores.every((score) => score < 0)) return null;
  return scores;
}

function headToHeadScores(book: StandingsBook, group: string[]): number[] | null {
  const opponents = new Set(group);
  const scores = group.map((team) => {
    const tally = recordAgainst(book, team, opponents);
    const games = tally.w + tally.l + tally.t;
    return games ? pctScore(tally) : -1;
  });
  if (scores.every((score) => score < 0)) return null;
  return scores;
}

function divisionScores(book: StandingsBook, group: string[]): number[] | null {
  return scoresOrSkip(
    group.map((team) => {
      const mates = new Set(book.divisions.get(book.divisionOf.get(team) ?? "") ?? []);
      mates.delete(team);
      const tally = recordAgainst(book, team, mates);
      return pctScore(tally);
    })
  );
}

function conferenceScores(book: StandingsBook, group: string[]): number[] | null {
  return scoresOrSkip(
    group.map((team) => {
      const mates = new Set(book.conferences.get(book.conferenceOf.get(team) ?? "") ?? []);
      mates.delete(team);
      const tally = recordAgainst(book, team, mates);
      return pctScore(tally);
    })
  );
}

function commonScores(
  book: StandingsBook,
  group: string[],
  minimum: number
): number[] | null {
  const opponents = commonOpponents(book, group);
  if (!opponents.size) return null;
  const tallies = group.map((team) => recordAgainst(book, team, opponents));
  if (tallies.some((tally) => tally.w + tally.l + tally.t < minimum)) return null;
  return tallies.map((tally) => pctScore(tally));
}

function strengthScores(
  book: StandingsBook,
  group: string[],
  winsOnly: boolean
): number[] | null {
  return scoresOrSkip(group.map((team) => strength(book, team, winsOnly)));
}

function pointRankScores(
  book: StandingsBook,
  group: string[],
  conference: boolean
): number[] | null {
  const pf = conference ? book.pfRank.conference : book.pfRank.league;
  const pa = conference ? book.paRank.conference : book.paRank.league;
  return group.map((team) => -((pf.get(team) ?? 99) + (pa.get(team) ?? 99)));
}

function netPointScores(
  book: StandingsBook,
  group: string[],
  commonOnly: boolean
): number[] | null {
  const opponents = commonOnly ? commonOpponents(book, group) : null;
  if (commonOnly && (!opponents || !opponents.size)) return null;
  return group.map((team) => {
    const tally = opponents
      ? recordAgainst(book, team, opponents)
      : (book.tally.get(team) ?? emptyTally());
    return tally.pf - tally.pa;
  });
}
