# IMAP Backup

<p align="center"><img src="assets/icon.png" width="128" alt="IMAP Backup icon"></p>

Pick a USB drive, enter your IMAP login, and every folder, mail and attachment is saved as standard `.eml` files
(`<drive>/IMAP-Backup/<user@host>/<Folder>/*.eml`). Re-running on the same drive only downloads new mail.
The **Browse** tab shows the backup like a normal inbox (folders, search, attachments).

Run from source (Python 3.9+): `pip install pywebview` then `python3 imap_backup.py` (opens a native window; without pywebview it falls back to your browser).
Downloads: see Releases (macOS `.app` zip, Windows `.exe`). The Windows exe is unsigned: choose "More info" → "Run anyway".
Use an app password for Gmail/iCloud/Outlook. Passwords are never stored.
