# Website Uptime Monitor

Checks Google, GitHub and Cloudflare every five minutes. Two consecutive failures create one down alert. Recovery creates one **Back up** alert with downtime. Every check is logged.

[Open the dashboard](https://uptime-monitor-cf24.onrender.com)

## Deploy on Render Free

1. Sign in to Render and select **New → Blueprint**.
2. Connect **akmsaleemdev/QuantLab_Project**, choose branch **main** and use **render.yaml**.
3. Confirm the instance type is **Free**. Enter your chosen **DASHBOARD_PASSWORD**, then select **Deploy Blueprint**.
4. Once **Live**, open the service URL. Log in with username **admin** and your configured password.
5. Confirm the three sites appear and **Last completed check** advances after five minutes. The public **/healthz** endpoint should return HTTP 200 with **{"healthy": true}**.

For an existing service, update **Environment** settings and save with a redeploy. To deploy a new GitHub commit manually, select **Manual Deploy → Deploy latest commit**. [Render Blueprint guide](https://render.com/docs/infrastructure-as-code)

| Setting | Value |
| --- | --- |
| Build command | `pip install -r requirements.txt` |
| Start command | `gunicorn --config gunicorn.conf.py web_app:application` |
| Health check path | `/healthz` |
| DATA_DIR | `/tmp/uptime-monitor` |
| CHECK_INTERVAL_SECONDS | `300` |
| FAILURE_THRESHOLD | `2` |
| SITES | Optional comma-separated HTTP(S) URLs |

Render Free sleeps after 15 minutes without incoming traffic, pausing checks. Opening the dashboard wakes it. Local history and log files reset on sleep, restart or redeployment. [Render Free limitations](https://render.com/docs/free)

## Optional Webhook.site alerts

1. Open Webhook.site and copy **Your unique URL**. Keep its inbox open to inspect requests. [Open Webhook.site](https://webhook.site/)
2. In Render, open your service → **Environment**. Add **WEBHOOK_URL** with the copied URL and redeploy.
3. To test locally, run the following from the cloned repository with Python 3.10+ installed.

~~~powershell
$env:WEBHOOK_URL = Read-Host 'Paste Your unique URL from Webhook.site'
python .\uptime_monitor.py --test-webhook
~~~

Expect **Sample delivered.** and a POST containing **site_down** for **example.invalid** in the inbox. Monitoring sends **site_down** after two consecutive failures and **site_up** on recovery. Retries can duplicate a received POST if its acknowledgement is lost.

Webhook.site is optional. Leave WEBHOOK_URL unset to use dashboard alerts. Free Webhook.site URLs expire after seven days and accept up to 100 requests. Keep passwords and webhook URLs in environment settings or the ignored local .env file. [Webhook.site documentation](https://docs.webhook.site/)

## Logs and verification

View **Render → Logs** for check results and recovery messages. The rotating **uptime_monitor.log** file is stored in DATA_DIR, with three 1 MiB backups.

Run `python -m unittest test_web` and `python test_monitor.py` for offline tests. The standalone monitors support `python uptime_monitor.py --once` and `pwsh -File Uptime-Monitor.ps1 -Once`.