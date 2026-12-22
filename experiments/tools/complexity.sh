#!/usr/bin/env bash
# Complejidad de implementación de una revisión, solo con git (no ejecuta nada):
# líneas de Python de src/ por módulo (sin líneas vacías ni comentarios
# completos), líneas de despliegue (deploy/) y dependencias de ejecución
# declaradas en pyproject.toml, más el número de paquetes que fija uv.lock.
# Uso: bash experiments/tools/complexity.sh [REVISIÓN]   (por defecto HEAD)
#   ej.: bash experiments/tools/complexity.sh fix/fase-1; bash experiments/tools/complexity.sh feat/fase2
set -euo pipefail
cd "$(dirname -- "${BASH_SOURCE[0]}")/../.."
rev="${1:-HEAD}"
code_lines() {  # archivo → líneas con código
  git show "$rev:$1" | grep -cvE '^[[:space:]]*(#.*)?$' || true
}
echo "# Complejidad de $rev ($(git rev-parse --short "$rev"))"
echo
echo "Módulo de src/ | Archivos | Líneas de código"
declare -A files lines
total=0
while read -r path; do
  module=$(echo "$path" | cut -d/ -f3)
  [[ $module == *.py ]] && module="(raíz)"
  n=$(code_lines "$path")
  files[$module]=$((${files[$module]:-0} + 1))
  lines[$module]=$((${lines[$module]:-0} + n))
  total=$((total + n))
done < <(git ls-tree -r --name-only "$rev" -- src | grep '\.py$')
for module in $(printf '%s\n' "${!lines[@]}" | sort); do
  echo "$module | ${files[$module]} | ${lines[$module]}"
done
echo "total | $(git ls-tree -r --name-only "$rev" -- src | grep -c '\.py$') | $total"
echo
deploy=0
while read -r path; do deploy=$((deploy + $(code_lines "$path"))); done \
  < <(git ls-tree -r --name-only "$rev" -- deploy | grep -E '\.(sh|py)$|Dockerfile')
echo "Despliegue (deploy/, scripts y Dockerfile): $deploy líneas de código"
echo
echo "Dependencias de ejecución (pyproject.toml):"
git show "$rev:pyproject.toml" |
  awk '/^dependencies *= *\[/ {on = 1; next} on && /^\]/ {on = 0} on' | sed 's/^ */- /; s/,$//'
echo
echo "Paquetes fijados en uv.lock (incluye los de desarrollo): $(git show "$rev:uv.lock" | grep -c '^\[\[package\]\]')"
