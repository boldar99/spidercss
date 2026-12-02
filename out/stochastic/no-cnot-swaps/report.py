"""Write the ablation summary and comparison figure from the saved holdouts."""
import csv
import json
from pathlib import Path

import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
from matplotlib.lines import Line2D
from matplotlib.ticker import PercentFormatter
import numpy as np

from experiments.retiming_ablation import CODES, OUT, comparison

study=OUT.parent
def historical(model):
    with (study/(model+'-deposited-vs-optimized')/'comparison.csv').open() as f:
        return {r['code']:r for r in csv.DictReader(f)}
old={k:historical(k) for k in ('memory','zero-idle')}
rows=[]
for code in CODES:
    f=OUT/code
    strict=json.loads((f/'retiming.json').read_text())
    assert len(strict['trials'])==20 and len(strict['holdout'])==6
    def arm(holds):
        return dict(**comparison(holds), baseline_route=min(holds[:-1],key=lambda r:r['result']['per_billion'])['route'],
                    route=holds[-1]['route'], policy=holds[-1]['policy'], winner=holds[-1]['circuit'],
                    group=holds[-1].get('group',holds[-1].get('source')),
                    winner_counts=holds[-1]['result'],parent_counts=[r['result'] for r in holds[:-1]])
    item=dict(code=code,reference= strict['holdout'][0]['source'],
              timing_memory=arm(strict['holdout']),timing_no_idle_gain_pct=0)
    if code in CODES[:8]:
        basis=json.loads((f/'basis.json').read_text())
        item.update(basis_memory=arm(basis['memory']['holdout']),basis_no_idle=arm(basis['gate_only']['holdout']),
                    old_memory_gain_pct=float(old['memory'][code]['reduction_pct']),
                    old_memory_ft_pass=(code not in ('49_1_5','20_2_6')),
                    old_gate_gain_pct=float(old['zero-idle'][code]['reduction_pct']))
    for kind in ('timing_memory','basis_memory','basis_no_idle'):
        if kind not in item: continue
        armdata=item[kind]
        for r in [*armdata['parent_counts'],armdata['winner_counts']]:
            assert r['accepted']+r['discarded']+r['flagged']==r['shots']
            assert 0<=r['failures']<=r['accepted']
    rows.append(item)
(OUT/'summary.json').write_text(json.dumps(dict(p=.001,p_idle=.00001,
    metric='logical failures per billion accepted LUT shots',comparison='best of the five original routes',
    uncertainty='95% simultaneous log-rate-ratio intervals, Bonferroni over 140 comparisons',
    rows=rows),indent=2)+'\n')

fig,ax=plt.subplots(figsize=(10,7.8),layout='constrained')
y=np.arange(len(rows))[::-1].astype(float)
y[8:]-=.55
clrs=['#1b6483','#cb6b27','#535961']
for i,(row,v) in enumerate(zip(rows,y)):
    for kind,delta,col in [('timing_memory',.13,clrs[0]),('basis_memory',-.13,clrs[1])]:
        if kind not in row: continue
        gain=row[kind]['gain']; lo,hi=row[kind]['ci']
        ax.plot([lo,hi],[v+delta]*2,color=col,lw=2)
        ax.plot(gain,v+delta,marker='o',ms=7,color=col)
    if 'old_memory_gain_pct' in row:
        ax.plot(row['old_memory_gain_pct'],v-.13,marker='D' if row['old_memory_ft_pass'] else 'x',
                ms=6,mew=1.5,markerfacecolor='none',color=clrs[2])
ax.set_yticks(y,[x['code'] for x in rows],fontfamily='monospace')
ax.axhline((y[7]+y[8])/2,color='#bfc8cc',lw=.9)
ax.axvline(0,color='#818a90',lw=.9)
ax.set_xlim(-1, max(53,5+max(x['timing_memory']['gain'] for x in rows)))
ax.xaxis.set_major_formatter(PercentFormatter(100,0))
ax.tick_params(length=0,pad=7)
ax.grid(axis='x',alpha=.18);ax.set_axisbelow(True)
for side in ['top','left','right']:ax.spines[side].set_visible(False)
ax.set_xlabel('Reduction in logical failures per accepted shot versus the best original route',labelpad=12)
ax.set_title('Memory-noise LER after removing shared-wire CNOT swaps',loc='left',weight='bold',fontsize=16,pad=15)
legend=[Line2D([],[],marker='o',ls='',color=clrs[0],label='Retiming only'),
        Line2D([],[],marker='o',ls='',color=clrs[1],label='Basis selection + retiming'),
        Line2D([],[],marker='D',ls='',color=clrs[2],markerfacecolor='none',label='Prior full search'),
        Line2D([],[],marker='x',ls='',color=clrs[2],label='Prior winner failed FT check')]
fig.legend(handles=legend,loc='outside lower center',ncols=2,frameon=False,fontsize=10)
fig.savefig(OUT/'reductions.png',dpi=170)
for r in rows:
    print(r['code'],*(round(r[k]['gain'],3) for k in ('timing_memory','basis_memory','basis_no_idle') if k in r),r['timing_memory']['ci'],flush=True)
