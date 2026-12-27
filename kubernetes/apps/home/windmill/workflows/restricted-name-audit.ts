// Cron: weekly, Mondays at 09:15 America/New_York.
//
// Restricted-name audit for rwlove/home-ops issues, PRs and comments
// (HOMELAB-SPEC Layer 2 #2, `.agents/instructions/data-classification.md`).
//
// The CI scrub job scans tracked *.md files only; nothing else watches the
// narrative people and agents write on GitHub: issue/PR titles and bodies,
// issue comments, and PR review comments. Once posted, a leak persists in
// edit history and title-change timeline events, so the point is to catch
// a new one within a week and fix it while it's still a single revision.
//
// 1. Build the pattern from the worker env DATACLASS_APP_NAMES, which the
//    windmill-workflows ExternalSecret fills from the 1Password item
//    `data-classification` (field `restricted_app_names`): the same list
//    the pr-mcp filter and the CI scrub use, parsed the same way (`|`/
//    newline entries, `#` comments, plain words literal, `re:` regexes,
//    matched between non-alphanumerics). The list never lives in this
//    public repo. An empty or malformed list fails the job.
// 2. List items created or updated since the last scan: issues and PRs
//    (`/issues?since=`), issue comments, PR review comments, and commits on
//    the default branch. Squash merges copy PR text into commit messages,
//    so a PR-body leak becomes permanent history on merge.
//    Not scanned: PR review *bodies* (`gh pr review -b`). They have no
//    repo-wide list endpoint, and one call per PR would blow the anonymous
//    60 req/hr budget at agent PR volume.
// 3. Skip Renovate only. Its PR titles, commits and dashboards are the
//    documented accepted exception (machine-generated dependency
//    metadata); every other author, including other bots, is scanned.
// 4. Email one itemized list of findings (links and where the match is,
//    never the matched text: the mail relays out via Mailgun). No findings
//    means no email.
// 5. Advance the cursor only after a successful scan and send.
//
// This is the weekly backstop. The merge-time gate on PR titles/bodies is
// a separate CI job (Vikunja #147).
//
// With no stored cursor (first run, or state lost) it scans from
// FIRST_RUN_SINCE rather than silently baselining, so nothing is skipped.
// Pass `since_override` (ISO time) with `dry_run: true` to test detection
// against a past window without emailing or moving the cursor.
//
// GitHub caps list pagination at about 1,000 results (page 11 of 100 is a
// 422), so the issue and comment lists page by keyset: oldest-updated
// first, and on reaching the cap the next round restarts at the last
// item's `updated_at` (`since` is inclusive; items are de-duplicated by
// id). A backlog of any size therefore scans in one run. Anonymous access
// is 60 req/hr; the run stops before MAX_REQUESTS, and a rate-limit or
// HTTP error fails the job, which windmill-failure-watcher reports.

import * as net from "node:net";
import * as wmill from "windmill-client@1.527.0";

const GH_BASE = "https://api.github.com";
const REPO = "rwlove/home-ops";
// GitHub's list-pagination ceiling (pages of 100) and this run's request
// budget, kept under the anonymous 60 req/hr.
const PAGE_CAP = 10;
const MAX_REQUESTS = 50;
const FIRST_RUN_SINCE = "2026-11-01T00:00:00Z";
const SKEW_MS = 10 * 60 * 1000;
// More than this many findings in one run most likely means a broken
// pattern (e.g. a stray `|` matching everything), not a real leak wave.
const MAX_SANE_FINDINGS = 75;

type AuditState = { last_scan_at?: string };

type Finding = { url: string; where: string; author: string };

// Renovate in all its forms (GitHub app, self-hosted operator, the old
// rosey bot). Deliberately narrow: other bots are audited.
function isRenovate(login: string | undefined | null): boolean {
    const l = (login ?? "").toLowerCase();
    return l.includes("renovat");
}

async function ghGet(url: string): Promise<any> {
    const res = await fetch(url, {
        headers: { Accept: "application/vnd.github+json", "User-Agent": "lovenet-restricted-name-audit" },
        signal: AbortSignal.timeout(30_000),
    });
    if (!res.ok) throw new Error(`GitHub ${res.status} on ${url.replace(GH_BASE, "")}`);
    return res.json();
}

let requests = 0;

async function ghPage(path: string, query: string, page: number): Promise<any[]> {
    if (++requests > MAX_REQUESTS) {
        throw new Error(
            `GitHub request budget (${MAX_REQUESTS}) exhausted on ${path}: the backlog is larger than one ` +
                `anonymous hour. Rerun in an hour; the cursor has not moved, so nothing is skipped.`,
        );
    }
    const sep = path.includes("?") ? "&" : "?";
    return (await ghGet(`${GH_BASE}/repos/${REPO}/${path}${sep}${query}&per_page=100&page=${page}`)) as any[];
}

