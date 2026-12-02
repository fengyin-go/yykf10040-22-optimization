.PHONY: install backend frontend

install:
	cd backend && python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
	cd frontend && npm ci

backend:
	cd backend && ./run.sh

frontend:
	cd frontend && npm run dev

test-backend:
	cd backend && .venv/bin/python -m unittest discover -s tests -v

verify-m7:
	cd backend && .venv/bin/python scripts/verify_m7.py --base-url http://127.0.0.1:8000
