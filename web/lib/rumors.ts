import { createServerClient } from "@/lib/supabase";
import type { IssueSummary } from "@/lib/issues";
import { sectionRumorExcerpt, type RumorFootnote } from "@/lib/rumorTalk";

export type IssueWithRumorCount = IssueSummary & {
  pending_rumors: number;
};

const REVIEWABLE_STATUSES = ["in_review", "draft", "approved"] as const;

type RumorFlagRow = {
  id: string;
  issue_id?: string;
  flags: string[] | null;
  activity_markdown?: string | null;
  talk_markdown?: string | null;
  intro_paragraphs?: string | null;
  fantasy_markdown?: string | null;
  footnotes?: RumorFootnote[] | null;
};

/**
 * A `review:rumor` flag with no sentence or reference to show is not a review
 * item. Drop the flag so Confirm/Reject never sits on an empty excerpt.
 */
export async function clearEmptyRumorFlags<T extends RumorFlagRow>(
  rows: T[]
): Promise<{ rows: T[]; error: Error | null }> {
  const stale = rows.filter(
    (row) => (row.flags ?? []).includes("review:rumor") && !sectionRumorExcerpt(row)
  );
  if (stale.length === 0) return { rows, error: null };

  const supabase = createServerClient();
  const results = await Promise.all(
    stale.map((row) =>
      supabase
        .from("newsletter_sections")
        .update({
          flags: (row.flags ?? []).filter((flag) => flag !== "review:rumor"),
        })
        .eq("id", row.id)
    )
  );
  const failedIds = new Set<string>();
  results.forEach((result, index) => {
    if (result.error) failedIds.add(stale[index].id);
  });
  const next = rows.map((row) =>
    (row.flags ?? []).includes("review:rumor") &&
    !sectionRumorExcerpt(row) &&
    !failedIds.has(row.id)
      ? {
          ...row,
          flags: (row.flags ?? []).filter((flag) => flag !== "review:rumor"),
        }
      : row
  );
  const failed = results.find((result) => result.error);
  return {
    rows: next,
    error: failed?.error ? new Error(failed.error.message) : null,
  };
}

async function pendingRumorCounts(
  issueIds: string[]
): Promise<{ counts: Map<string, number>; error: Error | null }> {
  const supabase = createServerClient();
  const { data: sectionRows, error: sectionError } = await supabase
    .from("newsletter_sections")
    .select(
      "id, issue_id, flags, activity_markdown, talk_markdown, intro_paragraphs, fantasy_markdown, footnotes"
    )
    .filter("flags", "cs", '["review:rumor"]')
    .in("issue_id", issueIds);

  if (sectionError) {
    return { counts: new Map(), error: new Error(sectionError.message) };
  }

  const { rows } = await clearEmptyRumorFlags(
    (sectionRows ?? []) as RumorFlagRow[]
  );
  const counts = new Map<string, number>();
  for (const row of rows) {
    if (!(row.flags ?? []).includes("review:rumor") || !row.issue_id) continue;
    if (!sectionRumorExcerpt(row)) continue;
    counts.set(row.issue_id, (counts.get(row.issue_id) ?? 0) + 1);
  }
  return { counts, error: null };
}

/** Editions that can still be reviewed, with pending `review:rumor` counts. */
export async function fetchIssuesWithRumorCounts(): Promise<{
  issues: IssueWithRumorCount[];
  error: Error | null;
}> {
  const supabase = createServerClient();

  const { data: issueRows, error: issueError } = await supabase
    .from("newsletter_issues")
    .select("issue_date, slug, title, status, issue_type, published_at, id")
    .in("status", [...REVIEWABLE_STATUSES])
    .order("issue_date", { ascending: false });

  if (issueError) {
    return { issues: [], error: new Error(issueError.message) };
  }

  const issues = issueRows ?? [];
  if (issues.length === 0) {
    return { issues: [], error: null };
  }

  const issueIds = issues.map((i) => i.id as string);
  const { counts, error: countError } = await pendingRumorCounts(issueIds);
  if (countError) {
    return { issues: [], error: countError };
  }

  const withCounts: IssueWithRumorCount[] = issues.map((issue) => ({
    issue_date: issue.issue_date as string,
    slug: issue.slug as string,
    title: issue.title as string,
    status: issue.status as string,
    issue_type: issue.issue_type as "daily" | "weekly",
    published_at: (issue.published_at as string | null) ?? null,
    pending_rumors: counts.get(issue.id as string) ?? 0,
  }));

  // Pending work first, then newest.
  withCounts.sort((a, b) => {
    if (b.pending_rumors !== a.pending_rumors) {
      return b.pending_rumors - a.pending_rumors;
    }
    return b.issue_date.localeCompare(a.issue_date);
  });

  return { issues: withCounts, error: null };
}

const DRAFTABLE_STATUSES = [
  "in_review",
  "draft",
  "approved",
  "published",
] as const;

/** Editions eligible for Substack/Reddit drafts (includes published). */
export async function fetchIssuesForExternalDrafts(): Promise<{
  issues: IssueWithRumorCount[];
  error: Error | null;
}> {
  const supabase = createServerClient();

  const { data: issueRows, error: issueError } = await supabase
    .from("newsletter_issues")
    .select("issue_date, slug, title, status, issue_type, published_at, id")
    .in("status", [...DRAFTABLE_STATUSES])
    .order("issue_date", { ascending: false })
    .limit(40);

  if (issueError) {
    return { issues: [], error: new Error(issueError.message) };
  }

  const issues = issueRows ?? [];
  if (issues.length === 0) {
    return { issues: [], error: null };
  }

  const issueIds = issues.map((i) => i.id as string);
  const { counts, error: countError } = await pendingRumorCounts(issueIds);
  if (countError) {
    return { issues: [], error: countError };
  }

  const withCounts: IssueWithRumorCount[] = issues.map((issue) => ({
    issue_date: issue.issue_date as string,
    slug: issue.slug as string,
    title: issue.title as string,
    status: issue.status as string,
    issue_type: issue.issue_type as "daily" | "weekly",
    published_at: (issue.published_at as string | null) ?? null,
    pending_rumors: counts.get(issue.id as string) ?? 0,
  }));

  // Cleared first, then newest.
  withCounts.sort((a, b) => {
    const aReady = a.pending_rumors === 0 ? 1 : 0;
    const bReady = b.pending_rumors === 0 ? 1 : 0;
    if (bReady !== aReady) return bReady - aReady;
    return b.issue_date.localeCompare(a.issue_date);
  });

  return { issues: withCounts, error: null };
}