// Issues, issue comments and PR review comments: keyset pagination on
// `updated_at` (see the header) so the 1,000-result cap never truncates.
async function ghListByUpdated(path: string, since: string): Promise<any[]> {
    const seen = new Map<number, any>();
    let cursor = since;
    while (true) {
        let last: any;
        let full = true;
        for (let page = 1; page <= PAGE_CAP; page++) {
            const items = await ghPage(path, `sort=updated&direction=asc&since=${encodeURIComponent(cursor)}`, page);
            for (const i of items) seen.set(i.id, i);
            if (items.length) last = items[items.length - 1];
            if (items.length < 100) {
                full = false;
                break;
            }
        }
        if (!full || !last) return [...seen.values()];
        if (last.updated_at === cursor) {
            throw new Error(`GitHub ${path}: over ${PAGE_CAP * 100} items share updated_at ${cursor}`);
        }
        cursor = last.updated_at;
    }
}

// Commits on the default branch: no `sort`, and no 1,000-result cap.
async function ghListCommits(since: string): Promise<any[]> {
    const out: any[] = [];
    for (let page = 1; ; page++) {
        const items = await ghPage("commits", `since=${encodeURIComponent(since)}`, page);
        out.push(...items);
        if (items.length < 100) return out;
    }
}

export async function main(dry_run: boolean = false, since_override: string = "") {
    const { re, entries } = buildPattern(process.env.DATACLASS_APP_NAMES ?? "");

    const state = ((await wmill.getState()) as AuditState | null) ?? {};
    const scanStartedAt = new Date().toISOString();
    const since = since_override ||
        (state.last_scan_at ? new Date(Date.parse(state.last_scan_at) - SKEW_MS).toISOString() : FIRST_RUN_SINCE);

    const [issues, issueComments, reviewComments, commits] = await Promise.all([
        ghListByUpdated("issues?state=all", since),
        ghListByUpdated("issues/comments", since),
        ghListByUpdated("pulls/comments", since),
        ghListCommits(since),
    ]);

    const findings: Finding[] = [];
    for (const i of issues) {
        const author = i.user?.login;
        if (isRenovate(author)) continue;
        const kind = i.pull_request ? "PR" : "issue";
        if (re.test(i.title ?? "")) findings.push({ url: i.html_url, where: `${kind} title`, author });
        if (re.test(i.body ?? "")) findings.push({ url: i.html_url, where: `${kind} body`, author });
    }
    for (const c of issueComments) {
        if (isRenovate(c.user?.login)) continue;
        if (re.test(c.body ?? "")) findings.push({ url: c.html_url, where: "comment", author: c.user?.login });
    }
    for (const c of reviewComments) {
        if (isRenovate(c.user?.login)) continue;
        if (re.test(c.body ?? "")) findings.push({ url: c.html_url, where: "PR review comment", author: c.user?.login });
    }
    for (const c of commits) {
        const author = c.author?.login ?? c.commit?.author?.name;
        if (isRenovate(author) || isRenovate(c.commit?.author?.name)) continue;
        if (re.test(c.commit?.message ?? "")) {
            findings.push({ url: c.html_url, where: "commit message (main history; fixing needs a rewrite)", author });
        }
    }

    if (findings.length > MAX_SANE_FINDINGS) {
        throw new Error(
            `${findings.length} findings exceeds ${MAX_SANE_FINDINGS}: the restricted-name list is probably broken`,
        );
    }

    const scanned = {
        issues_and_prs: issues.length,
        issue_comments: issueComments.length,
        review_comments: reviewComments.length,
        commits: commits.length,
        github_requests: requests,
    };

    if (findings.length > 0 && !dry_run) {
        const lines = findings.map((f) => `• ${f.where} (${f.author}): ${f.url}`);
        await sendEmail(
            `[home-ops] ${findings.length} restricted-name finding(s) in issues/PRs`,
            [
                `Restricted app names (HOMELAB-SPEC L2 #2) appeared in GitHub narrative since ${since}.`,
                `The matched text is deliberately left out of this email.`,
                ``,
                ...lines,
                ``,
                `Next step: rewrite each to generic wording ("the media stack"), then delete the`,
                `old revision in the GitHub UI ("edited" -> revision -> ... -> "Delete revision`,
                `from history"). A changed title leaves a timeline event; an issue may need`,
                `deleting instead. See .agents/instructions/data-classification.md.`,
            ].join("\n"),
        );
    }

    if (!dry_run) await wmill.setState({ last_scan_at: scanStartedAt });
    return { since, scanned, entries, findings };
}

