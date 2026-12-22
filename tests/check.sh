set -euo pipefail
git -C "$PWD" ls-files -co --exclude-standard -z | xargs -0 uv run --locked prek run --files
