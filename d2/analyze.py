#!/usr/bin/env python3
"""
Turns results/<scenario>/<policy>/run*/ into tables and plots.

    python3 analyze.py [results_dir]

Writes   results/summary.csv, results/summary.md, results/plots/*.png

Metrics (per scenario and policy, averaged over runs)
  mean_lat / p95_lat  time to complete a request incl. retries (s)
  thr_mbps            total goodput of all clients (Mbit/s)
  success_pct         requests that eventually succeeded (%)
  attempts_failed     failed download attempts (each one is retried)
  stall_s             longest period without ANY completed download in the
                      window after the first fault (service interruption)
  recovery_s          time from the fault until the slowest client completes a
                      request that STARTED after the fault (failover time)
"""
import glob
import json
import os
import sys

import matplotlib
import numpy as np
import pandas as pd

matplotlib.use('Agg')
import matplotlib.pyplot as plt  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
RES = sys.argv[1] if len(sys.argv) > 1 else os.path.join(HERE, 'results')
POLICIES = ['static', 'rr', 'least', 'aware']
SCENARIOS = ['normal', 'congestion', 'linkfail', 'serverfail']
FAULT_SCENARIOS = ['linkfail', 'serverfail']
LABEL = {'static': 'Static baseline', 'rr': 'Round-robin',
         'least': 'Least-connections', 'aware': 'SDN-aware'}
COLOR = {'static': '#8a8a8a', 'rr': '#4c78a8', 'least': '#f58518',
         'aware': '#2ca25f'}
SERVER_COLOR = {'srv1': '#264653', 'srv2': '#2a9d8f', 'srv3': '#e9c46a'}
SCEN_LABEL = {'normal': 'Normal load', 'congestion': 'Congestion',
              'linkfail': 'Link failure', 'serverfail': 'Server failure'}
FAULT_KINDS = ('link_down', 'server_kill')
plt.rcParams.update({'figure.dpi': 140, 'axes.spines.top': False,
                     'axes.spines.right': False, 'axes.grid': True,
                     'grid.alpha': 0.25, 'font.size': 9})


def load_run(rundir):
    files = sorted(glob.glob(os.path.join(rundir, '*_p*.csv')))
    frames = [pd.read_csv(f) for f in files if os.path.getsize(f) > 0]
    frames = [f for f in frames if len(f)]
    if not frames:
        return None
    df = pd.concat(frames, ignore_index=True)
    evf = os.path.join(rundir, 'events.json')
    ev = json.load(open(evf)) if os.path.exists(evf) else {}
    return df, ev


def run_metrics(df, ev):
    ok = df[df.status == 'OK']
    t_first, t_last = df.t_start.min(), df.t_end.max()
    span = max(t_last - t_first, 1e-9)

    first = df.groupby(['client', 'req']).t_start.min().rename('t_first')
    done = ok.groupby(['client', 'req']).t_end.min().rename('t_ok')
    req = pd.concat([first, done], axis=1)
    req['lat'] = req.t_ok - req.t_first
    n_req, n_ok = len(req), int(req.t_ok.notna().sum())

    m = {'requests': n_req,
         'success_pct': 100.0 * n_ok / n_req if n_req else np.nan,
         'attempts_failed': int((df.status != 'OK').sum()),
         'mean_lat': req.lat.mean(), 'p95_lat': req.lat.quantile(0.95),
         'thr_mbps': ok.bytes.sum() * 8 / 1e6 / span}
    shares = ok.server.value_counts(normalize=True)
    for s in ('srv1', 'srv2', 'srv3'):
        m['share_' + s] = float(shares.get(s, 0.0))

    faults = [e for e in ev.get('events', []) if e['event'] in FAULT_KINDS]
    if faults:
        tf = faults[0]['t']
        dur = ev.get('duration', t_last - t_first)
        win_end = min(tf + 0.4 * dur, t_last)
        times = sorted(ok.t_end[(ok.t_end >= tf) & (ok.t_end <= win_end)])
        m['stall_s'] = float(np.max(np.diff([tf] + times + [win_end])))
        recs = []
        for tag in df.client.unique():
            after = ok[(ok.client == tag) & (ok.t_start >= tf)]
            recs.append(after.t_end.min() - tf if len(after) else t_last - tf)
        m['recovery_s'] = float(max(recs))
        m['failed_after_fault'] = int(((df.status != 'OK') & (df.t_start >= tf)).sum())
    return m


def collect():
    rows, runs = [], {}
    for scen in SCENARIOS:
        for pol in POLICIES:
            for rundir in sorted(glob.glob(os.path.join(RES, scen, pol, 'run*'))):
                r = load_run(rundir)
                if r is None:
                    continue
                m = run_metrics(*r)
                m.update(scenario=scen, policy=pol, run=os.path.basename(rundir))
                rows.append(m)
                runs.setdefault((scen, pol), []).append((rundir, r))
    return pd.DataFrame(rows), runs


