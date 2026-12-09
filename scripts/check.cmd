@echo off
cd /d "%~dp0.."
uv run ruff check . && uv run ruff format --check . && uv run pytest -q
