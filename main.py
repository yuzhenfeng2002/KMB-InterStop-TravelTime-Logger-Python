#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
KMB inter-stop actual travel time logger (inferred from live ETA).
- Finds every KMB route/direction/service_type that serves STOP_A then STOP_B (in order)
- Polls ETAs and infers actual pass times when the front-most bus (eta_seq==1) changes
- Pairs A-arrivals -> B-arrivals FIFO per (route, dir, service_type) to compute travel time
- Appends results to travel_times.csv

Requirements: Python 3.9+, `requests`
Run:  python kmb_travel_time_logger.py
Stop: Ctrl+C
"""

import csv
import time
import sys
import signal
import requests
from datetime import datetime, timezone
from typing import Dict, List, Tuple, Optional

# --------- CONFIG ---------
POLL_SECONDS = 20  # KMB ETAs refresh ~ every minute; 15–30s is sensible. 20s default.
HANDOFF_TOL_SECS = 60 # when front bus changes, if new ETA is > this many seconds different, assume it's a swap

# Your two stops
STOP_A = {
    "stop": "7CC8FC8889FF1596",
    "name_en": "SAN LAU STREET (HH737)",
    "lat": 22.312282,
    "long": 114.186412,
}
STOP_B = {
    "stop": "DF4F6B54816F5172",
    "name_en": "PING CHI STREET HUNG HOM (HH741)",
    "lat": 22.309524,
    "long": 114.184594,
}

# Endpoints (KMB official open data)
KMB_ROUTE_LIST = "https://data.etabus.gov.hk/v1/transport/kmb/route/"  # daily @~05:00
KMB_ROUTE_STOP = "https://data.etabus.gov.hk/v1/transport/kmb/route-stop/{route}/{direction}/{service_type}"
KMB_ETA = "https://data.etabus.gov.hk/v1/transport/kmb/eta/{stop_id}/{route}/{service_type}"
# --------------------------


def _now() -> datetime:
    return datetime.now(timezone.utc)


def http_get_json(url: str, timeout=10):
    r = requests.get(url, timeout=timeout)
    r.raise_for_status()
    return r.json()


def load_relevant_route_configs(stopA: str, stopB: str) -> List[Dict]:
    """
    Build a list of (route, dir, service_type, seqA, seqB) where both stopA and stopB
    are on the route in the given direction and seqA < seqB.
    """
    print("Discovering routes that pass A -> B ...")
    routes = http_get_json(KMB_ROUTE_LIST)["data"]  # items include route, bound(I/O), service_type, etc.
    # note: 'bound' in route list indicates directions that exist; we’ll still fetch per direction below
    configs = []

    # de-duplicate (route, service_type, bound) combos
    seen = set()
    for r in routes:
        route = r["route"].strip()
        service_type = r["service_type"].strip()
        bound = r["bound"].strip()  # "I" or "O"
        key = (route, service_type, bound)
        if key in seen:
            continue
        seen.add(key)

    for route, service_type, bound in sorted(seen):
        try:
            url = KMB_ROUTE_STOP.format(route=route, direction=("inbound" if bound == "I" else "outbound"),
                                        service_type=service_type)
            data = http_get_json(url)["data"]  # list of {route,bound,service_type,seq,stop}
            seq_map = {d["stop"]: int(d["seq"]) for d in data}
            if stopA in seq_map and stopB in seq_map and seq_map[stopA] < seq_map[stopB]:
                cfg = {
                    "route": route,
                    "dir": bound,            # "I"/"O"
                    "service_type": service_type,
                    "seqA": seq_map[stopA],
                    "seqB": seq_map[stopB],
                }
                configs.append(cfg)
        except Exception as e:
            # Skip problematic combos (rare; e.g., withdrawn variants)
            continue

    print(f"Found {len(configs)} route configs:")
    for c in configs:
        print(f"  - {c['route']} ({'inbound' if c['dir']=='I' else 'outbound'}), svc={c['service_type']} "
              f"seqA={c['seqA']} -> seqB={c['seqB']}")
    return configs


def get_config_filename(stop_a: str, stop_b: str) -> str:
    """Generate configuration file name based on two stops"""
    return f"route_configs_{stop_a}_{stop_b}.csv"


def save_configs_to_csv(configs: List[Dict], filename: str):
    """Save route configurations to a CSV file"""
    if not configs:
        return

    with open(filename, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=["route", "dir", "service_type", "seqA", "seqB"])
        writer.writeheader()
        writer.writerows(configs)
    print(f"Saved {len(configs)} route configs to {filename}")


def load_configs_from_csv(filename: str) -> List[Dict]:
    """Load route configurations from a CSV file"""
    try:
        with open(filename, "r", encoding="utf-8") as f:
            reader = csv.DictReader(f)
            configs = []
            for row in reader:
                configs.append({
                    "route": row["route"],
                    "dir": row["dir"],
                    "service_type": row["service_type"],
                    "seqA": int(row["seqA"]),
                    "seqB": int(row["seqB"])
                })
        print(f"Loaded {len(configs)} route configs from {filename}")
        return configs
    except FileNotFoundError:
        return []
    except Exception as e:
        print(f"Error loading configs from {filename}: {e}")
        return []


def parse_iso8601(s: str) -> Optional[datetime]:
    if not s:
        return None
    try:
        # KMB returns e.g. "2025-09-14T12:20:06+08:00"
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except Exception:
        return None


def get_front_eta(stop_id: str, route: str, service_type: str, expect_dir: str) -> Tuple[Optional[datetime], Optional[str]]:
    """
    Return (eta_time, eta_id) for the front-most bus (eta_seq == 1) of this route at the stop, for the expected dir.
    eta_id is a small identity string we use to detect swaps (combination of eta + dest).
    """
    url = KMB_ETA.format(stop_id=stop_id, route=route, service_type=service_type)
    j = http_get_json(url)
    entries = j.get("data", [])
    # Filter to expected direction + has ETA
    entries = [e for e in entries if e.get("dir") == expect_dir and e.get("eta")]
    # Find the one with the smallest eta_seq; fallback to earliest ETA if eta_seq missing
    def seq_or_big(e): return int(e.get("eta_seq", 999))
    if not entries:
        return None, None
    entries.sort(key=lambda e: (seq_or_big(e), parse_iso8601(e["eta"]) or datetime.max.replace(tzinfo=timezone.utc)))
    front = entries[0]
    eta_time = parse_iso8601(front["eta"])
    # Build a simple id: route + eta ISO (second precision) + dest_en + seq number to reduce flapping
    dest_en = front.get("dest_en") or front.get("dest") or ""
    eta_seq = str(front.get("eta_seq", ""))
    eta_id = f"{route}|{eta_time.isoformat() if eta_time else 'None'}|{dest_en}|{eta_seq}"
    return eta_time, eta_id


class FrontWatcher:
    """
    Watches a single (route,dir,service_type, stop_id) and emits arrival timestamps
    when the front-most bus changes identity (eta_seq==1 swaps to the next bus).
    """
    def __init__(self, stop_id: str, route: str, service_type: str, dir_: str):
        self.stop_id = stop_id
        self.route = route
        self.service_type = service_type
        self.dir = dir_
        self.prev_eta_id = None
        self.prev_eta_time = None

    def poll(self) -> Optional[datetime]:
        """
        Returns a timestamp (UTC) when we infer that the previous front-most bus arrived.
        Logic: when eta_id changes from A to B, we mark an arrival for A at max(now, A.eta_time).
        """
        try:
            eta_time, eta_id = get_front_eta(self.stop_id, self.route, self.service_type, self.dir)
            # print(f"Route: {self.route}, Stop: {self.stop_id}, ETA ID: {eta_id}, ETA Time: {eta_time}")
        except Exception:
            return None

        now = _now()
        # First observation, just set baseline
        if self.prev_eta_id is None:
            self.prev_eta_id = eta_id
            self.prev_eta_time = eta_time
            return None

        # If current front is None but we used to have one, assume it arrived around now
        if eta_id is None and self.prev_eta_id is not None:
            arrived = max(now, self.prev_eta_time or now)
            self.prev_eta_id = None
            self.prev_eta_time = None
            return arrived

        # If identity changed to a different bus, assume the previous bus arrived
        if eta_id is not None and self.prev_eta_id is not None:
            if (eta_time - self.prev_eta_time).total_seconds() > HANDOFF_TOL_SECS:
                arrived = max(now, self.prev_eta_time or now)
                # Reset baseline to the new bus
                self.prev_eta_id = eta_id
                self.prev_eta_time = eta_time
                return arrived

        # Otherwise, just update the ETA (it may drift slightly)
        self.prev_eta_time = eta_time
        return None


# def get_eta_entries(stop_id: str, route: str, service_type: str, expect_dir: str):
#     """
#     Return ETA entries for the expected direction, sorted by (eta_seq, eta_dt).
#     Each item: {'eta_dt': datetime|None, 'eta_seq': int, 'dest': str, 'raw': dict}
#     """
#     url = KMB_ETA.format(stop_id=stop_id, route=route, service_type=service_type)
#     j = http_get_json(url)
#     entries = [e for e in (j.get("data") or []) if e.get("dir") == expect_dir and e.get("eta")]
#     norm = []
#     for e in entries:
#         eta_dt = parse_iso8601(e.get("eta"))
#         try:
#             eta_seq = int(e.get("eta_seq", 999))
#         except Exception:
#             eta_seq = 999
#         norm.append({
#             "eta_dt": eta_dt,
#             "eta_seq": eta_seq,
#             "dest": (e.get("dest_en") or e.get("dest") or ""),
#             "raw": e
#         })
#     # front-most first
#     norm.sort(key=lambda x: (x["eta_seq"], x["eta_dt"] or datetime.max.replace(tzinfo=timezone.utc)))
#     return norm

