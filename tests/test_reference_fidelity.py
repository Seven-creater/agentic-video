import pytest

from omni_story.evaluation import reference_fidelity as rf


def test_story_match_must_answer_every_reference_beat_and_scores_by_weight():
    ref = {'beats': [{'id': 'B1'}, {'id': 'B2'}]}
    valid = rf.match_valid(ref)
    with pytest.raises(ValueError, match='B1'):
        valid({'beats': [{'ref': 'B2', 'status': 'covered'}], 'relationship': 'kept', 'ending': 'kept', 'theme': 'kept'})
    match = valid({'beats': [{'ref': 'B1', 'status': 'covered'}, {'ref': 'B2', 'status': 'partial'}],
                   'relationship': 'kept', 'ending': 'lost', 'theme': 'partial', 'extra_confusions': []})
    assert rf.story_score(match) == round(100 * (.6 * .75 + .15 + 0 + .05), 1)


def test_lipsync_accepts_a_concealed_mouth_but_not_a_second_talker():
    base = dict(speaker_visible='yes', mouth='concealed', other_mouth='no', heard='yes')
    assert rf.lipsync_pass(base)
    assert not rf.lipsync_pass(dict(base, other_mouth='yes'))
    assert not rf.lipsync_pass(dict(base, speaker_visible='unclear'))
    assert rf.cer('老板，还是你稳啊！', '老板还是你稳啊') == 0.0
