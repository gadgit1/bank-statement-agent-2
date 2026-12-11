.PHONY: run test lint scenarios attack
run:
	python -m uvicorn bank_agent.api:create_app --factory --host 127.0.0.1 --port 8000 --workers 1
test:
	python -m pytest -q
lint:
	python -m ruff check .
	python -m ruff format --check .
scenarios:
	python scripts/run_scenarios.py --provider gigachat --runs 3
attack:
	python scripts/run_scenarios.py --provider gigachat --case injection --runs 3
