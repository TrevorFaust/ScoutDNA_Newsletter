/**
 * Editorial name for a weekly edition ("And Then There Was One").
 * Used as the Substack title prefix. Written from the week's own hook,
 * deck, and opener. Never invented when those are empty.
 */

const HYPE = /\b(electric|massive|game-changer|gamechanger|insane|wild|crazy)\b/i;
const WEEK_TAIL =
  /\s*:?\s*(?:(?:preseason|training camp)\s+)?week\s+\d+\s+recap\s*$/i;

export function acceptEditionTitle(raw: string): string | null {
  let text = raw.replace(/\s+/g, " ").trim();
  text = text.replace(/^["'“”]+|["'“”]+$/g, "");
  text = text.replace(WEEK_TAIL, "").trim().replace(/[:.\s]+$/, "");
  if (!text || text.length > 72 || /[.!?]$/.test(text) || text.includes(":")) {
    return null;
  }
  const words = text.split(" ");
  if (words.length < 2 || words.length > 8) return null;
  if (HYPE.test(text)) return null;
  if (/^(?:(?:preseason|training camp)\s+)?week\s+\d+\s+recap$/i.test(text)) {
    return null;
  }
  return text;
}

function plainExcerpt(markdown: string | null | undefined, max = 700): string {
  if (!markdown) return "";
  return markdown
    .replace(/!\[[^\]]*]\([^)]*\)/g, "")
    .replace(/\[([^\]]+)]\([^)]*\)/g, "$1")
    .replace(/[*_`#>]/g, "")
    .replace(/[¹²³⁴⁵⁶⁷⁸⁹⁰]/g, "")
    .replace(/\s+/g, " ")
    .trim()
    .slice(0, max);
}

function titlePrompt(facts: string, stricter: boolean): string {
  const retry = stricter
    ? "\nThe last attempt was rejected. Return 3 to 6 words, no colon, no period, no week number.\n"
    : "";
  return `Name this NFL week's recap. Return JSON only: {"title":"..."}
${retry}
The title is 3 to 7 words. We append ": Week N Recap" ourselves. Do not include a week number, the word Recap, a colon, or a period.

It has to come from the facts below. Name the turn in the standings or the result that defined the week. A fan who watched would recognize it.

Shape, not lines to copy:
- And Then There Was One
- Up Is Down and Down Is Up
- Who's Legit and Who's Fraudulent

No hype words (electric, massive, game-changer, insane, wild, crazy). No em dash. One line.

Facts:
${facts}`;
}

async function completeTitle(prompt: string): Promise<string | null> {
  const apiKey = process.env.ANTHROPIC_API_KEY;
  if (!apiKey) return null;
  const model = process.env.ANTHROPIC_MODEL ?? "claude-sonnet-4-6";
  const res = await fetch("https://api.anthropic.com/v1/messages", {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      "x-api-key": apiKey,
      "anthropic-version": "2023-06-01",
    },
    body: JSON.stringify({
      model,
      max_tokens: 80,
      messages: [{ role: "user", content: prompt }],
    }),
  });
  if (!res.ok) return null;
  const data = (await res.json()) as {
    content?: Array<{ text?: string }>;
  };
  const text = data.content?.[0]?.text?.trim();
  if (!text) return null;
  const jsonStart = text.indexOf("{");
  const jsonEnd = text.lastIndexOf("}");
  if (jsonStart >= 0 && jsonEnd > jsonStart) {
    try {
      const parsed = JSON.parse(text.slice(jsonStart, jsonEnd + 1)) as {
        title?: string;
      };
      if (typeof parsed.title === "string") return parsed.title;
    } catch {
      /* fall through to the raw line */
    }
  }
  return text.split("\n")[0] ?? null;
}

/** First two sentences of the league opener, when hook and deck are empty. */
export function synopsisFromLeague(
  markdown: string | null | undefined
): string | null {
  const plain = plainExcerpt(markdown, 500);
  if (plain.length < 40) return null;
  if (/^no league-wide headlines/i.test(plain)) return null;
  const sentences = plain.split(/(?<=[.!?])\s+/);
  const text = sentences.slice(0, 2).join(" ").trim();
  if (text.length >= 40 && text.length <= 320) return text;
  const first = sentences[0]?.trim() ?? "";
  if (first.length >= 40 && first.length <= 320) return first;
  return null;
}

export async function generateEditionTitle(input: {
  hook?: string | null;
  deck?: string | null;
  storylines?: string[] | null;
  leagueSection?: string | null;
}): Promise<string | null> {
  const lines = (input.storylines ?? [])
    .map((s) => s.trim())
    .filter(Boolean)
    .slice(0, 5);
  const opener = plainExcerpt(input.leagueSection);
  const facts = [
    input.hook?.trim() ? `Hook: ${input.hook.trim()}` : "",
    input.deck?.trim() ? `Synopsis: ${input.deck.trim()}` : "",
    lines.length ? `Storylines:\n- ${lines.join("\n- ")}` : "",
    opener ? `Opener: ${opener}` : "",
  ]
    .filter(Boolean)
    .join("\n");
  if (!facts) return null;

  const first = await completeTitle(titlePrompt(facts, false));
  const accepted = first ? acceptEditionTitle(first) : null;
  if (accepted) return accepted;
  const second = await completeTitle(titlePrompt(facts, true));
  return second ? acceptEditionTitle(second) : null;
}
