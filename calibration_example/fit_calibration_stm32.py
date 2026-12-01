"""Fit a positive-definite magnetic ellipsoid; coefficients remain unvalidated.

Usage: python fit_calibration.py calibration/mag_sweep.csv --out fitted
Requires NumPy and SciPy. This is offline fitting, not live heading processing.
The symmetric positive-definite square root avoids adding a Cholesky rotation
to the calibrated field. Absolute field strength and magnetic north are not
identified by this norm-only fit.
"""
import argparse
import csv
import hashlib
import itertools
import json
from pathlib import Path
import platform
import numpy as np
import scipy
from scipy.optimize import least_squares


def fit(m):
    scale=1000.0
    x=np.asarray(m,dtype=float)/scale
    D=np.column_stack((x[:,0]**2,x[:,1]**2,x[:,2]**2,
                      2*x[:,0]*x[:,1],2*x[:,0]*x[:,2],2*x[:,1]*x[:,2],2*x))
    q,_,rank,_=np.linalg.lstsq(D,np.ones(len(x)),rcond=None)
    if rank != 9:
        raise ValueError("Insufficient 3D coverage: ellipsoid design is rank deficient")
    Q=np.array([[q[0],q[3],q[4]],[q[3],q[1],q[5]],[q[4],q[5],q[2]]])
    c=-np.linalg.solve(Q,q[6:]); W=Q/(1+c@Q@c)
    L=np.linalg.cholesky(W)
    initial=np.r_[c,np.log(np.diag(L)),L[1,0],L[2,0],L[2,1]]
    def unpack(p):
        L=np.diag(np.exp(p[3:6])); L[1,0],L[2,0],L[2,1]=p[6:9]
        return p[:3],L@L.T
    def residual(p):
        c,W=unpack(p); y=x-c
        return np.sqrt(np.einsum('ni,ij,nj->n',y,W,y))-1
    result=least_squares(residual,initial,loss='soft_l1',f_scale=.015,max_nfev=3000)
    if not result.success:
        raise ValueError("Calibration optimizer did not converge")
    c,W=unpack(result.x); values,vectors=np.linalg.eigh(W)
    if np.any(values<=0): raise ValueError("Invalid ellipsoid")
    matrix=(vectors*np.sqrt(values))@vectors.T/scale
    return c*scale,matrix


def radial_stats(m,b,A):
    error=np.linalg.norm((m-b)@A.T,axis=1)-1
    return {'rms_percent':float(np.sqrt(np.mean(error**2))*100),
            'p95_absolute_percent':float(np.percentile(abs(error),95)*100),
            'max_absolute_percent':float(np.max(abs(error))*100)}