def summarise(runs_df):
    num = [c for c in runs_df.columns if c not in ('scenario', 'policy', 'run')]
    g = runs_df.groupby(['scenario', 'policy'])[num]
    mean, std, n = g.mean(), g.std().fillna(0.0), g.size().rename('runs')
    summ = mean.join(std, rsuffix='_std').join(n).reset_index()
    summ['scenario'] = pd.Categorical(summ.scenario, SCENARIOS, ordered=True)
    summ['policy'] = pd.Categorical(summ.policy, POLICIES, ordered=True)
    return summ.sort_values(['scenario', 'policy']).reset_index(drop=True)


def fmt(row, col, nd=2):
    v = row.get(col, np.nan)
    if pd.isna(v):
        return '-'
    s = row.get(col + '_std', 0.0)
    return f'{v:.{nd}f}' + (f' ± {s:.{nd}f}' if row['runs'] > 1 and s > 0 else '')


def write_markdown(summ, path):
    cols = [('mean_lat', 'Mean latency (s)', 2), ('p95_lat', 'p95 latency (s)', 2),
            ('thr_mbps', 'Throughput (Mbps)', 2), ('success_pct', 'Success (%)', 1),
            ('attempts_failed', 'Failed attempts', 1), ('stall_s', 'Stall (s)', 1),
            ('recovery_s', 'Recovery (s)', 1)]
    out = []
    for scen in SCENARIOS:
        sub = summ[summ.scenario == scen]
        if sub.empty:
            continue
        out += [f'### {SCEN_LABEL[scen]}', '',
                '| Policy | runs | ' + ' | '.join(c[1] for c in cols) + ' |',
                '| --- | ---: | ' + ' | '.join('---:' for _ in cols) + ' |']
        for _, r in sub.iterrows():
            out.append(f'| {LABEL[r.policy]} | {int(r.runs)} | ' +
                       ' | '.join(fmt(r, c, nd) for c, _, nd in cols) + ' |')
        out.append('')
    open(path, 'w').write('\n'.join(out))


def grouped_bars(ax, summ, scens, metric, ylabel, title):
    x = np.arange(len(scens))
    w = 0.8 / len(POLICIES)
    for i, pol in enumerate(POLICIES):
        vals, errs = [], []
        for s in scens:
            r = summ[(summ.scenario == s) & (summ.policy == pol)]
            vals.append(r[metric].iloc[0] if len(r) else np.nan)
            errs.append(r[metric + '_std'].iloc[0] if len(r) else 0)
        ax.bar(x + (i - (len(POLICIES) - 1) / 2) * w, vals, w, yerr=errs,
               color=COLOR[pol], label=LABEL[pol], capsize=2,
               error_kw={'elinewidth': 0.8})
    ax.set_xticks(x, [SCEN_LABEL[s] for s in scens])
    ax.set_ylabel(ylabel)
    ax.set_title(title, loc='left', fontsize=10, fontweight='bold')


def plot_all(summ, runs):
    pdir = os.path.join(RES, 'plots')
    os.makedirs(pdir, exist_ok=True)
    present = [s for s in SCENARIOS if (summ.scenario == s).any()]

    fig, axes = plt.subplots(1, 2, figsize=(11, 3.8))
    grouped_bars(axes[0], summ, present, 'mean_lat', 'seconds', 'Mean request latency')
    grouped_bars(axes[1], summ, present, 'p95_lat', 'seconds', '95th-percentile latency')
    axes[0].legend(frameon=False)
    fig.tight_layout(); fig.savefig(os.path.join(pdir, 'latency.png')); plt.close(fig)

    fig, ax = plt.subplots(figsize=(6.5, 3.8))
    grouped_bars(ax, summ, present, 'thr_mbps', 'Mbit/s', 'Total throughput of all clients')
    ax.legend(frameon=False)
    fig.tight_layout(); fig.savefig(os.path.join(pdir, 'throughput.png')); plt.close(fig)

    fscen = [s for s in FAULT_SCENARIOS if s in present]
    if fscen:
        fig, axes = plt.subplots(1, 3, figsize=(13, 3.8))
        for ax, (met, yl, ti) in zip(axes, [
                ('stall_s', 'seconds', 'Service stall after fault'),
                ('recovery_s', 'seconds', 'Failover time (slowest client)'),
                ('attempts_failed', 'attempts', 'Failed download attempts')]):
            grouped_bars(ax, summ, fscen, met, yl, ti)
        axes[0].legend(frameon=False)
        fig.tight_layout(); fig.savefig(os.path.join(pdir, 'failure_metrics.png')); plt.close(fig)

    sc = [s for s in ('normal', 'congestion') if s in present]
    if sc:
        fig, axes = plt.subplots(1, len(sc), figsize=(5.5 * len(sc), 3.8), squeeze=False)
        for ax, s in zip(axes[0], sc):
            bottom = np.zeros(len(POLICIES))
            for srv in ('srv1', 'srv2', 'srv3'):
                vals = []
                for pol in POLICIES:
                    r = summ[(summ.scenario == s) & (summ.policy == pol)]
                    vals.append(100 * r['share_' + srv].iloc[0] if len(r) else 0)
                ax.bar([LABEL[p] for p in POLICIES], vals, bottom=bottom,
                       color=SERVER_COLOR[srv], label=srv)
                bottom += np.array(vals)
            ax.set_ylabel('% of completed requests')
            ax.set_title(f'Server share - {SCEN_LABEL[s]}', loc='left', fontsize=10, fontweight='bold')
            ax.tick_params(axis='x', labelrotation=15)
        axes[0][0].legend(frameon=False, title='servers (20/10/5 Mbps)')
        fig.tight_layout(); fig.savefig(os.path.join(pdir, 'server_share.png')); plt.close(fig)

    for scen in fscen:
        timeline(scen, runs, pdir)
    for scen in present:
        utilisation(scen, runs, pdir)
    return pdir


