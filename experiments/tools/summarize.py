"""Resumen de una campaña o de una ronda de comparación: aprobadas, tm verify,
mediana y rango; cargas (partidas/s, latencias p50/p95/p99, recursos), arranque,
tiempos de recuperación y clientes que repiten (F17).

Uso: python experiments/tools/summarize.py experiments/results/campaign-<modo>-<fecha>.log
Toma las carpetas de experiments/results/ creadas entre el inicio y el fin del
registro y escribe Markdown por la salida estándar. Solo biblioteca estándar.
"""

import json
import re
import statistics
import sys
from pathlib import Path

FOLDER = re.compile(r"^(?P<name>.+)-(?P<stamp>\d{8}-\d{6})$")
CLOCK = re.compile(r"^\[(\d\d):(\d\d):(\d\d)\]")


def spread(values):
    values = [v for v in values if v is not None]
    if not values:
        return "—"
    low, mid, high = min(values), statistics.median(values), max(values)
    return f"{mid:g} [{low:g}–{high:g}]" if len(values) > 1 else f"{mid:g}"


def seconds(line):
    match = CLOCK.match(line)
    return int(match[1]) * 3600 + int(match[2]) * 60 + int(match[3]) if match else None


def run_info(folder):
    text = (folder / "resumen.txt").read_text(encoding="utf-8", errors="replace").splitlines()
    clocks = [s for s in map(seconds, text) if s is not None]
    verify = folder / "verify.json"
    info = {
        "folder": folder.name,
        "passed": any("todas las comprobaciones correctas" in line for line in text),
        "verify": json.loads(verify.read_text(encoding="utf-8"))["ok"] if verify.exists() else None,
        "duration": (clocks[-1] - clocks[0]) % 86400 if len(clocks) > 1 else None,
        "notes": [line.removeprefix("INFO  desenlace: ").strip() for line in text
                  if line.startswith("INFO  desenlace")],
    }
    pause = next((re.search(r"durante (\d+) s", line) for line in text if "Pausado" in line), None)
    info["variant"] = f" ({pause[1]} s)" if pause else ""
    ready = next((re.search(r"listo de nuevo en (-?\d+) s", line) for line in text
                  if "listo de nuevo" in line), None)
    info["restart_s"] = int(ready[1]) if ready else None
    for line in text:
        if "Tras reconectar" in line:
            info["notes"].append("readmitido" if "available=yes" in line else "no readmitido")
        if "INFO  intento aislado" in line or "INFO  intento pausado" in line:
            info["notes"].append(line.split("motivo", 1)[-1].split("(")[0].strip())
    for name in ("metrics", "startup", "recovery", "storm"):
        path = folder / f"{name}.json"
        if path.exists():
            info[name] = json.loads(path.read_text(encoding="utf-8"))
    return info


def pct(summary, key):
    return summary.get(key) if summary else None


