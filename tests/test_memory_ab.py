import json

from omni_story.evaluation.memory_ab import compare, markdown


def put(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False))


def call(name, sha, start, end):
    return dict(name=name, request_sha256=sha, submitted_at=f'2026-11-29T00:00:{start:02d}+00:00',
                completed_at=f'2026-11-29T00:00:{end:02d}+00:00', repair_of=None,
                usage={'completion_tokens_details': {'reasoning_tokens': 5}})


def test_pair_counts_cost_once_and_frame_level_memory_adoption(tmp_path):
    off, on = tmp_path / 'off', tmp_path / 'on'
    put(off / 'creative/library_state.json', {'calls': [
        call('material_scene_browser_masks_vl_aaaaaaaa1', 'a', 0, 10),
        call('material_scene_browser_masks_vl_bbbbbbbb2', 'b', 10, 20),
        call('material_scene_script_1_1', 'c', 20, 30)]})
    copied = call('material_scene_scene_sources_m01', 'd', 5, 9)
    put(on / 'creative/library_state.json', {'calls': [
        call('material_scene_browser_masks_vl_aaaaaaaa1', 'a', 0, 4), copied]})
    put(on / 'creative/evaluations/x/speaker/requests/r/library_state.json', {'calls': [copied]})
    edit = on / 'creative/evaluations/x/speaker'
    put(edit / 'locked_mouth_hints.json', {'scope': 's', 'hints': {'M1': [{'actor': 'A', 'start': 10, 'end': 14}]}})
    put(edit / 'outcome.json', {'selected': 'revision'})
    put(edit / 'revision_render.json', {'cuts': [{'at': 0, 'clip': 'M1', 'in': 10}]})
    put(edit / 'revision_score.json', {'lines': [{'id': 'l1', 'confirmed_at': [0, 1, 2]}]})
    put(edit.parent / 'bundle/bundle.json', {'lines': [
        {'id': 'l1', 'actor': 'A', 'voice_frames': [0, 1, 2, 3, 4, 5]},
        {'id': 'l0', 'actor': 'A', 'on_screen': False, 'voice_frames': [0, 1]}]})
    for side, pic in (('off', 40), ('on', 55)):
        put(tmp_path / f'{side}.json', {k: {'score': v} for k, v in
                                        dict(story=80, picture=pic, script=90, lipsync=100).items()})
    manifest = tmp_path / 'm.json'
    put(manifest, {'pairs': [{'template': 't', 'library_size': 3,
                              'off': {'trial': str(off), 'report': str(tmp_path / 'off.json')},
                              'on': {'trial': str(on), 'report': str(tmp_path / 'on.json')}}]})

    s = compare(manifest)
    p = s['pairs'][0]
    assert p['on']['stats']['requests'] == 2            # copied request counted once
    assert p['off']['stats']['windows_watched'] == 2
    assert p['on']['stats']['busy_s'] == 8.0             # 0-4 and 5-9, the gap is not counted
    assert p['delta'] == dict(requests=-1, selection_requests=-1, selection_seconds=-16.0,
                              windows_watched=-1, busy_s=-22.0, wall_s=-21.0, story=0, picture=15, script=0, lipsync=0)
    # frames 0-3 sit in the hint (source 10-13); 0-2 confirmed by review, 3 not; off-screen line ignored
    assert p['on']['memory'] == dict(edits=1, hint_spans=1, voiced_frames=6, adopted_frames=4,
                                     adopted_confirmed=3, adopted_unconfirmed=1)
    assert p['off']['quality']['picture'] == 40 and 'memory' not in p['off']
    assert s['curve'][3]['picture'] == 15
    assert '| t | 3 | -1 |' in markdown(s)
