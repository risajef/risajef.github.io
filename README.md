# Usage

Use a recursive checkout so all pinned embedded applications are present.
Python 3.11 and Node.js 22 are the deployment toolchain.

- `npm ci`
- `apt-get install libasound2`
- `uv sync --frozen`
- `npm run restore-runtime-assets`
- `.venv/bin/python -m scripts.echo_release restore`
- `npm run build-tools`
- `npm run check-site`
- `PATH="$PWD/node_modules/.bin:$PATH" .venv/bin/python -m scripts.site_tts serve`

# Deploying to GitHub Pages

Deployment is manual. Commit and push the intended changes for a regular
deployment with the already published narration:

```bash
git add <changed-files>
git commit -m "Describe the change"
git push origin main
.venv/bin/python scripts/deploy.py
```

The [Deploy GitHub Pages](.github/workflows/deploy-pages.yml) workflow checks
out submodules, restores the pinned runtime and Echo archives, builds the site,
and publishes it at <https://risajef.github.io/>.

The helper requires a clean `main` checkout matching the pushed remote revision
and dispatches that exact commit. It does not stage, commit, push, or publish runtime
assets. Its success means the workflow was requested; inspect GitHub Actions for
the actual build and deployment result.

You can also use **Actions → Deploy GitHub Pages → Run workflow**. Supply the
intended commit SHA in `revision`, or leave it blank to use the selected ref.

## Website narration

The site uses the Echo voice from `gpt-realtime-2.1-mini` for German and English.
Each playlist entry keeps its chapter title. The builder reuses audio for
identical chapter texts and narrates long chapters in smaller requests before
encoding a single MP3. A normal build uses a matching Echo MP3 first and a
valid Piper MP3 as fallback. To publish a full Piper backup build, choose
`audio = piper` in the deployment workflow.

To refresh the narration, add `OPENAI_API_KEY` under **Settings → Secrets and
variables → Actions**. Push the updated content to `main`, then start
**Deploy GitHub Pages** on `main` with `audio = refresh` and `revision` empty.
The workflow generates only new or changed Echo audio, verifies that every
chapter has an Echo MP3, publishes the verified archive, commits
`echo-tts.lock.json`, and deploys. A refresh on a feature branch produces an
`echo-tts-runtime` artifact for review. Ordinary `audio = echo` deployments
use the pinned archive from `echo-tts.lock.json`.

If a refresh fails after OpenAI has generated some sections, pass that run's
ID as `resume_run` when starting the next refresh. GitHub retains the completed
sections as `echo-tts-checkpoint` for seven days.

## Runtime assets and recovery

`runtime-assets.lock.json` pins the release name, archive filename, and exact
SHA-256. `npm run restore-runtime-assets` downloads and verifies those bytes
before installing only models, audio, and Z3. Tracked article images remain
owned by Git. An old v2 archive can contain images; they are verified but ignored.

The initial lock retains the existing published v2 release for compatibility.
Its downloaded archive bytes, checksum, layout, and every manifest hash were verified. Replacing that release's bytes will fail verification.
Future publication creates a new content-addressed release, never an overwrite.
Retain every referenced release and a verified local backup for historical builds.

To restore a local backup without downloading:

```bash
npm run restore-runtime-assets -- --archive /path/to/runtime-assets.tar.gz
```

To refresh the Piper backup, generate and verify its audio locally, then
publish a new runtime release:

```bash
PIPER_TTS_GENERATE_AUDIO=true npm run build
SITE_TTS_PROVIDER=piper PIPER_TTS_GENERATE_AUDIO=false npm run check-site
npm run publish-runtime-assets
```

The publisher builds, packages, creates a uniquely named draft release, downloads
and verifies both uploaded assets, and only then publishes it. It updates
`runtime-assets.lock.json` only after successful publication. Review and commit
that lock together with the corresponding source changes, push, then dispatch
deployment. Never edit the existing release or copy its checksum into the lock
without verifying the archive itself. Failed publication leaves the old release
and lock usable; inspect any leftover draft before retrying.

The archive manifest records the source revision and generation input hashes.
Piper audio generation requires the locally configured GPU/runtime. A deployment
with `audio = piper` validates every cached Piper chapter, so refresh the backup
archive first when the source has changed.

If a referenced release is lost, restore its exact bytes from a verified backup.
If exact recovery is impossible, create a new release and commit a new lock;
do not silently substitute assets for an existing source revision.

`npm run build-tools` stages every embedded application under
`docs/assets/apps`. Applications with a committed Node lockfile build in an
isolated temporary copy; source-static applications are copied as deployment
artifacts. `npm run finalize-site` writes redirects and the compatibility
sitemap after MkDocs has rendered the site. `npm run build-site` performs a
normal MkDocs build followed by finalization, while
`npm run check-site` applies the strict CI checks and validates rendered
language, canonical URL, JSON-LD, and redirect contracts.

Redirects in `mkdocs.yml` are permanent compatibility routes. Do not remove a
redirect unless its legacy URL has an explicit replacement; `check-site`
verifies every declared redirect after each build.

# Components and Features

NP Studio is pinned as the `docs/assets/np-hard` submodule and published at
`/assets/apps/np-hard/`. Its website-specific styles live in
`docs/assets/np-hard-theme.css`; `scripts/build_tools.py` adds them after the
application styles and includes them in the build fingerprint. Update the
submodule to upgrade the app while retaining the website theme.

- Framework: [MkDocs](https://www.mkdocs.org)
- Custom Theme: Allows subpages for pages
- Dark Mode: The main site and embedded tools follow the system preference by default and share saved manual choices
- RSS Feed: The blog entries are in a RSS feed

## Embedded application trust

All embedded tools are trusted components of this website, pinned by submodule
revision and reviewed before upgrading. Each runs in an iframe to separate its
DOM, styles, and script globals from the theme. The website never injects fetched
application markup or scripts into its own document.

These same-origin iframes deliberately retain origin storage, file selection,
downloads, workers, and clipboard behavior. They are not a security boundary:
a compromised tool could access this origin's storage and parent document. Do
not host untrusted applications under this origin. Supporting untrusted tools

`npm run build-tools` adds the shared theme runtime and stylesheet to each
published tool page. App-specific dark colors are centralized in
`docs/assets/theme/app-theme.css`, leaving the pinned submodule sources
unchanged. The runtime reads the site's `retoweber-theme` preference and
updates when the parent page changes it. Supporting untrusted tools
requires a separate origin, a narrow messaging protocol, and a permission review.
Changing origins would also require explicit migration of existing browser data.

## Parent checks

Run `npm test` for focused parent Python regressions and `npm run test:browser`
for Chromium integration checks. These use fixtures, do not build subrepositories,
and do not require voice models. A lightweight CI job runs both on source changes.
For a Python-only checks environment, use `python -m pip install -r tests/requirements.txt`
and `python -m unittest discover -s tests -v`.

Run `npm run build` for the complete application staging and strict rendered-site
validation. The parent checks and full build serve different purposes.