// Same parser as pr-mcp's restricted_filter.py and
// tools/lint-data-classification.py. Errors never echo an entry.
function buildPattern(raw: string): { re: RegExp; entries: number } {
    const parts: string[] = [];
    for (let line of raw.split("\n")) {
        line = line.trim();
        if (!line || line.startsWith("#")) continue;
        for (const e of line.split("|").map((p) => p.trim()).filter(Boolean)) {
            if (e.startsWith("re:")) {
                try {
                    new RegExp(e.slice(3));
                } catch {
                    throw new Error("DATACLASS_APP_NAMES has a malformed re: entry");
                }
                parts.push(`(?:${e.slice(3)})`);
            } else if (/^[A-Za-z0-9._ -]+$/.test(e)) {
                parts.push(e.replace(/[.*+?^${}()|[\]\\]/g, "\\$&"));
            } else {
                throw new Error("DATACLASS_APP_NAMES has an entry that is neither a plain word nor re:");
            }
        }
    }
    if (parts.length === 0) throw new Error("DATACLASS_APP_NAMES env is empty (windmill-workflows ExternalSecret)");
    return { re: new RegExp(`(?<![A-Za-z0-9])(?:${parts.join("|")})(?![A-Za-z0-9])`, "i"), entries: parts.length };
}

// ---------- Email (in-cluster smtp-relay -> Mailgun) ----------
//
// Raw SMTP over plaintext to smtp-relay:2525 (maddy, `tls off`, no auth
// on submission — it relays everything out via Mailgun). Kept
// self-contained per the workflows "no shared modules" convention.

async function sendEmail(subject: string, body: string) {
    const host = process.env.SMTP_HOST ?? "smtp-relay.home.svc.cluster.local";
    const port = parseInt(process.env.SMTP_PORT ?? "2525", 10);
    const from = process.env.NOTIFY_EMAIL_FROM;
    const to = process.env.NOTIFY_EMAIL_TO;
    if (!from) throw new Error("NOTIFY_EMAIL_FROM env not set");
    if (!to) throw new Error("NOTIFY_EMAIL_TO env not set");

    // node:net (Bun implements it natively) in place of the old
    // Deno.connect. Incoming bytes are buffered by the "data" handler;
    // reply() waits until the buffer holds one complete SMTP reply.
    const sock = net.createConnection({ host, port });
    sock.setEncoding("utf8");
    let rbuf = "";
    let closed = false;
    let sockErr: Error | undefined;
    let wake: (() => void) | undefined;
    const poke = () => {
        const w = wake;
        wake = undefined;
        w?.();
    };
    sock.on("data", (chunk: string) => {
        rbuf += chunk;
        poke();
    });
    sock.on("close", () => {
        closed = true;
        poke();
    });
    sock.on("error", (e: Error) => {
        sockErr = e;
        closed = true;
        poke();
    });

    // Read one full SMTP reply. Multi-line replies use "NNN-" for
    // continuation lines and "NNN " (space) on the final line.
    async function reply(): Promise<{ code: number; text: string }> {
        while (true) {
            const last = rbuf.split(/\r?\n/).filter((l) => l.length > 0).at(-1) ?? "";
            if (/^\d{3} /.test(last)) break;
            if (closed) {
                if (sockErr) throw sockErr;
                break;
            }
            await new Promise<void>((r) => {
                wake = r;
            });
        }
        const acc = rbuf;
        rbuf = "";
        return { code: parseInt(acc.slice(0, 3), 10) || 0, text: acc.trim() };
    }
    async function cmd(line: string, expect: number) {
        await new Promise<void>((resolve, reject) => {
            sock.write(line + "\r\n", (err) => (err ? reject(err) : resolve()));
        });
        const { code, text } = await reply();
        if (code !== expect) {
            throw new Error(`SMTP ${line.split(/\s/)[0]}: expected ${expect}, got ${text}`);
        }
    }

    try {
        const greet = await reply(); // 220 banner
        if (greet.code !== 220) throw new Error(`SMTP greeting: ${greet.text}`);
        await cmd(`EHLO windmill`, 250);
        await cmd(`MAIL FROM:<${from}>`, 250);
        await cmd(`RCPT TO:<${to}>`, 250);
        await cmd(`DATA`, 354);
        const msg =
            `From: ${from}\r\n` +
            `To: ${to}\r\n` +
            `Subject: ${subject}\r\n` +
            `Content-Type: text/plain; charset=utf-8\r\n` +
            `\r\n` +
            body.replace(/\r?\n/g, "\r\n").replace(/^\./gm, "..") +
            `\r\n.`;
        await cmd(msg, 250);
        await cmd(`QUIT`, 221);
    } finally {
        sock.destroy();
    }
}
