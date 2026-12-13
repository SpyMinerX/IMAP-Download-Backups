# IMAP Backup

<p align="center"><img src="assets/icon.png" width="128" alt="IMAP Backup icon"></p>

Back up a whole IMAP mailbox to a USB drive (or any folder), then browse it like a normal inbox – on any Mac or
Windows PC, without installing anything.

## Download

Get the latest build from [Releases](../../releases/latest):

| File | For |
|---|---|
| `IMAP-Backup-macOS.zip` | macOS (signed and notarized – unzip and open) |
| `IMAP-Backup-Windows.exe` | Windows (unsigned – if SmartScreen warns, click **More info → Run anyway**) |

Run from source (Python 3.9+, no other dependencies): `python3 imap_backup.py`.
For a native window instead of the browser, first run `pip install pywebview`.

## How to use

1. **Backup tab → Backup drive:** pick your USB drive (drives that already hold a backup are marked "backup found"), or type a folder path.
2. **IMAP account:** server, port, SSL/TLS, username, password. Use an app password for Gmail, iCloud, Outlook, etc.
3. Press **Start / update backup**. Run it again later on the same drive to update – only new mail is downloaded.
4. **Browse tab:** read the backup like an inbox.
5. **Upload tab:** optionally copy the backup into another IMAP account (see below).

## What you get

- **Everything:** every folder and subfolder, every mail, every attachment (nothing is ever deleted from the drive or the server).
- **Standard format:** one `.eml` file per mail, attachments included –
  `<drive>/IMAP-Backup/<user@host>/<Folder>/<Sub>/*.eml`. Apple Mail, Thunderbird and Outlook open these files directly.
- **Read-only on the server:** folders are opened read-only and mail is fetched with `BODY.PEEK`, so nothing is marked as read.
- **Flags kept:** read and starred state are saved and refreshed on every update.
- **Viewer on the drive:** each backup also stores the Windows exe, the macOS app and a short `READ ME` next to the mail, so the
  emails can be opened on a PC that has nothing installed. When the viewer is started from the drive it opens the backup by itself.

## Browsing

- Folder tree with unread counts, unread/starred filters, search (subject, sender, recipient).
- Opens large folders instantly: mail is loaded lazily as you scroll, and a background index makes search work.
- HTML mails render with their images (loaded through a local proxy that only fetches public images). Untick **Load images** to block them.
- Attachments can be downloaded; any mail can be exported as `.eml`.

## Upload (restore / migrate)

The **Upload** tab copies a backup into any other IMAP account, for example after moving to a new provider.

- Choose the backup (drive and account) and which folders to upload.
- Enter the destination server and login, and a **prefix** (default `Imported`). Everything lands below it, e.g.
  `Imported/INBOX`, `Imported/Sent`, `Imported/Projects/2019` – subfolders are kept. Existing mail is never touched or deleted.
- Read, starred, answered and draft flags and the original dates are kept (optional).
- It is resumable: what was already uploaded to that destination and prefix is remembered on the drive, so a second run only adds the rest.
  Uploading the same backup to a different account or prefix starts fresh.
- Some servers reject very large mails; those are logged and skipped, and the rest continues.

## Downloading well

- **Progress:** total on the server, downloaded, speed, time left, live bytes received, and where time goes (server vs. drive).
- **Download to this computer first** (on by default): mails are saved on your computer's fast disk and copied to the drive in the
  background, so a slow USB stick (FAT32 sticks on a Mac are often very slow) no longer holds back the download. Finished mails
  are removed from the staging folder (`~/.imap-backup-staging`) once they are safely on the drive; anything left over is copied on the next run.
- **Spotlight (macOS):** the app adds a `.metadata_never_index` file to the drive so Spotlight does not index it – indexing a USB stick while it is being written to can slow it to a crawl.
- **Parallel connections** (1–8, default 4): more is faster if the server is the bottleneck. Servers that limit logins may do better with 1–2;
  a connection the server stalls is dropped automatically.
- **Mails per request:** leave empty for **automatic** – the app measures real throughput and picks the fastest size. Or set a fixed number.
- **Resilient:** stalled or dropped connections reconnect and continue. A mail only counts as saved once its file is complete, so
  anything missed is picked up on the next run. **Stop** works immediately.
- Tip: use `caffeinate -dims` on macOS to keep the computer awake during a long backup.

## Passwords and privacy

- The password is only stored if you tick **Remember password on this drive**. It is then saved as **plain text** in the account's
  `account.json` on the drive – anyone holding the drive can read it. Leave it unticked on drives you carry around.
- Nothing is sent anywhere except to your IMAP server (and GitHub when the viewer apps are refreshed on the drive).
- The app listens only on `127.0.0.1` and requires a per-run token.

## Build and release (maintainers)

Pushing a tag like `v1.2.3` runs [`.github/workflows/release.yml`](.github/workflows/release.yml), which builds the macOS app and the
Windows exe with PyInstaller, stamps the version into the build, and attaches both to the GitHub release.

The macOS app is signed and notarized when these repository secrets exist: `MACOS_CERT_P12` (base64 Developer ID Application
certificate), `MACOS_CERT_PASSWORD`, `APPLE_ID`, `APPLE_TEAM_ID`, `APPLE_APP_PASSWORD` (app-specific password). Without them the
workflow still builds an unsigned app.
