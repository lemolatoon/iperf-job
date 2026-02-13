#!/usr/bin/env python3
from __future__ import annotations

import argparse
import base64
import csv
import datetime as dt
import itertools
import json
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

import matplotlib.pyplot as plt
import numpy as np


@dataclass
class NodePod:
    node: str
    pod: str
    ip: str | None = None


def run(cmd: list[str], check: bool = True, timeout: int | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, check=check, text=True, capture_output=True, timeout=timeout)


def kubectl_json(args: list[str]):
    cp = run(["kubectl", *args, "-o", "json"])
    return json.loads(cp.stdout)


def list_nodes() -> list[str]:
    data = kubectl_json(["get", "nodes"])
    names = [item["metadata"]["name"] for item in data.get("items", [])]
    if not names:
        raise RuntimeError("No Kubernetes nodes found")
    return sorted(names)


def pod_name_for(node: str, prefix: str) -> str:
    return f"{prefix}-{node.lower().replace('_', '-')}"


def apply_pod(namespace: str, pod_name: str, node: str, image: str, pull_policy: str, host_network: bool, port: int) -> None:
    manifest = {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {
            "name": pod_name,
            "namespace": namespace,
            "labels": {
                "app": "iperf3-matrix",
                "iperf3-matrix": "true",
            },
        },
        "spec": {
            "nodeName": node,
            "restartPolicy": "Never",
            "terminationGracePeriodSeconds": 1,
            "containers": [
                {
                    "name": "iperf3-server",
                    "image": image,
                    "imagePullPolicy": pull_policy,
                    "args": ["-s", "-p", str(port)],
                    "ports": [{"containerPort": port, "protocol": "TCP"}],
                }
            ],
        },
    }
    if host_network:
        manifest["spec"]["hostNetwork"] = True
        manifest["spec"]["dnsPolicy"] = "ClusterFirstWithHostNet"

    cp = subprocess.run(
        ["kubectl", "apply", "-f", "-"],
        input=json.dumps(manifest),
        text=True,
        capture_output=True,
        check=False,
    )
    if cp.returncode != 0:
        raise RuntimeError(f"Failed to apply pod {pod_name} on {node}: {cp.stderr.strip()}")


def wait_pod_ready(namespace: str, pod: str, timeout_sec: int) -> None:
    deadline = time.time() + timeout_sec
    while time.time() < deadline:
        cp = run(["kubectl", "-n", namespace, "get", "pod", pod, "-o", "json"], check=False)
        if cp.returncode != 0:
            time.sleep(1)
            continue
        data = json.loads(cp.stdout)
        phase = data.get("status", {}).get("phase")
        conds = data.get("status", {}).get("conditions", [])
        ready = any(c.get("type") == "Ready" and c.get("status") == "True" for c in conds)
        if phase == "Running" and ready:
            return
        if phase in {"Failed", "Succeeded"}:
            raise RuntimeError(f"Pod {pod} entered terminal phase: {phase}")
        time.sleep(1)
    raise TimeoutError(f"Timed out waiting for pod {pod} to become Ready")


def get_pod_ip(namespace: str, pod: str) -> str:
    data = kubectl_json(["-n", namespace, "get", "pod", pod])
    ip = data.get("status", {}).get("podIP")
    if not ip:
        raise RuntimeError(f"Pod {pod} has no podIP")
    return ip


