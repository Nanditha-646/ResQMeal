# ResQMeal

Verified surplus-food recovery platform. Hotels, restaurants and event
organisers declare leftover food; verified NGOs claim it; the system ranks
the NGOs, reserves quantities without double-promising, requires six on-site
safety checks, and records pickup and distribution. Admins approve everyone
and watch every recovery.

Built with Flask, MySQL 8 and server-rendered pages. Installable on a phone
(PWA). Matching is a rule-based weighted score (not machine learning).

## Run it

    python -m venv venv
    venv\Scripts\activate
    pip install -r requirements.txt
    copy .env.example .env        (set SECRET_KEY and the MySQL details)
    python run.py

Open http://127.0.0.1:5000. One-time codes print in the terminal unless a
Fast2SMS key is set.

## Documents

- `docs/ResQMeal_Project_Report.pdf` - full project report
- `tests/README.md` - how to run the automated tests
