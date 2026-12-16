# DDOSoft

Website for [DDOSoft](https://ddosoft.com) — sustainable software consulting.

Built with pure HTML5/CSS3/Vanilla JS. No build tools, no npm, no frameworks.

## Development

A local HTTP server is required (`fetch()` is blocked on `file://`):

```bash
python -m http.server 8000
```

Changes are live on page refresh.

## Deployment

While the Pages source is a branch, a merge to `main` is live within minutes: GitHub publishes the branch itself. The workflow in this repo is a nightly check. At 03:00 Türkiye time it validates `main` and deploys it to GitHub Pages again when it has something new. While the source is a branch it is not a release gate, so a merge that fails the checks is still published; wait for the pull request checks before merging (a draft pull request starts none until it is marked ready). `gh workflow run deploy.yml --ref main` runs it at once. Details are in `CLAUDE.md`.

## License

Copyright – DDOSoft. All rights reserved.
