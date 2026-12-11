# preqt-historical-ipo

Year-wise historical IPO data collection, Merchant Banker / BRLM mapping, and PostgreSQL storage pipeline.

## Setup

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env  # set DATABASE_URL (PostgreSQL)
```

## Usage

```bash
# Single year
python -m preqt_historical.run run --year 2005

# Year range with resume
python -m preqt_historical.run run --start-year 1996 --end-year 2026 --resume

# Check year-by-year completion state
python -m preqt_historical.run status

# Query Merchant Banker track record across years
python -m preqt_historical.run query-banker --name "JM Financial"
```
