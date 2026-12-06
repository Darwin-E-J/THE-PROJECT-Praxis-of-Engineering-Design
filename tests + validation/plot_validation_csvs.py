"""Generate publication-quality matplotlib plots for all CSVs in 'tests + validation'."""

from __future__ import annotations

import csv
from pathlib import Path

import matplotlib.pyplot as plt
import matplotlib.patches as mpatches
import numpy as np

BASE_DIR = Path(__file__).resolve().parent
PLOTS_DIR = BASE_DIR / "plots"

# Consistent styling
plt.rcParams.update(
    {
        "font.family": "sans-serif",
        "font.sans-serif": ["DejaVu Sans", "Arial", "Helvetica"],
        "axes.edgecolor": "#CCCCCC",
        "axes.linewidth": 0.9,
        "grid.color": "#E5E7EB",
        "grid.linestyle": "--",
        "grid.linewidth": 0.7,
        "figure.facecolor": "white",
        "axes.facecolor": "white",
    }
)


def load_csv(path: Path) -> list[dict[str, str]]:
    with path.open(newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def style_axis(ax: plt.Axes) -> None:
    ax.spines["top"].set_visible(False)
    ax.spines["right"].set_visible(False)
    ax.set_axisbelow(True)


def plot_dana305_packet_loss(csv_path: Path, out_path: Path) -> None:
    """Bar chart of packet loss (%) across Wi-Fi channels 1-11 (Dana 305 -> Maker-E)."""
    rows = load_csv(csv_path)
    channels = [int(r["channel"]) for r in rows]
    loss_pct = [float(r["loss_pct"]) for r in rows]
    lost = [int(r["lost"]) for r in rows]
    sent = [int(r["sent"]) for r in rows]
    sensor_mac = rows[0]["sensor_mac"]

    total_sent = sum(sent)
    total_lost = sum(lost)
    mean_loss = (total_lost / total_sent) * 100.0

    fig, ax = plt.subplots(figsize=(9.5, 5.2), dpi=300)
    style_axis(ax)

    # Highlight standard non-overlapping 2.4 GHz channels (1, 6, 11)
    for ch in (1, 6, 11):
        ax.axvspan(ch - 0.45, ch + 0.45, color="#EFF6FF", zorder=0)

    colors = ["#2A9D8F" if v == 0 else "#E76F51" for v in loss_pct]
    bars = ax.bar(channels, loss_pct, width=0.62, color=colors, edgecolor="#374151", linewidth=0.7, zorder=3)

    # Mean loss reference line
    ax.axhline(mean_loss, color="#1D4ED8", linestyle="--", linewidth=1.3, zorder=4)
    ax.text(
        0.55,
        mean_loss + 0.08,
        f"Mean: {mean_loss:.2f}%",
        color="#1D4ED8",
        fontsize=9,
        fontweight="bold",
        ha="left",
        va="bottom",
        bbox=dict(boxstyle="round,pad=0.2", facecolor="white", edgecolor="none", alpha=0.85),
    )

    # Direct value annotations
    for bar, pct, l_cnt, s_cnt in zip(bars, loss_pct, lost, sent):
        x = bar.get_x() + bar.get_width() / 2
        if pct == 0:
            ax.text(x, 0.08, "0%", ha="center", va="bottom", fontsize=8.5, color="#1F7A6E", fontweight="bold")
        else:
            ax.text(
                x,
                pct + 0.08,
                f"{pct:.0f}%\n({l_cnt}/{s_cnt})",
                ha="center",
                va="bottom",
                fontsize=8.5,
                color="#9A3412",
                fontweight="bold",
            )

    ax.set_xticks(channels)
    ax.set_xticklabels([f"Ch {c}" for c in channels], fontsize=9.5)
    ax.set_ylim(0, max(loss_pct) + 1.1)
    ax.set_xlim(0.3, 11.7)
    ax.set_ylabel("Packet Loss (%)", fontsize=11, fontweight="bold", color="#111827")
    ax.set_xlabel("2.4 GHz ESP-NOW / Wi-Fi Channel", fontsize=11, fontweight="bold", color="#111827")
    ax.yaxis.grid(True)

    fig.suptitle(
        "ESP-NOW Packet Loss by Channel: Dana 305 to Maker-E",
        fontsize=13.5,
        fontweight="bold",
        color="#111827",
        y=0.965,
    )
    fig.text(
        0.5,
        0.905,
        f"100 packets/channel ({total_sent} total)  |  11/11 channels paired  |  Total lost: {total_lost} ({mean_loss:.2f}%)  |  Sensor: {sensor_mac}",
        ha="center",
        fontsize=9,
        color="#4B5563",
    )

    legend_handles = [
        mpatches.Patch(facecolor="#E76F51", edgecolor="#374151", label="Packet Loss Observed"),
        mpatches.Patch(facecolor="#EFF6FF", edgecolor="#BFDBFE", label="Non-Overlapping Ch (1, 6, 11)"),
    ]
    ax.legend(handles=legend_handles, loc="upper left", frameon=True, facecolor="white", edgecolor="#E5E7EB", fontsize=8.5)

    fig.tight_layout(rect=(0, 0, 1, 0.88))
    fig.savefig(out_path, dpi=300)
    plt.close(fig)


def plot_gardner_packet_loss(csv_path: Path, out_path: Path) -> None:
    """Broken-axis bar chart of packet loss (%) for Gardner -> Maker-E (handles Ch 5 100% pair failure)."""
    rows = load_csv(csv_path)
    channels = [int(r["channel"]) for r in rows]
    paired = [r["paired"].strip().lower() == "true" for r in rows]
    loss_pct = [float(r["loss_pct"]) for r in rows]
    lost = [int(r["lost"]) for r in rows]
    sent = [int(r["sent"]) for r in rows]
    sensor_mac = next(r["sensor_mac"] for r in rows if r["sensor_mac"])

    paired_losses = [l for l, p in zip(loss_pct, paired) if p]
    paired_mean = float(np.mean(paired_losses))
    overall_mean = (sum(lost) / sum(sent)) * 100.0

    fig, (ax_top, ax_bot) = plt.subplots(
        2,
        1,
        sharex=True,
        figsize=(9.5, 5.8),
        dpi=300,
        gridspec_kw={"height_ratios": [1, 3.2], "hspace": 0.08},
    )

    for ax in (ax_top, ax_bot):
        style_axis(ax)
        for ch in (1, 6, 11):
            ax.axvspan(ch - 0.45, ch + 0.45, color="#EFF6FF", zorder=0)
        ax.yaxis.grid(True)

    colors = []
    hatches = []
    for p, pct in zip(paired, loss_pct):
        if not p:
            colors.append("#DC2626")
            hatches.append("///")
        elif pct == 0:
            colors.append("#2A9D8F")
            hatches.append("")
        else:
            colors.append("#E76F51")
            hatches.append("")

    for ax in (ax_top, ax_bot):
        bars = ax.bar(channels, loss_pct, width=0.62, color=colors, edgecolor="#374151", linewidth=0.7, zorder=3)
        for bar, h in zip(bars, hatches):
            if h:
                bar.set_hatch(h)

    # Configure split y-axis ranges
    ax_top.set_ylim(92, 108)
    ax_bot.set_ylim(0, 6.8)
    ax_top.set_yticks([95, 100])
    ax_top.spines["bottom"].set_visible(False)
    ax_top.tick_params(bottom=False, labelbottom=False)

    # Diagonal break marks
    d = 0.012
    kwargs = dict(transform=ax_top.transAxes, color="#6B7280", clip_on=False, linewidth=1.1)
    ax_top.plot((-d, +d), (-d * 2.5, +d * 2.5), **kwargs)
    kwargs.update(transform=ax_bot.transAxes)
    ax_bot.plot((-d, +d), (1 - d, 1 + d), **kwargs)

    # Paired-only mean reference line on lower panel
    ax_bot.axhline(paired_mean, color="#1D4ED8", linestyle="--", linewidth=1.3, zorder=4)
    ax_bot.text(
        0.55,
        paired_mean + 0.14,
        f"Paired Mean: {paired_mean:.2f}%",
        color="#1D4ED8",
        fontsize=8.8,
        fontweight="bold",
        ha="left",
        va="bottom",
        bbox=dict(boxstyle="round,pad=0.2", facecolor="white", edgecolor="none", alpha=0.85),
    )

    # Value labels
    for ch, p, pct, l_cnt, s_cnt in zip(channels, paired, loss_pct, lost, sent):
        if not p:
            ax_top.text(
                ch,
                101.2,
                "100% (Pair Failed)",
                ha="center",
                va="bottom",
                fontsize=8.8,
                color="#991B1B",
                fontweight="bold",
            )
        elif pct == 0:
            ax_bot.text(ch, 0.14, "0%", ha="center", va="bottom", fontsize=8.5, color="#1F7A6E", fontweight="bold")
        else:
            ax_bot.text(
                ch,
                pct + 0.14,
                f"{pct:.0f}%\n({l_cnt}/{s_cnt})",
                ha="center",
                va="bottom",
                fontsize=8.5,
                color="#9A3412",
                fontweight="bold",
            )

    ax_bot.set_xticks(channels)
    ax_bot.set_xticklabels([f"Ch {c}" for c in channels], fontsize=9.5)
    ax_bot.set_xlim(0.3, 11.7)
    ax_bot.set_xlabel("2.4 GHz ESP-NOW / Wi-Fi Channel", fontsize=11, fontweight="bold", color="#111827")
    fig.supylabel("Packet Loss (%)", fontsize=11, fontweight="bold", color="#111827", x=0.04)

    fig.suptitle(
        "ESP-NOW Packet Loss by Channel: Gardner to Maker-E",
        fontsize=13.5,
        fontweight="bold",
        color="#111827",
        y=0.97,
    )
    fig.text(
        0.5,
        0.915,
        f"100 packets/channel  |  10/11 channels paired (Ch 5 failed)  |  Paired mean: {paired_mean:.2f}% (Overall: {overall_mean:.2f}%)  |  Sensor: {sensor_mac}",
        ha="center",
        fontsize=8.8,
        color="#4B5563",
    )

    legend_handles = [
        mpatches.Patch(facecolor="#E76F51", edgecolor="#374151", label="Packet Loss Observed"),
        mpatches.Patch(facecolor="#DC2626", edgecolor="#374151", hatch="///", label="Pairing Failed (100%)"),
        mpatches.Patch(facecolor="#EFF6FF", edgecolor="#BFDBFE", label="Non-Overlapping Ch (1, 6, 11)"),
    ]
    ax_bot.legend(
        handles=legend_handles,
        loc="upper left",
        frameon=True,
        facecolor="white",
        edgecolor="#E5E7EB",
        fontsize=8.3,
    )

    fig.subplots_adjust(left=0.10, right=0.97, top=0.87, bottom=0.11)
    fig.savefig(out_path, dpi=300)
    plt.close(fig)


def plot_boot_gantt(
    title: str,
    subtitle: str,
    phases: list[tuple[str, float, str]],
    total_s: float,
    out_path: Path,
) -> None:
    """Sequential Gantt/waterfall timeline chart for bootup phase timings."""
    n = len(phases)
    fig_height = max(4.2, 2.2 + 0.68 * (n + 1))
    fig, ax = plt.subplots(figsize=(9.5, fig_height), dpi=300)
    style_axis(ax)

    # Top-to-bottom order: phases in execution order, then Total at bottom
    y_positions = list(range(n, 0, -1))
    cumulative = 0.0

    for y, (label, duration, color) in zip(y_positions, phases):
        # Draw bar starting at cumulative offset
        ax.barh(
            y,
            duration,
            left=cumulative,
            height=0.56,
            color=color,
            edgecolor="#374151",
            linewidth=0.75,
            zorder=3,
        )
        # Subtle connector line to next phase
        pct = (duration / total_s) * 100.0
        end_x = cumulative + duration

        # Place label inside bar if wide enough, else cleanly to the right
        if duration / total_s >= 0.22:
            ax.text(
                cumulative + duration / 2.0,
                y,
                f"{duration:.3f} s ({pct:.1f}%)",
                ha="center",
                va="center",
                fontsize=9.5,
                fontweight="bold",
                color="white",
                zorder=4,
            )
        else:
            ax.text(
                end_x + total_s * 0.015,
                y,
                f"{duration:.3f} s ({pct:.1f}%)",
                ha="left",
                va="center",
                fontsize=9.2,
                fontweight="bold",
                color="#1F2937",
                zorder=4,
            )
        cumulative = end_x

    # Divider above total bar
    ax.axhline(0.5, color="#D1D5DB", linestyle="-", linewidth=0.9, zorder=1)

    # Total bar at y = 0
    ax.barh(
        0,
        total_s,
        left=0.0,
        height=0.56,
        color="#1E293B",
        edgecolor="#0F172A",
        linewidth=0.8,
        zorder=3,
    )
    ax.text(
        total_s / 2.0,
        0,
        f"Total Boot Time: {total_s:.3f} s (100%)",
        ha="center",
        va="center",
        fontsize=9.8,
        fontweight="bold",
        color="white",
        zorder=4,
    )

    y_ticks = y_positions + [0]
    y_labels = [p[0] for p in phases] + ["Total Boot"]
    ax.set_yticks(y_ticks)
    ax.set_yticklabels(y_labels, fontsize=10, fontweight="bold", color="#111827")

    ax.set_xlim(0, total_s * 1.18)
    ax.set_xlabel("Elapsed Boot Time (seconds)", fontsize=11, fontweight="bold", color="#111827")
    ax.xaxis.grid(True)

    fig.suptitle(title, fontsize=13.5, fontweight="bold", color="#111827", y=0.96)
    fig.text(0.5, 0.885 if n <= 2 else 0.905, subtitle, ha="center", fontsize=9, color="#4B5563")

    fig.tight_layout(rect=(0, 0, 1, 0.85 if n <= 2 else 0.88))
    fig.savefig(out_path, dpi=300)
    plt.close(fig)


def plot_sensor_node_boot(csv_path: Path, out_path: Path, hub_location: str) -> None:
    row = load_csv(csv_path)[0]
    imports_s = float(row["imports_s"])
    espnow_pair_s = float(row["espnow_pair_s"])
    total_s = float(row["total_s"])
    channel = row["channel"]
    hub_mac = row["hub_mac"]

    phases = [
        ("Module Imports", imports_s, "#3B82F6"),
        ("ESP-NOW Pairing", espnow_pair_s, "#F59E0B"),
    ]
    if hub_location == "Maker-E":
        loc_note = "Sensor Node in Maker-E (fixed)  |  UI Hub in Maker-E"
    else:
        loc_note = f"Sensor Node in Maker-E (fixed)  |  UI Hub moved to {hub_location}"
    plot_boot_gantt(
        title=f"Sensor Node Bootup Time Breakdown (UI Hub in {hub_location})",
        subtitle=f"{loc_note}  |  Ch {channel}  |  Hub: {hub_mac}",
        phases=phases,
        total_s=total_s,
        out_path=out_path,
    )


def plot_ui_hub_boot(csv_path: Path, out_path: Path, hub_location: str) -> None:
    row = load_csv(csv_path)[0]
    phases = [
        ("Module Imports", float(row["imports_s"]), "#3B82F6"),
        ("Wi-Fi Connect", float(row["wifi_connect_s"]), "#10B981"),
        ("RTC Time Sync", float(row["rtc_sync_s"]), "#06B6D4"),
        ("ThingSpeak Config", float(row["thingspeak_config_s"]), "#8B5CF6"),
        ("ESP-NOW Pairing", float(row["espnow_pair_s"]), "#F59E0B"),
    ]
    total_s = float(row["total_s"])
    channel = row["channel"]
    wifi_ok = "Wi-Fi OK" if row["wifi_connected"].strip().lower() == "true" else "Wi-Fi Failed"
    rtc_ok = "RTC Synced" if row["rtc_synced"].strip().lower() == "true" else "RTC Unsynced"
    paired_str = f"{row['paired_count']}/{row['configured_macs']} Paired"

    if hub_location == "Maker-E":
        loc_note = "Sensor Node in Maker-E (fixed)  |  UI Hub in Maker-E"
    else:
        loc_note = f"Sensor Node in Maker-E (fixed)  |  UI Hub moved to {hub_location}"
    plot_boot_gantt(
        title=f"UI Hub Bootup Time Breakdown (UI Hub in {hub_location})",
        subtitle=f"{loc_note}  |  Ch {channel}  |  {wifi_ok}  |  {rtc_ok}  |  {paired_str}",
        phases=phases,
        total_s=total_s,
        out_path=out_path,
    )


def main() -> None:
    PLOTS_DIR.mkdir(parents=True, exist_ok=True)

    espnow_dir = BASE_DIR / "espnow packet loss"
    boot_dir = BASE_DIR / "thingspeak config bootup time"

    jobs = [
        (
            espnow_dir / "dana305_to_makere.csv",
            PLOTS_DIR / "dana305_to_makere.png",
            plot_dana305_packet_loss,
            (),
        ),
        (
            espnow_dir / "gardner_to_makere.csv",
            PLOTS_DIR / "gardner_to_makere.png",
            plot_gardner_packet_loss,
            (),
        ),
        (
            boot_dir / "makere_sensor_node_boot_time.csv",
            PLOTS_DIR / "makere_sensor_node_boot_time.png",
            plot_sensor_node_boot,
            ("Maker-E",),
        ),
        (
            boot_dir / "makere_ui_hub_boot_time.csv",
            PLOTS_DIR / "makere_ui_hub_boot_time.png",
            plot_ui_hub_boot,
            ("Maker-E",),
        ),
        (
            boot_dir / "gardner_sensor_node_boot_time.csv",
            PLOTS_DIR / "gardner_sensor_node_boot_time.png",
            plot_sensor_node_boot,
            ("Gardner",),
        ),
        (
            boot_dir / "gardner_ui_hub_boot_time.csv",
            PLOTS_DIR / "gardner_ui_hub_boot_time.png",
            plot_ui_hub_boot,
            ("Gardner",),
        ),
    ]

    for csv_path, out_path, fn, extra_args in jobs:
        fn(csv_path, out_path, *extra_args)
        print(f"Saved: {out_path}")


if __name__ == "__main__":
    main()
