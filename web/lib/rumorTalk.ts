/** True when a section still needs Confirm/Reject in the Rumors queue. */
export function hasPendingRumorFlag(flags: string[] | null | undefined): boolean {
  return (flags ?? []).includes("review:rumor");
}

/** Detect a marked rumor callout line (used when stripping on reject). */
function isRumorCalloutLine(line: string): boolean {
  const lower = line.toLowerCase();
  return (
    line.includes("🚩") ||
    /rumor-adjacent/i.test(line) ||
    (/^>\s*/.test(line) && /rumor/i.test(lower))
  );
}

/** Prefer Activity (where rumors now live); fall back to legacy Talk. */
export function rumorSourceMarkdown(
  activity: string | null | undefined,
  talk: string | null | undefined
): string {
  if (activity?.trim()) return activity;
  return talk?.trim() ? talk : "";
}

/** Pull rumor callouts from Activity/Talk for the review UI. */
export function extractRumorFromTalk(markdown: string | null): string {
  if (!markdown?.trim()) return "";

  const lines = markdown.split("\n");
  const blocks: string[] = [];
  let current: string[] = [];
  let inRumorBlock = false;

  for (const line of lines) {
    const looksLikeRumor =
      isRumorCalloutLine(line) || /\brumor\b/i.test(line);

    if (looksLikeRumor) {
      if (!inRumorBlock && current.length) {
        blocks.push(current.join("\n").trim());
        current = [];
      }
      inRumorBlock = true;
      current.push(line.replace(/^>\s*/, "").trim());
      continue;
    }
    if (inRumorBlock && /^>\s*/.test(line)) {
      current.push(line.replace(/^>\s*/, "").trim());
      continue;
    }
    if (inRumorBlock) {
      if (current.length) blocks.push(current.join("\n").trim());
      current = [];
      inRumorBlock = false;
    }
  }
  if (current.length) blocks.push(current.join("\n").trim());

  const extracted = blocks.filter(Boolean).join("\n\n").trim();
  if (extracted) return extracted;

  // No marked callout — show body so reviewers still see the rumor prose.
  return lines
    .filter(
      (l) =>
        !/^#{1,6}\s*(Talk|Activity)\s*$/i.test(l.trim())
    )
    .join("\n")
    .trim();
}

/**
 * Remove draft/review meta after a decision so the edition no longer
 * reads like it is waiting for approval.
 */
export function stripReviewMetaFromTalk(markdown: string | null): string {
  if (!markdown?.trim()) return markdown ?? "";

  const cleaned = markdown
    .split("\n")
    .map((line) => {
      let next = line;
      next = next.replace(/\*\*review:rumor\*\*/gi, "");
      next = next.replace(/\breview:rumor\b/gi, "");
      next = next.replace(
        /\s*[—–-]?\s*(?:and\s+)?(?:the\s+)?story carries a\s+flag[^.]*\./gi,
        ""
      );
      next = next.replace(
        /\s*[—–-]?\s*(?:given|with)\s+its\s+[^.]*flag[^.]*\./gi,
        ""
      );
      next = next.replace(/\s*\(\s*needs[- ]review\s*\)/gi, "");
      next = next.replace(/\s{2,}/g, " ").replace(/\s+([.,;:])/g, "$1");
      return next.trimEnd();
    })
    .join("\n")
    .replace(/\n{3,}/g, "\n\n")
    .trim();

  if (/^#{1,6}\s*(Talk|Activity)\s*$/i.test(cleaned)) {
    return "";
  }
  return cleaned;
}

/** Strip rumor callouts from Activity/Talk markdown after reject-remove. */
export function stripRumorFromTalk(markdown: string | null): string {
  if (!markdown?.trim()) return markdown ?? "";

  const lines = markdown.split("\n");
  const out: string[] = [];
  let inRumorBlock = false;

  for (const line of lines) {
    if (isRumorCalloutLine(line)) {
      inRumorBlock = true;
      continue;
    }
    if (inRumorBlock && /^>\s*/.test(line)) {
      continue;
    }
    if (inRumorBlock && line.trim() === "") {
      inRumorBlock = false;
      continue;
    }
    inRumorBlock = false;
    out.push(line);
  }

  let cleaned = out.join("\n").replace(/\n{3,}/g, "\n\n").trim();
  if (/^#{1,6}\s*(Talk|Activity)\s*$/i.test(cleaned)) {
    return "";
  }
  return cleaned;
}

export type RumorFootnote = {
  n: number;
  label: string;
  url?: string;
};

/**
 * Weekly recaps keep Activity empty and park trade buzz in a reference line.
 * Match those labels, plus an explicit rumor word in prose.
 */