# class FrontWatcher:
#     """
#     Robust watcher that tolerates brief swaps/jitter of the front two buses.
#     Emits an arrival only when the tracked candidate disappears or truly passes 'now'.
#     """
#     # Tune these to taste
#     SWAP_TOLERANCE_SEC = 60          # how much ETA drift can still be considered the same bus
#     ARRIVAL_EPSILON_SEC = 30         # allow ETA to be slightly ahead/behind 'now'
#     MISSING_POLLS_FOR_ARRIVAL = 2    # require consecutive misses before declaring arrival
#
#     def __init__(self, stop_id: str, route: str, service_type: str, dir_: str):
#         self.stop_id = stop_id
#         self.route = route
#         self.service_type = service_type
#         self.dir = dir_
#         # candidate we believe is approaching this stop next
#         self.cand_eta = None          # datetime | None
#         self.cand_dest = ""           # str
#         self.missing = 0              # consecutive polls we couldn't match candidate
#
#     def _match_candidate(self, entries):
#         """Return the entry (top1 or top2) that still looks like our candidate, else None."""
#         if not entries or self.cand_eta is None:
#             return None
#         head = entries[0] if len(entries) >= 1 else None
#         second = entries[1] if len(entries) >= 2 else None
#         tol = self.SWAP_TOLERANCE_SEC + POLL_SECONDS  # give a little room equal to poll cadence
#
#         for e in (x for x in (head, second) if x is not None):
#             if e["dest"] != self.cand_dest or e["eta_dt"] is None:
#                 continue
#             if abs((e["eta_dt"] - self.cand_eta).total_seconds()) <= tol:
#                 return e
#         return None
#
#     def poll(self):
#         """
#         Returns UTC datetime when the previous candidate arrived, else None.
#         """
#         try:
#             entries = get_eta_entries(self.stop_id, self.route, self.service_type, self.dir)
#         except Exception:
#             # network hiccup: don't change state
#             return None
#
#         now = _now()
#         head = entries[0] if entries else None
#
#         # First observation — seed candidate with the head
#         if self.cand_eta is None:
#             if head:
#                 self.cand_eta = head["eta_dt"]
#                 self.cand_dest = head["dest"]
#                 self.missing = 0
#             return None
#
#         # If our candidate is still visible among the top 2, treat as the same bus (even if swapped)
#         matched = self._match_candidate(entries)
#         if matched:
#             self.cand_eta = matched["eta_dt"]
#             self.missing = 0
#             return None
#
#         # Candidate not visible in top 2 -> either swapped further back or actually arrived
#         self.missing += 1
#         eta_crossed_now = (self.cand_eta is not None) and ((now - self.cand_eta).total_seconds() >= -self.ARRIVAL_EPSILON_SEC)
#
#         # Declare arrival only when we're confident:
#         # - either it's been missing for multiple polls, or
#         # - ETA already crossed 'now' and we've missed it once
#         if self.missing >= self.MISSING_POLLS_FOR_ARRIVAL or (eta_crossed_now and self.missing >= 1):
#             arrived = max(now, self.cand_eta or now)
#
#             # Reset candidate to current head (if any)
#             if head:
#                 self.cand_eta = head["eta_dt"]
#                 self.cand_dest = head["dest"]
#                 self.missing = 0
#             else:
#                 self.cand_eta = None
#                 self.cand_dest = ""
#                 self.missing = 0
#             return arrived
#
#         # Keep waiting; not confident yet
#         return None


