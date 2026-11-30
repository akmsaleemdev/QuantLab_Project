# Website Uptime Monitor

A private dashboard for Google, GitHub and Cloudflare availability. Checks run concurrently every five minutes. Two consecutive failures create one down event. The first successful check creates one recovery event with downtime.

The default Render deployment uses the Free plan. The app saves alert history and monitoring state in local SQLite storage during each running session. Open the dashboard to read alerts. An optional permanent outbound webhook can deliver the same JSON events to your own integration.

## Deploy on Render

1. Open the GitHub repository and confirm the main branch contains render.yaml.
2. Sign in to Render and choose **New → Blueprint**. Connect your GitHub account, authorize access to **akmsaleemdev/QuantLab_Project**, and select that repository.
3. Select **main** and use **render.yaml** at the repository root. Confirm the service's instance type is **Free**, then select **Deploy Blueprint**. The Blueprint creates one web service with local temporary storage.
4. When Render prompts for **DASHBOARD_PASSWORD**, enter your chosen password. For an existing service, open **Environment**, edit DASHBOARD_PASSWORD and save with a redeploy.
5. Once the service shows **Live**, open its HTTPS URL. Sign in with username **admin** and the password you configured.
6. Wait for the first cycle. Expect a row for each configured site, HTTP codes and latency. Check **Logs** for the Started message and three probe entries. After five minutes, confirm **Last completed check** advances.
7. Keep the dashboard open during your initial test and confirm **Last completed check** advances. On the Free plan, uptime totals, logs and alerts reset when Render replaces the filesystem during a restart, deployment or idle spin-down.
8. Optional. Under **Settings → Custom Domains**, add your domain and apply the DNS records Render provides. Render manages HTTPS.

