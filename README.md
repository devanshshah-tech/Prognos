# PROGNOS

[![Application CI](https://github.com/devanshshah-tech/Prognos/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/devanshshah-tech/Prognos/actions/workflows/ci.yml)
[![Documentation CI](https://github.com/devanshshah-tech/Prognos/actions/workflows/docs.yml/badge.svg?branch=main)](https://github.com/devanshshah-tech/Prognos/actions/workflows/docs.yml)

> **Clinical photography and follow-up records for hospitals.** Hospital teams document visits with patient consent, control who can review them, and compare photographs across follow-ups.

**[Open PROGNOS](https://prognos.sureshots.in/)** · **[Read the help center](https://devanshshah-tech.github.io/Prognos/)** | **[Changelog](https://devanshshah-tech.github.io/Prognos/changelog/)**

## Clinical workflow

![PROGNOS workflow from Google sign-in and patient consent through photo capture and authorized review](website/docs/_assets/clinical-workflow.svg)

- **Capture visits on a phone.** Choose a treating doctor and, where configured, an OPD or camp assignment. Record consent, preview the photos, and save the visit. Matching same-day retakes share a visit number and preserve both photo sets.
- **Review and compare photos.** Find cases by UHID or case number, browse recent visits, and compare photos by date. Open thumbnails to zoom, pan, rotate, or move through the gallery.
- **Share visits with a colleague.** Treating doctors can grant time-limited access to selected visits or all current visits they treat for that patient.
- **Manage a hospital workspace.** Hospital administrators manage doctor and assistant access, configure treating doctors and rotations, and connect private Google Drive storage. Platform administrators provision hospital workspaces separately.

## Architecture and data connections

![PROGNOS on Render connects to Neon PostgreSQL over pooled and direct TLS connections and delivers photographs from private Google Drive](website/docs/_assets/data-connections.svg)

| Component | Stack | Responsibility |
| --- | --- | --- |
| Web application | Python, Django, Render | Validates and compresses uploads, strips image metadata, checks record and photo access, and renders visit and comparison pages. |
| Records and thumbnails | PostgreSQL on Neon, psycopg | Stores visits, permissions, photo references, and thumbnails. The app uses a pooled TLS connection for requests and a direct TLS connection for migrations. |
| Full photographs | Private Google Drive | Holds full photographs for connected hospital workspaces. Django checks access before serving full photos or thumbnails. |
| Identity and roles | Google OAuth, Django allauth | Matches invited accounts and applies workspace permissions. Administrative access requires two-factor authentication. |
| Delivery and documentation | GitHub Actions, Docusaurus, GitHub Pages | Checks the app on Windows and PostgreSQL and publishes the help center through its own workflow. |

## Quickstart

Use Python 3.12 and synthetic records. Run the PowerShell setup in a shell without PostgreSQL settings (`DATABASE_URL`, `DATABASE_URL_UNPOOLED`, `DB_NAME`, or `DJANGO_DATABASE_UNPOOLED`) so Django uses local SQLite.

```powershell
py -3.12 -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.lock
$env:DJANGO_LOAD_ENV_FILES = 'false'
$env:DJANGO_DEBUG = 'true'
.venv\Scripts\python.exe manage.py migrate
.venv\Scripts\python.exe manage.py runserver
```

Open [localhost:8000](http://localhost:8000/). To use Django admin locally, first run `.venv\Scripts\python.exe manage.py createsuperuser`. To test Google sign-in, configure a development OAuth client with the callback `http://localhost:8000/accounts/google/login/callback/` and set the Google variables listed in [`.env.example`](.env.example). If you use `.env.local` for this configuration, enable local environment-file loading for that session.

## Checks and releases

With Python dependencies installed and Node.js available, run these from the repository root.

```powershell
npm.cmd test
node --test tests/*.test.cjs
```

`npm.cmd test` runs the Django suites with isolated SQLite settings. [Application CI](.github/workflows/ci.yml) runs the Windows and PostgreSQL jobs. Render releases are triggered manually after verification.

To work on the help center, use Node.js 24. From `website/`, run `npm.cmd ci --ignore-scripts`, then use `npm.cmd start` to preview or `npm.cmd run build` to verify links and generate the static site. The [docs workflow](.github/workflows/docs.yml) publishes from `main` when `website/` or the docs workflow changes. The public build uses `website/docs/` as its content source.

## Repository layout

```text
patientrecords/     Django settings, database configuration, and routing
users/              Clinical workflows, workspace roles, and private photo delivery
static/users/       Camera, photo viewer, and comparison controls
tests/              Browser JavaScript tests
website/            Docusaurus help center and shared diagrams
docs/               Runbooks and verification history
.github/workflows/  Application checks and GitHub Pages deployment
```

## Documentation

| Audience | Start here |
| --- | --- |
| Assistants, doctors, and hospital administrators | [PROGNOS help center](https://devanshshah-tech.github.io/Prognos/) with Explanation, How-to guides, Reference, and Tutorials |
| Contributors | [Specification](SPEC.md), [engineering rules](AGENTS.md), and [verification history](docs/VERIFICATION.md) |
| Operators | [Render setup](docs/RENDER_PREVIEW.md), [Neon setup](docs/NEON.md), [Drive setup](docs/GOOGLE_DRIVE_SETUP.md), and [deployment gates](SPEC.md#exit-criteria-clinical-production-launch) |

## License

[MIT](LICENSE)
