import { NextRequest, NextResponse } from "next/server";
import { createClient } from "@supabase/supabase-js";
import { requireAdminApi } from "@/lib/auth";
import { formatIssueDate, recapLabel } from "@/lib/dates";
import { generateEditionTitle, synopsisFromLeague } from "@/lib/editionTitle";
import { cleanCopy } from "@/lib/issues";
import {
  editionBlurb,
  fitSubstackSubtitle,
  storedEditionPhrase,
  substackDraftTitle,
} from "@/lib/issueTitle";
import {
  exportIssueMarkdown,
  exportTeamMarkdown,
  markdownToSubstackBody,
  redditDraftTitle,
  type ExportSection,
} from "@/lib/exportMarkdown";
import {
  createRedditTeamDrafts,
  redditDraftsConfigured,
} from "@/lib/redditDrafts";
import {
  createSubstackDraft,
  substackDraftsConfigured,
} from "@/lib/substackDrafts";
import { clearEmptyRumorFlags } from "@/lib/rumors";
import { sectionRumorExcerpt } from "@/lib/rumorTalk";

export const dynamic = "force-dynamic";
export const maxDuration = 300;

type Body = {
  issueId: string;
  targets?: Array<"reddit" | "substack">;
};

function teamFromJoin(raw: unknown): ExportSection["teams"] {
  const team = raw as
    | {
        slug: string;
        name: string;
        abbrev?: string;
        reddit_subreddit?: string | null;
      }
    | {
        slug: string;
        name: string;
        abbrev?: string;
        reddit_subreddit?: string | null;
      }[]
    | null;
  const t = Array.isArray(team) ? team[0] : team;
  return (
    t ?? {
      slug: "",
      name: "Team",
      abbrev: "",
      reddit_subreddit: null,
    }
  );
}

