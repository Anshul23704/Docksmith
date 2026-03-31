#!/bin/sh
echo "=== ${APP_NAME} ==="
echo "${GREETING}, from inside the container!"
echo ""
echo "Environment:"
echo "  APP_NAME = ${APP_NAME}"
echo "  GREETING = ${GREETING}"
echo "  PATH     = ${PATH}"
echo ""
echo "Working directory: $(pwd)"
echo ""

# Write a file — must NOT appear on host after container exits
echo "If you see this on the host, isolation FAILED." > /app/container_was_here.txt
echo "Wrote /app/container_was_here.txt — verify it does NOT appear on host."
echo ""
echo "Done!"
# change
