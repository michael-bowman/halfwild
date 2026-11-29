#!/bin/sh
set -eu
python3 -c 'import sys; assert sys.version_info >= (3,11), "Python 3.11+ required"'
src=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
base=${PREFIX:-"$HOME/.local"}
mkdir -p "$base/lib/halfwild/halfwild" "$base/bin"
cp "$src"/halfwild/*.py "$base/lib/halfwild/halfwild/"
cat > "$base/bin/halfwild" <<'EOF'
#!/bin/sh
base=$(CDPATH='' cd -- "$(dirname -- "$0")/.." && pwd)
export PYTHONPATH="$base/lib/halfwild"
exec python3 -m halfwild "$@"
EOF
chmod 755 "$base/bin/halfwild"
printf 'Installed %s/bin/halfwild\n' "$base"
