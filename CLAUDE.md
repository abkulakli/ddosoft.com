# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

DDOSoft is a static single-page landing website for a sustainable software consulting company. Built with pure HTML5/CSS3/Vanilla JavaScript — no build tools, no npm, no frameworks.

**Live site**: ddosoft.com (deployed via GitHub Pages)  
**Founder**: Dr. Ayşe Pınar KULAKLI — [LinkedIn](https://www.linkedin.com/in/apkulakli)  
**Contact**: info@ddosoft.com  
**LinkedIn**: [linkedin.com/company/ddosoft](https://www.linkedin.com/company/ddosoft)

### Products
- **Zekky** — casual math and reflex mobile game (Godot), playable free in the browser at [zekky.ddosoft.com](https://zekky.ddosoft.com) (an independent subdomain served from the DDOSoft cluster, not from this repo). English and Turkish, no ads, collects no data. Not in a store yet, so the homepage card links to the landing page and never promises an Android download.
- **Portfonio** (Beta) — Django app for Turkish mutual fund portfolio management (TEFAS data). [www.portfonio.com](https://www.portfonio.com).
- **SimItNow** (formerly SimIt, renamed 2026-08-25 to resolve a trademark conflict) — [www.simitnow.com](https://www.simitnow.com), an independent domain, not a ddosoft.com subdomain. The old `simit.ddosoft.com` still resolves for now but is no longer the canonical link.

### Services
Software consulting (OCPP 1.6, EV charging, AWS, embedded), digital transformation (cloud migration, CMMI), custom development (Python/Django, C++20, WebSocket protocols). 15+ years experience.

## Local Development

A local HTTP server is **required** — `fetch()` calls for JSON/HTML are blocked by CORS on `file://`.

```bash
python -m http.server 8000   # Python 3
npx http-server              # Node.js
php -S localhost:8000        # PHP
```

No install, build, or compile step. Changes are live on page refresh.

**Validation**: `python3 scripts/validate-site.py` — stdlib only, no install. Checks HTML nesting, language-file validity, that every `data-lang-key` / `data-lang-href` exists in **both** language files, that relative links and assets resolve, that the Google tag is in every page, that no removed quantitative claim has crept back, and that the sitemap covers every top-level page and lists no page whose file is gone. Run it before pushing; it is the only safety net this repo has.

**Checks for the workflow**: `python3 scripts/test-ci.py` uses only the standard library (`unittest`) and needs no install. It reads `.github/workflows/deploy.yml`, evaluates each job's `if:` for a schedule, a dispatch, a draft and a ready pull request, pins the trigger block and the Pages job, and runs `scripts/ci/changed-since-last-run.sh` against a fake `gh`. The `validate` job runs it after the site checks. Run it after any edit to the workflow or the script. A new workflow file fails it until it gets the same draft rule and its own pins. Everything under `scripts/` is published with the site, like every other file in the repo.

**Deployment**: while the Pages source is a branch (see "Pages source and the schedule" below), a merge to main is live within minutes, published by GitHub's own `pages-build-deployment` run, and `.github/workflows/deploy.yml` is a nightly check and re-deploy that is not a release gate: a merge that fails `validate` is still published, so wait for the pull request checks before merging. The workflow runs on a daily schedule (`0 0 * * *`, which is 03:00 Türkiye time, Türkiye being UTC+3 all year), on `workflow_dispatch` and on pull requests. It has no `push` trigger, so the workflow itself picks a merge up at the next scheduled run, up to about 24 hours later. The first job, `changed`, runs `scripts/ci/changed-since-last-run.sh`: any event but a schedule builds, and a schedule builds only when main is ahead of the head of the newest successful non-pull-request run of this workflow. It builds whenever it cannot judge (no earlier run, a failed API call, a compare that is not `ahead`, 300 file names or more). `validate` and `deploy` need `changed` and run only when it says `build`. A quiet night is a green run in which only `changed` ran, and its run summary says why. A failed run is not a success, so the next night tries again. There is no `PATH_FILTER`: the old push trigger had no `paths:`, so any change to main deploys. The workflow writes nothing back to main, so no bot commit can make the next night look changed. `gh workflow run deploy.yml --ref main` validates and deploys main at once (the re-deploy and recovery path). The same command with another `--ref` validates only: `deploy` runs only for a non-pull-request run on `main`, because the `github-pages` environment accepts deployments from `main` alone and a deploy job started anywhere else fails at that gate before any step runs. `.nojekyll` prevents Jekyll processing. `CNAME` sets the custom domain.

**Pages source and the schedule**: the repository's Pages setting is deploy from a branch (`gh api repos/abkulakli/ddosoft.com/pages --jq .build_type` prints `legacy`). GitHub's own `pages-build-deployment` run therefore publishes main as soon as a merge lands, and the `deploy` job publishes the same files a second time, so the daily schedule does not delay the live site while that setting stays. Setting it to `workflow` makes `deploy` the only publisher and then a merge really goes live at 03:00; that is the owner's decision. A public repository also stops scheduled runs after 60 days with no repository activity (`gh workflow list --all` shows the workflow as `disabled_inactivity`); `gh workflow enable deploy.yml` starts them again, and a dispatch deploys in the meantime.

**Pull request checks**: a pull request that is still a draft starts no job. `on.pull_request.types` is `[opened, synchronize, reopened, ready_for_review]` (naming a type replaces GitHub's default list, so all four are written) and `changed` carries `if: github.event_name != 'pull_request' || github.event.pull_request.draft == false`. `converted_to_draft` is left out because its skipped run would still join the concurrency group. A skipped check on a draft is not a pass and there is no branch protection, so mark the pull request ready with your own login (`gh pr ready`) and wait for the run that starts then before merging. Runs on `main` share one concurrency group and are never cancelled.

## Git Workflow

The primary workspace stays checked out on `main` at all times. Never commit a change directly onto whatever branch happens to be checked out there — a stray commit can land on someone else's in-progress branch (e.g. one already carrying an unmerged commit from earlier work) and has to be reverted out again.

For any change, create a git worktree for it instead of `git checkout -b` in the main workspace. Commit inside that worktree, push it, and open a PR (`gh pr create`) once the change is ready — a pushed branch should never sit without a PR.

Only remove a worktree and delete its branch after the user explicitly confirms the PR merged (verify with `gh pr view <n>` rather than assuming). Then fast-forward the main workspace's `main` to pick up the merge.

## Architecture

### DRY Component System

Header and footer live **only** in `components/header.html` and `components/footer.html`. Every page uses placeholder divs:

```html
<div id="header-placeholder"></div>
<!-- page content -->
<div id="footer-placeholder"></div>
<script src="js/component-loader.js"></script>   <!-- must be first script -->
```

`js/component-loader.js` injects the components, then rewrites their links for the current page's depth. The prefix is computed from directory depth (`ComponentLoader.getPathPrefix()`), so it works at any nesting level — `dir/x.html` gets `../`, `dir/sub/x.html` gets `../../`. Never hardcode `../` against a specific directory.

Links in the components that point at another page (not a `#section`) need a `data-internal-link="<page>.html"` attribute carrying the root-relative path; the loader prefixes that value.

### Multilingual System (EN/TR)

Translations live in `lang/en.json` and `lang/tr.json`. Every visible text element carries a `data-lang-key` attribute:

```html
<h1 data-lang-key="hero.title"></h1>
```

`js/language-manager.js` handles detection (URL param `?lang=tr` → localStorage → browser lang → EN default), real-time switching without reload, and meta tag / `<html lang>` updates.

**Important:** If no `?lang=` param is present, `language-manager.js` immediately redirects to `?lang=en`. The bare URL `https://www.ddosoft.com/` never serves content directly. Always use `?lang=en` / `?lang=tr` in canonical URLs, sitemap `<loc>` values, OG URLs, and hreflang `href` attributes.

### Per-language pages (`data-page-lang`) — currently unused

The site has no articles. `language-manager.js` still supports a page that carries its prose directly in the HTML, one file per language, and declares `<html lang="tr" data-page-lang="tr">`. For such a page the manager **does not touch** title, description, canonical, OG tags or hreflang links, and only repoints the EN/TR buttons at the page's counterpart (read from the static hreflang alternates), so the page must hand-write its own canonical (with `?lang=`), reciprocal absolute `en` / `tr` / `x-default` alternates, title, description, OG and Twitter tags. `scripts/validate-site.py` has no check for such pages; add one if the mechanism is used again.

### Page Structure

- `index.html` — single-page: Hero · Services · Products · About · Contact
- There is no separate products page: the Products section of `index.html` holds one card per product (Zekky, Portfonio, SimItNow), and each card links straight to that product's own site. A new product is a new card. Any new page other than the homepage must declare `meta.pages.<page>.canonical` in the language files: a page with that key gets its own canonical, `og:url`, title and description at runtime, while a page without it inherits the homepage's.
- `components/` — shared header and footer (single source of truth)
- `lang/` — `en.json` and `tr.json`
- `js/` — component-loader, language-manager, main, structured-data-manager
- `css/styles.css` — single stylesheet, mobile-first, light theme with one dark surface (the hero protocol trace)

### Brand & Logo

`logo.png` — transparent PNG (354×240, trimmed to the wordmark), used in nav/footer and as the schema.org `logo`. Source of truth for the brand mark. Use absolute path `/logo.png` in components so it resolves correctly from both root and subdirectory pages.

Favicon set, all derived from the same artwork and referenced with absolute paths in every page `<head>`: `favicon.ico` (16/32/48), `icon-192.png`, `icon-512.png` (both transparent, also listed in `site.webmanifest`), `apple-touch-icon.png` (180×180, opaque on `#050d07` because iOS fills transparency with black). The logo must keep its alpha channel — a white-background export looks like a sticker on the tinted `--paper-2` sections.

### Design Tokens (css/styles.css)

| Token | Value | Use |
|-------|-------|-----|
| `--paper` / `--paper-2` | `#F4F6F3` / `#EAEFEC` | Page background / tinted sections (Products, Contact) |
| `--ink` / `--ink-2` | `#0E1F1A` / `#4A5B55` | Text / secondary text |
| `--line` | `#D5DDD8` | Hairlines between rows |
| `--signal` / `--signal-ink` | `#0A7F59` / `#076646` | Buttons, links, badges (both pass 4.5:1 on `--paper`) |
| `--console-*` | `#0B1713` base | The only dark surface: the stack panel in the hero |
| `--font` | Schibsted Grotesk | Everything except the stack panel and tags |
| `--mono` | IBM Plex Mono | Stack panel and small technical tags only |

Layout rules: left-aligned, no cards, no all-caps labels, no numbered markers, no emoji icons; each section has its own structure (ruled service rows, horizontal product rows, two-column about, one large email link). The only non-user-triggered motion is the hero stack panel revealing once on load (CSS only, off under `prefers-reduced-motion`). DDOSoft is a software consultancy, not an OCPP company: OCPP is one technology among others and one product (SimItNow), so it never headlines the hero or the meta description. The panel lists only technologies named in the service copy; change it together with that copy.

### SEO

`sitemap.xml` lists all live pages with `hreflang` entries. **Update it whenever pages are added or removed.**

`js/structured-data-manager.js` injects JSON-LD schema.org markup dynamically. It bootstraps off the `languageApplied` event that `language-manager.js` dispatches once translations are loaded — not a timer — because it reads its field values out of the language data.

**Homepage metadata has two sources that drift apart.** The static `<head>` in `index.html` is what crawlers that skip JavaScript see; for pages without `data-page-lang` `language-manager.js` overwrites title, description, canonical, OG and Twitter tags at runtime from `meta.*` in `lang/en.json` / `lang/tr.json`. Change both when touching either. `sitemap.xml` lists only `www.ddosoft.com` URLs (never another host).

`scripts/validate-site.py` does not fetch absolute URLs. After touching canonical, `og:image`, `twitter:image`, the schema `logo` or the sitemap, run `curl -s -o /dev/null -w '%{http_code}'` on each one (200 expected). The only preview image is the square `icon-512.png`, so `twitter:card` is `summary`; going back to `summary_large_image` needs a 1200×630 image.

Content policy: no performance or savings figure goes into any page of the site unless a measurement backs it and the methodology is stated. Test counts and coverage percentages are kept qualitative, because they drift with every commit and the site cannot be updated per commit.

### Analytics

The Google tag (`G-R6E0SJZXT0`) is pasted as the first thing in every page's `<head>`, components excluded. It is per page rather than a shared script because there is no build step and a shared file would delay it. A new page must carry it too; `scripts/validate-site.py` fails any page missing it or carrying it twice. The site has no cookie-consent banner, unlike the other DDOSoft apps (portfonio, simitnow), which load the tag only after consent.

## Quality Targets

- **Performance**: FCP < 1.5s, LCP < 2.5s, CLS < 0.1, total page < 2MB
- **Accessibility**: WCAG 2.1 AA — semantic HTML, ARIA labels, keyboard navigation, screen reader support
- **Browser support**: Chrome 90+, Firefox 88+, Safari 14+, Edge 90+
- **Responsive**: mobile-first, tested at 320px / 768px / 1024px+

## Key Standards

- **DRY**: Never hardcode nav, footer, or contact info. Use the component system.
- **Translations**: All visible text needs a `data-lang-key` and entries in both JSON files.
- **No frameworks**: Vanilla JS only. No jQuery, no npm packages.
- **CSS**: Keep BEM class naming. Add `-webkit-` prefixes before unprefixed vendor properties.
- **Images**: Use absolute paths (`/logo.png`) in shared components to work from any page depth.
