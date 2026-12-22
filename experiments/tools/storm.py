"""Clientes que repiten (F17): N clientes hacen una lectura cada INTERVALO segundos
durante DURACIÓN segundos con el cliente de load.py (pasa al siguiente
coordinador si no hay conexión o recibe 503, y espera 1 s tras una vuelta
entera sin éxito). Cada operación lógica deja en storm.jsonl su inicio, su fin,
su código final y cuántas repeticiones hizo; al terminar escribe storm.json:
operaciones, peticiones HTTP, amplificación (peticiones por operación) en todo
el intervalo y en la ventana que empieza en el primer fallo de faults.txt, y
peticiones por segundo antes y durante esa ventana.

Uso: python experiments/tools/storm.py API DIR RUTA [--clients 20]
       [--interval 0.2] [--seconds 40] [--window 15]
"""

import argparse
import importlib.util
import json
import statistics
import threading
import time
from pathlib import Path

spec = importlib.util.spec_from_file_location("load_tool", Path(__file__).with_name("load.py"))
load = importlib.util.module_from_spec(spec)
spec.loader.exec_module(load)


def client(api, path, interval, deadline, records, lock):
    while time.time() < deadline:
        start = time.time()
        try:
            status = api.request("GET", path)[0]
        except OSError:
            status = 0
        end = time.time()
        with lock:
            records.append({"start": start, "end": end, "status": status,
                            "tries": api.tries()})
        time.sleep(max(0.0, interval - (end - start)))


def summarize(records, fault, window):
    def stats(chosen, seconds):
        requests = sum(1 + r["tries"] for r in chosen)
        return {
            "operations": len(chosen),
            "requests": requests,
            "amplification": round(requests / len(chosen), 3) if chosen else None,
            "requests_per_s": round(requests / seconds, 2) if seconds > 0 else None,
            "latency_s": load.summary([r["end"] - r["start"] for r in chosen]),
            "failed": sum(1 for r in chosen if r["status"] != 200),
        }

    first, last = min(r["start"] for r in records), max(r["end"] for r in records)
    result = {"all": stats(records, last - first)}
    if fault is not None:
        before = [r for r in records if r["end"] <= fault]
        during = [r for r in records if fault <= r["start"] < fault + window]
        result["before_fault"] = stats(before, fault - first)
        result["fault_window"] = {"seconds": window, **stats(during, window)}
        result["max_tries"] = max((r["tries"] for r in during), default=0)
        result["slowest_s"] = round(max((r["end"] - r["start"] for r in during), default=0), 3)
    result["mean_tries"] = round(statistics.fmean(r["tries"] for r in records), 3)
    return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("api")
    parser.add_argument("out")
    parser.add_argument("path")
    parser.add_argument("--clients", type=int, default=20)
    parser.add_argument("--interval", type=float, default=0.2)
    parser.add_argument("--seconds", type=float, default=40)
    parser.add_argument("--window", type=float, default=15, help="ventana tras el fallo")
    args = parser.parse_args()
    out = Path(args.out)
    records, lock = [], threading.Lock()
    deadline = time.time() + args.seconds
    threads = [
        threading.Thread(target=client, daemon=True,
                         args=(load.Api(args.api), args.path, args.interval, deadline,
                               records, lock))
        for _ in range(args.clients)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    with open(out / "storm.jsonl", "w", encoding="utf-8") as f:
        for record in sorted(records, key=lambda r: r["start"]):
            f.write(json.dumps(record) + "\n")
    faults = out / "faults.txt"
    fault = (float(faults.read_text(encoding="utf-8").split()[0])
             if faults.exists() else None)
    result = summarize(records, fault, args.window)
    (out / "storm.json").write_text(json.dumps(result, indent=1), encoding="utf-8")
    print(json.dumps(result))


if __name__ == "__main__":
    main()
