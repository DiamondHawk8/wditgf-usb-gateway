"""A local alignment offset per USB tracker, separate from sensor calibration."""

import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from heading_contract import topics


def _offset_path(device_id):
    topics(device_id)
    local_app_data = os.environ.get('LOCALAPPDATA')
    root = Path(local_app_data) if local_app_data else Path.home() / '.config'
    # Encoding the ID preserves distinct names on a case-insensitive Windows volume.
    filename = device_id.encode('ascii').hex() + '.json'
    return root / 'WDITGF' / 'heading-alignment' / filename


def _validate_offset(degrees):
    if type(degrees) not in (float, int) or not -180 <= degrees <= 180:
        raise ValueError('Enter an offset between -180 and +180 degrees.')
    return float(degrees)


def load_offset(device_id):
    try:
        return _validate_offset(json.loads(_offset_path(device_id).read_text(encoding='utf-8')))
    except FileNotFoundError:
        return 0.0
    except (ValueError, RecursionError):
        raise ValueError('Saved heading offset is invalid. Set it again or use --reset-heading-offset.') from None


def set_offset(device_id, degrees):
    degrees = _validate_offset(degrees)
    path = _offset_path(device_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent, delete=False)
    temporary_path = Path(temporary.name)
    try:
        with temporary:
            json.dump(degrees, temporary)
        temporary_path.replace(path)
    finally:
        temporary_path.unlink(missing_ok=True)
    return degrees


def reset_offset(device_id):
    _offset_path(device_id).unlink(missing_ok=True)


def align_heading(heading, offset):
    aligned = (heading + offset) % 360.0
    # A tiny negative float can round up to 360 after the modulo operation.
    return 0.0 if aligned == 360.0 else aligned