def timeline(scen, runs, pdir):
    pols = [p for p in POLICIES if (scen, p) in runs]
    fig, axes = plt.subplots(len(pols), 1, figsize=(9, 2.1 * len(pols) + 0.6),
                             sharex=True, squeeze=False)
    for ax, pol in zip(axes[:, 0], pols):
        df, ev = runs[(scen, pol)][0][1]
        t0 = ev.get('t_start') or df.t_start.min()
        ok, bad = df[df.status == 'OK'], df[df.status != 'OK']
        ax.scatter(ok.t_end - t0, ok.duration, s=7, color=COLOR[pol], label='completed')
        ax.scatter(bad.t_end - t0, bad.duration, s=16, marker='x', color='#d62728', label='failed attempt')
        for e in ev.get('events', []):
            ax.axvline(e['t'] - t0, color='black', ls='--', lw=0.9)
            ax.text(e['t'] - t0, ax.get_ylim()[1], ' ' + e['event'], fontsize=7, va='top')
        ax.set_ylabel('s'); ax.set_title(LABEL[pol], loc='left', fontsize=9, fontweight='bold')
    axes[0, 0].legend(frameon=False, ncol=2, loc='upper right', fontsize=7)
    axes[-1, 0].set_xlabel('time since start of load (s)')
    fig.suptitle(f'{SCEN_LABEL[scen]}: time per download attempt', x=0.01, ha='left', fontsize=11, fontweight='bold')
    fig.tight_layout(); fig.savefig(os.path.join(pdir, f'timeline_{scen}.png')); plt.close(fig)


def utilisation(scen, runs, pdir):
    pols = [p for p in POLICIES if (scen, p) in runs and
            os.path.exists(os.path.join(runs[(scen, p)][0][0], 'controller_metrics.jsonl'))]
    if not pols:
        return
    fig, axes = plt.subplots(len(pols), 1, figsize=(9, 2.0 * len(pols) + 0.6),
                             sharex=True, squeeze=False)
    for ax, pol in zip(axes[:, 0], pols):
        rundir, (df, ev) = runs[(scen, pol)][0]
        t0 = ev.get('t_start') or df.t_start.min()
        rows = [json.loads(l) for l in open(os.path.join(rundir, 'controller_metrics.jsonl')) if l.strip()]
        ts = [r['t'] - t0 for r in rows if 'util' in r]
        for key, name, col in (('1:4', 's1 to s2 path (10 Mbps)', '#2a9d8f'),
                               ('1:5', 's1 to s3 path (5 Mbps)', '#e76f51')):
            ax.plot(ts, [100 * r['util'].get(key, 0) for r in rows if 'util' in r],
                    color=col, label=name, lw=1.4)
        for e in ev.get('events', []):
            ax.axvline(e['t'] - t0, color='black', ls='--', lw=0.9)
        ax.set_ylim(0, 105); ax.set_ylabel('% util')
        ax.set_title(LABEL[pol], loc='left', fontsize=9, fontweight='bold')
    axes[0, 0].legend(frameon=False, ncol=2, loc='upper right', fontsize=7)
    axes[-1, 0].set_xlabel('time since start of load (s)')
    fig.suptitle(f'{SCEN_LABEL[scen]}: link utilisation seen by the controller', x=0.01, ha='left', fontsize=11, fontweight='bold')
    fig.tight_layout(); fig.savefig(os.path.join(pdir, f'utilisation_{scen}.png')); plt.close(fig)


def main():
    runs_df, runs = collect()
    if runs_df.empty:
        sys.exit(f'No results found under {RES}. Run ./run_experiments.sh first.')
    summ = summarise(runs_df)
    runs_df.to_csv(os.path.join(RES, 'all_runs.csv'), index=False)
    summ.to_csv(os.path.join(RES, 'summary.csv'), index=False)
    write_markdown(summ, os.path.join(RES, 'summary.md'))
    pdir = plot_all(summ, runs)
    print(open(os.path.join(RES, 'summary.md')).read())
    print('Plots written to', pdir)


if __name__ == '__main__':
    main()
