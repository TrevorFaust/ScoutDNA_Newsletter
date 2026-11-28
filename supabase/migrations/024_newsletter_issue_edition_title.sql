-- Short editorial name for a weekly edition. Substack titles use
-- "{edition_title}: Week N Recap". The site heading stays the week label
-- unless title itself was set to a custom line.
alter table newsletter_issues
  add column if not exists edition_title text;
