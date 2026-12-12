.PHONY: install test test-unit test-integration eval eval-adk local-dashboard playground terraform-fmt terraform-validate deploy-cloud-run deploy-agent-runtime clean

PYTHON ?= python3

install:
	uv sync

test: test-unit test-integration eval

test-unit:
	$(PYTHON) -m unittest discover -s tests/unit -p "test_*.py" -v

test-integration:
	$(PYTHON) -m unittest discover -s tests/integration -p "test_*.py" -v

eval:
	$(PYTHON) -m tests.eval.run_golden_eval --min-pass-rate 0.95

eval-adk:
	agents-cli eval run --config tests/eval/eval_config.yaml --dataset tests/eval/datasets/golden_expense_dataset.json

local-dashboard:
	$(PYTHON) -m app.local_server

playground:
	agents-cli playground

terraform-fmt:
	terraform fmt -recursive deployment/terraform/single-project

terraform-validate:
	cd deployment/terraform/single-project && terraform init -backend=false && terraform validate

deploy-cloud-run:
	agents-cli infra single-project --apply
	agents-cli deploy --no-confirm-project

deploy-agent-runtime:
	agents-cli scaffold enhance . --deployment-target agent_runtime
	agents-cli deploy --no-confirm-project

clean:
	rm -rf data/*.db artifacts/*.json .pytest_cache __pycache__
