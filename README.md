# BTG weekly article and Notes publisher

Use this Windows launcher to prepare a Monday–Sunday batch from Google Drive and schedule it through the GoDaddy, Medium, and Substack editors. All three articles are assigned noon Eastern. Substack Notes 1–5 are assigned 9 AM, 11 AM, 1 PM, 3 PM, and 5 PM Eastern.

## Set up Windows and Google access

1. Install Python 3.11 or newer and Google Chrome. Open PowerShell in this directory.
2. Create the virtual environment and install the dependencies.

   ```powershell
   py -3 -m venv .venv
   .\.venv\Scripts\python.exe -m pip install -r requirements.txt
   ```

3. Enable the Google Drive API and Google Docs API in the Google Cloud project that issues your credentials. Use one of these options.

   - With an existing Google Application Default Credentials setup, use an identity with Viewer access to the Generated Content folder and authorize the Drive and Docs read-only scopes. If using a service account JSON file, set `GOOGLE_APPLICATION_CREDENTIALS` to its path outside this repository.
   - With a Google OAuth Desktop client, save the downloaded client JSON as `%LOCALAPPDATA%\BTGWeeklyPublisher\client_secret.json`. To use another location, set `BTG_GOOGLE_OAUTH_CLIENT` to that local path. Add your Google account as an OAuth test user if your consent screen is in Testing. Run source validation and approve the two read-only scopes in the browser. The launcher stores the refresh token in `%LOCALAPPDATA%\BTGWeeklyPublisher\token.json`. [Google Docs Python quickstart](https://developers.google.com/workspace/docs/api/quickstart/python)

4. Create `publisher.local.json` in the repository directory. Use your Generated Content folder ID and the URL visible on your signed-in GoDaddy Blog Posts page. Git ignores this local configuration file.

   ```json
   {
     "generated_content_folder_id": "YOUR_GOOGLE_DRIVE_FOLDER_ID",
     "godaddy_url": "https://blog.marketing.godaddy.com/blog/YOUR_BLOG_ID/posts"
   }
   ```

## Validate and rehearse

1. Double-click `Run_Weekly_Publisher.bat`, choose **Validate Google Drive content only**, and confirm the week. The terminal reports missing or duplicate files and unexpected image dimensions. The fetched assets go under `downloads\YYYY-MM-DD`.
2. Choose **Run test mode**, select one workflow and one publication date, and use one Note number when rehearsing Notes. Test mode stops before the final scheduling action. Article editors can save draft text and retain uploaded images. Review any matching draft before a live rerun.
3. Leave your signed-in Chrome window open. Before running GoDaddy, sign in and leave the configured **Blog → Posts** page open in a tab. The launcher uses that tab and skips GoDaddy if the page is missing. On Chrome 144 or newer, open `chrome://inspect/#remote-debugging` and enable remote debugging. Click **Allow** when Chrome asks to approve the connection. The publisher opens and closes its own Medium and Substack tabs. It leaves the GoDaddy tab and your other tabs open. [Chrome's connection guide](https://developer.chrome.com/docs/devtools/agents/get-started/configuration/#connect-to-an-existing-browser-session)

The implementation has been checked against a full week of source content, local Chrome tests, and single-day live scheduling on all three platforms. Local browser tests also cover consecutive GoDaddy article schedules. A full-week live run remains untested.

## Run or rerun a placement

After the individual workflows pass rehearsal, choose **Run all publishing workflows** or a single workflow from the launcher. Confirm the week, optionally narrow the date or Note number, and sign in when prompted. Review the final report. The publisher checks scheduled items and relevant drafts on the platform and records placement results in `logs\placements.jsonl`.

Use these commands for a targeted run from PowerShell.

```powershell
.\.venv\Scripts\python.exe main.py --mode validate --week 2026-12-14
.\Run_Weekly_Publisher.bat --mode test --workflow substack-notes --date 2026-12-14 --note 1
```

Substitute a future date that has content in Drive when running a browser rehearsal. The script accepts `--mode live` for intentional scheduling. Run `main.py --help` for the available workflow names and filters.

## Resolve problems

- **Google credentials unavailable or access denied.** Check the credential file location, the two read-only scopes, API enablement, and Viewer access. If the publisher’s Desktop OAuth token was revoked or expired, move `token.json` out of the data directory and run validation to sign in again.
- **A matching draft or an uncertain result appears.** Check the platform’s drafts and scheduled list before rerunning the reported date. The publisher keeps an uncertain submission in the log until it can verify the matching schedule. Review that result before making any changes to the log.
- **An editor control changed or an image or article failed verification.** Open the affected platform, review the failed step in the terminal or log, and rerun one placement in test mode after the control or source issue is resolved.
- **A GoDaddy article title exceeds 65 characters.** Shorten the title in its source document if you want to schedule it on GoDaddy. Publisher validation skips the affected GoDaddy placement and preserves the original headline for the other platforms.
- **GoDaddy says “Your browser is a bit unusual.”** Sign in manually in regular Chrome and confirm you can reach the configured Blog’s Posts page before retrying. A GoDaddy sign-in redirect stops that workflow. [GoDaddy's browser warning FAQ](https://www.godaddy.com/help/your-browser-is-a-bit-unusual-faq-41807)
- **The launcher cannot connect to Chrome.** In the signed-in Chrome window, check `chrome://inspect/#remote-debugging`, then approve the browser prompt when the launcher asks to connect. To use the separate publisher profile, run `.\Run_Weekly_Publisher.bat --browser dedicated` from PowerShell.
- **Signed-in Chrome uses a different time zone.** The launcher checks for `America/New_York` before scheduling. Dedicated mode uses the configured Eastern time zone.

## Run the local tests

```powershell
$env:BTG_TEST_CHROME = '1'
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

The Chrome checks use local test pages. Omit the environment variable to run only the Python tests.