def run_iperf_client(namespace: str, src_pod: str, dst_ip: str, duration: int, connect_timeout: int, port: int) -> dict[str, object]:
    cmd = [
        "kubectl",
        "-n",
        namespace,
        "exec",
        src_pod,
        "--",
        "iperf3",
        "-c",
        dst_ip,
        "-p",
        str(port),
        "-t",
        str(duration),
        "--connect-timeout",
        str(connect_timeout),
        "-J",
    ]
    cp = run(cmd, check=False, timeout=duration + max(30, connect_timeout // 1000 + 20))
    if cp.returncode != 0:
        return {"ok": False, "error": cp.stderr.strip() or cp.stdout.strip() or f"exit {cp.returncode}"}

    try:
        data = json.loads(cp.stdout)
    except json.JSONDecodeError as exc:
        return {"ok": False, "error": f"invalid json output: {exc}"}

    end = data.get("end", {})
    sent = end.get("sum_sent", {})
    recv = end.get("sum_received", {})
    return {
        "ok": True,
        "sender_bps": sent.get("bits_per_second"),
        "receiver_bps": recv.get("bits_per_second"),
        "retransmits": sent.get("retransmits"),
    }


def delete_matrix_pods(namespace: str) -> None:
    run(
        [
            "kubectl",
            "-n",
            namespace,
            "delete",
            "pod",
            "-l",
            "iperf3-matrix=true",
            "--ignore-not-found=true",
        ],
        check=False,
    )


def build_matrices(rows: list[dict[str, object]]) -> tuple[list[str], np.ndarray, np.ndarray]:
    nodes = sorted({str(r["src_node"]) for r in rows} | {str(r["dst_node"]) for r in rows})
    n = len(nodes)
    idx = {node: i for i, node in enumerate(nodes)}

    mbps = np.full((n, n), np.nan)
    retr = np.full((n, n), np.nan)

    for r in rows:
        i = idx[str(r["src_node"])]
        j = idx[str(r["dst_node"])]
        if str(r.get("ok", "")).lower() == "true":
            mbps[i, j] = float(r["receiver_mbps"]) if r.get("receiver_mbps") not in (None, "") else np.nan
            retr[i, j] = float(r["retransmits"]) if r.get("retransmits") not in (None, "") else np.nan

    return nodes, mbps, retr


def save_plot(nodes: list[str], mbps: np.ndarray, retr: np.ndarray, out_png: Path) -> None:
    fig, axes = plt.subplots(1, 2, figsize=(16, 7), constrained_layout=True)

    im0 = axes[0].imshow(mbps, cmap="viridis")
    axes[0].set_title("TCP Receiver Throughput (Mbps)")
    axes[0].set_xticks(range(len(nodes)), nodes, rotation=45, ha="right")
    axes[0].set_yticks(range(len(nodes)), nodes)
    axes[0].set_xlabel("dst")
    axes[0].set_ylabel("src")
    for i in range(len(nodes)):
        for j in range(len(nodes)):
            text = f"{mbps[i, j]:.1f}" if np.isfinite(mbps[i, j]) else "-"
            axes[0].text(j, i, text, ha="center", va="center", color="white", fontsize=8)
    fig.colorbar(im0, ax=axes[0], fraction=0.046, pad=0.04)

    im1 = axes[1].imshow(retr, cmap="magma_r")
    axes[1].set_title("TCP Retransmits")
    axes[1].set_xticks(range(len(nodes)), nodes, rotation=45, ha="right")
    axes[1].set_yticks(range(len(nodes)), nodes)
    axes[1].set_xlabel("dst")
    axes[1].set_ylabel("src")
    for i in range(len(nodes)):
        for j in range(len(nodes)):
            text = f"{int(retr[i, j])}" if np.isfinite(retr[i, j]) else "-"
            axes[1].text(j, i, text, ha="center", va="center", color="white", fontsize=8)
    fig.colorbar(im1, ax=axes[1], fraction=0.046, pad=0.04)

    fig.suptitle("iperf3 Node-to-Node TCP Matrix", fontsize=16)
    fig.savefig(out_png, dpi=160)
    plt.close(fig)


def render_html(rows: list[dict[str, object]], nodes: list[str], out_png: Path, out_html: Path, csv_name: str) -> None:
    ok_count = sum(1 for r in rows if str(r.get("ok", "")).lower() == "true")
    total = len(rows)
    now = dt.datetime.now(dt.timezone.utc).isoformat()

    b64 = base64.b64encode(out_png.read_bytes()).decode("ascii")
    html = f"""<!doctype html>
<html lang=\"en\">
<head>
  <meta charset=\"utf-8\" />
  <meta name=\"viewport\" content=\"width=device-width, initial-scale=1\" />
  <title>iperf3 TCP Matrix Report</title>
  <style>
    body {{ font-family: sans-serif; margin: 24px; background: #f7f7fb; color: #222; }}
    .card {{ background: white; border: 1px solid #ddd; border-radius: 12px; padding: 16px; }}
    img {{ max-width: 100%; border-radius: 8px; border: 1px solid #ddd; }}
    .meta {{ margin-bottom: 12px; line-height: 1.7; }}
    code {{ background: #f0f0f5; padding: 2px 6px; border-radius: 6px; }}
  </style>
</head>
<body>
  <div class=\"card\">
    <h1>iperf3 TCP Matrix Report</h1>
    <div class=\"meta\">
      Generated at (UTC): <code>{now}</code><br/>
      Nodes: <code>{", ".join(nodes)}</code><br/>
      Results: <code>{ok_count}/{total}</code> successful<br/>
      CSV: <a href=\"./{csv_name}\">{csv_name}</a>
    </div>
    <img alt=\"iperf3 matrix\" src=\"data:image/png;base64,{b64}\" />
  </div>
</body>
</html>
"""
    out_html.write_text(html, encoding="utf-8")


def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="Run iperf matrix and render HTML report")
    ap.add_argument("--namespace", default="net-tools")
    ap.add_argument("--image", default="networkstatic/iperf3:latest")
    ap.add_argument("--image-pull-policy", default="IfNotPresent", choices=["Always", "IfNotPresent", "Never"])
    ap.add_argument("--duration", type=int, default=20)
    ap.add_argument("--connect-timeout-ms", type=int, default=12000)
    ap.add_argument("--startup-timeout", type=int, default=180)
    ap.add_argument("--sleep-between", type=float, default=0.2)
    ap.add_argument("--port", type=int, default=35201)
    ap.add_argument("--host-network", action="store_true")
    ap.add_argument("--output-dir", default="/data")
    ap.add_argument("--csv-name", default="iperf3_node_matrix.latest.csv")
    return ap.parse_args()


def main() -> int:
    args = parse_args()
    out_dir = Path(args.output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    out_csv = out_dir / args.csv_name
    out_png = out_dir / "plot.png"
    out_html = out_dir / "index.html"

    nodes = list_nodes()
    node_pods: list[NodePod] = []

    for node in nodes:
        pod = pod_name_for(node, "iperf3-matrix")
        apply_pod(args.namespace, pod, node, args.image, args.image_pull_policy, args.host_network, args.port)
        node_pods.append(NodePod(node=node, pod=pod))

    try:
        for npod in node_pods:
            wait_pod_ready(args.namespace, npod.pod, args.startup_timeout)
            npod.ip = get_pod_ip(args.namespace, npod.pod)

        rows: list[dict[str, object]] = []
        for src, dst in itertools.permutations(node_pods, 2):
            assert dst.ip is not None
            started = dt.datetime.now(dt.timezone.utc)
            result = run_iperf_client(args.namespace, src.pod, dst.ip, args.duration, args.connect_timeout_ms, args.port)
            ended = dt.datetime.now(dt.timezone.utc)

            row: dict[str, object] = {
                "started_at_utc": started.isoformat(),
                "ended_at_utc": ended.isoformat(),
                "src_node": src.node,
                "dst_node": dst.node,
                "src_pod": src.pod,
                "dst_pod": dst.pod,
                "dst_ip": dst.ip,
                "duration_sec": args.duration,
                "sender_mbps": "",
                "receiver_mbps": "",
                "retransmits": "",
                "ok": result.get("ok", False),
                "error": "",
            }
            if result.get("ok"):
                sender_bps = result.get("sender_bps")
                receiver_bps = result.get("receiver_bps")
                retrans = result.get("retransmits")
                row["sender_mbps"] = round(float(sender_bps) / 1_000_000, 3) if sender_bps is not None else ""
                row["receiver_mbps"] = round(float(receiver_bps) / 1_000_000, 3) if receiver_bps is not None else ""
                row["retransmits"] = retrans if retrans is not None else ""
            else:
                row["error"] = result.get("error", "unknown error")

            rows.append(row)
            if args.sleep_between > 0:
                time.sleep(args.sleep_between)

        fieldnames = [
            "started_at_utc",
            "ended_at_utc",
            "src_node",
            "dst_node",
            "src_pod",
            "dst_pod",
            "dst_ip",
            "duration_sec",
            "sender_mbps",
            "receiver_mbps",
            "retransmits",
            "ok",
            "error",
        ]
        with out_csv.open("w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=fieldnames)
            writer.writeheader()
            writer.writerows(rows)

        plot_nodes, mbps, retr = build_matrices(rows)
        save_plot(plot_nodes, mbps, retr, out_png)
        render_html(rows, plot_nodes, out_png, out_html, args.csv_name)

        print(f"[INFO] Wrote CSV: {out_csv}")
        print(f"[INFO] Wrote PNG: {out_png}")
        print(f"[INFO] Wrote HTML: {out_html}")
    finally:
        delete_matrix_pods(args.namespace)

    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        print("\n[WARN] Interrupted", file=sys.stderr)
        raise SystemExit(130)
