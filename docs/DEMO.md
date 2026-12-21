# Demo video: script and recording guide

Goal: a **2-minute** screen recording for your resume, LinkedIn and GitHub README.
Recruiters rarely clone a repo, but they do watch short videos.

## Before you record (5 minutes)
1. Close other apps (8 GB RAM), and set the screen to 1920×1080 with browser zoom around 110%.
2. Start everything, each in its own terminal:
   ```powershell
   docker compose up -d --build
   uv run python -m opspilot.api
   uv run streamlit run dashboard/app.py
   ```
3. Reset the shop in the dashboard's **Shop** tab and wait until "No alarms firing".
4. Do one full practice run. The Groq free plan has per-minute limits, so wait about 2 minutes
   between runs.

**Recording tools (free):** OBS Studio (best), or Windows Game Bar (`Win + Alt + R`).
Record your voice, or add captions afterwards. Speed up the waiting parts ×2–×4 when editing
(DaVinci Resolve or Clipchamp, both free).

## The script

| Time | Screen | What to say |
|---|---|---|
| 0:00–0:10 | Dashboard, **Shop** tab, all green | "This is OpsPilot, an AI on-call engineer. It investigates production incidents with a team of agents, and a human approves every fix." |
| 0:10–0:20 | Click **bad-config** | "I'll break the shop the way real outages happen: a bad config deploy sets the payment timeout to 10 milliseconds." |
| 0:20–0:30 | Alarm appears; switch to **Incidents** | "Prometheus fires an alarm, and OpsPilot starts investigating by itself." |
| 0:30–0:55 | **Agent steps** expanding (sped up) | "A triage step, then three investigators in parallel: metrics, logs and infrastructure, each with only its own MCP tools. They follow the error chain from the gateway down to payments." |
| 0:55–1:10 | Timeline: hypothesis, then "skeptic could not disprove" | "The lead agent forms hypotheses, and a skeptic agent tries to prove the top one wrong before anyone acts." |
| 1:10–1:25 | The **Approval needed** box | "It proposes one fix: roll back the setting. A policy engine written in plain Python checked it first, and now it waits for me." |
| 1:25–1:35 | Type your name, click **Approve** | "I approve, and my name goes in the audit log." |
| 1:35–1:50 | Recovery succeeds, open the **Postmortem** | "It applies exactly that fix, confirms the shop is healthy again, and writes the postmortem into its knowledge base for next time." |
| 1:50–2:00 | **Evaluation** tab | "I evaluated it on 20 incidents, including red herrings, a false alarm and a prompt-injection attack. The numbers are on GitHub." |

## Optional 30-second extras
- **Policy block:** click **crash** twice within 10 minutes. The second restart is blocked:
  "restarting again this soon suggests a crash loop, which needs a human."
- **A2A:** run `uv run python tools/ask_opspilot.py "customers say checkout is failing"` in a
  terminal to show another agent asking OpsPilot for help.

## After recording
- Upload to YouTube as **unlisted**, and link it at the top of the README and on your resume.
- Make a 10–15 second GIF of the approval moment for the top of the README
  (ScreenToGif is free).