def main():
    log = Path(sys.argv[1])
    lines = log.read_text(encoding="utf-8").splitlines()
    start = lines[0].split()[1]
    revision = lines[1].split()[1] if len(lines) > 1 else "?"
    groups: dict[str, list[dict]] = {}
    for folder in sorted(log.parent.iterdir()):
        match = FOLDER.match(folder.name)
        if not folder.is_dir() or not match or match["stamp"] < start:
            continue
        if not (folder / "resumen.txt").exists():
            continue
        info = run_info(folder)
        groups.setdefault(match["name"] + info["variant"], []).append(info)
    print(f"# Campaña {log.stem}\n\nRevisión {revision} (diff de src/ sin commit en "
          f"`{log.stem}.src.diff`). Duraciones en segundos: mediana [mín–máx].\n")
    print("| Escenario | Ejecuciones | Aprobadas | tm verify OK | Duración (s) | Notas |")
    print("|---|---|---|---|---|---|")
    for name, runs in groups.items():
        notes: dict[str, int] = {}
        for run in runs:
            for note in run["notes"]:
                notes[note] = notes.get(note, 0) + 1
        restart = spread([r["restart_s"] for r in runs])
        extra = ([f"coordinador listo en {restart} s"] if restart != "—" else []) + [
            f"{k}: {v}" for k, v in notes.items()]
        print(f"| {name} | {len(runs)} | {sum(r['passed'] for r in runs)} | "
              f"{sum(r['verify'] is True for r in runs)} | "
              f"{spread([r['duration'] for r in runs])} | "
              f"{'; '.join(extra) or '—'} |")
    loads = {k: v for k, v in groups.items() if all("metrics" in r for r in v)}
    startups = [r["startup"] for runs in groups.values() for r in runs if "startup" in r]
    if startups:
        print("\n| Arranque | Comando (s) | /ready (s) | Primer resultado (s) |")
        print("|---|---|---|---|")
        print(f"| {len(startups)} ejecuciones | {spread([s['command_s'] for s in startups])} | "
              f"{spread([s['ready_s'] for s in startups])} | "
              f"{spread([s['first_accepted_s'] for s in startups])} |")
    recoveries = {k: [f for r in v for f in r.get("recovery", [])] for k, v in groups.items()}
    recoveries = {k: v for k, v in recoveries.items() if v}
    if recoveries:
        print("\n| Recuperación | Fallos | Siguiente evento (s) | Siguiente aceptado (s) |"
              " Siguiente 202 (s) |")
        print("|---|---|---|---|---|")
        for name, faults in recoveries.items():
            print(f"| {name} | {len(faults)} | {spread([f['next_event_s'] for f in faults])} | "
                  f"{spread([f['next_accepted_s'] for f in faults])} | "
                  f"{spread([f['next_created_s'] for f in faults])} |")
    storms = [r["storm"] for runs in groups.values() for r in runs if "storm" in r]
    if storms:
        print("\n| Clientes que repiten | Peticiones/s antes | Peticiones/s tras el fallo |"
              " Amplificación tras el fallo | Lectura más lenta (s) | Fallidas |")
        print("|---|---|---|---|---|---|")
        print(f"| {len(storms)} ejecuciones | "
              f"{spread([s['before_fault']['requests_per_s'] for s in storms])} | "
              f"{spread([s['fault_window']['requests_per_s'] for s in storms])} | "
              f"{spread([s['fault_window']['amplification'] for s in storms])} | "
              f"{spread([s['slowest_s'] for s in storms])} | "
              f"{spread([s['all']['failed'] for s in storms])} |")
    if loads:
        print("\n| Carga | Duración (s) | Partidas/s | Intentos simultáneos (media) | Pico | 429 |")
        print("|---|---|---|---|---|---|")
        for name, runs in loads.items():
            m = [r["metrics"] for r in runs]
            print(f"| {name} | {spread([x['run_seconds'] for x in m])} | "
                  f"{spread([x['throughput_per_s'] for x in m])} | "
                  f"{spread([x['mean_running_attempts'] for x in m])} | "
                  f"{spread([x['peak_running_attempts'] for x in m])} | "
                  f"{spread([x['rejections_429'] for x in m])} |")
        print("\nLatencias en segundos, mediana [mín–máx] de las ejecuciones. Creación: el POST"
              " que obtuvo el 202; espera: de lista a emitida; servicio: de emitida a aceptada.\n")
        print("| Carga | Creación p50 | p95 | p99 | Espera p95 | Servicio p50 | p95 | p99 |"
              " Repeticiones del cliente |")
        print("|---|---|---|---|---|---|---|---|---|")
        for name, runs in loads.items():
            m = [r["metrics"] for r in runs]
            create = [x.get("create_latency_s") for x in m]
            service = [x.get("issued_to_accepted_s") for x in m]
            print(f"| {name} | {spread([pct(c, 'p50') for c in create])} | "
                  f"{spread([pct(c, 'p95') for c in create])} | "
                  f"{spread([pct(c, 'p99') for c in create])} | "
                  f"{spread([pct(x.get('ready_to_issued_s'), 'p95') for x in m])} | "
                  f"{spread([pct(s, 'p50') for s in service])} | "
                  f"{spread([pct(s, 'p95') for s in service])} | "
                  f"{spread([pct(s, 'p99') for s in service])} | "
                  f"{spread([x.get('client_retries') for x in m])} |")
        print("\n| Carga | Proceso | CPU media (%) | CPU máx. (%) | Memoria media (MiB) |"
              " Memoria máx. (MiB) |")
        print("|---|---|---|---|---|---|")
        for name, runs in loads.items():
            per: dict[str, list[dict]] = {}
            for run in runs:
                for who, values in (run["metrics"].get("resources") or {}).items():
                    per.setdefault(who, []).append(values)
            for who, values in per.items():
                print(f"| {name} | {who} | {spread([v['cpu_pct_mean'] for v in values])} | "
                      f"{spread([v['cpu_pct_max'] for v in values])} | "
                      f"{spread([v['memory_mib_mean'] for v in values])} | "
                      f"{spread([v['memory_mib_max'] for v in values])} |")
    print("\nCarpetas: " + ", ".join(r["folder"] for runs in groups.values() for r in runs))


if __name__ == "__main__":
    main()
