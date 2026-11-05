@echo off
rem The inbox CLI shim: one place that knows where bili_digest lives.
rem
rem Moving into this directory is what makes `python -m bili_digest...` importable.
rem The Source panel's `cwd` can then stay empty, which is the point: a filled-in
rem `cwd` would be a second copy of the same fact (the MCP config has the other),
rem and the two are not kept in step by anything.
rem
rem %~dp0 is the directory of this script, so moving the checkout does not break it.
cd /d "%~dp0" || exit /b 1
python -m bili_digest.ingest.inbox_cli %*
