#!/bin/sh
# Генерирует runtime-конфиг /usr/share/nginx/html/config.js из переменных окружения.
# Секретов здесь нет: API Key вводится пользователем в разделе «Подключение»
# и хранится только в его браузере (localStorage).
set -eu

CONFIG_FILE="/usr/share/nginx/html/config.js"

escape_js() {
  # Экранируем обратный слеш и двойные кавычки, чтобы значение осталось корректной JS-строкой.
  printf '%s' "$1" | sed -e 's/\\/\\\\/g' -e 's/"/\\"/g'
}

API_MODE="$(escape_js "${ADMIN_API_MODE:-mock}")"
API_URL="$(escape_js "${ADMIN_API_URL:-http://host.docker.internal}")"
API_PORT="$(escape_js "${ADMIN_API_PORT:-8000}")"
MOCK_DELAY_MS="$(escape_js "${ADMIN_MOCK_DELAY_MS:-450}")"

case "${ADMIN_MOCK_FORCE_ERROR:-false}" in
  true|TRUE|1|yes) FORCE_ERROR="true" ;;
  *) FORCE_ERROR="false" ;;
esac

cat > "$CONFIG_FILE" <<EOF
window.__ADMIN_CONFIG__ = {
  apiMode: "${API_MODE}",
  apiUrl: "${API_URL}",
  apiPort: "${API_PORT}",
  mockForceError: ${FORCE_ERROR},
  mockDelayMs: ${MOCK_DELAY_MS}
};
EOF

echo "admin-panel: config.js сгенерирован (apiMode=${API_MODE}, apiUrl=${API_URL}, apiPort=${API_PORT})"