def ensure_csv_header(path: str):
    try:
        with open(path, "x", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow([
                "logged_at_utc",
                "route", "dir", "service_type",
                "from_stop_id", "from_stop_name",
                "to_stop_id", "to_stop_name",
                "seq_from", "seq_to",
                "arrive_from_utc", "arrive_to_utc",
                "travel_seconds", "travel_minutes"
            ])
    except FileExistsError:
        pass


def get_travel_times_filename(stop_a_id: str, stop_b_id: str, stop_a_name: str, stop_b_name: str) -> str:
    """Generate travel times file name based on two stops"""
    return f"travel_times_{stop_a_id}_{stop_b_id}.csv"


def get_arrivals_filename(stop_id: str, stop_name: str) -> str:
    """Generate arrivals file name based on stop"""
    return f"arrivals_{stop_id}.csv"


def ensure_arrivals_csv_header(path: str):
    """Ensure arrivals CSV file has proper header"""
    try:
        with open(path, "x", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow([
                "logged_at_utc",
                "route", "dir", "service_type",
                "stop_id", "stop_name",
                "seq",
                "arrived_at_utc"
            ])
    except FileExistsError:
        pass


def save_arrival(filename: str, route: str, dir_: str, service_type: str,
                stop_id: str, stop_name: str, seq: int, arrived_at: datetime):
    """Save arrival information to CSV"""
    row = [
        _now().isoformat(),
        route, dir_, service_type,
        stop_id, stop_name,
        seq,
        arrived_at.isoformat()
    ]
    with open(filename, "a", newline="", encoding="utf-8") as f:
        csv.writer(f).writerow(row)


def main():
    travel_times_filename = get_travel_times_filename(
        STOP_A["stop"], STOP_B["stop"], STOP_A["name_en"], STOP_B["name_en"]
    )

    ensure_csv_header(travel_times_filename)
    arrivals_A_filename = get_arrivals_filename(STOP_A["stop"], STOP_A["name_en"])
    arrivals_B_filename = get_arrivals_filename(STOP_B["stop"], STOP_B["name_en"])
    ensure_arrivals_csv_header(arrivals_A_filename)
    ensure_arrivals_csv_header(arrivals_B_filename)

    # 1) Load route configurations
    config_filename = get_config_filename(STOP_A["stop"], STOP_B["stop"])
    configs = load_configs_from_csv(config_filename)

    if not configs:
        print("No saved configs found, discovering routes...")
        configs = load_relevant_route_configs(STOP_A["stop"], STOP_B["stop"])
        if configs:
            save_configs_to_csv(configs, config_filename)
        else:
            print("No KMB routes found that pass STOP_A → STOP_B in order. Exiting.")
            sys.exit(0)
    else:
        print(f"Using saved configs for {len(configs)} routes:")
        for c in configs:
            print(f"  - {c['route']} ({'inbound' if c['dir'] == 'I' else 'outbound'}), svc={c['service_type']} "
                  f"seqA={c['seqA']} -> seqB={c['seqB']}")

    # 2) Build watchers and queues
    watchers_A = {}
    watchers_B = {}
    queues_A: Dict[Tuple[str, str, str], List[datetime]] = {}

    for c in configs:
        key = (c["route"], c["dir"], c["service_type"])
        watchers_A[key] = FrontWatcher(STOP_A["stop"], c["route"], c["service_type"], c["dir"])
        watchers_B[key] = FrontWatcher(STOP_B["stop"], c["route"], c["service_type"], c["dir"])
        queues_A[key] = []

    print("\nPolling… (Ctrl+C to stop)")
    print(f"Writing results to: {travel_times_filename}")
    print(f"Writing arrivals to: {arrivals_A_filename} and {arrivals_B_filename}\n")

    # 3) Open files once and keep them open
    travel_times_file = open(travel_times_filename, "a", newline="", encoding="utf-8")
    arrivals_A_file = open(arrivals_A_filename, "a", newline="", encoding="utf-8")
    arrivals_B_file = open(arrivals_B_filename, "a", newline="", encoding="utf-8")

    travel_times_writer = csv.writer(travel_times_file)
    arrivals_A_writer = csv.writer(arrivals_A_file)
    arrivals_B_writer = csv.writer(arrivals_B_file)

    stop = False

    def handle_sigint(signum, frame):
        nonlocal stop
        stop = True
        print("\nStopping...")

    signal.signal(signal.SIGINT, handle_sigint)

    try:
        while not stop:
            loop_started = _now()
            for c in configs:
                key = (c["route"], c["dir"], c["service_type"])

                arrived_A = watchers_A[key].poll()
                if arrived_A:
                    queues_A[key].append(arrived_A)
                    # Write to arrivals A file directly
                    arrivals_A_writer.writerow([
                        _now().isoformat(),
                        c["route"], c["dir"], c["service_type"],
                        STOP_A["stop"], STOP_A["name_en"],
                        c["seqA"],
                        arrived_A.isoformat()
                    ])
                    arrivals_A_file.flush()
                    print(f"[{c['route']} {c['dir']} svc={c['service_type']}] "
                          f"Arrived at {STOP_A['name_en']} at {arrived_A.strftime('%H:%M:%S')}")

                arrived_B = watchers_B[key].poll()
                if arrived_B:
                    # Write to arrivals B file directly
                    arrivals_B_writer.writerow([
                        _now().isoformat(),
                        c["route"], c["dir"], c["service_type"],
                        STOP_B["stop"], STOP_B["name_en"],
                        c["seqB"],
                        arrived_B.isoformat()
                    ])
                    arrivals_B_file.flush()
                    print(f"[{c['route']} {c['dir']} svc={c['service_type']}] "
                          f"Arrived at {STOP_B['name_en']} at {arrived_B.strftime('%H:%M:%S')}")

                    # Pair with A arrivals
                    fifo = queues_A[key]
                    while fifo and fifo[0] >= arrived_B:
                        fifo.pop(0)
                    if fifo:
                        tA = fifo.pop(0)
                        travel_sec = (arrived_B - tA).total_seconds()
                        travel_min = round(travel_sec / 60.0, 2)

                        # Write to travel times file directly
                        travel_times_writer.writerow([
                            _now().isoformat(),
                            c["route"], c["dir"], c["service_type"],
                            STOP_A["stop"], STOP_A["name_en"],
                            STOP_B["stop"], STOP_B["name_en"],
                            c["seqA"], c["seqB"],
                            tA.isoformat(), arrived_B.isoformat(),
                            int(travel_sec), travel_min
                        ])
                        travel_times_file.flush()
                        print(f"[{c['route']} {c['dir']} svc={c['service_type']}] "
                              f"{STOP_A['name_en']} -> {STOP_B['name_en']}: {travel_min} min")

            elapsed = (_now() - loop_started).total_seconds()
            to_sleep = max(0, POLL_SECONDS - elapsed)
            time.sleep(to_sleep)

    finally:
        # Ensure files are properly closed
        travel_times_file.close()
        arrivals_A_file.close()
        arrivals_B_file.close()
        print("Files closed.")


if __name__ == "__main__":
    main()
