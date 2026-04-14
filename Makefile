install:
	pip install -r requirements.txt
	playwright install chromium

test:
	pytest -v

e2e:
	python scripts/run_real_e2e.py
