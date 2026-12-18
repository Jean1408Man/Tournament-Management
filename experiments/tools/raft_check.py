"""Revisión de los registros de consenso (diseño, sección 5.4).

Lee los logs de cada coordinador guardados en <resultados>/logs/tm-coordinator-N.log
(líneas JSON del servicio) y comprueba:
  1. un solo líder elegido por término (nunca dos);
  2. la misma entrada (índice) se aplicó con el mismo término en todos los nodos;
  3. cada nodo aplica los índices sin repetirlos con términos distintos.
También resume cambios de término y elecciones ganadas, para la evidencia.
Uso: python raft_check.py CARPETA   (código de salida = comprobaciones fallidas)
"""

import json
import re
import sys
from collections import defaultdict
from pathlib import Path

ELECTED = re.compile(r"Líder elegido en el término (\d+)")
ADOPTED = re.compile(r"Término (\d+) adoptado")
APPLIED = re.compile(r"Aplicada la entrada (\d+) del término (\d+)")


def messages(path: Path):
    for line in path.read_text(errors="replace").splitlines():
        if not line.startswith("{"):
            continue
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if record.get("logger", "").endswith("consensus.node"):
            yield record["message"]


def main(folder: str) -> int:
    logs = sorted(Path(folder, "logs").glob("tm-coordinator-*.log"))
    if not logs:
        print("FALLO no hay logs de coordinadores en logs/ (¿modo Docker?)")
        return 1
    leaders: dict[int, set[str]] = defaultdict(set)
    applied: dict[int, dict[str, set[int]]] = defaultdict(lambda: defaultdict(set))
    terms: dict[str, set[int]] = defaultdict(set)
    for log in logs:
        node = log.stem.removeprefix("tm-")
        for message in messages(log):
            if found := ELECTED.search(message):
                leaders[int(found.group(1))].add(node)
            elif found := ADOPTED.search(message):
                terms[node].add(int(found.group(1)))
            elif found := APPLIED.search(message):
                applied[int(found.group(1))][node].add(int(found.group(2)))
    failures = 0

    def check(text: str, ok: bool) -> None:
        nonlocal failures
        print(("OK    " if ok else "FALLO ") + text)
        failures += not ok

    split = {t: sorted(n) for t, n in leaders.items() if len(n) > 1}
    check(f"un solo líder elegido por término ({len(leaders)} términos con líder)", not split)
    if split:
        print(f"      términos con dos líderes: {split}")
    mixed = {i: {n: sorted(t) for n, t in per.items()} for i, per in applied.items()
             if len({t for ts in per.values() for t in ts}) > 1}
    check(f"cada entrada se aplicó con un único término en todos los nodos "
          f"({len(applied)} entradas revisadas)", not mixed)
    if mixed:
        print(f"      entradas con términos distintos: {dict(list(mixed.items())[:5])}")
    last = {n: max(i for i, per in applied.items() if n in per) for n in
            {n for per in applied.values() for n in per}}
    print("INFO  última entrada aplicada vista en logs: "
          + ", ".join(f"{n}={i}" for n, i in sorted(last.items())))
    print("INFO  líder por término: "
          + ", ".join(f"{t}→{'/'.join(sorted(n))}" for t, n in sorted(leaders.items())))
    return failures


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
