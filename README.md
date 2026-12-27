# EventLens AI

Private event galleries built with [Next.js](frontend/), [FastAPI](backend/app/main.py), Supabase Storage and PostgreSQL with pgvector. The [deployment guide](DEPLOYMENT_GUIDE.md) covers setup, migration and verification.

**Status — staging only.** Commercial use excludes Vercel Hobby. Render Free is suitable for a limited preview. The web container provides private galleries and sharing without PyTorch. Run the CPU stack locally for consented indexing and selfie matching. Keep real client data out of staging.

## Local gallery

1. Copy [backend/.env.example](backend/.env.example) to backend/.env. Set an admin email, a unique password of at least 16 characters and an independent random JWT secret of at least 32 characters. Generate each secret separately with `python -c "import secrets; print(secrets.token_urlsafe(48))"`. Never commit or paste secrets in chat.
2. Use Python 3.12 in a fresh virtual environment. From backend run `python -m pip install -r requirements-web.txt` then `python -m uvicorn app.main:app --host 127.0.0.1 --port 8000 --no-access-log`.
3. In frontend run `npm ci` and `npm run dev` using Node 22. Open [the admin page](http://localhost:3000/admin). Alternatively, `docker compose up --build` from the repository root serves both layers on localhost port 3000 using a named local volume.
4. Create an event with an invitation code and password. Attendees enter both and choose View All Photos without using a camera. A valid event invitation grants the full event gallery. Sharing a link grants bearer access to its selected photos. Keep links private.

## Architecture and audit

Baseline commit 1757abf loaded FaceNet at import, ran a backfill after startup, exposed raw file routes and public Storage objects, and used permissive CORS and public table policies. Password verification previously produced no server-side event authorization. A global RPC and per-match photo lookups risked incorrect results across events. Drive jobs submitted every item at once. The frontend shipped a vulnerable Next.js version and included a designated admin address.

- [Auth](backend/app/routers/auth.py) uses separate admin and event claims. Administrator sessions last one hour, attendee sessions 15 minutes. The public directory is empty. A code lookup returns a masked record until unlocked.
- [Storage](backend/app/storage.py) issues 10-minute signed API tickets. ZIP requests validate each object and never fetch arbitrary submitted URLs. Thumbnails and originals stay private. Revoking a share prevents new tickets. Existing tickets can work until expiry. Refresh the gallery to renew.
- [Matching](backend/app/database.py) uses the event-scoped RPC and a batched photo lookup. Existing FaceNet 512-dimensional vectors stay in place. The model is loaded on demand with serialized CPU execution. Failed model inference cannot silently substitute a different embedding algorithm.
- [Drive](backend/app/drive_importer.py) saves private copies. The queue allows four pending or running admin syncs and one worker. Resubmit an interrupted import with the same event and Drive IDs to skip stored items. An edited Drive file with the same ID must be explicitly deleted before reimport. Job progress survives in the database. Automatic worker recovery is pending.
- [Frontend](frontend/src/lib/api.ts) uploads one compressed image per request, lazy loads QR scanning and pages through galleries. The camera effect stops late streams when the user navigates away.

## Measurements

Windows x64, Python 3.12, CPU, cached FaceNet VGGFace2 weights, NumPy 1.26.4 and OpenCV 4.11.0.86. One fresh process per revision. [Benchmark](backend/benchmark.py) uses psutil peak working set and a 720 × 720 solid JPEG with a forced crop to exercise inference. This measures compute and allocation, not matching accuracy or Linux container memory.

| Measurement | Baseline | Optimization |
|---|---:|---:|
| Import time | 7.802 s | 1.876 s |
| Peak at import | 496.0 MiB | 74.5 MiB |
| First extraction | 3.617 s | 10.229 s |
| Two warm extractions | 481 / 483 ms | 732 / 717 ms |
| Peak through extraction | 700.5 MiB | 686.2 MiB |

Lazy loading moves work to the first request. Warm extraction regressed in this sample. Both inference peaks exceed the free instance budget. No alternate runtime has passed embedding compatibility testing. An ONNX conversion would need the same preprocessing, alignment, three crops, weights and normalization, plus a consented comparison of cosine scores and false matches before use.

## Verification

Run the following in separate processes from backend with SQLite and disposable credentials. Install pytest and httpx for tests. Legacy scripts may call external systems or use real photos. Do not run those against client data.

```sh
python -m pytest -q test_private_flow.py
python -m pytest -q test_auth_flow.py test_drive_helpers.py
python -m pytest -q test_deployment_readiness.py
```

- 24 targeted tests passed. [Synthetic flow](backend/test_private_flow.py) covers admin login, event creation, invalid uploads, password access, cross-event denial, consent, matching, signed files, expiry, ZIP, share revocation, repeat Drive imports, eight concurrent reads, reopening SQLite and deletion. Drive transport and model outputs were stubbed.
- Staging PostgreSQL verified RLS on eight tables, private photos bucket, denied anonymous table and RPC access, service role matching, and isolation of two synthetic vectors in a rolled-back transaction.
- Frontend production build and static export passed. TypeScript passed. ESLint reported 0 errors and 57 warnings. npm audit reported 0 known issues after updating packages. Headless desktop Chrome verified landing widths 390, 768 and 1440, admin login and password entry through to a rendered synthetic gallery image.

Remaining checks include a real Docker build, Linux memory under load, full service-role Storage round trips, Drive credentials, physical iOS and Android cameras and downloads, and consented matching accuracy. The legacy test suite was not run wholesale.