const RUMOR_SOURCE =
  /\brumou?rs?\b|\breview:rumor\b|\btrade\s+(?:buzz|rumou?rs?|suitor|idea|chatter|talks?|conversation|help)\b|\btop\s+trade\s+suitor\b|\blinked\b[^.]{0,80}\btrade\b|\bcalls?\s+for\s+trade\b|\bcould be dealt\b|\bcoaching change\b|\bno choice but to\b|\bto fire\b/i;

/** Fantasy-advice lines that look like rumors because they say "speculative." */
const FANTASY_ADVICE =
  /\bspeculative (?:add|stash|pickup|bench)\b|\bdeeper leagues\b|\bwaiver[- ]wire\b/i;

export function isRumorSourceLabel(label: string): boolean {
  return RUMOR_SOURCE.test(label);
}

const QUIET_STUB = /^_No verified updates\b/i;

function isQuietStub(markdown: string): boolean {
  const body = markdown
    .replace(/^#{1,6}\s*(Talk|Activity|Fantasy lens)\s*$/gim, "")
    .trim();
  return !body || QUIET_STUB.test(body);
}

/** Activity when it has real copy; otherwise leftover Talk. Skip quiet stubs. */
export function usableRumorMarkdown(
  activity: string | null | undefined,
  talk: string | null | undefined
): string {
  const act = activity?.trim() ?? "";
  if (act && !isQuietStub(act)) return act;
  const talkBody = talk?.trim() ?? "";
  if (talkBody && !isQuietStub(talkBody)) return talkBody;
  return "";
}

/**
 * Weekly compose writes rumors as reporting, not with the word "rumor":
 * "with reports suggesting the move was made above Brad Holmes."
 * Prose-only; footnote matching stays on RUMOR_SOURCE so reject keeps cited notes.
 */
const SPECULATION_PROSE =
  /\breportedly\b|\breports?\s+(?:suggest|say|indicate|claim|describ|float)\w*|\breporting\b[^.]{0,60}\b(?:describ|suggest|indicat|float)\w*|\baccording to\b|\bspeculation\b|\bspeculated\b|\bdays\s+(?:appear|seem)\s+to\s+be\s+numbered\b|\bhot seat\b|\bjob security\b|\btrade deadline\b|\bcould be (?:traded|moved|released|fired|dealt)\b|\b(?:trade|front-office)\s+(?:buzz|chatter)\b|\bcoaching change\b|\bno choice but to\b/i;

function splitSentences(markdown: string): string[] {
  return markdown
    .split(/\n+/)
    .flatMap((line) => line.split(/(?<=[.!?][¹²³⁴⁵⁶⁷⁸⁹⁰]*)\s+/))
    .map((part) => part.trim())
    .filter((part) => part.length > 0 && !/^#{1,6}\s/.test(part));
}

function hasNamedSubject(sentence: string): boolean {
  return /\*\*[^*]{2,}\*\*/.test(sentence) || /\b[A-Z][a-z]+ [A-Z][a-z]+/.test(sentence);
}

function isRumorSentence(part: string): boolean {
  if (FANTASY_ADVICE.test(part)) return false;
  return isRumorSourceLabel(part) || SPECULATION_PROSE.test(part);
}

function rumorSentences(markdown: string | null | undefined): string[] {
  if (!markdown?.trim()) return [];
  return splitSentences(markdown).filter(isRumorSentence);
}

/** Rumor sentences in weekly prose: prefer named intro reporting over "he/him" fantasy takes. */
export function weeklyRumorSentences(intro: string, fantasy: string): string[] {
  const introHits = rumorSentences(intro);
  const fantasyHits = rumorSentences(fantasy);
  const introNamed = introHits.filter(hasNamedSubject);
  if (introNamed.length) return introNamed;
  if (introHits.length) return introHits;
  const fantasyNamed = fantasyHits.filter(hasNamedSubject);
  if (fantasyNamed.length) return fantasyNamed;
  return fantasyHits;
}

/**
 * Swap rumor sentences in weekly prose. The first hit takes `replacement`
 * (empty string = cut); later hits are cut.
 */
export function replaceRumorSentences(
  markdown: string,
  sentences: string[],
  replacement: string
): { markdown: string; replaced: boolean } {
  let next = markdown;
  let replaced = false;
  for (const sentence of sentences) {
    if (!next.includes(sentence)) continue;
    next = next.replace(sentence, replaced ? "" : replacement.trim());
    replaced = true;
  }
  next = next
    .split("\n")
    .map((line) => line.replace(/ {2,}/g, " ").trimEnd())
    .filter((line, i, arr) => !(line.trim() === "-" || (line === "" && arr[i - 1] === "")))
    .join("\n")
    .trim();
  return { markdown: next, replaced };
}

export function cleanRumorLabel(label: string): string {
  const withoutToken = label
    .replace(/\s*\(\s*review:rumor\s*\)/gi, "")
    .replace(/\*\*review:rumor\*\*/gi, "")
    .replace(/\breview:rumor\b/gi, "");
  return stripReviewMetaFromTalk(withoutToken)
    .replace(/\(\s*\)/g, "")
    .replace(/\s{2,}/g, " ")
    .trim();
}

const SUPER_DIGITS = "⁰¹²³⁴⁵⁶⁷⁸⁹";

function toSuperscript(n: number): string {
  return String(n).replace(/\d/g, (digit) => SUPER_DIGITS[Number(digit)] ?? digit);
}

export function citedFootnoteNumbers(text: string): Set<number> {
  const found = new Set<number>();
  for (let n = 12; n >= 1; n -= 1) {
    if (text.includes(toSuperscript(n))) found.add(n);
  }
  return found;
}

/** Drop a trailing rumor clause from a reference that the body still cites. */
export function stripRumorClause(label: string): string {
  let next = label
    .replace(/\s*\+\s*[^,+]*\brumou?rs?\b[^,]*/gi, "")
    .replace(/\s*[,;]\s*[^,;]*\brumou?rs?\b[^,;]*/gi, "")
    .replace(/\s*\(\s*review:rumor\s*\)/gi, "");
  next = cleanRumorLabel(next);
  return next.replace(/^[,;:\s]+|[,;:\s]+$/g, "").trim();
}

export function rumorFootnoteLines(footnotes: RumorFootnote[] | null | undefined): string[] {
  return (footnotes ?? [])
    .filter((fn) => fn?.label && isRumorSourceLabel(fn.label))
    .map((fn) => `${fn.n}. ${cleanRumorLabel(fn.label)}`);
}

export function sectionRumorExcerpt(section: {
  activity_markdown?: string | null;
  talk_markdown?: string | null;
  intro_paragraphs?: string | null;
  fantasy_markdown?: string | null;
  footnotes?: RumorFootnote[] | null;
}): string {
  return collectRumorExcerpt({
    activity: section.activity_markdown,
    talk: section.talk_markdown,
    intro: section.intro_paragraphs,
    fantasy: section.fantasy_markdown,
    footnotes: section.footnotes,
  });
}

/**
 * Text the Rumors queue should show.
 * Daily/camp: Activity (or legacy Talk).
 * Weekly: rumor sentences plus reference lines, because Activity is empty.
 * Empty string means the review:rumor flag has nothing to confirm or reject.
 */
export function collectRumorExcerpt(input: {
  activity?: string | null;
  talk?: string | null;
  intro?: string | null;
  fantasy?: string | null;
  footnotes?: RumorFootnote[] | null;
}): string {
  const parts: string[] = [];
  const body = usableRumorMarkdown(input.activity, input.talk);
  if (body) {
    const extracted = extractRumorFromTalk(body);
    if (extracted) parts.push(extracted);
  } else {
    const sentences = weeklyRumorSentences(input.intro ?? "", input.fantasy ?? "");
    if (sentences.length) parts.push(sentences.join("\n"));
  }

  const notes = rumorFootnoteLines(input.footnotes).filter((line) => {
    const label = line.replace(/^\d+\.\s*/, "");
    return !parts.some((part) => part.includes(label.slice(0, 48)));
  });
  if (notes.length) parts.push(notes.join("\n"));
  return parts.join("\n\n").trim();
}

/** Remove rumor references. Keep a cited note after cutting the rumor clause. */
export function dropRumorFootnotes(
  footnotes: RumorFootnote[] | null | undefined,
  citedIn: string
): RumorFootnote[] {
  const cited = citedFootnoteNumbers(citedIn);
  return (footnotes ?? []).flatMap((fn) => {
    if (!fn?.label || !isRumorSourceLabel(fn.label)) return [fn];
    if (!cited.has(fn.n)) return [];
    const label = stripRumorClause(fn.label);
    if (!label || label.length < 8 || isRumorSourceLabel(label)) return [fn];
    return [{ ...fn, label }];
  });
}

/**
 * Apply an edited "n. label" list. Omitted rumor notes are dropped when the
 * body does not cite them.
 */
export function applyRumorFootnoteEdits(
  footnotes: RumorFootnote[] | null | undefined,
  edited: string,
  citedIn: string
): RumorFootnote[] {
  const editedByN = new Map<number, string>();
  for (const line of edited.split("\n")) {
    const match = line.trim().match(/^(\d+)\.\s+(.+)$/);
    if (!match) continue;
    editedByN.set(Number(match[1]), cleanRumorLabel(match[2]));
  }
  const cited = citedFootnoteNumbers(citedIn);
  return (footnotes ?? []).flatMap((fn) => {
    if (!fn?.label || !isRumorSourceLabel(fn.label)) return [fn];
    const next = editedByN.get(fn.n);
    if (!next) {
      if (cited.has(fn.n)) {
        const label = stripRumorClause(fn.label);
        return label ? [{ ...fn, label }] : [fn];
      }
      return [];
    }
    return [{ ...fn, label: next }];
  });
}
