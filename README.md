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

A scheduled GitHub Actions run at 03:00 Türkiye time validates `main` and deploys it to GitHub Pages when it has something new. `gh workflow run deploy.yml --ref main` does it at once. Details are in `CLAUDE.md`.

## License

Copyright – DDOSoft. All rights reserved.