export async function POST(req: NextRequest) {
  const gate = await requireAdminApi();
  if (!gate.ok) return gate.response;

  if (process.env.EXTERNAL_DRAFTS_ENABLED?.toLowerCase() !== "true") {
    return NextResponse.json(
      {
        error:
          "External drafts are disabled. Set EXTERNAL_DRAFTS_ENABLED=true after adding Reddit/Substack credentials.",
      },
      { status: 403 }
    );
  }

  let body: Body;
  try {
    body = (await req.json()) as Body;
  } catch {
    return NextResponse.json({ error: "Invalid JSON body" }, { status: 400 });
  }

  if (!body.issueId) {
    return NextResponse.json({ error: "issueId required" }, { status: 400 });
  }

  const targets = new Set(body.targets ?? ["reddit", "substack"]);
  const url = process.env.NEXT_PUBLIC_SUPABASE_URL!;
  const key =
    process.env.SUPABASE_SERVICE_ROLE_KEY ??
    process.env.NEXT_PUBLIC_SUPABASE_ANON_KEY!;
  const supabase = createClient(url, key);

  const { data: issue, error: issueErr } = await supabase
    .from("newsletter_issues")
    .select(
      "id, slug, title, issue_date, issue_type, status, league_section, league_footnotes, hook, deck, storylines, edition_title"
    )
    .eq("id", body.issueId)
    .maybeSingle();

  if (issueErr || !issue) {
    return NextResponse.json(
      { error: issueErr?.message || "Issue not found" },
      { status: 404 }
    );
  }

  const { data: sectionRows, error: secErr } = await supabase
    .from("newsletter_sections")
    .select(
      `id, intro_paragraphs, rookie_paragraph, activity_markdown, talk_markdown,
       fantasy_markdown, footnotes, is_empty, sort_order, flags,
       newsletter_teams(slug, name, abbrev, reddit_subreddit)`
    )
    .eq("issue_id", issue.id)
    .order("sort_order");

  if (secErr) {
    return NextResponse.json({ error: secErr.message }, { status: 500 });
  }

  const { rows: rumorRows } = await clearEmptyRumorFlags(
    (sectionRows ?? []).map((row) => ({
      id: row.id as string,
      flags: (row.flags as string[]) ?? [],
      activity_markdown: row.activity_markdown as string | null,
      talk_markdown: row.talk_markdown as string | null,
      intro_paragraphs: row.intro_paragraphs as string | null,
      fantasy_markdown: row.fantasy_markdown as string | null,
      footnotes:
        (row.footnotes as { n: number; label: string; url?: string }[] | null) ??
        [],
    }))
  );
  const pending = rumorRows.filter(
    (row) =>
      (row.flags ?? []).includes("review:rumor") && sectionRumorExcerpt(row)
  ).length;

  if (pending > 0) {
    return NextResponse.json(
      {
        error: `Clear ${pending} pending rumor(s) before creating external drafts.`,
        pendingRumors: pending,
      },
      { status: 409 }
    );
  }

  const sections: ExportSection[] = (sectionRows ?? []).map((row) => ({
    intro_paragraphs: row.intro_paragraphs as string | null,
    rookie_paragraph: row.rookie_paragraph as string | null,
    activity_markdown: row.activity_markdown as string | null,
    talk_markdown: row.talk_markdown as string | null,
    fantasy_markdown: row.fantasy_markdown as string | null,
    footnotes: (row.footnotes as ExportSection["footnotes"]) ?? [],
    is_empty: Boolean(row.is_empty),
    teams: teamFromJoin(row.newsletter_teams),
  }));

  const dateLabel = formatIssueDate(issue.issue_date as string);
  const title = cleanCopy(issue.title as string);

  const teamPosts = sections.flatMap((section) => {
    const bodyMd = exportTeamMarkdown(section);
    if (!bodyMd) return [];
    return [
      {
        teamSlug: section.teams.slug,
        teamName: section.teams.name,
        subreddit: section.teams.reddit_subreddit,
        title: redditDraftTitle(section.teams.name, dateLabel),
        body: bodyMd,
      },
    ];
  });

  const result: {
    issueId: string;
    slug: string;
    teamPostsPrepared: number;
    reddit?: Awaited<ReturnType<typeof createRedditTeamDrafts>>;
    substack?: Awaited<ReturnType<typeof createSubstackDraft>> & {
      title?: string;
      subtitle?: string;
    };
    warnings: string[];
  } = {
    issueId: issue.id as string,
    slug: issue.slug as string,
    teamPostsPrepared: teamPosts.length,
    warnings: [],
  };

  if (targets.has("reddit")) {
    if (!redditDraftsConfigured()) {
      result.warnings.push(
        "Reddit skipped: set REDDIT_CLIENT_ID, REDDIT_CLIENT_SECRET, and either REDDIT_REFRESH_TOKEN or REDDIT_USERNAME + REDDIT_PASSWORD."
      );
    } else {
      result.reddit = await createRedditTeamDrafts(teamPosts);
    }
  }

  if (targets.has("substack")) {
    if (!substackDraftsConfigured()) {
      result.warnings.push(
        "Substack skipped: set SUBSTACK_CONNECT_SID from your browser cookie."
      );
    } else {
      const md = exportIssueMarkdown({
        title,
        leagueSection: issue.league_section as string | null,
        leagueFootnotes:
          (issue.league_footnotes as ExportSection["footnotes"]) ?? [],
        sections,
        includeTitle: false,
      });
      const weekly = issue.issue_type === "weekly";
      let draftTitle = title;
      let draftSubtitle = `${dateLabel} · ${weekly ? "Weekly" : "Daily"}`;
      if (weekly) {
        const weekLabel = recapLabel(String(issue.issue_date).slice(0, 10));
        let phrase = storedEditionPhrase({
          title,
          edition_title: issue.edition_title as string | null,
        });
        if (!phrase) {
          const storylines = Array.isArray(issue.storylines)
            ? (issue.storylines as unknown[]).filter(
                (line): line is string => typeof line === "string"
              )
            : [];
          phrase = await generateEditionTitle({
            hook: issue.hook as string | null,
            deck: issue.deck as string | null,
            storylines,
            leagueSection: issue.league_section as string | null,
          });
          if (!phrase) {
            result.warnings.push(
              "Substack title stayed on the week label. No edition title could be written from this week's synopsis."
            );
          }
        }
        if (phrase && !(issue.edition_title as string | null)?.trim()) {
          const { error: saveErr } = await supabase
            .from("newsletter_issues")
            .update({ edition_title: phrase })
            .eq("id", issue.id);
          if (saveErr) {
            result.warnings.push(
              `Edition title was used for this draft but not saved: ${saveErr.message}`
            );
          }
        }
        draftTitle = substackDraftTitle(phrase, weekLabel);
        const blurb =
          editionBlurb(
            issue.hook as string | null,
            issue.deck as string | null
          ) || synopsisFromLeague(issue.league_section as string | null);
        draftSubtitle = fitSubstackSubtitle(blurb || draftSubtitle);
      }
      const drafted = await createSubstackDraft({
        title: draftTitle,
        subtitle: draftSubtitle,
        body: markdownToSubstackBody(md),
      });
      result.substack = {
        ...drafted,
        title: draftTitle,
        subtitle: draftSubtitle,
      };
    }
  }

  return NextResponse.json(result);
}
