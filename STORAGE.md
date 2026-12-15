# Keep videos forever (Talya-Tube)

Free Render wipes the server's disk whenever the app restarts, redeploys, or
falls asleep after 15 minutes without visitors. To keep everything, connect a
**Cloudflare R2** bucket. The app then stores in it:

- every uploaded video and thumbnail
- the database (the video list, guest names, comments, likes) as `talyatube-db.json`

When Render restarts, the app reloads everything from the bucket.

---

## Set up Cloudflare R2 (about 10 minutes)

R2 is free up to 10 GB, with no download fees. Cloudflare asks for a payment
card to turn R2 on, even on the free tier.

1. Sign up at https://dash.cloudflare.com
2. Left menu → **R2 Object Storage** → turn on R2
3. **Create bucket** → name it `talyatube-videos` → Create
4. Open the bucket → **Settings** → **Public Development URL** (r2.dev) → **Allow**.
   Copy the URL; it looks like `https://pub-xxxxxxxx.r2.dev`
5. Back on the R2 overview page → **Manage API tokens** → **Create API token**
   - Permissions: **Object Read & Write**
   - Specify bucket: `talyatube-videos`
   - Create, then copy the **Access Key ID** and **Secret Access Key**.
     The secret is shown only once.
6. Your **Account ID** is on the R2 overview page (right side).
7. Let phones upload straight into the bucket: open the bucket → **Settings** →
   **CORS Policy** → **Add CORS policy**, paste this, and save:

   ```json
   [
     {
       "AllowedOrigins": ["https://talyatube.onrender.com"],
       "AllowedMethods": ["PUT", "GET", "HEAD"],
       "AllowedHeaders": ["content-type"],
       "MaxAgeSeconds": 3600
     }
   ]
   ```

   Photos and videos then go from the guest's phone directly to R2 and never
   pass through the small Render server, so several big videos at once can't
   crash it. If you later use a different web address, add it to `AllowedOrigins`.

## Add the keys on Render

Render dashboard → the talyatube service → **Environment** → add:

```text
R2_ACCOUNT_ID=<account id>
R2_ACCESS_KEY_ID=<access key id>
R2_SECRET_ACCESS_KEY=<secret access key>
R2_BUCKET=talyatube-videos
R2_PUBLIC_BASE=https://pub-xxxxxxxx.r2.dev
```

Save. Render redeploys by itself. In the **Logs** tab you should see
`Cloud storage ON: bucket 'talyatube-videos'`.

Then test it: upload a video, use **Manual Deploy → Restart service**, and
check that the video is still in the app.

Also check that uploads go **straight to R2**. In the Render **Logs**, a
photo or video upload should show `POST /api/posts/upload-url` and then
`POST /api/posts/complete`. If you see `POST /api/posts/media` instead, the
CORS policy (step 7) isn't working, and uploads are going through the Render
server. They still work, but big videos at the same time could overload it.

## Notes

- Anything uploaded **before** the keys were added was only on Render's disk
  and is not copied over. Upload again after setup if needed.
- If the bucket can't be reached when the app starts, the app refuses to
  start rather than come up empty. Check the keys in the logs if that happens.
- Any S3-compatible storage works (Backblaze B2, AWS S3): set `S3_ENDPOINT`,
  `S3_REGION`, and the `R2_*` key/bucket variables.
- To save everything to a computer after the event, download the bucket with
  a tool such as `rclone` or from the Cloudflare dashboard.

## Local dev

No environment variables needed. Uses `./data/talyatube.sqlite3` and `./uploads/`.
