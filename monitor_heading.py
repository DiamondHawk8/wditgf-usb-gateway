"""Display provisional HEAD rows, invalidate stale data, and reconnect USB.

python monitor_heading.py --port COM6
Uses pyserial==3.5 and capture_calibration.py from this package. No MQTT.
"""
import argparse
import math
import time
from capture_calibration import LineFramer

def parse_head(line):
    try:
        fields=line.decode('ascii').split(',')
        if len(fields)!=11 or fields[0]!='HEAD': return None
        counters=tuple(int(v) for v in fields[1:4])
        if any(not 0<=v<2**32 for v in counters): return None
        angles=[None if v=='null' else float(v) for v in fields[4:8]]
        for i,v in enumerate(angles):
            if v is not None and (not math.isfinite(v) or not 0<=v<(360 if i<3 else 181)):
                return None
        if fields[8]=='ok' and angles[0] is None: return None
        if fields[8]!='ok' and angles[0] is not None: return None
        if fields[9]!='fitted_unvalidated' or fields[10] not in ('level','tilt'): return None
        delta=abs(counters[1]-counters[2])
        if min(delta,2**32-delta)>100: return None
        return counters,angles,fields[8],fields[9],fields[10]
    except (ValueError,UnicodeError): return None


class StreamState:
    def __init__(self): self.invalidate()
    def invalidate(self):
        self.previous=None
        self.last_received=None
    def accept(self,row,now):
        counters=row[0]
        if self.previous is not None:
            steps=[(a-b)%(2**32) for a,b in zip(counters,self.previous)]
            if steps[0]==0: return False
            if any(s==0 or s>=2**31 for s in steps):
                # Possible reset with a missed BOOT line. Clear old state and
                # discard this row; require another new row to resume display.
                self.invalidate(); return False
        self.previous=counters; self.last_received=now
        return True
    def stale(self,now):
        return self.last_received is None or now-self.last_received>=3.0


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--port',default='COM6')
    args=parser.parse_args()
    try: import serial
    except ImportError:
        parser.exit(1,'Install pyserial: python -m pip install pyserial==3.5\n')
    try:
        while True:
            try:
                with serial.Serial(args.port,115200,timeout=.2) as port:
                    port.reset_input_buffer(); framer=LineFramer(); state=StreamState()
                    announced_stale=True
                    print(f'CONNECTED {args.port} | waiting for fresh HEAD data | calibration=fitted_unvalidated',flush=True)
                    while True:
                        chunk=port.read(min(max(port.in_waiting,1),4096))
                        now=time.monotonic()
                        for line in framer.feed(chunk):
                            if line.startswith((b'BOOT,',b'ERROR,')) or (line.startswith(b'INFO,') and b'init=FAIL' in line):
                                state.invalidate(); announced_stale=True
                                print('UNAVAILABLE | '+line.decode('ascii',errors='replace'),flush=True)
                                continue
                            if line.startswith(b'INFO,'):
                                print(line.decode('ascii',errors='replace'),flush=True)
                            row=parse_head(line)
                            if row is None: continue
                            if not state.accept(row,now):
                                if state.stale(now) and not announced_stale:
                                    print('UNAVAILABLE | source counter/time restarted; waiting for a fresh row',flush=True)
                                    announced_stale=True
                                continue
                            counters,angles,status,cal,mode=row
                            heading='--' if angles[0] is None else f'{angles[0]:6.2f} deg'
                            tilt='--' if angles[3] is None else f'{angles[3]:.1f} deg'
                            print(f'FRESH | heading={heading} | mode={mode} | board tilt={tilt} | status={status} | cal={cal} | seq={counters[0]}',flush=True)
                            announced_stale=False
                        if state.stale(now) and not announced_stale:
                            print('STALE | heading=-- | no new HEAD data for 3 seconds',flush=True)
                            announced_stale=True
            except (serial.SerialException,OSError) as error:
                print(f'DISCONNECTED | heading=-- | {error} | retrying {args.port}',flush=True)
                time.sleep(1.0)
    except KeyboardInterrupt:
        print('\nStopped; heading unavailable.')

if __name__=='__main__': main()
