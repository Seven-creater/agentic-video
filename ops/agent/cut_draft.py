"""Patch a cut batch by stable source-window IDs and exact integer offsets."""
def conflicts(data, cuts):
    result = []
    for slot, cut in cuts:
        source = data['pool'][cut['shot']]
        start = round(source['start'] * 30) + cut['offset']
        for sha, a, b in data['protected']:
            lo, hi = max(a, start), min(b, start + cut['frames'])
            if sha == source['source_sha'] and lo < hi:
                result.append((sha, lo, hi, slot))
    return result


def legal_ranges(source, frames, reserved):
    """Inclusive local start-frame ranges. Removed intervals include partial overlaps."""
    origin = round(source['start'] * 30)
    last = source['frames'] - frames
    cuts = sorted((max(0, a - origin - frames + 1), min(last, b - origin - 1))
                  for sha, a, b, _ in reserved if sha == source['source_sha'])
    result, start = [], 0
    for lo, hi in cuts:
        if hi < start or lo > last:
            continue
        if lo > start:
            result.append([start, lo - 1])
        start = max(start, hi + 1)
    if start <= last:
        result.append([start, last])
    return result


class CutDraft:
    def __init__(self, data, slots, prefix):
        self.data = data
        self.lengths = {s['id']: s['length'] for s in slots}
        self.reserved = conflicts(data, enumerate(prefix, 1))
        self.rows = {}
        self.version = 0

    def menu(self):
        # Slots of equal length share the same admissible starts.
        return {n: {k: ranges for k, source in self.data['pool'].items()
                    if (ranges := legal_ranges(source, n, self.reserved))}
                for n in sorted(set(self.lengths.values()))}

    def apply(self, rows, version):
        if version != self.version:
            return None, {'code':'stale_draft', 'version':self.version}
        if not isinstance(rows, list) or not rows or not all(isinstance(r, dict) for r in rows):
            return None, {'code':'rows_expected'}
        ids = [r.get('slot') for r in rows]
        if any(type(i) is not int or i not in self.lengths for i in ids):
            return None, {'code':'unknown_slot','expected':list(self.lengths)}
        if ids != sorted(set(ids)) or (not self.version and ids != list(self.lengths)):
            return None, {'code':'slot_order','expected':list(self.lengths) if not self.version else sorted(set(ids))}
        proposal = dict(self.rows)
        proposal.update(zip(ids, rows))
        kept, selected, errors = {}, [], []
        used = self.reserved.copy()
        for slot, length in self.lengths.items():
            row = proposal.get(slot)
            if not row:
                errors.append({'slot':slot,'code':'missing'})
                continue
            shot, offset = row.get('shot'), row.get('offset')
            source = self.data['pool'].get(shot) if isinstance(shot, str) else None
            if not source or type(offset) is not int:
                errors.append({'slot':slot,'code':'unknown_window_or_offset'})
                continue
            ranges = legal_ranges(source, length, used)
            if not any(a <= offset <= b for a,b in ranges):
                origin = round(source['start'] * 30) + offset
                overlaps = [[i,a,b] for sha,a,b,i in used
                            if sha == source['source_sha'] and origin < b and a < origin + length]
                errors.append({'slot':slot,'code':'outside_source' if offset<0 or offset+length>source['frames'] else 'used_action',
                               'window':shot,'conflicts':overlaps,'available_offsets':ranges})
                continue
            cut = dict(shot=shot,offset=offset,frames=length)
            kept[slot] = dict(slot=slot,shot=shot,offset=offset)
            selected.append(cut)
            used.extend(conflicts(self.data, [(slot,cut)]))
        self.version += 1
        self.rows = kept
        response = dict(version=self.version,kept=list(kept),errors=errors)
        return (None if errors else selected), response
