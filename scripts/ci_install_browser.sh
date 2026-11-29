#!/usr/bin/env bash
# Install Playwright's Chromium on a GitHub runner for a lock pass.
# "--with-deps" runs apt, which fails now and then (2026-11-27: three times in a row; the step still passed and the CFB pass crashed without locking). The runner image already has most of the
# libraries, so fall back to the browser alone; if that fails too, this step fails and says so.
set -u
for i in 1 2 3; do
  playwright install --with-deps chromium && exit 0
  echo "Playwright install attempt $i failed -- retrying in 20s..."
  sleep "${RETRY_SLEEP:-20}"
done
echo "::warning::Playwright could not install its system packages -- installing the browser without them"
exec playwright install chromium
