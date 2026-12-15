# Talya-Tube

One shared feed where guests send Talya messages, photos and videos for her
bat mitzvah (English / עברית).

## Run

```bash
python3 server.py
```

Open http://127.0.0.1:8081 (or your PORT).

## How guests use it
1. Choose language: **English** / **עברית** (remembered on the phone)
2. Enter your name (remembered; tap your name in the top right to change it)
3. "Send messages and videos to Talya for her Bat Mitzvah!" → **Let's go!**
4. The feed: newest posts at the bottom, like a chat. The bottom bar has:
   - 📷 take a photo, 🎥 record a video (opens the phone's own camera)
   - 🖼️ pick photos/videos from the gallery (several at once)
   - a message box and **Send**

Everyone can ❤️ any post and delete their own posts.

## Admin
Enter the name `Aba313` to get delete-anything access. You then show up as "Aba".
To change the secret, set `ADMIN_NAME` (and optionally `ADMIN_DISPLAY`) in
Render's Environment. Do this if the code is in a public GitHub repo.

### After the party: view-only mode
As Aba, tap your name (top right) and turn on **Event over (view only)**.
Everyone can still see the whole feed, but only you can post or delete. Nobody
else can post, heart or delete. New visitors skip the name screen. Phones that
already have the site open switch over within a few seconds. Turn it off again
to reopen posting.

## Limits
- Videos: up to 200 MB each (`MAX_UPLOAD_MB`). Photos are shrunk on the phone before sending.
- Messages: up to 1000 characters.

## Deploy (Render)
- Start command: `python3 server.py`
- To keep everything safe across restarts, set up cloud storage: see [STORAGE.md](STORAGE.md).
