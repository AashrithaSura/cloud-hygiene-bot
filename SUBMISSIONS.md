# Submissions — two separate assignments

Each assignment is a self-contained document you can hand in on its own.
Both PDFs are also copied flat to `C:\Users\suraa\Desktop\`.

## Assignment 1 — Troubleshooting (real bug write-up)

| | |
|---|---|
| **What it is** | The duplicate-notification bug I hit while building the bot, written in the 5 slide sections: Scenario → Customer-side steps → System-side steps → Root cause + fix → What I learned + automation. |
| **PDF (hand this in)** | `docs/assignment1-troubleshooting.pdf` · Desktop: `Assignment1_Troubleshooting_AashrithaSura.pdf` |
| **Markdown source** | `docs/assignment1-troubleshooting.md` |

## Assignment 2 — Automation (the bot itself)

| | |
|---|---|
| **What it is** | The complete Cloud Hygiene & Cost Optimization Bot — project folder `cloud-hygiene-bot` (this folder). |
| **PDF (hand this in)** | `docs/assignment2-submission.pdf` · Desktop: `Assignment2_Automation_AashrithaSura.pdf` |
| **Markdown source** | `docs/assignment2-submission.md` |
| **GitHub repository** | https://github.com/AashrithaSura/cloud-hygiene-bot (public) |
| **Proves it works** | `python -m pytest tests/` (60 passed) · `python scripts/demo.py` (full pipeline demo) · `docs/screenshots/dashboard.png` · `docs/sample-output.txt` |
| **No live link?** | Correct — nothing was deployed to a real AWS account. The PDF explains what was built, what was verified with mocked AWS, what was *not* verified, and links the exact deploy script: `docs/aws-deploy-walkthrough.md` (~20 min, includes teardown). |
| **How to run** | `pip install -r requirements.txt` → `python -m pytest tests/` → `python scripts/demo.py` (no AWS account needed) |

## Which file do I send where?

| Course asks for | Send |
|---|---|
| Troubleshooting write-up (Assignment 1) | `Assignment1_Troubleshooting_AashrithaSura.pdf` |
| Automation project (Assignment 2) | The `cloud-hygiene-bot` folder **plus** `Assignment2_Automation_AashrithaSura.pdf` as the walkthrough |
