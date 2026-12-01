#!/usr/bin/env python3
"""Reproduce the calibration overview from a raw CSV and fitted JSON.

python plot_calibration.py --csv calibration_example/mag_sweep.csv \
  --calibration calibration_example/calibration.json --out overview.png

Requires NumPy and Matplotlib only. This plots an existing fit; it does not fit
or validate a new sensor. Bias and matrix must match the CSV's native raw axes.
"""
import argparse
import csv
import hashlib
import json
from pathlib import Path

import numpy as np
import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
from matplotlib.patches import Circle


def load_data(csv_path, calibration_path):
    report = json.loads(calibration_path.read_text(encoding='utf-8'))
    expected = report.get('source_sha256')
    if expected and hashlib.sha256(csv_path.read_bytes()).hexdigest() != expected:
        raise ValueError('CSV hash differs from the calibration fit; use matching files')
    with csv_path.open(newline='', encoding='utf-8-sig') as stream:
        reader = csv.DictReader(stream)
        required = ['host_elapsed_s', 'mx', 'my', 'mz']
        if not set(required).issubset(reader.fieldnames or []):
            raise ValueError('CSV requires host_elapsed_s,mx,my,mz columns')
        values = np.array([[float(row[k]) for k in required] for row in reader])
    if values.ndim != 2 or values.shape[0] < 2 or not np.isfinite(values).all():
        raise ValueError('Need at least two complete finite samples')
    elapsed, raw = values[:, 0] - values[0, 0], values[:, 1:]
    if np.any(np.diff(elapsed) <= 0):
        raise ValueError('Capture time must increase')
    bias = np.asarray(report['bias_counts'], dtype=float)
    matrix = np.asarray(report['matrix_per_count'], dtype=float)
    if bias.shape != (3,) or matrix.shape != (3, 3):
        raise ValueError('Expected bias_counts[3] and matrix_per_count[3][3]')
    if not np.isfinite(bias).all() or not np.isfinite(matrix).all():
        raise ValueError('Calibration coefficients must be finite')
    corrected = (raw - bias) @ matrix.T
    return elapsed, raw, corrected, report


def make_figure(elapsed, raw, corrected, title):
    magnitude = np.linalg.norm(corrected, axis=1)
    error = magnitude - 1.0
    rms = np.sqrt(np.mean(error**2)) * 100
    p95 = np.percentile(np.abs(error), 95) * 100
    octants = len(np.unique((corrected > 0) @ np.array([1, 2, 4])))
    plt.rcParams.update({'font.family': 'DejaVu Sans', 'font.size': 11,
                         'axes.titlesize': 14, 'axes.labelsize': 11,
                         'axes.spines.top': False, 'axes.spines.right': False,
                         'savefig.facecolor': 'white'})
    fig = plt.figure(figsize=(14.5, 13.5), facecolor='white')
    grid = fig.add_gridspec(3, 3, height_ratios=[1, 1, .65],
                           left=.075, right=.975, top=.87, bottom=.06,
                           hspace=.48, wspace=.42)
    fig.suptitle(f'{title} — {len(raw)} samples across {octants}/8 octants',
                 y=.975, fontsize=21)
    fig.text(.5, .944,
             'Candidate calibration only. Field-magnitude consistency does not establish heading accuracy.',
             ha='center', color='#4b5872', fontsize=12)
    fig.text(.5, .923, 'Point color follows capture time: purple → blue → green → yellow.',
             ha='center', color='#4b5872', fontsize=10)
    raw_limit = max(1.0, float(np.max(np.abs(raw))) * 1.08)
    corrected_limit = max(1.15, float(np.max(np.abs(corrected))) * 1.08)
    for column, (i, j) in enumerate([(0, 1), (0, 2), (1, 2)]):
        for row, data, label, unit, limit in [
                (0, raw, 'Raw', 'counts', raw_limit),
                (1, corrected, 'Corrected', 'normalized', corrected_limit)]:
            ax = fig.add_subplot(grid[row, column])
            ax.scatter(data[:, i], data[:, j], c=elapsed, cmap='viridis',
                       s=15, alpha=.78, edgecolors='none')
            ax.axhline(0, color='#b1bfd1', lw=.8)
            ax.axvline(0, color='#b1bfd1', lw=.8)
            ax.set(xlim=(-limit, limit), ylim=(-limit, limit), aspect='equal',
                   title=f'{label} {"XYZ"[i]} / {"XYZ"[j]}',
                   xlabel=f'{"XYZ"[i]} ({unit})', ylabel=f'{"XYZ"[j]} ({unit})')
            ax.grid(alpha=.14)
            ax.set_axisbelow(True)
            if row == 1:
                ax.add_patch(Circle((0, 0), 1, fill=False, ls='--', lw=1, color='#344056'))
    ax = fig.add_subplot(grid[2, :])
    ax.plot(elapsed, magnitude, color='#087e8b', lw=1)
    ax.axhline(1, color='#344056', ls='--', lw=1)
    lower = min(.88, float(magnitude.min()) - .02)
    upper = max(1.12, float(magnitude.max()) + .02)
    ax.set(ylim=(lower, upper), xlabel='Capture time (seconds)',
           ylabel='Corrected field magnitude',
           title=f'Residual field variation: {rms:.2f}% RMS; {p95:.2f}% at the 95th percentile')
    ax.grid(alpha=.16)
    return fig


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--csv', type=Path, required=True)
    p.add_argument('--calibration', type=Path, required=True)
    p.add_argument('--out', type=Path, required=True, help='New .png, .pdf or .svg filename')
    p.add_argument('--title', default='STM32 magnetic calibration')
    args = p.parse_args()
    if args.out.exists():
        p.error('Choose a new output filename; existing diagrams are preserved')
    if args.out.suffix.lower() not in ('.png', '.pdf', '.svg'):
        p.error('--out must end in .png, .pdf or .svg')
    elapsed, raw, corrected, _ = load_data(args.csv, args.calibration)
    figure = make_figure(elapsed, raw, corrected, args.title)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    figure.savefig(args.out, dpi=180)
    plt.close(figure)
    print(f'Saved {args.out}')


if __name__ == '__main__':
    main()
