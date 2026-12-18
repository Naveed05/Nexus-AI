# NEXUS AI — LinkedIn demo runbook

This is a rehearsal and recording guide for the local NEXUS work platform. It is not a claim that every external model works or that NEXUS is hosted publicly. The sample dataset is synthetic, not real customer data.

## 1. Prepare the app (Windows / Docker Desktop)

From a clean checkout of the intended release commit:

```powershell
git pull --ff-only
docker compose up --build -d
docker compose ps
Invoke-RestMethod http://localhost:8000/api/v1/ready
```

Open http://localhost:8000 in a new browser profile or private window. Create a workspace named **NEXUS Demo**. Do not delete existing workspaces or data. Under Settings, configure and test your own provider key before recording. Use the provider that actually passes the live connection test; never expose the key, settings entry form, terminal secrets, private files or notifications.

Keep the browser and camera capture at 1080p (1920 × 1080), 30 fps; test the microphone and lighting. Use screen capture plus your facecam in a lower corner that doesn't cover the UI. Use browser zoom as needed; 100% is a good starting point.

## 2. Record a 2–3 minute walkthrough

| Time | Action | What to explain |
| --- | --- | --- |
| 0:00–0:15 | Open Home, show runtime and provider state | "I built NEXUS AI, a task-oriented AI work platform with provider choice and observable execution." |
| 0:15–0:45 | Submit a real prompt shown below; inspect the returned result | Show the actual model and verification state. If it fails, explain the error rather than substituting a prerecorded output. |
| 0:45–1:05 | Workspace → upload `examples/customer_churn_demo.csv` | Explain how workspace context keeps files together. |
| 1:05–1:45 | Data Lab → select the uploaded dataset → choose target `churn` → Run Data Autopilot | Show measured rows, quality, missing values, duplicates, EDA and the baseline metric with its train/test sizes. |
| 1:45–2:10 | Jobs / Executions / Control center | Show the actual observable job or result and how errors can be diagnosed. |
| 2:10–2:25 | GitHub repository and CI for the exact recorded commit | Explain the regression checks and mention that browser provider responses are mocked in CI to avoid external service costs. |

### Live chat prompt

```text
Explain the difference between classification and regression in three concise points,
using customer churn and monthly spend as examples.
```

### Data Lab demonstration

The checked-in CSV has 41 rows, four columns (tenure_months, monthly_spend, support_tickets, churn), one deliberately missing spend value, and one duplicated row. Choose churn, a binary classification target. NEXUS reports a heuristic quality score, an audit of deterministic cleaning and EDA, and a logistic regression baseline on a held-out split. The small synthetic dataset is for demonstrating workflow mechanics, not proving real-world predictive accuracy. Do not promise a particular accuracy value.

## 3. Publication gate

- [ ] Confirm API, browser E2E, and container workflows are green for the exact release commit.
- [ ] Verify the provider in Settings off camera, then perform a live chat request.
- [ ] Run Data Autopilot on the supplied demo CSV and inspect its actual output.
- [ ] Verify the recording shows no secrets or private data.
- [ ] Watch the full recording for readability, legible metrics, clear audio and accurate descriptions.
- [ ] Share the repository URL and disclose that the demo ran locally; do not call this a public production deployment unless a deployment has been independently verified.

## Troubleshooting

- Provider unavailable: test another already configured provider or wait for service recovery. Never show a secret on camera.
- Dataset not visible: select the demo workspace; open Workspace and confirm the upload is marked Dataset ready; reopen Data Lab.
- Old UI: close/reopen the browser tab or use a hard refresh after pulling and rebuilding.
- Baseline fails: preserve and show actual descriptive analysis; do not call an unsuccessful benchmark verified.
- Runtime fails: inspect `docker compose logs --tail=100 nexus-api` and rerun the readiness check.

Repository: https://github.com/Naveed05/Nexus-AI
