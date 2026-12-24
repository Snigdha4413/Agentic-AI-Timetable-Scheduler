# Setup for shared use

Running `streamlit run app.py` on one computer keeps data in a local file.
For everyone to share one live system you need three things: a hosted
database, the app deployed, and (optionally) the Google Sheet linked.

The **System check** page in the app shows which of these are in place.

## 1. Hosted database (Supabase or Neon, free tier)

1. Create a project. Choose a region **close to where the app is hosted**, not close to you: the app asks the
   database several questions for every page, so distance between those two is what makes it slow.
2. Copy the connection string (Supabase: Connect > Session pooler). It looks like
   `postgresql://postgres.abcd:[PASSWORD]@....pooler.supabase.com:5432/postgres`. If the password has
   characters such as `@ # / :`, use one without them.
3. That string is your `DATABASE_URL`. The app creates its tables itself.
4. To bring over what is already in your local `college.db`:

   ```powershell
   $env:DATABASE_URL = "postgresql://..."
   python move_to_postgres.py college.db
   ```

## 2. Deploy the app (Streamlit Community Cloud)

1. Push this code to GitHub. At share.streamlit.io choose New app, pick the repository, the `chatbot` branch
   (or the branch you merged it into) and the main file `app.py`.
2. Under Advanced settings choose Python 3.12. Under Secrets paste the contents of
   `.streamlit/secrets.toml.example` with your own values.
3. Deploy, sign in with the admin email, open **System check**. "Database" must say *Hosted Postgres*. If it says
   *Local file*, the app did not receive `DATABASE_URL`.
4. Add users under Users.

## 3. Link the college's workbooks

The committee's workbooks are `.xlsx` files in Google Drive. Apps Script (`sheet_script.gs`) does not run inside
.xlsx files, so the app reads the files itself. Pick the simplest access that works:

| Sharing of the file | What to set |
|---|---|
| Anyone with the link can view | nothing, or `GOOGLE_API_KEY` (avoids downloading unchanged files) |
| Only named people | a service account, below |

**Service account** (also needed to write the live copy):
1. console.cloud.google.com > new project > enable the **Google Drive API**.
2. IAM > Service accounts > create one (no roles) > Keys > Add key > JSON.
3. Put the whole JSON in the secret `GOOGLE_SERVICE_ACCOUNT_JSON` (between triple single quotes).
4. Ask the owner of the workbooks to share them with the account's email address as **Viewer**.

Then in the app: **Live sheets** > paste each link. Before the first link, set the academic year and term under
Data > Settings, because bookings such as "Booked on 5 Jan" have no year.

**Checking by itself.** The app checks when someone opens it (at most every 10 minutes). To check when nobody has it
open, `.github/workflows/sync.yml` runs every 15 minutes: add `DATABASE_URL` and the Google secret under the
repository's Settings > Secrets and variables > Actions. GitHub runs timers only from the repository's default
branch, may start them late, and pauses them in public repositories after 60 days without a commit.

**A live copy in Excel layout.** Versions > "Keep a live copy in Google Drive". Create two empty .xlsx files, share
them with the service account as **Editor**, paste their links. The app never writes to the college's own files.

If the master is ever converted to a native Google Sheet, `sheet_script.gs` can send edits within seconds: see the
notes at the top of that file.

## 4. Housekeeping

- Back up: Supabase > Database > Backups, or download each view from
  Timetables.
- New semester: upload the new workbooks and inputs, generate, publish.
- Tests: `python -m pytest tests`.