def analyze(path):
    columns=['host_elapsed_s','seq','acc_read_ms','mag_read_ms','ax','ay','az','mx','my','mz']
    with Path(path).open(newline='',encoding='utf-8-sig') as f:
        reader=csv.DictReader(f)
        if reader.fieldnames!=columns: raise ValueError('Unexpected CSV columns')
        data=np.array([[float(row[k]) for k in columns] for row in reader])
    if len(data)<300 or data.shape[1]!=10 or not np.isfinite(data).all():
        raise ValueError('Need at least 300 finite, complete samples')
    if np.any(data[:,1:]!=np.floor(data[:,1:])): raise ValueError('Noninteger raw data')
    if np.any((data[:,1:4]<0)|(data[:,1:4]>2**32-1)): raise ValueError('Counter out of range')
    if np.any((data[:,4:]<-32768)|(data[:,4:]>32767)): raise ValueError('Raw count out of range')
    steps=(np.diff(data[:,1:4],axis=0).astype(np.int64))%(2**32)
    if np.any(steps[:,0]!=1) or np.any(steps[:,1:]<=0) or np.any(steps[:,1:]>=2**31):
        raise ValueError('Gap, reset, duplicate, or non-advancing source time in capture')
    if np.any(np.diff(data[:,0])<=0) or np.max(np.diff(data[:,0]))>=3:
        raise ValueError('Host timing is not continuous')
    skew=abs(data[:,2]-data[:,3]); skew=np.minimum(skew,2**32-skew)
    if np.max(skew)>100: raise ValueError('Sensor pair times too far apart')
    a=data[:,4:7]; m=data[:,7:10]
    b,A=fit(m); corrected=(m-b)@A.T; u=corrected/np.linalg.norm(corrected,axis=1)[:,None]
    octants=np.bincount((u>0)@np.array([1,2,4]),minlength=8)
    moment=np.linalg.eigvalsh(u.T@u/len(u))
    folds=[]
    for block in np.array_split(np.arange(len(m)),3):
        keep=np.ones(len(m),bool); keep[block]=False
        bb,AA=fit(m[keep])
        folds.append({'first_row':int(block[0]),'last_row':int(block[-1]),
                      'bias_counts':bb.tolist(),**radial_stats(m[block],bb,AA)})
    full=radial_stats(m,b,A)
    usable=(octants.min()>=10 and moment.min()>.08 and np.linalg.cond(A)<3
            and full['rms_percent']<6 and full['p95_absolute_percent']<12
            and max(f['rms_percent'] for f in folds)<10)
    # Axis consistency: relative sign/permutation only. Global inversion remains
    # ambiguous, and near-1g does not guarantee absence of linear acceleration.
    an=np.linalg.norm(a,axis=1); stable=abs(an*.000061-1)<.08
    aa=a[stable]/an[stable,None]
    candidates=[]
    for perm in itertools.permutations(range(3)):
        for signs in itertools.product([-1,1],repeat=3):
            dot=np.sum(aa*u[stable][:,perm]*signs,axis=1)
            candidates.append({'permutation':perm,'signs':signs,
                               'dot_std':float(np.std(dot)), 'dot_median':float(np.median(dot))})
    candidates.sort(key=lambda v:v['dot_std'])
    digest=hashlib.sha256(Path(path).read_bytes()).hexdigest()
    report={'schema':'swen549-offline-calibration-v1','calibration_id':digest[:12],
      'source_file':Path(path).name,'source_sha256':digest,
      'status':'fitted_unvalidated' if usable else 'rejected',
      'sensor':'LSM303C','board':'STM32L476G Discovery MB1184 C-02',
      'board_label':'218490881','bsp_version':'2.0.7',
      'units':{'input':'raw signed counts','output':'unit sphere; not microtesla'},
      'formula':'corrected = matrix @ (raw - bias)',
      'bias_counts':b.tolist(),'matrix_per_count':A.tolist(),
      'samples':len(data),'duration_s':float(data[-1,0]-data[0,0]),
      'mean_rate_hz':float((len(data)-1)*1000/steps[:,1].sum()),
      'maximum_host_gap_s':float(np.max(np.diff(data[:,0]))),
      'maximum_pair_skew_ms':float(np.max(skew)), 'sequence_gaps':0,
      'octant_counts':octants.tolist(),'direction_moment_eigenvalues':moment.tolist(),
      'matrix_condition':float(np.linalg.cond(A)), 'radial_fit':full,
      'held_out_contiguous_thirds':folds,'axis_check_near_1g_samples':int(stable.sum()),
      'best_relative_axis_candidates':candidates[:4],
      'raw_to_body_flu':[[0,1,0],[1,0,0],[0,0,1]],
      'physical_heading_validation':'pending',
      'absolute_north_and_global_sign':'not proven by norm-only fitting',
      'analysis_versions':{'python':platform.python_version(),'numpy':np.__version__,'scipy':scipy.__version__}}
    return report,m,corrected,data[:,0]


def header(report):
    def numbers(v): return ', '.join(f'{x:.10e}f' for x in v)
    return ('/* Measured board-specific coefficients. Regenerate for another board/mount. */\n'
      '#ifndef HEADING_BOARD_CALIBRATION_H\n#define HEADING_BOARD_CALIBRATION_H\n'
      f'#define HEADING_CALIBRATION_ID "{report["calibration_id"]}"\n'
      f'static const float heading_mag_bias[3] = {{{numbers(report["bias_counts"])}}};\n'
      'static const float heading_mag_matrix[3][3] = {\n'+
      ',\n'.join('    {'+numbers(row)+'}' for row in report['matrix_per_count'])+
      '\n};\n#endif\n')


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('csv',type=Path); p.add_argument('--out',type=Path,required=True)
    args=p.parse_args()
    if args.out.exists(): p.error('Choose a new output directory; existing results are preserved')
    report,_,_,_=analyze(args.csv)
    args.out.mkdir(parents=True)
    (args.out/'calibration.json').write_text(json.dumps(report,indent=2)+'\n')
    if report['status']=='rejected':
        print('Capture failed calibration quality gates; see calibration.json'); return 2
    (args.out/'heading_board_calibration.h').write_text(header(report))
    print(json.dumps({'status':report['status'],'samples':report['samples'],
                      'radial_fit':report['radial_fit']},indent=2))
    return 0

if __name__=='__main__': raise SystemExit(main())