Free web services sleep after 15 minutes without inbound traffic. Website checks stop while the service sleeps. Opening the dashboard wakes the service, which can take about a minute. Free instances have ephemeral filesystems, so monitoring state and alert history can reset on sleep, restart or redeployment. Free instance hours are shared across the workspace, with 750 hours per month. [Render free service behavior](https://render.com/docs/free)

The service URL continues to work while the service exists, including after it wakes. Continuous unattended monitoring and durable history require a hosting and storage arrangement that supports those capabilities.

If you already created the earlier Starter service, open its **Settings** and review its current instance type and disks before changing it. Save any required history before removing an existing disk, because removing it deletes its stored data. Select **Free** for the instance type and set DATA_DIR to **/tmp/uptime-monitor**. If Render blocks a downgrade while a disk is attached, remove the disk after saving the data you need, then retry. Confirm the deployed configuration matches render.yaml.

The Render-provided URL remains assigned to the service while it exists. Your alert history lives in your app. Configure a custom domain if you want an address you control.

## Render configuration

| Setting | Default | Purpose |
| --- | --- | --- |
| DASHBOARD_PASSWORD | Required at deployment | Nonempty password. Login user is admin. |
| DATA_DIR | /tmp/uptime-monitor | Temporary database and logs for the Free instance. |
| CHECK_INTERVAL_SECONDS | 300 | Positive interval in seconds. |
| FAILURE_THRESHOLD | 2 | Positive consecutive-failure threshold. |
| SITES | Google, GitHub, Cloudflare | Comma-separated absolute HTTP(S) URLs. |
| WEBHOOK_URL | Empty | Optional permanent outgoing JSON receiver. |

Set overrides on the service's **Environment** page, save and redeploy. The JSON configuration example uses the same interval, threshold and sites keys. Environment settings take precedence over config.json.

Keep one service instance and one Gunicorn worker. The supplied gunicorn.conf.py enforces one worker with four HTTP threads. Completed cycles are saved atomically. The app resumes previous state when its database remains available. Free-plan filesystem resets start a new monitoring session.

Use the supplied start command exactly. Its post_worker_init hook starts the monitoring thread inside the serving worker, including when Gunicorn preloads the app. Health uses process-local monotonic progress so old database timestamps cannot prevent a fresh worker from starting.

Basic authentication protects the dashboard, script and JSON status API. Use Render's HTTPS address. The unauthenticated /healthz route exposes only a boolean and reports failure if the coordinator exits or stops completing cycles. A monitored site's failure is separate from coordinator health.

## Alerts without a temporary endpoint

Within the available local database, the dashboard records the newest 10,000 transition events and displays the latest 100. Down events include the failure count, HTTP status or null, error and UTC detection time. Recovery events include response time and downtime measured from the confirmed down timestamp.

The first successful check after DOWN records one **Back up** message. Continued successful checks produce ordinary check entries. The human-readable **uptime_monitor.log** file lives in DATA_DIR and includes a recovery line such as **Back up after 10m 12s**. Rotation retains three backups of up to 1 MiB each. The same log messages are available in the Render service's Logs view.

To receive external notifications, set WEBHOOK_URL to a permanent endpoint that accepts the documented JSON schema. The outgoing request timeout is 10 seconds, with three retries after 1, 2 and 4 seconds. Receiver acknowledgements can be lost, so deduplicate by URL, event and transition timestamp. Exhausted external deliveries are logged and dropped. The dashboard retains the event. The app records alerts in its dashboard by default. Email and phone notifications require a separate integration.

## Local dashboard on Windows

From PowerShell in the project directory, generate a session password and start the local development server.

~~~powershell
Set-Location 'D:\projects\QuantLab'
$env:DASHBOARD_PASSWORD = python -c "import secrets; print(secrets.token_urlsafe(24))"
$env:DASHBOARD_PASSWORD
python .\web_app.py
~~~

Open http://127.0.0.1:8000 and log in as admin using the printed password. Local data is stored under data/. Ctrl+C stops the server. The local server is for development. Render uses Gunicorn.

The dashboard reads its password from process environment variables, with a local .env file as a fallback. Local .env files are ignored by Git.

## Standalone monitors

Both command-line implementations remain available.

~~~powershell
python .\uptime_monitor.py --once
python .\uptime_monitor.py
pwsh -NoProfile -File .\Uptime-Monitor.ps1 -Once
pwsh -NoProfile -File .\Uptime-Monitor.ps1
~~~

Without WEBHOOK_URL, the standalone scripts save alert JSON in uptime_monitor.log. They read an optional WEBHOOK_URL from a local .env file if no process environment value is present. Set a permanent URL to enable outgoing POSTs and use --test-webhook or -TestWebhook to test it.

The CLI uses Python 3.10+ standard library only. PowerShell needs version 7+. Gunicorn is a separate dependency for hosting the web dashboard on Linux. Both CLIs keep state within a session. They rotate logs at 1 MiB with three backups. Set NO_COLOR to disable ANSI output. A nonzero exit from webhook test mode indicates failed delivery.

## Behavior and verification

GET probes evaluate the configured endpoint's response headers. A redirect counts as a reachable endpoint. Timeouts, transport failures and status codes of 400 or greater fail. Uptime is successful probes divided by total probes. A warning observation retains the UP state until the failure threshold is reached.

When every site fails in a multi-site cycle, the monitor logs a possible local network issue, clears pending failure streaks and preserves confirmed states. This heuristic can suppress a genuine simultaneous outage. Single-site monitoring uses the normal failure threshold.

Run the offline acceptance tests.

~~~powershell
python -m unittest test_web
python test_monitor.py
~~~

Set PWSH to a PowerShell executable path or install it on PATH to include that implementation. Add --powershell to require it.

The tests verify isolated failures, one down event after two consecutive failures, silence during continued failures, one recovery with matching downtime, concurrent probes, log rotation, shared-failure suppression and retry delays. Dashboard tests cover authentication, protected routes, persisted events and restart behavior. CI also starts Gunicorn on Linux and tests its real HTTP entry point.

For a live simulation, add https://outage-test.invalid as a fourth SITES URL and shorten the interval to five seconds. With the other sites reachable, expect a warning and then one down event. Restore the configuration afterward. To test recovery reliably, use a controlled endpoint whose response can be changed between 503 and 200 while monitoring continues.

Configuration is trusted operator input. Use public URLs and protect access to the Render account. Monitor operation is limited by the availability of the host and its network. Gaps between probes and periods when the Free service sleeps remain unobserved.
