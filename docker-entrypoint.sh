#!/bin/sh
# Генерирует runtime-конфиг /usr/share/nginx/html/config.js из переменных окружения.
# Секретов здесь нет: API Key вводится пользователем в разделе «Подключение»
# и хранится только в его браузере (localStorage).
set -eu

CONFIG_FILE="/usr/share/nginx/html/config.js"

escape_js() {
  printf '%s' "$1" | sed -e 's/\\/\\\\/g' -e 's/"/\\"/g'
}

# Пусто — тот же адрес, что у панели (nginx проксирует /api/ на admin-backend).
API_URL="$(escape_js "${ADMIN_API_URL:-}")"
API_PORT="$(escape_js "${ADMIN_API_PORT:-}")"

cat > "$CONFIG_FILE" <<EOF
window.__ADMIN_CONFIG__ = {
  apiUrl: "${API_URL}",
  apiPort: "${API_PORT}"
};
EOF

echo "admin-panel: config.js сгенерирован (apiUrl='${API_URL}', apiPort='${API_PORT}')"
