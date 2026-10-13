PYTHON ?= .venv/bin/python
.PHONY: setup check test run voice automation memory learning email static
setup:
	test -x .venv/bin/python || uv venv --python 3.13 .venv
	uv pip install --python .venv/bin/python -r requirements/backend.txt
check:
	$(PYTHON) backend/manage.py check --settings=config.settings.dev
	$(PYTHON) backend/manage.py makemigrations --check --dry-run --settings=config.settings.dev
test:
	$(PYTHON) tools/test_backend.py
run:
	$(PYTHON) backend/manage.py runserver 127.0.0.1:8100 --settings=config.settings.dev
voice:
	$(PYTHON) backend/manage.py monitor_voice_sessions --settings=config.settings.dev
automation:
	$(PYTHON) backend/manage.py run_automations --poll-interval 0.1 --settings=config.settings.dev
memory:
	$(PYTHON) backend/manage.py run_account_memory --settings=config.settings.dev
learning:
	$(PYTHON) backend/manage.py run_account_memory --learning-only --settings=config.settings.dev
email:
	$(PYTHON) backend/manage.py process_email_queue --settings=config.settings.dev
static:
	$(PYTHON) backend/manage.py collectstatic --noinput --settings=config.settings.dev
